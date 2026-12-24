"""Paper Trading tab: indicators, signal rules, session clock, contract selection, backtests, engine (mock)."""
import asyncio
import datetime as dt
import shutil
import sqlite3
import time
import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.config import ConfigStore
from backend.gateway.base import OpenDError
from backend.gateway.mock_gw import SIM_ACC
from backend.paper import indicators as ind
from backend.paper import store as paper_store
from backend.paper.analytics import stats, with_pnl_basis
from backend.paper.backtest import replay_day, spy_direction
from backend.paper.broker import BrokerError, remark_for
from backend.paper.calendar import CT, Session, build_session, ct_str
from backend.paper.selector import (check_tradable, pick, quote_of, side_problem, sl_price, src_ts, stale_problem,
                                    tp_price)
from backend.paper.store import PaperStore
from backend.timeutil import now_et

ROOT = Path(__file__).resolve().parent.parent
H = {"X-Dashboard": "1"}


def bar(key, o, h, l, c, v=1000.0):
    return {"time_key": key, "open": o, "high": h, "low": l, "close": c, "volume": v}


# ------------------------------------------------------------------ indicators
def test_vwap_is_session_anchored_ohlc4():
    bars = [bar("2026-12-16 15:57:00", 10, 10, 10, 10, 500),
            bar("2026-12-17 09:33:00", 100, 104, 96, 102, 1000),
            bar("2026-12-17 09:36:00", 102, 106, 100, 104, 3000)]
    rows = ind.compute(bars, ema_len=2)
    assert rows[0]["vwap"] == 10
    assert rows[1]["vwap"] == pytest.approx((100 + 104 + 96 + 102) / 4)          # reset at the new session
    o1, o2 = (100 + 104 + 96 + 102) / 4, (102 + 106 + 100 + 104) / 4
    assert rows[2]["vwap"] == pytest.approx((o1 * 1000 + o2 * 3000) / 4000)


def test_ema_matches_textbook_and_runs_across_sessions():
    closes = [float(x) for x in range(1, 21)]
    bars = [bar(f"2026-12-{16 + (i >= 10):02d} 10:{i:02d}:00", c, c, c, c) for i, c in enumerate(closes)]
    rows = ind.compute(bars)
    ema = sum(closes[:9]) / 9
    for c in closes[9:]:
        ema = 0.2 * c + 0.8 * ema
    assert rows[-1]["ema"] == pytest.approx(ema)
    assert rows[7]["ema"] is None and rows[8]["ema"] == pytest.approx(5.0)


def test_cross_rules_and_first_bar_of_day():
    rows = [{"session": "d1", "ema": 1.0, "vwap": 1.0}, {"session": "d1", "ema": 1.1, "vwap": 1.0},
            {"session": "d1", "ema": 0.9, "vwap": 1.0}, {"session": "d2", "ema": 1.2, "vwap": 1.0},
            {"session": "d2", "ema": 1.3, "vwap": 1.0}]
    assert ind.cross_at(rows, 1) == "CALL"        # prev <= and cur >
    assert ind.cross_at(rows, 2) == "PUT"
    assert ind.cross_at(rows, 3) is None          # previous bar belongs to another session
    assert ind.cross_at(rows, 4) is None          # no cross


def test_rth_filter():
    assert ind.is_rth_bar("2026-12-17 09:33:00") and ind.is_rth_bar("2026-12-17 16:00:00")
    assert not ind.is_rth_bar("2026-12-17 09:30:00") and not ind.is_rth_bar("2026-12-17 16:03:00")
    assert not ind.is_rth_bar("2026-12-24 13:03:00", "13:00:00")


# ---------------------------------------------------------------- session clock
def test_session_times_and_early_close():
    s = build_session(dt.date(2026, 12, 17), "WHOLE")
    v = s.view()
    assert (v["monitor"], v["cutoff"], v["force"], v["close"]) == ("08:30", "14:50", "14:55", "15:00")
    assert s.phase(dt.datetime(2026, 12, 17, 8, 0, tzinfo=CT)) == "pre"
    assert s.phase(dt.datetime(2026, 12, 17, 10, 0, tzinfo=CT)) == "monitor"
    assert s.phase(dt.datetime(2026, 12, 17, 14, 52, tzinfo=CT)) == "no_new"
    assert s.phase(dt.datetime(2026, 12, 17, 14, 56, tzinfo=CT)) == "force"
    e = build_session(dt.date(2026, 12, 24), "MORNING").view()
    assert (e["cutoff"], e["force"], e["close"]) == ("11:50", "11:55", "12:00")
    assert build_session(dt.date(2026, 12, 25), None).phase() == "closed"


def test_dec24_early_close_cutoff_and_forced_exit_phases():
    s = build_session(dt.date(2026, 12, 24), "MORNING")
    at = lambda h, m: s.phase(dt.datetime(2026, 12, 24, h, m, tzinfo=CT))  # noqa: E731
    assert at(11, 49) == "monitor"
    assert at(11, 50) == "no_new"        # entry cutoff 11:50 CT
    assert at(11, 55) == "force"         # forced exit 11:55 CT
    assert at(12, 0) == "after"          # closed: the engine submits no new exit from here


# ------------------------------------------------- penny levels / quote freshness
def test_penny_tp_ceiling_sl_floor():
    assert tp_price(0.16, 20) == Decimal("0.20") and sl_price(0.16, 20) == Decimal("0.12")
    assert tp_price(0.15, 20) == Decimal("0.18") and sl_price(0.15, 20) == Decimal("0.12")
    assert tp_price(0.17, 20) == Decimal("0.21") and sl_price(0.17, 20) == Decimal("0.13")
    assert tp_price(1.00, 20) == Decimal("1.20") and sl_price(1.00, 20) == Decimal("0.80")
    assert tp_price(None, 20) is None and sl_price(0, 20) is None


def et_ts(age=0.0):
    return (now_et() - dt.timedelta(seconds=age)).strftime("%Y-%m-%d %H:%M:%S")


def test_source_timestamp_freshness_per_side():
    now = time.time()
    for v in ("", 0, "0", None, "N/A"):
        assert src_ts(v) is None                                   # OpenD may send '' / 0: never fresh
    ts = src_ts(et_ts(2))
    assert ts and abs((now - 2) - ts) < 1.5
    fresh = {"bid": 1.0, "ask": 1.04, "bid_ts": now - 1, "ask_ts": now - 1}
    assert stale_problem(fresh, ("bid", "ask"), now, 10) is None
    assert "过期" in side_problem({**fresh, "bid_ts": now - 60}, "bid", now, 10)    # repeated old timestamp
    assert "缺少" in side_problem({**fresh, "bid_ts": None}, "bid", now, 10)
    assert "未来" in side_problem({**fresh, "bid_ts": now + 60}, "bid", now, 10)
    assert "无效" in side_problem({**fresh, "bid": 0}, "bid", now, 10)
    assert "卖价" in stale_problem({**fresh, "ask_ts": now - 60}, ("bid", "ask"), now, 10)   # each side checked
    q = quote_of({"code": "X", "bid_price": 1, "ask_price": 1.02, "update_time": ""})
    assert q["bid_ts"] is None and q["ask_ts"] is None             # no local receive time substituted


# ----------------------------------------------------- history / fee basis
def test_store_migration_preserves_legacy_rows_and_fee_basis(tmp_path):
    p = tmp_path / "paper_trading.db"
    db = sqlite3.connect(p)
    db.executescript(paper_store.SCHEMA)          # the schema before the new columns existed
    cols = "id, mode, side, code, qty, status, entry_price, exit_price, entry_fees, exit_fees, pnl, created_ts"
    db.execute(f"INSERT INTO trades ({cols}) VALUES ('o1','official','CALL','US.XSP261217C700000',1,'closed',"
               "1.00,1.20,0,0,20.0,1)")
    db.execute(f"INSERT INTO trades ({cols}) VALUES ('l1','local','PUT','US.XSP261217P700000',1,'closed',"
               "1.00,0.90,0.65,0.65,-11.3,2)")
    db.commit()
    db.close()
    s = PaperStore(p)
    try:
        have = {r[1] for r in s._db.execute("PRAGMA table_info(trades)")}
        assert {"pnl_gross", "pnl_net", "fees_status", "exit_seq", "exit_filled_qty"} <= have
        rows = {r["id"]: r for r in s.trades()}
        assert rows["o1"]["pnl"] == 20.0 and rows["o1"]["fees_status"] is None      # stored rows untouched
        assert rows["l1"]["pnl"] == -11.3 and rows["l1"]["entry_fees"] == 0.65
        o, lo = with_pnl_basis(rows["o1"]), with_pnl_basis(rows["l1"])
        assert o["pnl_gross"] == 20.0 and o["pnl_net"] is None and o["fees_status"] == "unknown"
        assert o["entry_fees"] is None and o["exit_fees"] is None                    # old 0 was not a broker fee
        assert lo["pnl_gross"] == -10.0 and lo["pnl_net"] == -11.3 and lo["fees_status"] == "local_estimate"
        g, n = stats([o, lo], value="pnl_gross"), stats([o, lo], value="pnl_net")
        assert g["trades"] == 2 and g["total"] == 10.0
        assert n["trades"] == 1 and n["total"] == -11.3                              # unknown net not counted as 0
    finally:
        s.close()


def test_paper_module_has_no_sdk_or_real_trading_path():
    for p in (ROOT / "backend" / "paper").glob("*.py"):
        src = p.read_text(encoding="utf-8")
        for bad in ("import moomoo", "from moomoo", "import futu", "from futu", "TrdEnv.REAL", "unlock_trade(",
                    'env="REAL"', "env='REAL'", '== "REAL"', "services.trading", "OpenSecTradeContext"):
            assert bad not in src, f"{p.name} contains {bad!r}"
    src = (ROOT / "backend" / "paper" / "broker.py").read_text(encoding="utf-8")
    assert 'SIM_ENV = "SIMULATE"' in src and src.count("env=SIM_ENV") >= 5


# ------------------------------------------------------------ contract selection
def chain(level=716.9):
    out = []
    for k in range(710, 724):
        intrinsic_c, intrinsic_p = max(level - k, 0), max(k - level, 0)
        c = intrinsic_c + 0.8
        p = intrinsic_p + 0.8
        out += [{"code": f"US.SPY261216C{k}000", "type": "CALL", "strike": float(k), "bid": round(c - 0.03, 2), "ask": round(c + 0.03, 2),
                 "ask_vol": 10, "delta": max(0.05, min(0.95, 0.5 + (level - k) * 0.1))},
                {"code": f"US.SPY261216P{k}000", "type": "PUT", "strike": float(k), "bid": round(p - 0.03, 2), "ask": round(p + 0.03, 2),
                 "ask_vol": 10, "delta": -max(0.05, min(0.95, 0.5 - (level - k) * 0.1))}]
    return out


def test_pick_modes():
    qs = chain(716.9)
    assert pick(qs, "CALL", 716.9, "ATM")[0]["strike"] == 717
    assert pick(qs, "CALL", 716.9, "ITM1")[0]["strike"] == 716
    assert pick(qs, "CALL", 716.9, "OTM2")[0]["strike"] == 719
    assert pick(qs, "PUT", 716.9, "OTM1")[0]["strike"] == 716
    assert pick(qs, "PUT", 716.9, "ITM1")[0]["strike"] == 718
    assert abs(pick(qs, "CALL", 716.9, "DELTA", target_delta=0.3)[0]["delta"] - 0.3) < 0.06
    assert pick(qs, "PUT", 716.9, "PREMIUM", target_premium=2.0)[0]["strike"] == 718


def test_tradable_checks():
    assert check_tradable({"bid": 1.0, "ask": 1.05, "ask_vol": 5}, 10) is None
    assert "价差" in check_tradable({"bid": 1.0, "ask": 1.3, "ask_vol": 5}, 10)
    assert "无效" in check_tradable({"bid": 0, "ask": 0.05}, 10)
    assert "挂单量" in check_tradable({"bid": 1.0, "ask": 1.02, "ask_vol": 0}, 10)


# ------------------------------------------------------------------- backtests
def _wave_day(day, base, amp):
    """Price goes up then down: one CALL cross then one PUT cross."""
    out, p = [], base
    t = dt.datetime.fromisoformat(day + " 09:30")
    for i in range(130):
        t += dt.timedelta(minutes=3)
        target = base + amp * (1 if i < 65 else -1) * min(i if i < 65 else 130 - i, 20) / 20
        o, p = p, target
        out.append(bar(t.strftime("%Y-%m-%d %H:%M:%S"), o, max(o, p) + 0.05, min(o, p) - 0.05, p, 1000))
    return out


def test_spy_direction_backtest_no_lookahead():
    bars = _wave_day("2026-12-15", 700, -2) + _wave_day("2026-12-16", 700, 3)
    sess = lambda d: build_session(dt.date.fromisoformat(d), "WHOLE")  # noqa: E731
    trades = spy_direction(bars, sess)
    assert trades, "the wave must produce trades"
    for t in trades:
        assert t["exit_time"] >= t["entry_time"]
        assert t["entry_time"][11:16] < "14:50"            # no new entries after the cutoff
        assert t["exit_time"][11:16] <= "14:55"            # forced close
        assert t["points"] == pytest.approx((t["exit"] - t["entry"]) * (1 if t["side"] == "CALL" else -1))
    # truncating the future must not change past trades (no look-ahead)
    cut = bars[:130 + 70]
    early = spy_direction(cut, sess)
    assert early[0] == trades[0]
    s = stats(trades, value="points")
    assert s["trades"] == len(trades) and s["max_drawdown"] >= 0


def test_replay_fixed_exit_uses_recorded_bid():
    day = "2026-12-16"
    bars = _wave_day("2026-12-15", 700, -2) + _wave_day(day, 700, 3)
    rows = ind.compute(bars)
    sig_i = next(i for i, s in ind.signals(rows) if rows[i]["session"] == day)
    sig_key = rows[sig_i]["time_key"]
    t0 = dt.datetime.fromisoformat(sig_key) - dt.timedelta(hours=1)   # ET -> CT
    quotes = []
    for k in range(60):
        ts = (t0 + dt.timedelta(seconds=10 * k)).strftime("%Y-%m-%d %H:%M:%S")
        bump = 0.05 * k
        for q in chain(716.9):
            q2 = dict(q, ts=ts, spy=716.9)
            if q["strike"] == 717:
                q2["bid"], q2["ask"] = round(q["bid"] + bump, 2), round(q["ask"] + bump, 2)
            quotes.append(q2)
    cfg = {"take_profit_pct": 20, "stop_loss_pct": 20, "select_mode": "ATM", "max_spread_pct": 10,
           "local_sim": {"slippage_ticks": 0, "commission_per_contract": 0}}
    tr = replay_day(day, bars, quotes, build_session(dt.date.fromisoformat(day), "WHOLE"), cfg, "fixed")
    assert tr and tr[0]["strike"] == 717
    first = tr[0]
    assert first["exit_reason"].startswith("止盈")
    assert first["pnl_pct"] >= 20                       # the recorded bid past the threshold, not exactly 20 %


# ------------------------------------------------------------------ engine (mock)
def wait(pred, timeout=20.0, step=0.2):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    raise AssertionError("condition not met in time")


@pytest.fixture()
def client(tmp_path):
    cfg = tmp_path / "config.yaml"
    shutil.copy(ROOT / "config.yaml", cfg)
    store = ConfigStore(cfg)
    store.set(("stocks", "watchlist"), [], save=False)
    store.set(("options", "underlyings"), [], save=False)
    store.set(("options", "pinned"), [], save=False)
    store.set(("rate_limits", "get_plate_stock"), {"max_calls": 200, "window_sec": 30}, save=False)
    # tests reconcile / poll orders many times in a few seconds (mock only)
    store.set(("rate_limits", "order_list_query"), {"max_calls": 500, "window_sec": 30}, save=False)
    store.save()
    app = create_app(cfg, True, ROOT, 8600, extra_hosts={"testserver"}, data_root=tmp_path)
    with TestClient(app) as c:
        c.app_state = app.state.s
        wait(lambda: c.get("/api/paper").json()["warm"])
        c.over = steady(c.app_state.gw)
        set_session(c.app_state.paper)
        yield c


def run(c, coro):
    return c.portal.call(lambda: coro)


def steady(gw):
    """Deterministic, VALID mock option books (the 10 % spread rule is unchanged).

    The mock prices 0DTE options with Black-Scholes, so late in the day (or after 16:00 ET) ATM
    premiums collapse to a few cents and a 0.01 tick is > 10 % of the mid: entries were then
    rejected depending on the wall clock. Here every contract is lifted by 1.00 with a fixed 0.02
    half-spread (<= 4 %), sizes of 50 and a fresh source timestamp. `over[code]` replaces fields for one contract."""
    orig = gw._option_quote
    over: dict = {}

    def q(code):
        r = orig(code)
        mid = round((r["bid_price"] + r["ask_price"]) / 2 + 1.0, 2)
        r.update(bid_price=round(mid - 0.02, 2), ask_price=round(mid + 0.02, 2), last_price=mid,
                 bid_vol=50.0, ask_vol=50.0, update_time=et_ts())
        if code in over:
            r.update(over[code]() if callable(over[code]) else over[code])
        return r

    gw._option_quote = q
    return over


def set_session(eng, cutoff_in=3000, force_in=3300, close_in=3600):
    """A session clock relative to now (deterministic phases whatever the wall-clock time is)."""
    now = dt.datetime.now(CT)
    eng.session = Session(date=now.date().isoformat(), trading=True, early_close=False,
                          open_ct=now - dt.timedelta(hours=2), close_ct=now + dt.timedelta(seconds=close_in),
                          monitor_ct=now - dt.timedelta(hours=2), cutoff_ct=now + dt.timedelta(seconds=cutoff_in),
                          force_ct=now + dt.timedelta(seconds=force_in))


def book(code, bid, ask, ts=None):
    ts = et_ts() if ts is None else ts
    return {"code": code, "bids": [[bid, 50.0]], "asks": [[ask, 50.0]], "svr_recv_time_bid": ts,
            "svr_recv_time_ask": ts}


def stop_loop(c):
    """Stop the engine's own 1 s loop so a test drives _manage / _exit itself (the mock market keeps running)."""
    c.portal.call(lambda: c.app_state.paper._task.cancel())


def spy_orders(gw):
    sent = []
    orig = gw.place_order

    async def place(**kw):
        sent.append(kw)
        return await orig(**kw)

    gw.place_order = place
    return sent


def call_code(c):
    chain = run(c, c.app_state.paper._ensure_chain())
    return next(r["code"] for r in chain if r.get("option_type") == "CALL")


def open_trade(eng, code, entry, qty=1, mode="official", status="open"):
    t = {"id": uuid.uuid4().hex[:12], "mode": mode, "side": "CALL", "code": code, "strike": 700.0,
         "expiry": dt.datetime.now(CT).date().isoformat(), "qty": qty, "status": status, "entry_order_id": None,
         "entry_price": entry if status != "entry_pending" else None,
         "entry_time": ct_str() if status != "entry_pending" else None, "entry_fees": None, "exit_fees": None,
         "fees_status": "unknown" if mode == "official" else "local_estimate", "created_ts": time.time(),
         "note": "", "max_pct": 0.0, "min_pct": 0.0}
    eng.db.save_trade(t)
    eng.trade, eng.recovered = t, False
    return t


def sells(sent):
    return [s for s in sent if s["side"] == "SELL"]


def test_paper_api_defaults_and_controls(client):
    v = client.get("/api/paper").json()
    assert v["state"] == "PAUSED"                                      # entries start paused
    assert v["overview"]["mode"] == "official"
    assert client.post("/api/paper/start").status_code == 403          # needs the dashboard header
    assert client.post("/api/paper/start", headers=H).json()["state"] == "RUNNING"
    assert client.post("/api/paper/pause", headers=H).json()["state"] == "PAUSED"
    ch = client.get("/api/paper/chart?days=3").json()
    assert ch["bars"] and all("ema" in b and "vwap" in b for b in ch["bars"])
    s = client.get("/api/paper/settings").json()
    assert s["take_profit_pct"] == 20 and s["stop_loss_pct"] == 20 and s["ema_exit"] is False
    assert s["trailing_stop"]["enabled"] is False
    r = client.put("/api/paper/settings", json={"select_mode": "OTM1", "max_spread_pct": 8}, headers=H)
    assert r.json()["select_mode"] == "OTM1"
    assert client.put("/api/paper/settings", json={"select_mode": "XX"}, headers=H).status_code == 400
    assert client.get("/api/paper/export.csv").content.startswith("\ufeff".encode())
    assert client.get("/api/paper/export.xlsx").content[:2] == b"PK"


def _signal(eng, side, key="2099-01-01 10:00:00"):
    r = eng.rows[-1]
    return {"time_key": key, "side": side, "close": r["close"], "ema_prev": 0, "vwap_prev": 0,
            "ema": r["ema"], "vwap": r["vwap"]}


@pytest.mark.parametrize("execution", ["official", "local"])
def test_paper_trade_round_trip_take_profit(client, execution):
    eng = client.app_state.paper
    client.put("/api/paper/settings", json={"execution": execution}, headers=H)
    client.post("/api/paper/start", headers=H)
    wait(lambda: eng.official.acc_id)
    eng.last_push = time.time()
    run(client, eng._enter(_signal(eng, "CALL")))
    t = eng.trade
    assert t and t["code"].startswith("US.SPY") and t["side"] == "CALL" and t["qty"] == 1
    assert "C" in t["code"][-10:]
    # the duplicate signal is refused while a position exists
    run(client, eng._enter(_signal(eng, "PUT")))
    assert eng.trade["id"] == t["id"]
    wait(lambda: eng.trade and eng.trade["status"] == "open")
    entry = eng.trade["entry_price"]
    assert entry > 0
    # push a bid 25 % above the entry: the take profit must fire from the book push
    code = eng.trade["code"]
    gw = client.app_state.gw   # make the mock market agree with the pushed book (fills use it)
    orig_q = gw._option_quote
    def quote(c):
        q = orig_q(c)
        if c == code:
            q.update(bid_price=round(entry * 1.25, 2), ask_price=round(entry * 1.27, 2), bid_vol=50.0, ask_vol=50.0)
        return q
    gw._option_quote = quote
    def push():   # an order-book push with per-side OpenD source timestamps
        eng.on_book(code, book(code, round(entry * 1.25, 2), round(entry * 1.27, 2)))
    client.portal.call(push)
    done = wait(lambda: (lambda x: x and x["status"] == "closed" and x)(eng.db.trades(5)[0]), timeout=25)
    assert done["exit_reason"].startswith("止盈")
    assert done["exit_price"] is not None and done["pnl_gross"] is not None
    if execution == "official":   # official fees are not queried: unknown, never 0
        assert done["pnl_net"] is None and done["fees_status"] == "unknown" and done["entry_fees"] is None
    else:                         # local commission is an estimate and is separated from gross
        assert done["fees_status"] == "local_estimate" and done["pnl_net"] < done["pnl_gross"]
    assert eng.trade is None
    tv = client.get("/api/paper/trades").json()
    assert tv["perf"]["trades"] >= 1


def test_paper_emergency_stop_and_cutoff(client):
    eng = client.app_state.paper
    client.put("/api/paper/settings", json={"execution": "local"}, headers=H)
    client.post("/api/paper/start", headers=H)
    eng.last_push = time.time()
    run(client, eng._enter(_signal(eng, "PUT")))
    wait(lambda: eng.trade and eng.trade["status"] == "open")
    v = client.post("/api/paper/emergency_stop", headers=H).json()
    assert v["state"] == "STOPPED"
    done = wait(lambda: (lambda x: x and x["status"] == "closed" and x)(eng.db.trades(5)[0]))
    assert done["exit_reason"] == "紧急停止"
    # stopped: a new signal is recorded but not traded
    assert eng._entry_block({"session": eng.session.date}) == "已紧急停止"


def test_paper_restart_recovers_position(tmp_path):
    cfg = tmp_path / "config.yaml"
    shutil.copy(ROOT / "config.yaml", cfg)
    st = ConfigStore(cfg)
    st.set(("paper_trading", "execution"), "local")
    app = create_app(cfg, True, ROOT, 8600, extra_hosts={"testserver"}, data_root=tmp_path)
    with TestClient(app) as c:
        eng = app.state.s.paper
        wait(lambda: c.get("/api/paper").json()["warm"])
        steady(app.state.s.gw)
        set_session(eng)
        c.post("/api/paper/start", headers=H)
        eng.last_push = time.time()
        c.portal.call(lambda: eng._enter(_signal(eng, "CALL")))
        wait(lambda: eng.trade and eng.trade["status"] == "open")
        tid = eng.trade["id"]
    app2 = create_app(cfg, True, ROOT, 8600, extra_hosts={"testserver"}, data_root=tmp_path)
    with TestClient(app2) as c2:
        eng2 = app2.state.s.paper
        steady(app2.state.s.gw)
        assert eng2.trade and eng2.trade["id"] == tid and eng2.state == "PAUSED"
        wait(lambda: not eng2.recovered)
        assert eng2.trade["status"] == "open"


# ------------------------------------------- paper-only broker: fail closed / ownership
def test_official_broker_fail_closed_and_order_ownership(client):
    eng, gw = client.app_state.paper, client.app_state.gw
    wait(lambda: eng.official.acc_id)
    stop_loop(client)
    code = call_code(client)
    sent = spy_orders(gw)
    cancels = []
    orig_cancel = gw.cancel_order

    async def cancel(**kw):
        cancels.append(kw)
        return await orig_cancel(**kw)

    gw.cancel_order = cancel
    b = eng.official
    mine = run(client, b.submit(code, "BUY", 1, 0.01, remark_for("t1", "E")))   # 0.01 never fills in the mock
    assert sent[-1]["env"] == "SIMULATE" and sent[-1]["acc_id"] == SIM_ACC
    assert sent[-1]["remark"] == remark_for("t1", "E") and b.owns(mine["order_id"], code)
    with pytest.raises(BrokerError) as ei:                     # not this strategy's remark: refused locally
        run(client, b.submit(code, "BUY", 1, 1.0, "manual"))
    assert not ei.value.sent
    # a foreign order in the same paper account is never cancelled or tracked
    foreign = run(client, gw.place_order(code=code, side="BUY", qty=1, price=0.01, env="SIMULATE", acc_id=SIM_ACC,
                                         remark="manual"))[0]["order_id"]
    assert "不属于本策略" in run(client, b.cancel(foreign, code)) and not cancels
    assert run(client, b.status(foreign))["state"] == "unknown"
    assert run(client, b.cancel(mine["order_id"], "US.OTHER")) and not cancels          # contract must match
    assert run(client, b.cancel(mine["order_id"], code)) is None
    assert cancels[-1]["env"] == "SIMULATE" and cancels[-1]["acc_id"] == SIM_ACC
    # the account stops being a paper STOCK_AND_OPTION account -> refused before anything is sent
    orig_accs = gw.get_acc_list

    async def now_real():
        return [{**a, "trd_env": "REAL"} if a["acc_id"] == SIM_ACC else a for a in await orig_accs()]

    gw.get_acc_list = now_real
    n = len(sent)
    with pytest.raises(BrokerError) as ei:
        run(client, b.submit(code, "SELL", 1, 1.0, remark_for("t1", "X1")))
    assert not ei.value.sent and len(sent) == n and b.acc_id is None
    # the account list cannot be read -> refused as well (submit and cancel)

    async def broken():
        raise OpenDError("timeout")

    gw.get_acc_list = broken
    b.acc_id = SIM_ACC
    with pytest.raises(BrokerError):
        run(client, b.submit(code, "SELL", 1, 1.0, remark_for("t1", "X1")))
    n_cxl = len(cancels)
    assert run(client, b.cancel(mine["order_id"], code)) and len(cancels) == n_cxl
    assert len(sent) == n
    gw.get_acc_list = orig_accs


# --------------------------------------------- lost acknowledgement / restart reconciliation
def test_entry_accepted_but_unacknowledged_restart_reconciles_no_duplicate(client):
    eng, gw = client.app_state.paper, client.app_state.gw
    client.put("/api/paper/settings", json={"execution": "official"}, headers=H)
    client.post("/api/paper/start", headers=H)
    wait(lambda: eng.official.acc_id)
    stop_loop(client)
    set_session(eng)
    eng.last_push = time.time()
    sent = spy_orders(gw)
    spy = gw.place_order

    async def accepted_but_lost(**kw):
        await spy(**kw)                       # the paper account accepts the order ...
        raise OpenDError("request timeout")   # ... but the acknowledgement never arrives

    gw.place_order = accepted_but_lost
    run(client, eng._enter(_signal(eng, "CALL")))
    t = eng.trade
    assert len(sent) == 1 and t and t["status"] == "entry_pending" and not t.get("entry_order_id")
    assert eng.db.active_trade()["id"] == t["id"]               # written before the order was sent
    run(client, eng._enter(_signal(eng, "PUT", key="2099-01-01 10:03:00")))
    assert len(sent) == 1                                        # no second entry while unresolved
    # "restart": memory rebuilt from the database only
    gw.place_order = spy
    eng.trade, eng.recovered = eng.db.active_trade(), True
    eng.official.orders.clear()
    run(client, eng._manage())                                   # recovery pass
    assert not eng.recovered
    run(client, eng._manage())                                   # reconcile by remark
    at_broker = [o for o in gw._orders.values() if o["remark"] == remark_for(t["id"], "E")]
    assert len(at_broker) == 1 and eng.trade["entry_order_id"] == at_broker[0]["order_id"]
    assert eng._entry_block({"session": eng.session.date}).startswith("已有持仓")
    wait(lambda: (run(client, eng._manage()), eng.trade and eng.trade["status"] == "open")[1], timeout=15)
    assert len(sent) == 1 and eng.trade["entry_price"] > 0


def test_reconcile_fails_closed_when_ambiguous(client):
    eng, gw = client.app_state.paper, client.app_state.gw
    wait(lambda: eng.official.acc_id)
    stop_loop(client)
    set_session(eng)
    code = call_code(client)
    sent = spy_orders(gw)
    t = open_trade(eng, code, None, status="entry_pending")
    orig_list = gw.order_list_query

    async def broken(**kw):
        raise OpenDError("timeout")

    gw.order_list_query = broken                         # cannot read the order list: stay locked
    run(client, eng._reconcile(t, "E"))
    assert eng.trade is t and t["status"] == "entry_pending"
    gw.order_list_query = orig_list
    for _ in range(3):                                   # confirmed absent 3 times: never accepted
        t["_rc_ts"] = 0
        run(client, eng._reconcile(t, "E"))
    assert eng.trade is None and eng.db.trades(1)[0]["status"] == "cancelled"
    # two orders carry the same remark -> unresolved, entries stay blocked, nothing is sent
    t2 = open_trade(eng, code, None, status="entry_pending")
    for _ in range(2):
        run(client, gw.place_order(code=code, side="BUY", qty=1, price=1.0, env="SIMULATE", acc_id=SIM_ACC,
                                   remark=remark_for(t2["id"], "E")))
    n = len(sent)
    run(client, eng._reconcile(t2, "E"))
    assert t2["status"] == "unresolved" and eng.trade is t2 and eng.db.active_trade()["id"] == t2["id"]
    client.post("/api/paper/start", headers=H)
    eng.last_push = time.time()
    assert eng._entry_block({"session": eng.session.date}).startswith("已有持仓")
    run(client, eng._manage())
    run(client, eng._enter(_signal(eng, "CALL", key="2099-01-01 11:00:00")))
    assert len(sent) == n


# ------------------------------------------- same tick SL + forced exit, partial / delayed fills
def test_same_tick_stop_loss_and_forced_exit_partial_delayed_single_sell(client):
    eng, gw = client.app_state.paper, client.app_state.gw
    client.put("/api/paper/settings", json={"exit_reprice_sec": 60}, headers=H)
    wait(lambda: eng.official.acc_id)
    stop_loop(client)
    set_session(eng, cutoff_in=-600, force_in=-60, close_in=600)     # forced-exit window, market open
    code = call_code(client)
    client.over[code] = lambda: {"bid_price": 0.70, "ask_price": 0.72, "update_time": et_ts()}
    gw._fill_orders = lambda: None                                   # delayed: nothing fills by itself
    sent = spy_orders(gw)
    t = open_trade(eng, code, 1.00, qty=2)

    async def same_tick():
        eng.on_book(code, book(code, 0.70, 0.72))   # stop loss (0.70 <= 0.80) inside the forced-exit window
        await asyncio.gather(eng._manage(), eng._exit("收盘强制平仓（测试）"), eng._exit("止损（测试）"))
        await asyncio.sleep(0.3)

    run(client, same_tick())
    assert len(sells(sent)) == 1 and sells(sent)[0]["qty"] == 2
    assert t["status"] == "exit_pending" and t["exit_order_id"]
    for _ in range(3):                                               # delayed execution: still one SELL
        run(client, same_tick())
    assert len(sells(sent)) == 1
    oid = t["exit_order_id"]

    def partial():                                                   # 1 of 2 filled, rest cancelled
        o = gw._orders[oid]
        o["dealt_qty"], o["dealt_avg_price"] = 1.0, 0.70
        gw._set_status(o, "CANCELLED_PART")

    client.portal.call(partial)
    run(client, eng._manage())
    assert len(sells(sent)) == 2 and sells(sent)[1]["qty"] == 1      # only the remainder is re-offered
    assert t["exit_filled_qty"] == 1 and t["status"] == "exit_pending"
    run(client, same_tick())
    assert len(sells(sent)) == 2
    client.portal.call(lambda: delattr(gw, "_fill_orders"))          # let the mock fill again
    wait(lambda: (run(client, eng._manage()), eng.trade is None)[1], timeout=15)
    row = next(r for r in eng.db.trades(10) if r["id"] == t["id"])
    assert row["status"] == "closed" and row["exit_filled_qty"] == 2 and row["exit_price"] == 0.70
    assert row["pnl_gross"] == -60.0 and row["pnl_net"] is None and row["fees_status"] == "unknown"
    # submitted 2, then the remaining 1; what counts is that exactly the 2 held contracts were SOLD
    assert [s["qty"] for s in sells(sent)] == [2, 1]
    assert sum(o["dealt_qty"] for o in gw._orders.values() if o["trd_side"] == "SELL") == 2


# ------------------------------------------------------------- stale quotes
def test_stale_quotes_block_entry_and_exit_without_invented_fills(client):
    eng, gw = client.app_state.paper, client.app_state.gw
    client.put("/api/paper/settings", json={"execution": "official"}, headers=H)
    client.post("/api/paper/start", headers=H)
    wait(lambda: eng.official.acc_id)
    stop_loop(client)
    set_session(eng)
    eng.last_push = time.time()
    sent = spy_orders(gw)
    valid_q = gw._option_quote
    old = et_ts(120)
    gw._option_quote = lambda c: {**valid_q(c), "update_time": old}   # OpenD repeats an old source time
    run(client, eng._enter(_signal(eng, "CALL", key="2099-01-02 10:00:00")))
    sig = eng.db.signals("2099-01-02", 5)[0]
    assert eng.trade is None and not sent and sig["action"] == "skip" and "源时间戳" in sig["reason"]
    gw._option_quote = valid_q
    # order-book push: per-side source times parsed; '' -> unknown; an older time never overrides a newer one
    client.portal.call(lambda: eng.on_book("US.OTHER", book("US.OTHER", 1.0, 1.02, "")))
    assert eng.books["US.OTHER"]["bid_ts"] is None
    client.portal.call(lambda: eng.on_book("US.OTHER", book("US.OTHER", 1.0, 1.02)))
    fresh_ts = eng.books["US.OTHER"]["bid_ts"]
    client.portal.call(lambda: eng.on_book("US.OTHER", book("US.OTHER", 0.5, 0.52, et_ts(300))))
    assert eng.books["US.OTHER"]["bid_ts"] == fresh_ts and eng.books["US.OTHER"]["bid"] == 1.0
    # holding: a take-profit-level bid with a stale / missing source time never triggers an exit
    code = call_code(client)
    t = open_trade(eng, code, 1.00)

    def put(bid, ts):
        eng.books[code] = {"bid": bid, "ask": bid + 0.02, "bid_ts": ts, "ask_ts": ts}

    put(1.50, time.time() - 120)
    assert eng._exit_reason(t) is None
    put(1.50, None)
    assert eng._exit_reason(t) is None
    put(1.50, time.time())
    assert eng._exit_reason(t).startswith("止盈")
    # forced exit without a valid book: bounded refresh, position kept, nothing sold
    client.over[code] = {"update_time": ""}
    snaps = []
    orig_snap = gw.get_market_snapshot

    async def snap(codes):
        snaps.append(list(codes))
        return await orig_snap(codes)

    gw.get_market_snapshot = snap
    put(1.00, None)
    set_session(eng, cutoff_in=-600, force_in=-60, close_in=600)
    for _ in range(8):
        t["_refresh_t"] = 0
        run(client, eng._exit("收盘强制平仓（测试）"))
    assert not sells(sent) and t["status"] == "open" and t["_exit_blocked"]
    assert sum(1 for c in snaps if code in c) == 5                   # exit_refresh_max default
    assert eng._position_view()["exit_blocked"]
    # after the close: no new exit order even with a fresh bid; the position is kept and surfaced
    set_session(eng, cutoff_in=-900, force_in=-600, close_in=-1)
    put(1.00, time.time())
    run(client, eng._manage())
    run(client, eng._exit("收盘后再次触发"))
    assert t["status"] == "unresolved" and eng.trade is t and not sells(sent)
    assert eng.db.active_trade()["status"] == "unresolved"
    assert client.get("/api/paper").json()["position"]["status"] == "unresolved"


# ------------------------------------------------------- UI and logic share the penny levels
def test_penny_levels_ui_and_logic_agree(client):
    eng = client.app_state.paper
    client.put("/api/paper/settings", json={"stop_mode": "fixed"}, headers=H)     # the baseline rule
    stop_loop(client)
    set_session(eng)
    code = call_code(client)
    t = open_trade(eng, code, 0.16)

    def at(bid):
        eng.books[code] = {"bid": bid, "ask": bid + 0.01, "bid_ts": time.time(), "ask_ts": time.time()}
        return eng._exit_reason(t) or ""

    pv = eng._position_view()
    assert pv["tp_price"] == 0.20 and pv["sl_price"] == 0.12
    assert at(0.19) == "" and at(0.20).startswith("止盈") and at(0.13) == "" and at(0.12).startswith("止损")
    t["entry_price"] = 0.15
    pv = eng._position_view()
    assert pv["tp_price"] == 0.18 and pv["sl_price"] == 0.12
    assert at(0.17) == "" and at(0.18).startswith("止盈") and at(0.13) == "" and at(0.12).startswith("止损")
    assert at(0.18000000000000002).startswith("止盈") and at(0.12000000000000001).startswith("止损")


def test_backtest_job_mock(client):
    r = client.post("/api/paper/backtest", json={"days": 20}, headers=H).json()
    assert r["status"] == "running"
    res = wait(lambda: (lambda x: x if x.get("status") in ("done", "error") else None)(
        client.get("/api/paper/backtest").json()), timeout=60)
    assert res["status"] == "done", res
    assert res["days"] >= 15 and "不是期权收益" in res["spy"]["label"]
    assert "stats_points" in res["spy"] and res["replay"]["symbol"] == "SPY"
    assert "XSP" not in str(res) and "replay_xsp" not in res
