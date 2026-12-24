"""SPY 0DTE contracts and the trend-assisted stop of the Paper Trading tab (offline).

Scripted paper account, fake clock and temp database from test_paper_chase; its fixture fails a test when anything
but a SIMULATE order for the paper account is sent. The last tests use the application entry point in mock mode.
"""
import asyncio
import datetime as dt
import io
import time as real_time
from decimal import Decimal

import pytest
from openpyxl import load_workbook

from backend.config import ConfigStore
from backend.errors import UserError
from backend.gateway.base import parse_option_code
from backend.paper import indicators as ind
from backend.paper import stops
from backend.paper.backtest import replay_day
from backend.paper.calendar import build_session, ct_str
from backend.paper.engine import _spy_backtest
from backend.paper.selector import contract_problem, option_root, quote_of, spot_problem
from backend.paper.store import PaperStore
from test_paper import (H, ROOT, _wave_day, book, call_code, chain, client, open_trade, run, sells, spy_orders,  # noqa: F401
                        stop_loop, wait)
from test_paper_chase import Harness, make  # noqa: F401  (fixtures)

D = Decimal
DAY = "2026-12-22"


# ------------------------------------------------------------------ helpers
def hold(h, entry=0.87, **kw):
    """A filled position in the paper account, stop_mode trend, nothing sent yet."""
    t = {"id": "t1", "mode": "official", "side": h.side, "code": h.gw.code, "strike": 732.0, "expiry": h.day.isoformat(),
         "qty": 1, "status": "open", "entry_price": entry, "entry_time": f"{h.day} 09:00:00", "entry_orders": "[]",
         "created_ts": h.t0, "note": "", "max_pct": 0.0, "min_pct": 0.0, **kw}
    h.eng.db.save_trade(t)
    h.eng.trade, h.eng.recovered = t, False
    return t


async def tick(h, n=1, bid=None, spot=True, push=True):
    """n seconds: fresh SPY push and spot, the option book, one engine pass."""
    for _ in range(n):
        h.clock.t += 1
        if push:
            h.push(h.eng, 0.05)
        if spot:
            h.eng._note_spot({"last_price": h.gw.spy, "update_time": h.clock.t})
        if bid is not None:
            h.set(bid, round(bid + 0.02, 2))
        h.eng._merge_book(h.gw.code, quote_of(h.gw.option()))
        await h.eng._manage()


def close_bar(h, support=True, key=None):
    gap = h.sign * (0.04 if support else -0.04)
    h.eng.rows.append({"time_key": key or h.next_key,"close": 727.0, "ema": 727.2 + gap, "vwap": 727.2,
                       "session": h.key[:10]})


def stop_events(h):
    return [e for e in reversed(h.eng.db.events(50)) if e["kind"] == "stop"]


# ------------------------------------------------------------------ pure rules
def test_stop_levels_use_the_actual_fill_and_decimal_floor():
    assert stops.hard_price(0.87, 20) == D("0.56")
    assert stops.hard_price(1.00, 20) == D("0.65") and stops.hard_price(0.16, 20) == D("0.10")
    assert stops.hard_price(1.00, 50) == D("0.50")              # a wider normal stop is never tightened
    assert stops.hard_price(None, 20) is None


def test_window_is_one_fixed_deadline():
    now = dt.datetime(2026, 12, 22, 11, 3, 5, tzinfo=stops.ET).timestamp()
    row = {"time_key": f"{DAY} 11:03:00", "ema": 727.1, "vwap": 727.2, "session": DAY}
    t = {"side": "PUT"}
    assert stops.update(t, False, row, now, None) is None and "grace_start" not in t
    assert stops.update(t, True, row, now, None)[0] == "start" and t["grace_deadline"] == now + 180
    assert stops.update(t, False, row, now + 30, None) is None       # recovered: the clock keeps running
    assert stops.update(t, True, row, now + 179.9, None) is None
    assert stops.update(t, True, row, now + 180, None)[0] == "time"
    assert stops.update(t, True, row, now + 181, None) is None and t["grace_deadline"] == now + 180
    back = {"side": "PUT"}
    stops.update(back, True, row, now, None)
    assert stops.update(back, True, row, now - 2, None)[0] == "time"  # the system clock was set back


def test_contract_and_spot_validation():
    ok = "US.SPY261222C680000"
    assert contract_problem(ok, DAY, "CALL", 680) is None and option_root(ok) == "US.SPY"
    for args in (("US.XSP261222C680000", DAY, "CALL", 680), ("US.SPY261223C680000", DAY, "CALL", 680),
                 (ok, DAY, "PUT", 680), (ok, DAY, "CALL", 681), ("US.SPY", DAY, "CALL", 680), (None, DAY, "CALL", 680)):
        assert contract_problem(*args)
    assert spot_problem(680.0, 100, 105) is None
    assert spot_problem(680.0, 100, 111) and spot_problem(None, 100, 100) and spot_problem(680.0, None, 100)
    assert spot_problem(680.0, 200, 100)


# ------------------------------------------------------------------ the 730P of 2026-12-22, 10:03 signal
def test_user_scenario_730p_is_held_through_the_dip(make):  # noqa: F811
    h = make(side="PUT", at=(2026, 12, 22, 10, 5, 20))

    async def go():
        t = hold(h)
        assert h.eng._levels(t) == (D("1.05"), D("0.69"))
        await tick(h, 5, 0.80)
        await tick(h, 1, 0.65)                                   # 10:05:26, the bid that stopped it out
        assert not h.gw.sent and t["grace_start"] == h.clock.t and t["grace_deadline"] == h.clock.t + 180
        assert h.row()["grace_deadline"] == t["grace_deadline"]  # durable
        assert h.eng._position_view()["grace_left"] == 180 and h.eng._position_view()["hard_sl_price"] == 0.56
        await tick(h, 4, 0.67)
        await tick(h, 10, 0.74)                                  # above the stop again, still one window
        assert not t.get("grace_end")
        await tick(h, 23, 0.74)
        close_bar(h)                                             # 11:06 ET bar confirmed, still on the PUT side
        await tick(h, 1, 0.74)
        assert t["grace_end"].startswith("bar:") and t["grace_end_ts"] == h.clock.t
        await tick(h, 60, 0.90)
        assert not h.gw.sent and t["status"] == "open"
        await tick(h, 1, 0.69)                                   # no second window
        assert [s["price"] for s in h.gw.sells] == [0.69]
        ev = stop_events(h)
        assert len(ev) == 2 and "10:08:26" in ev[0]["text"] and all(e["ct"] for e in ev)
    asyncio.run(go())


def test_baseline_mode_sells_the_same_dip_at_once(make):  # noqa: F811
    h = make(side="PUT", at=(2026, 12, 22, 10, 5, 20))
    h.eng.update_settings({"stop_mode": "fixed"})

    async def go():
        t = hold(h)
        await tick(h, 1, 0.70)
        assert not h.gw.sent
        await tick(h, 1, 0.65)
        assert [s["price"] for s in h.gw.sells] == [0.65] and not t.get("grace_start")
        assert t["exit_reason"].startswith("止损")
    asyncio.run(go())


# ------------------------------------------------------------------ how the window ends
@pytest.mark.parametrize("side", ["CALL", "PUT"])
@pytest.mark.parametrize("recovered", [False, True])
def test_opposite_closed_bar_ends_it(make, side, recovered):  # noqa: F811
    h = make(side=side, at=(2026, 12, 22, 10, 5, 40))

    async def go():
        t = hold(h, 1.00)
        await tick(h, 22, 0.78)
        assert not h.gw.sent and t["grace_start"]
        close_bar(h, support=False)
        await tick(h, 1, 0.90 if recovered else 0.78)
        assert t["grace_end"].startswith("reversal:")            # the stop had triggered: sold, recovered or not
        assert [s["price"] for s in h.gw.sells] == [0.90 if recovered else 0.78]
        assert t["exit_reason"].startswith("止损") and "反转" in t["exit_reason"]
    asyncio.run(go())


@pytest.mark.parametrize("side", ["CALL", "PUT"])
@pytest.mark.parametrize("breached", [False, True])
def test_reversal_outside_the_window_never_sells_by_itself(make, side, breached):  # noqa: F811
    h = make(side=side, at=(2026, 12, 22, 10, 5, 40))

    async def go():
        t = hold(h, 1.00)
        await tick(h, 22, 0.78 if breached else 0.90)
        close_bar(h)                                             # still supports: an open window ends here
        await tick(h, 181, 0.90)
        assert str(t.get("grace_end")).startswith("bar:") == breached
        close_bar(h, support=False, key=f"{DAY} 11:09:00")
        await tick(h, 30, 0.90)
        assert not h.gw.sent and t["status"] == "open"
        await tick(h, 1, 0.80)                                   # the plain stop, without a (second) window
        assert [s["price"] for s in h.gw.sells] == [0.80]
        assert t["grace_end"].startswith("bar:" if breached else "opposite:")
    asyncio.run(go())


@pytest.mark.parametrize("restart", [False, True])
def test_reversal_in_the_window_waits_for_a_fresh_bid(make, restart):  # noqa: F811
    h = make(at=(2026, 12, 22, 10, 5, 50))

    async def go():
        hold(h, 1.00)
        await tick(h, 4, 0.78)
        h.gw.opt_ts = h.clock.t                                  # the option quote freezes at 10:05:54
        await tick(h, 10, 0.90)
        close_bar(h, support=False)
        await tick(h, 1, 0.90)                                   # 10:06:05: the bid is 11 s old
        assert h.row()["grace_end"].startswith("reversal:") and not h.gw.sent
        if restart:
            h.restart()
            await tick(h, 1, 0.90)
            assert h.row()["grace_end"].startswith("reversal:") and not h.gw.sent
        h.gw.opt_ts = None
        await tick(h, 1, 0.91)
        assert [s["price"] for s in h.gw.sells] == [0.91]
    asyncio.run(go())


@pytest.mark.parametrize("side", ["CALL", "PUT"])
@pytest.mark.parametrize("middle", [0.78, 0.95])
def test_180_seconds_in_total_even_after_a_recovery(make, side, middle):  # noqa: F811
    h = make(side=side, at=(2026, 12, 22, 10, 3, 5))

    async def go():
        t = hold(h, 1.00)
        await tick(h, 10, 0.78)
        await tick(h, 30, middle)
        await tick(h, 140, 0.78)                                 # 10:06:05, the 10:06 bar is not confirmed yet
        assert h.clock.t == t["grace_start"] + 179 and not h.gw.sent
        await tick(h, 1, 0.78)
        assert len(h.gw.sells) == 1 and t["grace_end"].startswith("time:")
    asyncio.run(go())


@pytest.mark.parametrize("side", ["CALL", "PUT"])
@pytest.mark.parametrize("first", [False, True])
def test_hard_stop_ignores_trend_and_grace(make, side, first):  # noqa: F811
    h = make(side=side, at=(2026, 12, 22, 10, 3, 5))

    async def go():
        t = hold(h, 1.00)
        if not first:
            await tick(h, 5, 0.66)
            assert not h.gw.sent
        await tick(h, 1, 0.65)
        assert [s["price"] for s in h.gw.sells] == [0.65] and "硬止损" in t["exit_reason"]
        assert t["grace_end"].startswith("hard:")
    asyncio.run(go())


def test_take_profit_is_unchanged_inside_the_window(make):  # noqa: F811
    h = make(at=(2026, 12, 22, 10, 3, 5))

    async def go():
        t = hold(h, 1.00)
        await tick(h, 5, 0.78)
        await tick(h, 1, 1.20)
        assert [s["price"] for s in h.gw.sells] == [1.20] and t["exit_reason"].startswith("止盈")
    asyncio.run(go())


def _no_ema(h):
    h.eng.rows[-1]["ema"] = None


def _yesterday(h):
    h.eng.rows[-1]["session"] = "2026-12-21"


def _old_bar(h):
    h.eng.rows[-1]["time_key"] = f"{DAY} 11:00:00"


def _against(h):
    h.eng.rows[-1]["ema"] = h.vwap - h.sign * 0.01


def _right_lost(h):
    h.eng.app.status.right_lost = True


@pytest.mark.parametrize("broken,kw", [(_no_ema, {}), (_yesterday, {}), (_old_bar, {}), (_against, {}),
                                       (_right_lost, {}), (lambda h: h.eng.rows.clear(), {}),
                                       (lambda h: None, {"spot": False})])
def test_no_grace_on_unknown_stale_or_opposite_data(make, broken, kw):  # noqa: F811
    h = make(side="PUT", at=(2026, 12, 22, 10, 3, 20))
    broken(h)

    async def go():
        t = hold(h, 1.00)
        await tick(h, 1, 0.78, **kw)
        assert len(h.gw.sells) == 1 and t["grace_end"].split(":")[0] in ("stale", "opposite")
    asyncio.run(go())


@pytest.mark.parametrize("kw", [{"spot": False}, {"push": False}, {}])
def test_data_that_goes_stale_ends_an_open_window(make, kw):  # noqa: F811
    h = make(at=(2026, 12, 22, 10, 5, 30))                       # {}: the bar due at 10:06:00 never arrives
    if "push" in kw:
        h.eng._realtime_problem = lambda: "K线推送延迟" if h.clock.t - h.eng.last_push > 10 else None

    async def go():
        t = hold(h, 1.00)
        await tick(h, 1, 0.78)
        await tick(h, 10, 0.78, **kw)
        assert not h.gw.sent
        await tick(h, 30, 0.78, **kw)
        assert t["grace_end"].startswith("stale:") and h.gw.sells[0]["at"] < t["grace_deadline"]
    asyncio.run(go())


def test_a_stale_bid_ends_the_window_but_sells_nothing(make):  # noqa: F811
    h = make(at=(2026, 12, 22, 10, 3, 5))

    async def go():
        t = hold(h, 1.00)
        await tick(h, 1, 0.78)
        h.gw.opt_ts = h.clock.t
        await tick(h, 10, 0.78)
        await tick(h, 5, 0.50)                                   # even a hard-stop price: not a fresh bid any more
        assert t["grace_end"].startswith("stale:") and not h.gw.sent and t["status"] == "open"
        h.gw.opt_ts = None
        await tick(h, 1, 0.79)
        assert [s["price"] for s in h.gw.sells] == [0.79]
    asyncio.run(go())


# ------------------------------------------------------------------ restart, forced and manual exits, one order
@pytest.mark.parametrize("used", [False, True])
def test_restart_forfeits_the_grace(make, used):  # noqa: F811
    h = make(at=(2026, 12, 22, 10, 3, 5))

    async def go():
        hold(h, 1.00)
        await tick(h, 3, 0.78 if used else 0.90)
        start = h.row()["grace_start"]
        assert bool(start) == used
        h.restart()
        await tick(h, 1, 0.78)                                   # recovery pass
        assert h.row()["grace_end"].startswith("restart:") and h.row()["grace_start"] == start
        await tick(h, 1, 0.78)
        assert len(h.gw.sells) == 1
    asyncio.run(go())


@pytest.mark.parametrize("at,day_type", [((2026, 12, 22, 14, 54, 50), "WHOLE"), ((2026, 12, 24, 11, 54, 50), "MORNING")])
@pytest.mark.parametrize("bid", [0.78, 0.95])
def test_forced_close_is_never_delayed(make, at, day_type, bid):  # noqa: F811
    h = make(at=at, day_type=day_type)

    async def go():
        hold(h, 1.00)
        await tick(h, 9, bid)
        assert not h.gw.sent
        await tick(h, 1, bid)
        assert len(h.gw.sells) == 1 and h.gw.sells[0]["at"] == h.t0 + 10       # 14:55:00 / 11:55:00 CT
    asyncio.run(go())


@pytest.mark.parametrize("emergency", [False, True])
def test_manual_and_emergency_exits_ignore_the_window(make, emergency):  # noqa: F811
    h = make(at=(2026, 12, 22, 10, 3, 5))

    async def go():
        t = hold(h, 1.00)
        await tick(h, 3, 0.78)
        assert t["grace_start"] and not h.gw.sent
        await (h.eng.emergency_stop() if emergency else h.eng.close_position())
        assert len(h.gw.sells) == 1
    asyncio.run(go())


def test_simultaneous_triggers_send_one_order(make):  # noqa: F811
    h = make(at=(2026, 12, 22, 10, 3, 5))

    async def go():
        t = hold(h, 1.00)
        await tick(h, 180, 0.78)
        assert not h.gw.sent
        h.clock.t += 1
        push = {"code": h.gw.code, "bids": [[0.78, 20.0]], "asks": [[0.80, 20.0]], "svr_recv_time_bid": h.clock.t,
                "svr_recv_time_ask": h.clock.t}
        for _ in range(3):
            h.eng.on_book(h.gw.code, push)
        await asyncio.gather(h.eng._manage(), h.eng._exit("止损（测试）"))
        for _ in range(5):
            await asyncio.sleep(0)
        assert len(h.gw.sent) == 1 and t["status"] == "exit_pending" and t["exit_seq"] == 1
        h.gw.fill(h.gw.sells[0], 0.77)
        await tick(h, 5, 0.78)
        r = h.row()
        assert r["status"] == "closed" and r["pnl_gross"] == -23.0 and len(h.gw.sent) == 1
    asyncio.run(go())


def test_no_exit_when_the_account_is_not_simulate(make):  # noqa: F811
    h = make(at=(2026, 12, 22, 10, 3, 5))

    async def go():
        t = hold(h, 1.00)
        h.gw.env = "REAL"
        await tick(h, 3, 0.60)
        assert not h.gw.sent and t["status"] == "open"
    asyncio.run(go())


# ------------------------------------------------------------------ end of session: SPY settles in shares
@pytest.mark.parametrize("at,day_type", [((2026, 12, 22, 14, 59, 50), "WHOLE"), ((2026, 12, 24, 11, 59, 50), "MORNING")])
@pytest.mark.parametrize("sent", [False, True])
def test_unfilled_at_the_close_is_unresolved(make, at, day_type, sent):  # noqa: F811
    h = make(at=at, day_type=day_type)
    h.gw.on_cancel = lambda o: [{}]                              # accepted, never confirmed

    async def go():
        t = hold(h, 1.00)
        if not sent:
            h.gw.opt_ts = h.t0 - 60                              # no fresh bid at all
        await tick(h, 9, 0.90)
        assert len(h.gw.sells) == int(sent)
        await tick(h, 125, 0.90)
        r = h.row()
        assert t["status"] == r["status"] == "unresolved" and r["exit_price"] is None and r["pnl"] is None
        assert len(h.gw.sells) == int(sent)
        assert h.eng._entry_block({"session": h.key[:10]})
    asyncio.run(go())


@pytest.mark.parametrize("restart", [False, True])
def test_expired_spy_stays_locked_until_the_account_is_clear(make, restart):  # noqa: F811
    h = make()
    rows = [{"code": "US.SPY", "qty": 100.0}]                    # shares from an exercise

    async def positions(**kw):
        assert kw["env"] == "SIMULATE"
        return rows
    h.gw.position_list = positions

    async def go():
        hold(h, 1.00, expiry="2026-12-21")
        if restart:
            h.restart()
        await tick(h, 3, 0.50)
        t = h.eng.trade
        assert t["status"] == "unresolved" and not h.gw.sent
        h.eng.state = "RUNNING"
        assert h.eng._entry_block({"session": h.key[:10]}).startswith("已有持仓")
        rows[:] = [{"code": t["code"], "qty": 1.0}]
        await tick(h, 61, 0.50)
        assert h.eng.trade is t
        rows.clear()
        await tick(h, 61, 0.50)
        r = h.row()
        assert h.eng.trade is None and r["status"] == "expired" and r["pnl"] is None and r["exit_price"] is None
        assert not h.gw.sent
    asyncio.run(go())


# ------------------------------------------------------------------ old XSP positions and records
def test_open_xsp_position_is_managed_by_its_own_contract(make):  # noqa: F811
    h = make(at=(2026, 12, 22, 10, 3, 5))
    h.gw.code = "US.XSP261222C732000"

    async def go():
        hold(h, 1.00, xsp_entry=731.9, select_note="ATM：XSP 731.90")
        h.restart()
        h.eng.state = "RUNNING"
        await tick(h, 1, 0.90)
        lo = h.eng._legacy_open()                                # still outstanding: reported, never hidden
        assert [(x["code"], x["status"], x["managed"]) for x in lo] == [("US.XSP261222C732000", "open", True)]
        assert any("US.XSP261222C732000" in e["text"] for e in h.eng.events_view())
        assert h.eng.trades_view()["trades"] == [] and h.eng.overview()["today_pnl"] == 0
        await h.eng._enter({"time_key": h.next_key, "side": "PUT", "close": 727.0, "ema": 727.0, "vwap": 727.1})
        assert not h.gw.sent                                     # no SPY trade beside it
        await tick(h, 1, 0.79)
        assert [(s["code"], s["qty"]) for s in h.gw.sells] == [("US.XSP261222C732000", 1)]
        h.gw.fill(h.gw.sells[0], 0.79)
        await tick(h, 5, 0.79)
        r = h.row()
        assert (r["status"], r["code"], r["xsp_entry"]) == ("closed", "US.XSP261222C732000", 731.9)
        h.eng.db.save_trade({**r, "id": "t2", "code": "US.SPY261222C730000", "xsp_entry": None, "pnl_gross": 12.0})
        v = h.eng.trades_view()                                  # finished: only the SPY trade is shown and counted
        assert [x["id"] for x in v["trades"]] == ["t2"] and (v["perf"]["trades"], v["perf"]["total"]) == (1, 12.0)
        assert h.eng._legacy_open() == [] and not any("XSP" in e["text"] for e in h.eng.events_view())
        assert len(h.eng.db.trades()) == 2 and any("XSP" in e["text"] for e in h.eng.db.events())    # raw rows kept
    asyncio.run(go())


def test_an_older_unfinished_xsp_trade_is_reported_beside_a_newer_one(make):  # noqa: F811
    h = make()
    t = hold(h, 1.00)
    h.eng.db.save_trade({**t, "id": "t0", "code": "US.XSP261221C732000", "status": "unresolved", "created_ts": 1.0})
    assert h.eng.db.active_trade()["id"] == "t1"
    assert [(x["code"], x["status"], x["managed"]) for x in h.eng._legacy_open()] == \
        [("US.XSP261221C732000", "unresolved", False)]


def test_expired_xsp_ends_as_before(make):  # noqa: F811
    h = make()
    h.gw.code = "US.XSP261221C732000"

    async def go():
        hold(h, 1.00, expiry="2026-12-21")
        h.restart()
        await tick(h, 1, 0.50)
        assert h.eng.trade is None and h.row()["status"] == "expired" and h.row()["code"] == "US.XSP261221C732000"
    asyncio.run(go())


def test_unmanaged_positions_of_both_roots_and_shares(make):  # noqa: F811
    h = make()
    codes = ["US.SPY261222C700000", "US.XSP261222P700000", "US.SPY", "US.QQQ261222C600000", "US.QQQ", h.gw.code]

    async def positions(**kw):
        return [{"code": c, "qty": 1.0, "cost_price": 1.0} for c in codes]

    async def account(**kw):
        return {}
    h.gw.position_list, h.gw.accinfo = positions, account

    async def go():
        hold(h)
        await h.eng._maybe_account()
        assert [u["code"] for u in h.eng.unmanaged] == codes[:3]
    asyncio.run(go())


def test_recorded_quotes_are_separated_by_contract(tmp_path):
    s = PaperStore(tmp_path / "p.db")
    try:
        def q(code):
            return {"code": code, "type": "CALL", "strike": 700.0, "bid": 1.0, "ask": 1.02}
        s.put_quotes("2026-12-21 10:00:00", "2026-12-21", [q("US.XSP261221C700000")], 700.9, 699.9)
        s.put_quotes("2026-12-22 10:00:00", DAY, [q("US.XSP261222C700000")], 700.9, 699.9)
        s.put_quotes("2026-12-22 10:00:10", DAY, [q("US.SPY261222C700000")], None, 699.9)
        assert s.quote_days("US.SPY") == [DAY] and s.quote_days("US.XSP") == ["2026-12-21", DAY]
        assert [r["code"] for r in s.quotes_of_day(DAY, "US.SPY")] == ["US.SPY261222C700000"]
        old = s.quotes_of_day(DAY, "US.XSP")
        assert [(r["code"], r["xsp"]) for r in old] == [("US.XSP261222C700000", 700.9)]
        assert s.quote_stats("US.SPY")["rows"] == 1 and s.quote_stats("US.XSP")["days"] == 2
    finally:
        s.close()


# ------------------------------------------------------------------ choosing the SPY contract
class Market:
    """Same-day SPY chain (plus contracts that must be ignored) and quotes, behind the scripted gateway."""

    def __init__(self, h, spot):
        self.h, self.spot, self.spot_ts, self.asked, self.roots = h, spot, None, [], []
        self.quote = {"bid_price": 1.00, "ask_price": 1.04}
        self.swap = False
        self.rows = [self.row("SPY", "261222", cp, k) for k in range(700, 761) for cp in "CP"]
        self.junk = [self.row("XSP", "261222", "C", 733), self.row("SPY", "261223", "C", 733),
                     {**self.row("SPY", "261222", "C", 733.5), "option_standard_type": "NON_STANDARD"},
                     {**self.row("SPY", "261222", "P", 733.5), "lot_size": 10}]
        h.gw.option_chain, h.gw.snapshot = self.chain, self.snapshot
        del h.eng._snapshot_near                                 # the harness stub; use the real one
        h.eng.chain_day, h.eng.state = "", "RUNNING"

    @staticmethod
    def row(sym, ymd, cp, k):
        return {"code": f"US.{sym}{ymd}{cp}{int(k * 1000)}", "option_type": "CALL" if cp == "C" else "PUT",
                "strike_time": f"20{ymd[:2]}-{ymd[2:4]}-{ymd[4:]}", "strike_price": float(k), "lot_size": 100,
                "suspension": False, "option_standard_type": "STANDARD"}

    async def chain(self, code, start, end, *a):
        self.roots.append(code)
        return self.rows + self.junk

    async def snapshot(self, codes, *a):
        self.asked.append(list(codes))
        out = []
        for c in codes:
            p = parse_option_code(c)
            if not p:
                out.append({"code": c, "last_price": self.spot, "update_time": self.spot_ts or self.h.clock.t})
                continue
            typ = {"CALL": "PUT", "PUT": "CALL"}[p["option_type"]] if self.swap else p["option_type"]
            out.append({"code": c, "option_type": typ, "option_strike_price": p["strike"], "bid_vol": 20.0,
                        "ask_vol": 20.0, "update_time": self.h.clock.t, **self.quote})
        return out

    async def enter(self):
        h = self.h
        await h.eng._enter({"time_key": h.key, "side": h.side, "close": h.close, "ema_prev": 0, "vwap_prev": 0,
                            "ema": h.ema, "vwap": h.vwap})


@pytest.mark.parametrize("side", ["CALL", "PUT"])
@pytest.mark.parametrize("spot,strike,requests", [(730.4, 730, 1), (745.2, 745, 2)])
def test_strike_comes_from_the_fresh_spy_price(make, side, spot, strike, requests):  # noqa: F811
    h = make(side=side)                                          # K-line price 726 to 728: only the first guess
    h.cfg.set(("paper_trading", "option_underlying"), "US..XSP")  # left behind by an older version: ignored
    m = Market(h, spot)

    async def go():
        await m.enter()
        t = h.eng.trade
        assert t["code"] == f"US.SPY261222{side[0]}{strike}000" and t["expiry"] == DAY and t["qty"] == 1
        assert t["xsp_entry"] is None and f"SPY {spot:.2f}" in t["select_note"]
        assert [(s["code"], s["side"], s["env"]) for s in h.gw.sent] == [(t["code"], "BUY", "SIMULATE")]
        assert m.roots == ["US.SPY"] and len(m.asked) == requests
        assert all(c == "US.SPY" or option_root(c) == "US.SPY" for codes in m.asked for c in codes)
        assert {r["code"] for r in h.eng.chain} == {r["code"] for r in m.rows}
    asyncio.run(go())


@pytest.mark.parametrize("change", [
    lambda m: m.rows.clear(),                                    # only XSP / tomorrow / non-standard contracts left
    lambda m: setattr(m, "spot_ts", m.h.clock.t - 11),
    lambda m: setattr(m, "spot", None),
    lambda m: m.quote.update(bid_price=0.0),
    lambda m: m.quote.update(ask_price=1.40),
    lambda m: m.quote.update(update_time=m.h.clock.t - 60),
    lambda m: setattr(m, "swap", True),                          # quote disagrees with the contract code
])
def test_entry_fails_closed(make, change):  # noqa: F811
    h = make()
    m = Market(h, 733.4)
    change(m)

    async def go():
        await m.enter()
        assert h.eng.trade is None and not h.gw.sent
        s = h.eng.db.signals(limit=1)[0]
        assert s["action"] == "skip" and s["reason"]
    asyncio.run(go())


def test_recorder_stores_spy_with_its_real_price(make):  # noqa: F811
    h = make()
    m = Market(h, 733.4)

    async def go():
        await h.eng._maybe_record()
        rows = h.eng.db.quotes_of_day(DAY, "US.SPY")
        assert len(rows) == 34 and {(r["spy"], r["xsp"]) for r in rows} == {(733.4, None)}
        assert h.eng.db.quote_days("US.XSP") == []
        m.spot_ts = h.clock.t                                    # frozen source time: the price is not recorded
        h.clock.t += 20
        await h.eng._maybe_record()
        assert h.eng.db.quotes_of_day(DAY, "US.SPY")[-1]["spy"] is None
    asyncio.run(go())


# ------------------------------------------------------------------ settings and session times
def test_settings_default_validation_and_old_keys(make, tmp_path):  # noqa: F811
    pt = ConfigStore(tmp_path / "none.yaml").get("paper_trading")
    assert pt["stop_mode"] == "trend" and pt["take_profit_pct"] == pt["stop_loss_pct"] == 20
    assert pt["entry_chase"] == {"enabled": False} and "option_underlying" not in pt
    h = make()
    h.cfg.set(("paper_trading", "option_underlying"), "US..XSP")
    with pytest.raises(UserError):
        h.eng.update_settings({"stop_mode": "forever"})
    v = h.eng.update_settings({"stop_mode": "fixed"})
    assert v["stop_mode"] == "fixed" and v["option_underlying"] == "US.SPY"
    assert "option_underlying" not in h.cfg.get("paper_trading")


def test_cutoff_and_forced_close_can_only_be_earlier(make):  # noqa: F811
    h = make()
    for k, v in (("entry_cutoff_ct", "14:58"), ("force_close_ct", "14:59")):
        h.cfg.set(("paper_trading", k), v)
    assert h.eng._day_times()[1:] == ("14:50", "14:55")
    v = build_session(dt.date(2026, 12, 24), "MORNING", *h.eng._day_times()).view()
    assert (v["cutoff"], v["force"]) == ("11:50", "11:55")
    h.cfg.set(("paper_trading", "force_close_ct"), "14:40")
    assert h.eng._day_times()[2] == "14:40"


# ------------------------------------------------------------------ replay
def test_replay_compares_stop_modes_and_uses_spy_quotes_only():
    day = "2026-12-16"
    bars = _wave_day("2026-12-15", 700, -2) + _wave_day(day, 700, 3)
    rows = ind.compute(bars)
    key = next(rows[i]["time_key"] for i, _ in ind.signals(rows) if rows[i]["session"] == day)
    t0 = dt.datetime.fromisoformat(key) - dt.timedelta(hours=1)  # ET -> CT
    spy, xsp = [], []
    for k in range(30):
        ts = (t0 + dt.timedelta(seconds=10 * k)).strftime("%Y-%m-%d %H:%M:%S")
        for q in chain(716.9):
            bid = q["bid"] if k == 0 else round(q["ask"] * (0.75 if k < 4 else 1.3), 2)
            q = dict(q, ts=ts, spy=716.9, bid=bid, ask=q["ask"] if k == 0 else round(bid + 0.02, 2))
            spy.append(q)
            xsp.append(dict(q, code=q["code"].replace("SPY", "XSP"), xsp=718.0, bid=9.0, ask=9.05))
    cfg = {"take_profit_pct": 20, "stop_loss_pct": 20, "select_mode": "ATM", "max_spread_pct": 10,
           "local_sim": {"slippage_ticks": 0, "commission_per_contract": 0}}
    sess = build_session(dt.date.fromisoformat(day), "WHOLE")
    fixed = replay_day(day, bars, spy + xsp, sess, cfg, "fixed")
    trend = replay_day(day, bars, spy + xsp, sess, cfg, "trend")
    assert fixed[0]["exit_reason"].startswith("止损") and trend[0]["exit_reason"].startswith("止盈")
    assert fixed[0]["entry_price"] == trend[0]["entry_price"] < 2 and trend[0]["strike"] == 717
    assert fixed == replay_day(day, bars, spy, sess, cfg, "fixed")
    assert replay_day(day, bars, xsp, sess, cfg, "trend") == []   # no SPY recording: no result


def test_saved_backtest_is_shown_without_the_old_replay():
    old = {"status": "done", "spy": {"label": "x"}, "spy_fixed_note": "OpenD 不提供 XSP 历史期权盘口",
           "replay": {"days": ["2026-12-21"], "label": "XSP 0DTE"}}                      # before the change to SPY
    got = _spy_backtest(old)
    assert got["replay"]["symbol"] == "SPY" and got["replay"]["days"] == [] and got["spy"] == old["spy"]
    assert "XSP" not in str(got) and old["replay"]["days"] == ["2026-12-21"]             # the stored one is untouched
    spy = {"symbol": "SPY", "days": [DAY]}
    got = _spy_backtest({"status": "done", "replay": spy, "replay_xsp": {"symbol": "XSP", "days": ["2026-12-21"]}})
    assert got["replay"] == spy and "replay_xsp" not in got
    assert _spy_backtest(None) == {"status": "idle"}


# ------------------------------------------------------------------ application entry point (mock mode)
def test_mock_app_trades_and_records_spy(client):  # noqa: F811
    eng, gw = client.app_state.paper, client.app_state.gw
    assert gw.is_mock and client.get("/api/paper").json()["option_symbol"] == "SPY"
    s = client.get("/api/paper/settings").json()
    assert s["stop_mode"] == "trend" and set(s["stop_modes"]) == {"trend", "fixed"} and s["option_underlying"] == "US.SPY"
    assert client.put("/api/paper/settings", json={"stop_mode": "x"}, headers=H).status_code == 400
    assert call_code(client).startswith("US.SPY")
    wait(lambda: eng.db.quote_days("US.SPY"))
    assert eng.db.quote_days("US.XSP") == []
    today = dt.date.today().isoformat()
    other = run(client, gw.get_option_chain("US..XSP", today, "2099-01-01"))       # the rest of the mock keeps XSP
    assert other and all(r["code"].startswith("US.XSP") for r in other)


def test_mock_app_shows_counts_and_exports_spy_only(client):  # noqa: F811
    eng = client.app_state.paper
    stop_loop(client)
    now, keys = ct_str(), [b["time_key"] for b in client.get("/api/paper/chart?days=3").json()["bars"]][-4:]

    def trade(i, code, key, gross):
        eng.db.save_trade({"id": i, "mode": "official", "side": "CALL", "code": code, "strike": 700.0, "qty": 1,
                           "status": "closed", "signal_time": key, "entry_time": now, "entry_price": 1.0, "exit_time": now,
                           "exit_price": 1.0 + gross / 100, "pnl_gross": gross, "pnl_pct": gross, "fees_status": "unknown",
                           "created_ts": real_time.time()})
        eng.db.save_signal({"time_key": key, "side": "CALL", "action": "enter", "reason": "", "trade_id": i})

    trade("s1", "US.SPY261222C700000", keys[0], 10.0)
    trade("x1", "US.XSP261222C700000", keys[1], -50.0)
    eng.db.save_signal({"time_key": keys[2], "side": "PUT", "action": "skip", "reason": "无法取得 XSP 0DTE 报价"})
    eng.db.save_signal({"time_key": keys[3], "side": "PUT", "action": "skip", "reason": "价差过大"})
    eng.db.add_event("info", "fill", "US.XSP261222C700000 成交", now)
    eng.db.add_event("info", "fill", "US.SPY261222C700000 成交", now)

    ch = client.get("/api/paper/chart?days=3").json()
    assert [t["id"] for t in ch["trades"]] == ["s1"]
    assert {s["time_key"] for s in ch["signals"]} & set(keys) == {keys[0], keys[3]}
    tv = client.get("/api/paper/trades?limit=1").json()                    # the newer XSP row does not use up the limit
    assert [t["id"] for t in tv["trades"]] == ["s1"] and tv["spy_only"] is True
    for p in (tv["perf"], tv["perf_mode"]["official"]):
        assert (p["trades"], p["total"]) == (1, 10.0) and "by_root" not in p
    v = client.get("/api/paper").json()
    o = v["overview"]
    assert v["spy_only"] is True and v["legacy_open"] == []
    assert (o["trades"], o["trades_today"], o["cum_pnl"], o["today_pnl"], o["win_rate"]) == (1, 1, 10.0, 10.0, 100.0)
    assert v["signal"]["last_signal"]["time_key"] == keys[3]
    ev = [e["text"] for e in client.get("/api/paper/events").json()["events"]]
    assert "US.SPY261222C700000 成交" in ev and not any("XSP" in x for x in ev)
    csv_text = client.get("/api/paper/export.csv").content.decode("utf-8-sig")
    assert "US.SPY261222C700000" in csv_text and "XSP" not in csv_text and len(csv_text.splitlines()) == 2
    wb = load_workbook(io.BytesIO(client.get("/api/paper/export.xlsx").content))
    assert wb["Trades"].max_row == 2 and not any("XSP" in str(c) for ws in wb for r in ws.values for c in r)
    assert {r[0]: r[1] for r in wb["Performance"].values}["total"] == 10.0
    assert {t["id"] for t in eng.db.trades()} == {"s1", "x1"}              # nothing deleted


def test_paper_page_has_no_xsp_labels():
    page = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    assert "XSP" not in page[page.index('id="view-paper"'):]
    js = (ROOT / "frontend" / "paper.js").read_text(encoding="utf-8")
    assert js.count("XSP") == 1 and "/XSP/.test" in js                     # only the filter that hides old log lines


def test_mock_app_grace_then_hard_stop(client):  # noqa: F811
    eng, gw = client.app_state.paper, client.app_state.gw
    wait(lambda: eng.official.acc_id)
    stop_loop(client)
    code = call_code(client)
    sent = spy_orders(gw)
    now = real_time.time()
    eng.rows[-1].update(time_key=stops.grid_key(now), session=stops.grid_key(now)[:10], ema=700.1, vwap=700.0)
    eng.last_push = now
    run(client, eng._poll_spot())
    open_trade(eng, code, 1.00)
    client.portal.call(lambda: eng.on_book(code, book(code, 0.75, 0.77)))
    pos = client.get("/api/paper").json()["position"]
    assert not sent and 60 < pos["grace_left"] <= 180 and pos["hard_sl_price"] == 0.65 and pos["sl_price"] == 0.80
    client.over[code] = {"bid_price": 0.60, "ask_price": 0.62}
    client.portal.call(lambda: eng.on_book(code, book(code, 0.60, 0.62)))
    wait(lambda: sells(sent))
    assert len(sells(sent)) == 1 and sells(sent)[0]["env"] == "SIMULATE" and "硬止损" in eng.trade["exit_reason"]
