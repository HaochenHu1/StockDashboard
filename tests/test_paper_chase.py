"""Bounded entry repricing of the Paper Trading tab (offline: scripted paper account, fake clock, temp database).

Only the last test uses the application entry point (create_app in mock mode, real clock). Nothing here can reach
OpenD: the scripted gateway has no network code and refuses every order that is not SIMULATE.
"""
import asyncio
import datetime as dt
import sqlite3
import time as real_time
from decimal import Decimal
from types import SimpleNamespace

import pytest

from backend.config import ConfigStore
from backend.gateway.base import OpenDError
from backend.paper import broker as broker_mod
from backend.paper import calendar as calendar_mod
from backend.paper import chase
from backend.paper import engine as engine_mod
from backend.paper import store as paper_store
from backend.paper.calendar import CT, build_session
from backend.paper.engine import PaperTradingService
from backend.paper.selector import quote_of
from backend.paper.store import PaperStore
from backend.timeutil import ET
from test_paper import H, _signal, client, set_session, spy_orders, wait  # noqa: F401  (client is a fixture)

ACC = 4242
LIVE = {"SUBMITTED", "FILLED_PART"}
D = Decimal


# ------------------------------------------------------------------ pure rules
def test_price_cap_and_historical_examples():
    assert chase.price_cap(1.14) == D("1.19") and chase.price_cap(0.49) == D("0.53")
    assert chase.next_limit(1.17, 1.14, 1.14)[0] == D("1.18")
    assert chase.next_limit(0.53, 0.49, 0.49)[0] == D("0.53")          # ask + 0.01 is cut at the cap
    assert chase.next_limit(0.54, 0.49, 0.49)[0] is None               # never 0.54 for the 731C
    assert chase.next_limit(1.20, 1.14, 1.14)[0] is None
    assert chase.next_limit(1.19, 1.18, 1.14)[0] == D("1.19")          # still anchored to the FIRST limit
    assert chase.next_limit(1.19, 1.19, 1.14)[0] is None               # strictly higher only
    assert chase.next_limit(1.10, 1.14, 1.14)[0] is None
    assert chase.price_cap(0.05) == D("0.05") and chase.price_cap(None) is None


def test_time_and_leg_bounds():
    assert chase.time_problem(100, 115, 1) is None and chase.time_problem(100, 115, 2) is None
    assert chase.time_problem(100.1, 115, 1) and chase.time_problem(100, None, 1)
    assert chase.time_problem(0, 45, 3)
    assert [chase.leg_name(i) for i in (1, 2, 3)] == ["E", "E2", "E3"]


@pytest.mark.parametrize("side,sign", [("CALL", 1), ("PUT", -1)])
def test_signal_and_spy_rules_are_symmetric(side, sign):
    def row(gap):
        return {"ema": 700 + sign * gap, "vwap": 700.0}
    assert chase.signal_problem(side, row(0.1), row(0.2), sign * 0.1) is None
    assert chase.signal_problem(side, row(-0.1), row(0.2), sign * 0.1)      # closed bar flipped
    assert chase.signal_problem(side, row(0), row(0.2), sign * 0.1)
    assert chase.signal_problem(side, row(0.1), row(0.05), sign * 0.1)      # forming bar vetoes
    assert chase.signal_problem(side, row(0.1), None, sign * 0.1)           # missing data refuses

    def spy(*moves, t0=100):
        return [(t0 + i, 700 + sign * m) for i, m in enumerate(moves)]
    ok = spy(0.10, 0.12, 0.13, 0.14)
    check = lambda s, now=103, ref=700.1: chase.spy_problem(side, s, now, 700.0, 700 + sign * (ref - 700))  # noqa: E731
    assert check(ok) is None
    assert check(ok[:3])                                       # spans only 2 seconds
    assert check([ok[0], ok[3]])                               # two samples
    assert check(ok, now=106.5)                                # last one older than 3 s
    assert check(spy(0.10, 0.20, 0.20, 0.14))                  # pulled back 0.06
    assert check(spy(0.10, 0.18, 0.18, 0.13)) is None          # exactly 0.05 is allowed
    assert check(ok, ref=700.2)                                # below the price at the last submit
    assert check(spy(-0.4, -0.3, -0.2, -0.1), ref=699.0)       # wrong side of the signal close


def test_option_rules_need_the_whole_market_to_move():
    def q(bid, ask, ts, vol=10):
        return {"bid": bid, "ask": ask, "bid_ts": ts, "ask_ts": ts, "ask_vol": vol}
    seen = [q(1.13, 1.16, 99), q(1.15, 1.17, 100)]
    check = lambda b, s=seen, now=100, fb=1.10: chase.option_problem(b, s, now, 1.14, fb, 10, 1)  # noqa: E731
    now_q = seen[-1]
    assert check(now_q) is None
    assert check(now_q, s=[now_q])                             # one quote is not a trend
    assert check(now_q, s=[q(1.13, 1.16, 99.5), now_q])        # source times under 1 s apart
    assert check(now_q, now=103.5) and check({**now_q, "bid_ts": 90}) and check({**now_q, "ask_ts": None})
    assert "价差扩大" in check(q(1.10, 1.17, 100), s=[q(1.10, 1.16, 99)])          # only the ask rose
    assert "价差" in check(q(1.04, 1.17, 100), fb=1.0)          # over the 10 % limit
    assert check(q(1.15, 1.17, 100, vol=0))
    assert check(q(1.12, 1.14, 100))                           # still marketable: leave it alone
    assert check(q(1.13, 1.15, 100), s=[q(1.15, 1.18, 99)])    # falling again


# ------------------------------------------------------------------ scripted engine
class Paper:
    """Scripted paper account. Records everything; a BUY while another one is live or filled is a test failure."""
    is_mock = False

    def __init__(self, clock):
        self.clock, self.orders, self.cancels, self.sent, self.bad = clock, [], [], [], []
        self.on_place = self.on_cancel = self.on_acc = None
        self.env, self.quote, self.spy, self.opt_ts, self.spy_ts, self.snaps = "SIMULATE", {}, 0.0, None, None, 0
        self.code = ""
        self.lists, self.list_down, self.hidden = 0, False, set()

    def connection_state(self):
        return "connected"

    def trade_ready(self):
        return True

    # client interface -------------------------------------------------
    async def acc_list(self, *a):
        if self.on_acc:
            self.on_acc()
        return [{"acc_id": ACC, "trd_env": self.env, "sim_acc_type": "STOCK_AND_OPTION", "trdmarket_auth": ["US"]}]

    def new(self, kw):
        o = {"order_id": f"O{len(self.orders) + 1}", "code": kw["code"], "trd_side": kw["side"], "qty": kw["qty"],
             "price": kw["price"], "remark": kw["remark"], "order_status": "SUBMITTED", "dealt_qty": 0.0,
             "dealt_avg_price": 0.0, "at": self.clock.t}
        self.orders.append(o)
        return o

    def rule(self, ok, what):
        """The broker layer catches exceptions, so violations are recorded and asserted by the fixture."""
        if not ok:
            self.bad.append(what)

    async def place_order(self, **kw):
        self.rule(kw["env"] == "SIMULATE" and kw["acc_id"] == ACC, f"not the paper account: {kw}")
        if kw["side"] == "BUY":
            self.rule(kw["qty"] == 1, f"quantity {kw}")
            self.rule(not [o for o in self.buys if o["order_status"] in LIVE or o["dealt_qty"]], f"two live buys {kw}")
        self.sent.append(kw)
        if self.on_place:
            r = self.on_place(kw)
            if r is not None:
                return r
        return [dict(self.new(kw))]

    async def cancel_order(self, *, order_id, env, acc_id):
        self.rule(env == "SIMULATE" and acc_id == ACC, "cancel outside the paper account")
        self.cancels.append((order_id, self.clock.t))
        o = next(o for o in self.orders if o["order_id"] == order_id)
        if self.on_cancel:
            return self.on_cancel(o)
        o["order_status"] = "CANCELLED_ALL"
        return [{}]

    async def order_list(self, *, env, acc_id, **kw):
        self.rule(env == "SIMULATE" and acc_id == ACC, "order list outside the paper account")
        self.lists += 1
        if self.list_down:
            raise OpenDError("order list unavailable")
        return [dict(o) for o in self.orders if o["order_id"] not in self.hidden]

    def option(self):
        return {"code": self.code, "option_type": self.quote["type"], "option_strike_price": 732.0,
                "bid_price": self.quote["bid"], "ask_price": self.quote["ask"], "bid_vol": 20.0,
                "ask_vol": self.quote.get("vol", 20.0), "update_time": self.opt_ts or self.clock.t}

    async def snapshot(self, codes, *a):
        self.snaps += 1
        return [self.option() if c == self.code else
                {"code": c, "last_price": self.spy, "update_time": self.spy_ts or self.clock.t} for c in codes]

    # helpers -----------------------------------------------------------
    @property
    def buys(self):
        return [o for o in self.orders if o["trd_side"] == "BUY"]

    @property
    def sells(self):
        return [o for o in self.orders if o["trd_side"] == "SELL"]

    @staticmethod
    def fill(o, px, qty=1.0, status="FILLED_ALL"):
        o.update(dealt_qty=qty, dealt_avg_price=px, order_status=status)


class Harness:
    def __init__(self, tmp_path, monkeypatch, side="CALL", at=(2026, 12, 22, 9, 18, 3), day_type="WHOLE"):
        base = dt.datetime(*at, tzinfo=CT)
        self.clock = clock = SimpleNamespace(t=float(int(base.timestamp())))
        self.t0 = clock.t
        fake = SimpleNamespace(time=lambda: clock.t, monotonic=lambda: clock.t - self.t0 + 1000.0)
        now_ct = lambda: dt.datetime.fromtimestamp(clock.t, CT)  # noqa: E731
        monkeypatch.setattr(engine_mod, "time", fake)
        monkeypatch.setattr(broker_mod, "time", fake)
        monkeypatch.setattr(engine_mod, "now_ct", now_ct)
        monkeypatch.setattr(calendar_mod, "now_ct", now_ct)
        self.dir, self.side, self.sign, self.day_type = tmp_path, side, 1 if side == "CALL" else -1, day_type
        self.day = base.date()
        self.gw = Paper(clock)
        self.gw.code = f"US.SPY{base:%y%m%d}{side[0]}732000"
        self.cfg = ConfigStore(tmp_path / "config.yaml")           # defaults, plus the opt-in switch
        self.cfg.set(("paper_trading", "entry_chase"), {"enabled": True})
        end = int(clock.t // 180) * 180
        key = lambda e: dt.datetime.fromtimestamp(e, ET).strftime("%Y-%m-%d %H:%M:%S")  # noqa: E731
        self.key, self.next_key = key(end), key(end + 180)
        self.vwap, self.ema = 727.226, 727.226 + self.sign * 0.004
        self.close = 727.226 + self.sign * 1.06
        self.i = 0
        self.eng = self.boot()

    def boot(self):
        async def ok(*a, **k):
            return None
        app = SimpleNamespace(
            cfg=self.cfg, gw=self.gw, client=self.gw, hub=SimpleNamespace(publish=lambda *a: None),
            status=SimpleNamespace(rights={"us_qot_right": "LV3", "us_option_qot_right": "LV1"}, right_lost=False),
            subs=SimpleNamespace(subscribe=ok, unsubscribe=ok),
            store=SimpleNamespace(get=lambda c: {}, update=lambda *a: None))
        eng = PaperTradingService(app, self.dir)
        eng.day_types = {self.day.isoformat(): self.day_type}
        eng.session = build_session(self.day, self.day_type)
        eng.official.acc_id = ACC
        b = {"time_key": self.key, "open": self.vwap, "high": self.vwap, "low": self.vwap, "close": self.vwap,
             "volume": 1e6}
        eng.bars = [b]
        eng.rows = [{"time_key": self.key, "close": self.close, "ema": self.ema, "vwap": self.vwap,
                     "session": self.key[:10]}]
        eng.last_closed_key, eng.warm = self.key, True
        eng.chain_day = self.day.isoformat()

        async def near(priority):
            q = quote_of(self.gw.option())
            eng._merge_book(q["code"], q)
            return [q], 731.9
        eng._snapshot_near = near
        self.push(eng, 0.01)
        return eng

    def push(self, eng, move, forming=None):
        """SPY moves `move` beyond the signal close, in the signal's direction."""
        self.gw.spy = round(self.close + self.sign * move, 3)
        px = self.gw.spy if forming is None else forming
        eng.on_kline([{"code": "US.SPY", "k_type": "K_3M", "time_key": self.next_key, "open": px, "high": px,
                       "low": px, "close": px, "volume": 100.0}])

    def set(self, bid, ask, **kw):
        self.gw.quote = {"type": self.side, "bid": bid, "ask": ask, **kw}

    async def enter(self, bid=1.04, ask=1.14):
        self.eng.state = "RUNNING"
        self.set(bid, ask)
        await self.eng._enter({"time_key": self.key, "side": self.side, "close": self.close, "ema_prev": 0,
                               "vwap_prev": 0, "ema": self.ema, "vwap": self.vwap})
        assert self.eng.trade and self.gw.buys[0]["price"] == ask
        return self.eng.trade

    async def step(self, n=1, move=None, forming=None):
        for _ in range(n):
            self.i += 1
            self.clock.t += 1
            self.push(self.eng, 0.05 + 0.01 * self.i if move is None else move, forming)
            t = self.eng.trade
            if t and t["status"] != "entry_pending":        # held contract: the order-book push
                self.eng._merge_book(self.gw.code, quote_of(self.gw.option()))
            await self.eng._manage()

    async def until(self, pred, limit=60, **kw):
        for _ in range(limit):
            if pred():
                return
            await self.step(**kw)
        raise AssertionError(f"not reached; events: {[e['text'] for e in self.eng.db.events(20)]}")

    def restart(self):
        self.eng.db.close()
        self.eng = self.boot()
        return self.eng

    def row(self):
        return self.eng.db.trades(1)[0]

    @property
    def elapsed(self):
        return self.clock.t - self.t0


@pytest.fixture()
def make(tmp_path, monkeypatch):
    made = []

    def build(**kw):
        made.append(Harness(tmp_path, monkeypatch, **kw))
        return made[-1]
    yield build
    for h in made:
        h.eng.db.close()
        assert not h.gw.bad, h.gw.bad


# ------------------------------------------------------------------ following the ask
@pytest.mark.parametrize("side,first,later,second,tp,sl", [
    ("CALL", (1.04, 1.14), (1.15, 1.17), 1.18, "1.42", "0.94"),     # prices of 2026-12-22 09:18 CT (then XSP 732C)
    ("CALL", (0.47, 0.49), (0.51, 0.53), 0.53, "0.64", "0.42"),     # prices of 2026-12-22 12:39 CT (then XSP 731C)
    ("PUT", (1.04, 1.14), (1.15, 1.17), 1.18, "1.42", "0.94"),
])
def test_follows_a_rising_ask_and_manages_the_real_fill(make, side, first, later, second, tp, sl):
    h = make(side=side)

    async def go():
        t = await h.enter(*first)
        h.set(*later)
        await h.step(4)
        assert not h.gw.cancels                                 # rests at least 5 s
        await h.until(lambda: len(h.gw.buys) == 2)
        assert [o["price"] for o in h.gw.buys] == [first[1], second]
        assert [o["remark"].rsplit(":", 1)[1] for o in h.gw.buys] == ["E", "E2"]
        assert h.gw.buys[0]["order_status"] == "CANCELLED_ALL" and h.elapsed <= 10
        r = h.row()
        assert r["id"] == t["id"] and r["entry_seq"] == 2 and r["entry_first_limit"] == first[1]
        assert r["entry_first_bid"] == first[0] and r["entry_deadline"] == h.t0 + 45 and r["created_ts"] == h.t0
        h.gw.fill(h.gw.buys[1], second)
        await h.until(lambda: h.eng.trade["status"] == "open", 6)
        assert h.eng.trade["entry_price"] == second and h.eng.trade["qty"] == 1
        assert h.eng._levels(h.eng.trade) == (D(tp), D(sl))     # +/-20 % of the actual fill
        h.set(float(tp), float(tp) + 0.02)
        await h.step()
        assert len(h.gw.sells) == 1 and h.gw.sells[0]["qty"] == 1 and h.eng.trade["exit_reason"].startswith("止盈")
        assert len(h.gw.buys) == 2
    asyncio.run(go())


def test_731c_ask_above_cap_is_not_followed(make):
    h = make()

    async def go():
        await h.enter(0.47, 0.49)
        h.set(0.51, 0.53)
        await h.until(lambda: h.gw.cancels)
        h.set(0.52, 0.54)                                       # rose past the 0.53 cap while cancelling
        await h.until(lambda: h.eng.trade is None)
        assert len(h.gw.buys) == 1 and h.row()["status"] == "cancelled" and "上限" in h.row()["note"]
    asyncio.run(go())


def test_marketable_order_is_left_alone_until_the_timeout(make):
    h = make()

    async def go():
        await h.enter()
        h.set(1.12, 1.14)
        await h.until(lambda: h.eng.trade is None)
        assert len(h.gw.buys) == 1 and [t - h.t0 for _, t in h.gw.cancels] == [15.0]
    asyncio.run(go())


def test_never_more_than_three_orders_above_the_cap_or_past_the_deadline(make):
    h = make()

    async def go():
        await h.enter(0.98, 1.00)
        while h.eng.trade:
            ask = round(h.gw.buys[-1]["price"] + 0.01, 2)       # always just out of reach
            h.set(round(ask - 0.01, 2), ask)
            await h.step()
            assert h.elapsed < 60
        prices = [o["price"] for o in h.gw.buys]
        assert prices == [1.00, 1.02, 1.04] and max(prices) <= 1.05
        assert all(o["at"] - h.t0 <= 30 for o in h.gw.buys) and max(t for _, t in h.gw.cancels) - h.t0 <= 45
        assert all(o["order_status"] == "CANCELLED_ALL" for o in h.gw.buys)
        assert len(h.eng.db.trades(10)) == 1
    asyncio.run(go())


def _frozen_option(h):
    h.gw.opt_ts = h.t0 + 1


def _frozen_spy(h):
    h.gw.spy_ts = h.t0 + 1


@pytest.mark.parametrize("quote,setup,step", [
    ((1.15, 1.17), _frozen_option, {}),                          # the same old option quote again and again
    ((1.15, 1.17), _frozen_spy, {}),
    ((1.04, 1.17), None, {}),                                    # spread over 10 %
    ((1.15, 1.20), None, {}),                                    # ask above the cap
    ((1.15, 1.17), None, {"move": -0.05}),                       # SPY back through the signal close
    ((1.15, 1.17), None, {"forming": 727.0}),                    # the forming bar vetoes
    ((1.15, 1.17), lambda h: h.cfg.set(("paper_trading", "entry_chase"), {"enabled": False}), {}),
])
def test_refusals_keep_one_order_and_time_out(make, quote, setup, step):
    h = make()

    async def go():
        await h.enter()
        if setup:
            setup(h)
        h.set(*quote)
        await h.until(lambda: h.eng.trade is None, **step)
        assert len(h.gw.buys) == 1 and h.gw.cancels[0][1] - h.t0 == 15 and h.row()["status"] == "cancelled"
    asyncio.run(go())


def test_ask_rising_alone_is_only_a_wider_spread(make):
    h = make()

    async def go():
        await h.enter(1.10, 1.14)
        h.set(1.10, 1.17)
        await h.until(lambda: h.eng.trade is None)
        assert len(h.gw.buys) == 1 and "价差扩大" in h.row()["note"]
    asyncio.run(go())


# ------------------------------------------------------------------ giving the entry up
@pytest.mark.parametrize("at,day_type", [((2026, 12, 22, 14, 49, 50), "WHOLE"), ((2026, 12, 24, 11, 49, 50), "MORNING")])
def test_cutoff_aborts_including_early_close(make, at, day_type):
    h = make(at=at, day_type=day_type)

    async def go():
        await h.enter()
        h.set(1.12, 1.14)
        await h.step(9)
        assert not h.gw.cancels
        h.set(1.15, 1.17)
        await h.until(lambda: h.eng.trade is None, 6)
        assert len(h.gw.buys) == 1 and h.row()["entry_abort"].startswith("cutoff:")
    asyncio.run(go())


def test_reversal_on_the_next_closed_bar_aborts(make):
    h = make()

    async def go():
        await h.enter()
        h.set(1.12, 1.14)
        await h.step(2)
        h.eng.rows.append({"time_key": h.next_key, "close": 726.0, "ema": 727.0, "vwap": 727.2,
                           "session": h.key[:10]})
        await h.step(3)
        assert h.eng.trade is None and h.row()["entry_abort"].startswith("reversal:") and len(h.gw.buys) == 1
    asyncio.run(go())


@pytest.mark.parametrize("stop", [False, True])
def test_pause_or_stop_right_before_the_replacement_is_sent(make, stop):
    h = make()

    async def go():
        t = await h.enter()
        h.set(1.15, 1.17)
        pending = []

        def acc():
            if t.get("_inflight") and t["entry_seq"] == 2 and not pending:       # inside the final account check
                pending.append(1)
                if stop:
                    h.eng.state = "STOPPED"
                    h.eng._abort_entry(t, "stop", "紧急停止")
                else:
                    h.eng.set_state("pause")
        h.gw.on_acc = acc
        await h.until(lambda: h.eng.trade is None)
        assert pending and len(h.gw.sent) == 1 and h.row()["status"] == "cancelled"
    asyncio.run(go())


@pytest.mark.parametrize("filled", [False, True])
def test_emergency_stop_survives_a_lost_ack_and_a_restart(make, filled):
    h = make()

    def lost(kw):
        if kw["side"] == "BUY":
            h.gw.new(kw)
            raise TimeoutError("no answer")
        return None

    async def go():
        h.gw.on_place = lost
        t = await h.enter()
        assert not t["entry_order_id"]
        await h.eng.emergency_stop()
        assert h.row()["entry_abort"] == "stop:紧急停止"
        eng = h.restart()
        assert eng.state == "PAUSED"
        if filled:
            h.gw.fill(h.gw.buys[0], 1.14)
        await h.until(lambda: h.gw.sells if filled else h.eng.trade is None, 20)
        assert len(h.gw.buys) == 1
        if filled:                                               # sold at once by the normal simulated exit
            assert h.eng.trade["exit_reason"] == "紧急停止" and h.gw.sells[0]["qty"] == 1
        else:
            assert h.gw.buys[0]["order_status"] == "CANCELLED_ALL"
    asyncio.run(go())


# ------------------------------------------------------------------ cancel ambiguity and fills
@pytest.mark.parametrize("error", [None, OpenDError("busy"), RuntimeError("socket")])
def test_unconfirmed_cancel_never_gets_a_replacement(make, error):
    h = make()

    def cancel(o):
        if error:
            raise error
        return [{}]                                              # accepted, but the order stays live

    async def go():
        await h.enter()
        h.set(1.15, 1.17)
        h.gw.on_cancel = cancel
        await h.step(40)
        assert len(h.gw.buys) == 1 and h.eng.trade["status"] == "entry_pending" and len(h.gw.cancels) == 3
        h.gw.buys[0]["order_status"] = "CANCELLED_ALL"           # confirmed too late: under 15 s left
        await h.until(lambda: h.eng.trade is None, 12)
        assert len(h.gw.buys) == 1
    asyncio.run(go())


def test_cancel_error_but_really_cancelled_is_reconciled(make):
    h = make()

    def cancel(o):
        o["order_status"] = "CANCELLED_ALL"
        raise RuntimeError("answer lost")

    async def go():
        await h.enter()
        h.set(1.15, 1.17)
        h.gw.on_cancel = cancel
        await h.until(lambda: len(h.gw.buys) == 2, 12)
    asyncio.run(go())


@pytest.mark.parametrize("status", ["FAILED", "DISABLED", "DELETED"])
def test_other_terminal_states_end_the_entry(make, status):
    h = make()

    async def go():
        await h.enter()
        h.set(1.15, 1.17)
        h.gw.on_cancel = lambda o: o.update(order_status=status)
        await h.until(lambda: h.eng.trade is None, 20)
        assert len(h.gw.buys) == 1
    asyncio.run(go())


def test_fill_during_the_cancel_is_the_position(make):
    h = make()

    async def go():
        await h.enter()
        h.set(1.15, 1.17)
        h.gw.on_cancel = lambda o: h.gw.fill(o, 1.13)
        await h.until(lambda: h.eng.trade["status"] == "open", 12)
        await h.step(5)
        assert len(h.gw.buys) == 1 and h.eng.trade["entry_price"] == 1.13 and h.eng.trade["qty"] == 1
    asyncio.run(go())


def test_partial_fill_cancels_the_rest_without_top_up(make):
    h = make()

    async def go():
        t = await h.enter()
        t["qty"] = h.gw.buys[0]["qty"] = 2                       # the strategy trades 1; the rule must hold anyway
        h.eng.official.orders["O1"]["qty"] = 2
        h.set(1.15, 1.17)
        h.gw.fill(h.gw.buys[0], 1.14, 1.0, "FILLED_PART")
        h.gw.on_cancel = lambda o: o.update(order_status="CANCELLED_PART")
        await h.until(lambda: h.eng.trade["status"] == "open", 12)
        await h.step(3)
        assert h.eng.trade["qty"] == 1 and len(h.gw.buys) == 1
    asyncio.run(go())


@pytest.mark.parametrize("both", [False, True])
def test_late_fill_of_an_earlier_order(make, both):
    h = make()

    async def go():
        await h.enter()
        h.set(1.15, 1.17)
        await h.until(lambda: len(h.gw.buys) == 2)
        h.gw.fill(h.gw.buys[0], 1.14)                            # the broker revises a "cancelled" order
        if both:
            h.gw.on_cancel = lambda o: h.gw.fill(o, 1.18)
        await h.until(lambda: h.eng.trade["status"] == "open", 12)
        assert h.gw.cancels[-1][0] == "O2" and len(h.gw.buys) == 2
        t = h.eng.trade
        assert (t["qty"], t["entry_price"]) == ((2, 1.16) if both else (1, 1.14))
        if both:                                                 # everything that was bought is sold
            await h.eng.close_position()
            assert h.gw.sells[0]["qty"] == 2
    asyncio.run(go())


# ------------------------------------------------------------------ lost acknowledgements and restarts
@pytest.mark.parametrize("accepted", [True, False])
@pytest.mark.parametrize("restart", [True, False])
def test_lost_ack_of_the_replacement(make, accepted, restart):
    h = make()

    def lost(kw):
        if kw["remark"].endswith(":E2"):
            if accepted:
                h.gw.new(kw)
            raise TimeoutError("no answer")
        return None

    async def go():
        t = await h.enter()
        h.set(1.15, 1.17)
        h.gw.on_place = lost
        await h.until(lambda: len(h.gw.sent) == 2)
        assert not t["entry_order_id"] and h.row()["entry_seq"] == 2
        if restart:
            h.restart()
        if accepted:
            await h.until(lambda: h.eng.trade.get("entry_order_id") == "O2", 8)
            h.gw.fill(h.gw.buys[1], 1.17)
            await h.until(lambda: h.eng.trade["status"] == "open", 8)
            assert h.eng.trade["entry_price"] == 1.17
        else:
            await h.until(lambda: h.eng.trade is None, 25)
            assert h.row()["status"] == "cancelled"
        assert len(h.gw.sent) == 2
    asyncio.run(go())


def test_two_orders_with_the_same_remark_are_unresolved(make):
    h = make()

    def twice(kw):
        if kw["remark"].endswith(":E2"):
            h.gw.new(kw), h.gw.new(kw)
            raise TimeoutError("no answer")
        return None

    async def go():
        await h.enter()
        h.set(1.15, 1.17)
        h.gw.on_place = twice
        await h.until(lambda: h.eng.trade["status"] == "unresolved", 20)
        await h.step(5)
        assert len(h.gw.sent) == 2
    asyncio.run(go())


@pytest.mark.parametrize("legs", [1, 2])
def test_restart_recovers_all_orders_but_never_resumes(make, legs):
    h = make()

    async def go():
        t = await h.enter()
        h.set(1.15, 1.17)
        await h.until(lambda: len(h.gw.buys) == legs)
        before = {k: h.row()[k] for k in ("entry_first_limit", "entry_deadline", "entry_seq", "entry_orders", "created_ts")}
        eng = h.restart()
        assert eng.state == "PAUSED" and eng.trade["id"] == t["id"] and {k: eng.trade[k] for k in before} == before
        await h.step()
        assert set(eng.official.orders) == {o["order_id"] for o in h.gw.buys}
        eng.set_state("start")                                   # even after Start Trading
        h.set(1.18, 1.19)
        await h.until(lambda: h.eng.trade is None, 25)
        assert len(h.gw.sent) == legs and h.elapsed <= 45 and h.row()["entry_deadline"] == before["entry_deadline"]
    asyncio.run(go())


# ------------------------------------------------------------------ isolation, switch, storage
def test_account_that_is_no_longer_simulate_stops_the_chase(make):
    h = make()

    async def go():
        await h.enter()
        h.set(1.15, 1.17)
        await h.until(lambda: h.gw.cancels)
        h.gw.env = "REAL"
        await h.step(20)
        assert len(h.gw.sent) == 1 and h.eng.trade is not None
    asyncio.run(go())


def test_repricing_only_ignores_its_own_trade(make):
    h = make()

    async def go():
        t = await h.enter()
        r = {"session": h.key[:10]}
        assert h.eng._entry_block(r).startswith("已有持仓") and h.eng._entry_block(r, own="other").startswith("已有持仓")
        assert h.eng._entry_block(r, own=t["id"]) is None
        h.eng.state = "PAUSED"
        assert h.eng._entry_block(r, own=t["id"])
    asyncio.run(go())


def test_repricing_is_off_by_default(tmp_path):
    assert ConfigStore(tmp_path / "none.yaml").get("paper_trading", "entry_chase") == {"enabled": False}


# ------------------------------------------------- an old order fills after its replacement became the position
async def _replaced_and_open(h):
    h.cfg.set(("paper_trading", "exit_reprice_sec"), 60)
    await h.enter()
    h.set(1.15, 1.17)
    await h.until(lambda: len(h.gw.buys) == 2)
    h.gw.fill(h.gw.buys[1], 1.18)
    await h.until(lambda: h.eng.trade["status"] == "open", 8)
    return h.eng.trade


async def _locked(h, sells):
    """Unresolved, nothing more is sent (not even at a take-profit bid or after a restart), no new trade."""
    assert h.eng.trade["status"] == "unresolved" and len(h.gw.sells) == sells
    n = len(h.gw.sent)
    h.set(1.60, 1.62)
    await h.step(5)
    await h.eng.close_position()
    h.restart()
    await h.step(5)
    h.eng.state = "RUNNING"
    assert h.eng._entry_block({"session": h.key[:10]}).startswith("已有持仓")
    await h.eng._enter({"time_key": h.next_key, "side": h.side, "close": h.close, "ema": h.ema, "vwap": h.vwap})
    assert h.eng.trade["status"] == "unresolved" and len(h.gw.sent) == n


def test_late_fill_while_open_locks_the_trade(make):
    h = make()

    async def go():
        await _replaced_and_open(h)
        n = h.gw.lists
        await h.step(30)
        assert h.eng.trade["status"] == "open" and 2 <= h.gw.lists - n <= 4        # about one list per 10 s
        h.gw.fill(h.gw.buys[0], 1.14)
        await h.until(lambda: h.eng.trade["status"] == "unresolved", 12)
        assert "延迟成交" in h.row()["note"]
        await _locked(h, sells=0)
    asyncio.run(go())


def test_late_fill_known_from_a_push_stops_the_sell(make):
    h = make()

    async def go():
        await _replaced_and_open(h)
        h.gw.fill(h.gw.buys[0], 1.14)
        h.eng.on_order_push([dict(h.gw.buys[0])])
        h.set(1.42, 1.44)                                        # take profit on the same pass
        await h.step()
        await _locked(h, sells=0)
    asyncio.run(go())


@pytest.mark.parametrize("sold", [False, True])
def test_late_fill_while_the_sell_is_out(make, sold):
    h = make()

    async def go():
        t = await _replaced_and_open(h)
        h.set(1.42, 1.44)
        await h.step()
        assert t["status"] == "exit_pending" and len(h.gw.sells) == 1
        h.gw.fill(h.gw.buys[0], 1.14)
        if sold:                                                 # the SELL fill arrives first, by push
            h.gw.fill(h.gw.sells[0], 1.42)
            h.eng.on_order_push([dict(h.gw.sells[0])])
        await h.until(lambda: t["status"] != "exit_pending", 8)
        assert t["status"] == "unresolved" and h.gw.sells[0]["order_id"] in t["note"]
        assert (t.get("exit_filled_qty") or 0) == (1 if sold else 0)
        await _locked(h, sells=1)
    asyncio.run(go())


@pytest.mark.parametrize("selling", [False, True])
@pytest.mark.parametrize("late", [False, True])
def test_restart_checks_the_old_entry_orders(make, selling, late):
    h = make()

    async def go():
        await _replaced_and_open(h)
        if selling:
            h.set(1.42, 1.44)
            await h.step()
            assert len(h.gw.sells) == 1
        if late:
            h.gw.fill(h.gw.buys[0], 1.14)                        # while the program is down
        h.restart()
        h.set(1.42, 1.44)
        await h.eng._exit("止盈（测试）")                          # nothing is sold before the check
        assert len(h.gw.sells) == int(selling)
        if late:
            await h.until(lambda: h.eng.trade["status"] == "unresolved", 5)
            await _locked(h, sells=int(selling))
            return
        await h.until(lambda: h.gw.sells, 5)
        h.gw.fill(h.gw.sells[0], 1.42)
        await h.until(lambda: h.eng.trade is None, 8)
        assert h.row()["status"] == "closed" and len(h.gw.sells) == 1
    asyncio.run(go())


@pytest.mark.parametrize("forever", [False, True])
def test_missing_entry_order_needs_three_lists(make, forever):
    h = make()

    async def go():
        await _replaced_and_open(h)
        h.gw.hidden.add("O1")
        seq = h.eng.official.list_seq
        await h.until(lambda: h.eng.official.list_seq == seq + 2)
        assert h.eng.trade["status"] == "open"
        if not forever:
            h.gw.hidden.clear()
        await h.until(lambda: h.eng.official.list_seq == seq + 5 or h.eng.trade["status"] != "open")
        assert h.eng.trade["status"] == ("unresolved" if forever else "open")
        assert h.eng.official.list_seq == seq + (3 if forever else 5) and not h.gw.sells
    asyncio.run(go())


def test_unreadable_list_does_not_delay_the_exit_but_delays_the_close(make):
    h = make()

    async def go():
        t = await _replaced_and_open(h)
        h.gw.list_down = True
        await h.step(12)
        h.set(1.42, 1.44)
        await h.step()
        assert len(h.gw.sells) == 1                              # take profit is not held up
        h.gw.fill(h.gw.sells[0], 1.42)
        h.eng.on_order_push([dict(h.gw.sells[0])])
        await h.step(10)
        assert t["status"] == "exit_pending"                     # still locked: old orders not confirmed
        h.gw.list_down = False
        await h.until(lambda: h.eng.trade is None, 6)
        r = h.row()
        assert r["status"] == "closed" and r["exit_filled_qty"] == 1 and len(h.gw.sells) == 1
    asyncio.run(go())


def test_switched_off_takes_no_extra_quotes_and_setting_is_validated(make):
    h = make()
    assert h.eng.settings_view()["entry_chase"] == {"enabled": True}
    h.eng.update_settings({"entry_chase": {"enabled": False, "max_chase_pct": 99}})
    assert h.eng.settings_view()["entry_chase"] == {"enabled": False}       # the limits are not configurable

    async def go():
        t = await h.enter()
        assert t["entry_deadline"] is None
        h.set(1.15, 1.17)
        await h.step(10)
        assert h.gw.snaps == 0 and not h.gw.cancels
    asyncio.run(go())


def test_old_database_is_migrated_additively(tmp_path):
    p = tmp_path / "paper_trading.db"
    db = sqlite3.connect(p)
    db.executescript(paper_store.SCHEMA)
    db.execute("INSERT INTO trades (id, status, entry_order_id, entry_limit, created_ts) "
               "VALUES ('old','entry_pending','A1',1.14,1)")
    db.commit()
    db.close()
    s = PaperStore(p)
    try:
        t = s.active_trade()
        assert t["entry_limit"] == 1.14 and t["entry_seq"] is None and t["entry_deadline"] is None
        assert PaperTradingService._legs(t) == [{"leg": "E", "id": "A1"}]
    finally:
        s.close()


# ------------------------------------------------------------------ application entry point (mock mode)
def test_through_the_app_in_mock_mode(client):  # noqa: F811
    eng, gw = client.app_state.paper, client.app_state.gw
    assert gw.is_mock

    async def no_new_bar():
        return None
    eng._maybe_finalize_bar = no_new_bar
    assert client.get("/api/paper/settings").json()["entry_chase"] == {"enabled": False}
    r = client.put("/api/paper/settings", json={"entry_chase": {"enabled": True}}, headers=H)     # temp config only
    assert r.json()["entry_chase"] == {"enabled": True}
    wait(lambda: eng.official.acc_id)
    set_session(eng)
    assert client.post("/api/paper/start", headers=H).json()["state"] == "RUNNING"
    r = eng.rows[-1]
    r["ema"] = r["vwap"] + 0.1
    eng._provisional = lambda: {"ema": r["vwap"] + 0.2, "vwap": r["vwap"]}
    gw._fill_orders = lambda: None                               # nothing fills while the ask runs away
    orig, t0 = gw.get_market_snapshot, real_time.time()

    async def snap(codes):
        recs = await orig(codes)
        for rec in recs:
            if rec["code"] == "US.SPY":
                rec["last_price"] = r["close"] + 50 + (real_time.time() - t0) / 100
        return recs
    gw.get_market_snapshot = snap
    sent = spy_orders(gw)
    eng.last_push = real_time.time()
    client.portal.call(lambda: eng._enter(_signal(eng, "CALL")))
    code, first = eng.trade["code"], eng.trade["entry_limit"]
    client.over[code] = {"bid_price": round(first - 0.01, 2), "ask_price": round(first + 0.03, 2)}
    wait(lambda: len(sent) == 2, timeout=25)
    assert sent[1]["price"] == round(first + 0.04, 2) and all(s["env"] == "SIMULATE" and s["qty"] == 1 for s in sent)
    client.portal.call(lambda: delattr(gw, "_fill_orders"))
    wait(lambda: eng.trade and eng.trade["status"] == "open")
    pos = client.get("/api/paper").json()["position"]
    assert pos["entry_price"] == sent[1]["price"] and pos["entry_seq"] == 2 and len(sent) == 2
