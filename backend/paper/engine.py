"""Paper Trading engine: EMA9 / session-VWAP crossover on SPY 3-minute candles -> XSP 0DTE options.

Runs inside the backend process as an asyncio service, independent of any browser tab:
switching tabs or reloading the page never places an order, and every order decision is
made here. State lives in SQLite (store.py); after a restart the open trade is recovered
and managed again, and automatic entries always start PAUSED.

Data (all from OpenD, nothing synthesized):
* SPY K_3M candles: subscribed (push) and finalized with get_cur_kline a moment after each
  bar end; warm-up from request_history_kline (unadjusted, regular session).
* XSP 0DTE chain: get_option_chain; quotes / greeks / sizes: get_market_snapshot and,
  for the held contract, QUOTE + ORDER_BOOK pushes (real-time bid for TP / SL).
* XSP level: put-call parity on the 0DTE options (OpenD cannot quote the XSP index).
* Trading days / early closes: request_trading_days.

Rules (see README "Paper Trading"):
* signals only on CLOSED bars; one action per crossover (signals table, time_key primary key)
* at most one position, 1 contract; no new position while one is open
* exits: fixed take profit / stop loss on the live bid, forced close at 14:55 CT, manual close
  and emergency stop. EMA9 reverse-cross exit and trailing stop exist but are OFF by default.
* no automatic entry on delayed data (quote rights below LV1 or stale candle pushes)
* quote freshness uses OpenD SOURCE timestamps per contract and per side (order-book push
  svr_recv_time_bid / _ask, snapshot update_time), never the local receive time; empty / 0 /
  old timestamps are stale. Entry needs a fresh two-sided book; TP / SL / exits need a fresh
  positive bid. TP = entry x (1 + TP%) rounded UP to 0.01, SL = entry x (1 - SL%) rounded DOWN.
* write-ahead orders: the trade row is saved before each order and every order carries the remark
  paper-vwap-ema9:<trade>:<leg>; a lost acknowledgement is reconciled by remark (fail closed:
  ambiguous -> "unresolved", no further automatic orders). No new exit order after the close.
"""
from __future__ import annotations

import asyncio
import csv
import datetime as dt
import io
import logging
import time
import uuid
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..errors import UserError
from ..gateway.base import OpenDError
from ..ratelimit import Priority
from ..services.market import from_snapshot
from ..timeutil import ET, now_et
from . import indicators as ind
from .analytics import stats, with_pnl_basis
from .backtest import replay_day, spy_direction
from .broker import BrokerError, LocalSimBroker, OfficialSimBroker, mask, remark_for
from .calendar import CT, Session, build_session, ct_str, et_key_to_ct, now_ct
from .selector import (DEFAULT_QUOTE_MAX_AGE, MODES, PENNY, check_tradable, dec, parity_level, pick, quote_of,
                       side_problem, sl_price, src_ts, stale_problem, tp_price)
from .store import ACTIVE_STATUSES, PaperStore

if TYPE_CHECKING:
    from ..app_state import AppState

log = logging.getLogger(__name__)

ACTIVE = ACTIVE_STATUSES   # "unresolved" = needs a manual check in moomoo; blocks new entries
STATE_ZH = {"RUNNING": "运行中（自动开仓）", "PAUSED": "已暂停（不自动开仓）", "STOPPED": "紧急停止"}
PHASE_ZH = {"closed": "今日休市", "pre": "等待开盘监控", "monitor": "监控中", "no_new": "停止新增仓位",
            "force": "强制平仓时段", "after": "已收盘"}
RIGHT_RANK = {None: 0, "N/A": 0, "NO": 0, "BMP": 1, "LV1": 2, "LV2": 3, "LV3": 4, "SF": 5}
BAR_SEC = 180
FINALIZE_DELAY = 2.0


def _f(v: Any) -> float | None:
    try:
        x = float(v)
        return x if x == x else None
    except (TypeError, ValueError):
        return None


def _grid_key(epoch: float) -> str:
    """ET time_key of the 3-minute bar that ENDS at or before `epoch`."""
    end = int(epoch // BAR_SEC) * BAR_SEC
    return dt.datetime.fromtimestamp(end, ET).strftime("%Y-%m-%d %H:%M:%S")


class PaperTradingService:
    def __init__(self, app: "AppState", data_dir: Path):
        self.app = app
        self.db = PaperStore(data_dir / "paper_trading.db")
        self.official = OfficialSimBroker(app)
        self.local = LocalSimBroker(app, self.cfg)
        self.anytime = bool(app.gw.is_mock)       # mock mode: the session is open around the clock
        self.state = "PAUSED"                     # never persisted as RUNNING
        self.session: Session | None = None
        self.day_types: dict[str, str] = {}
        self.bars: list[dict] = []                # closed candles used for indicators (sorted)
        self.rows: list[dict] = []
        self.forming: dict | None = None
        self.last_closed_key = ""
        self.warm = False
        self.warm_error: str | None = None
        self.chain: list[dict] = []
        self.chain_day = ""
        self.quotes: dict[str, dict] = {}         # latest near-ATM snapshot (normalized)
        # per-contract executable book with per-side OpenD SOURCE timestamps (never local receive time)
        self.books: dict[str, dict] = {}
        self.xsp: float | None = None
        self.xsp_ts = 0.0
        self.ratio = float(self.cfg().get("xsp_per_spy", 1.0014))
        self.last_push = 0.0
        self.account: dict = {}
        self.unmanaged: list[dict] = []
        self.trade: dict | None = self.db.active_trade()
        self.recovered = self.trade is not None
        self.backtest: dict = self.db.get("backtest_last") or {"status": "idle"}
        self._bt_task: asyncio.Task | None = None
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._busy = False
        self._t_rec = self._t_acc = self._t_pos = self._t_pub = self._t_bar = self._t_poll_q = self._t_disc = 0.0
        self._rec_stats: dict = {}
        self._t_rec_stats = 0.0
        self._finalize_since: dict[str, float] = {}
        self._bar_pending = False
        self._subscribed: set[str] = set()

    # ------------------------------------------------------------------ config
    def cfg(self) -> dict:
        return self.app.cfg.get("paper_trading", default={}) or {}

    @property
    def broker(self) -> OfficialSimBroker | LocalSimBroker:
        return self.local if self.cfg().get("execution") == "local" else self.official

    @property
    def code(self) -> str:
        return self.cfg().get("signal_code", "US.SPY")

    @property
    def underlying(self) -> str:
        return self.cfg().get("option_underlying", "US..XSP")

    # --------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        if self.trade:
            self.event("warn", "recover", f"发现未完成的交易 {self.trade['code']}（{self.trade['status']}），"
                                          f"连接 OpenD 后继续管理；自动开仓保持暂停")
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        for t in (self._task, self._bt_task):
            if t:
                t.cancel()
        self.db.close()

    def event(self, level: str, kind: str, text: str, data: Any = None, toast: bool = False) -> None:
        rec = self.db.add_event(level, kind, text, ct_str(), data)
        (log.warning if level in ("warn", "error") else log.info)("paper: %s", text)
        self.app.hub.publish("paper_event", rec)
        if toast:
            self.app.hub.publish("toast", {"level": "error" if level == "error" else ("warn" if level == "warn" else "info"),
                                           "text": f"Paper Trading：{text}"})

    # -------------------------------------------------------------------- loop
    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            try:
                await self._tick()
            except Exception:
                log.exception("paper tick failed")

    async def _tick(self) -> None:
        if self.app.gw.connection_state() != "connected":
            self._publish()
            return
        await self._ensure_day()
        if self.official.acc_id is None and self.app.gw.trade_ready() and time.monotonic() - self._t_disc > 20:
            self._t_disc = time.monotonic()
            await self.official.discover()
            if self.official.acc_id:
                self.event("info", "account", f"已识别模拟账户 {self.official.acc_info['acc_id']}"
                                              f"（TrdEnv.SIMULATE / TrdMarket.US / {self.official.acc_info['sim_acc_type']}）")
            elif self.official.acc_error:
                self.event("error", "account", self.official.acc_error)
        if not self.warm:
            await self._warmup()
        await self._maybe_finalize_bar()
        await self._maybe_record()
        await self._manage()
        await self._maybe_account()
        self._publish()

    # ---------------------------------------------------------------- calendar
    async def _ensure_day(self) -> None:
        today = now_ct().date()
        if self.session and self.session.date == today.isoformat():
            return
        c = self.cfg()
        if self.anytime:
            d = today
            self.session = Session(date=d.isoformat(), trading=True, early_close=False,
                                   open_ct=dt.datetime.combine(d, dt.time(0, 0), CT),
                                   close_ct=dt.datetime.combine(d, dt.time(23, 59, 59), CT),
                                   monitor_ct=dt.datetime.combine(d, dt.time(0, 0), CT),
                                   cutoff_ct=dt.datetime.combine(d, dt.time(23, 50), CT),
                                   force_ct=dt.datetime.combine(d, dt.time(23, 55), CT))
        else:
            try:
                days = await self.app.client.trading_days((today - dt.timedelta(days=40)).isoformat(),
                                                          (today + dt.timedelta(days=10)).isoformat())
                self.day_types = {x["time"]: x.get("trade_date_type") or "WHOLE" for x in days}
            except OpenDError as e:
                self.event("error", "calendar", f"获取交易日历失败：{e.msg}")
                return
            self.session = build_session(today, self.day_types.get(today.isoformat()),
                                         c.get("monitor_start_ct", "08:30"), c.get("entry_cutoff_ct", "14:50"),
                                         c.get("force_close_ct", "14:55"))
        self.chain, self.chain_day, self.quotes, self.xsp = [], "", {}, None
        s = self.session
        if not s.trading:
            self.event("info", "calendar", f"{s.date} 美股休市，今日不交易")
        else:
            self.event("info", "calendar", f"{s.date} 交易日{'（提前收盘）' if s.early_close else ''}：监控 {s.view()['monitor']}，"
                                           f"停止新仓 {s.view()['cutoff']}，强制平仓 {s.view()['force']}（芝加哥时间）")

    def _session_for(self, day: str) -> Session:
        if self.anytime:
            return build_session(dt.date.fromisoformat(day), "WHOLE", "00:00", "23:50", "23:55")
        c = self.cfg()
        return build_session(dt.date.fromisoformat(day), self.day_types.get(day, "WHOLE"),
                             c.get("monitor_start_ct", "08:30"), c.get("entry_cutoff_ct", "14:50"),
                             c.get("force_close_ct", "14:55"))

    def _close_et(self, day: str) -> str:
        if self.anytime:
            return "23:59:59"
        return "13:00:00" if self.day_types.get(day) == "MORNING" else "16:00:00"

    def _keep(self, b: dict) -> bool:
        return True if self.anytime else ind.is_rth_bar(b["time_key"], self._close_et(b["time_key"][:10]))

    # ------------------------------------------------------------------ warmup
    async def _fetch_history(self, start: str, end: str, progress=None) -> int:
        n, key, pages = 0, None, 0
        while True:
            rows, key = await self.app.client.history_kline(self.code, start, end, "K_3M", 1000, key)
            n += self.db.put_bars(self.code, "K_3M", ind.merge_bars([], rows))
            pages += 1
            if progress:
                progress(pages, n)
            if not key:
                return n

    async def _warmup(self) -> None:
        c = self.cfg()
        today = now_ct().date()
        try:
            days = sorted(d for d in self.day_types if d < today.isoformat()) if not self.anytime else []
            if self.anytime:
                d, days = today, []
                while len(days) < int(c.get("warmup_days", 10)):
                    d -= dt.timedelta(days=1)
                    if d.weekday() < 5:
                        days.insert(0, d.isoformat())
            need = days[-max(int(c.get("warmup_days", 10)), int(c.get("chart_days", 5))):]
            have = self.db.bar_days(self.code, "K_3M")
            missing = [d for d in need if d not in have]
            end = (today - dt.timedelta(days=1)).isoformat() if self.anytime else today.isoformat()
            if missing:
                await self._fetch_history(missing[0], end)
            elif not self.anytime:
                await self._fetch_history(today.isoformat(), end)   # today's closed bars so far
            await self._subscribe(self.code, ["K_3M"], False)
            cur = await self.app.client.cur_kline(self.code, 200, "K_3M", Priority.ORDER)
            closed_cut = _grid_key(time.time() - FINALIZE_DELAY)
            self.db.put_bars(self.code, "K_3M", [b for b in ind.merge_bars([], cur) if b["time_key"] <= closed_cut])
            start_key = (need[0] if need else today.isoformat())
            self.bars = [b for b in self.db.bars(self.code, "K_3M", start_key) if self._keep(b)
                         and b["time_key"] <= closed_cut]
            self.rows = ind.compute(self.bars)
            self.last_closed_key = self.bars[-1]["time_key"] if self.bars else closed_cut
            self.warm, self.warm_error = True, None
            last = self.rows[-1] if self.rows else {}
            self.event("info", "warmup", f"SPY 3 分钟K线预热完成：{len(self.bars)} 根（{len(need)} 个交易日 + 今日），"
                                         f"EMA9 {last.get('ema') or 0:.3f}，VWAP {last.get('vwap') or 0:.3f}")
            self.app.hub.publish("paper_chart_reset", {})
        except (OpenDError, UserError) as e:
            msg = getattr(e, "msg", str(e))
            if self.warm_error != msg:
                self.event("error", "warmup", f"预热失败，稍后重试：{msg}")
            self.warm_error = msg
            await asyncio.sleep(10)

    async def _subscribe(self, code: str, subtypes: list[str], is_option: bool) -> bool:
        try:
            await self.app.subs.subscribe(f"PAPER|{code}", [code], subtypes, is_option)
            self._subscribed.add(code)
            return True
        except UserError as e:
            self.event("warn", "subscribe", f"订阅 {code} {'/'.join(subtypes)} 失败：{e}")
            return False

    async def _unsubscribe(self, code: str, subtypes: list[str]) -> None:
        if code in self._subscribed:
            self._subscribed.discard(code)
            try:
                await self.app.subs.unsubscribe(f"PAPER|{code}", subtypes)
            except Exception:
                log.exception("paper unsubscribe failed")

    # ------------------------------------------------------------------ pushes
    def on_kline(self, recs: list[dict]) -> None:
        for r in recs or []:
            if r.get("code") == self.code and str(r.get("k_type")) == "K_3M":
                self.forming = {k: r.get(k) for k in ("time_key", "open", "high", "low", "close", "volume")}
                self.last_push = time.time()
        if self.forming and time.monotonic() - self._t_bar > 0.5:
            self._t_bar = time.monotonic()
            self.app.hub.publish("paper_bar", self._bar_view())

    def _max_age(self) -> float:
        return float(self.cfg().get("quote_max_age_sec", DEFAULT_QUOTE_MAX_AGE))

    def _merge_book(self, code: str, q: dict) -> None:
        """Merge one side at a time. A side whose source timestamp is missing / zero replaces the
        stored side with ts=None (unknown freshness); an OLDER source timestamp is ignored."""
        b = self.books.setdefault(code, {})
        for side in ("bid", "ask"):
            if side not in q:
                continue
            ts = q.get(f"{side}_ts")
            old = b.get(f"{side}_ts")
            if ts is not None and old is not None and ts < old:
                continue
            b[side], b[f"{side}_ts"] = q.get(side), ts
            if f"{side}_vol" in q:
                b[f"{side}_vol"] = q.get(f"{side}_vol")

    def on_book(self, code: str, book: dict | None = None) -> None:
        if book and code:
            bids, asks = book.get("bids") or [], book.get("asks") or []
            self._merge_book(code, {
                "bid": _f(bids[0][0]) if bids else None, "bid_vol": _f(bids[0][1]) if bids else None,
                "bid_ts": src_ts(book.get("svr_recv_time_bid")),
                "ask": _f(asks[0][0]) if asks else None, "ask_vol": _f(asks[0][1]) if asks else None,
                "ask_ts": src_ts(book.get("svr_recv_time_ask"))})
        t = self.trade
        if t and t["status"] == "open" and t["code"] == code and not self._busy:
            reason = self._exit_reason(t)
            if reason:
                asyncio.create_task(self._exit(reason))

    def on_order_push(self, recs: list[dict]) -> None:
        for r in recs or []:
            self.official.ingest(r)

    # ------------------------------------------------------------ bar closes
    def _provisional(self) -> dict | None:
        """EMA / VWAP including the forming bar (display only, never used for signals)."""
        f = self.forming
        if not f or not self.rows or not f.get("time_key") or f["time_key"] <= self.last_closed_key:
            return None
        if not self._keep(f):
            return None
        last = self.rows[-1]
        c = float(f["close"])
        ema = None if last["ema"] is None else (2 / 10) * c + (1 - 2 / 10) * last["ema"]
        day = ind.session_of(f["time_key"])
        today = [b for b in self.bars if ind.session_of(b["time_key"]) == day]
        pv = sum(ind.ohlc4(b) * b["volume"] for b in today) + ind.ohlc4(f) * float(f.get("volume") or 0)
        v = sum(b["volume"] for b in today) + float(f.get("volume") or 0)
        return {"ema": ema, "vwap": pv / v if v else None}

    async def _maybe_finalize_bar(self) -> None:
        if not self.warm:
            return
        key = _grid_key(time.time() - FINALIZE_DELAY)
        if key <= self.last_closed_key:
            return
        if not self.anytime and not ind.is_rth_bar(key, self._close_et(key[:10])):
            self.last_closed_key = key
            return
        try:
            cur = await self.app.client.cur_kline(self.code, 6, "K_3M", Priority.ORDER)
        except OpenDError as e:
            log.debug("cur_kline failed: %s", e)
            return
        got = [b for b in ind.merge_bars([], cur) if self.last_closed_key < b["time_key"] <= key and self._keep(b)]
        if not any(b["time_key"] == key for b in got):
            first = self._finalize_since.setdefault(key, time.time())
            if time.time() - first < 20:
                return  # OpenD has not delivered the bar yet; retry next tick
            self.event("warn", "bar", f"{key} 的 3 分钟K线 20 秒内未取得，跳过该K线")
        self._finalize_since.pop(key, None)
        self.db.put_bars(self.code, "K_3M", got)
        self.bars = ind.merge_bars(self.bars, got)
        keep_from = (now_et() - dt.timedelta(days=30)).strftime("%Y-%m-%d")
        self.bars = [b for b in self.bars if b["time_key"] >= keep_from]
        self.rows = ind.compute(self.bars)
        self.last_closed_key = key
        self.app.hub.publish("paper_bar", self._bar_view(closed=True))
        if got and self.rows and self.rows[-1]["time_key"] == got[-1]["time_key"]:
            await self._on_closed_bar(len(self.rows) - 1)

    async def _on_closed_bar(self, i: int) -> None:
        r = self.rows[i]
        side = ind.cross_at(self.rows, i)
        t = self.trade
        if t and t["status"] == "open" and self.cfg().get("ema_exit") and side and side != t["side"]:
            await self._exit("EMA9 反向穿越 VWAP")
        if not side or self.db.signal_seen(r["time_key"]):
            return
        p = self.rows[i - 1]
        sig = {"time_key": r["time_key"], "side": side, "close": r["close"], "ema_prev": p["ema"],
               "vwap_prev": p["vwap"], "ema": r["ema"], "vwap": r["vwap"]}
        why = self._entry_block(r)
        if why:
            sig.update(action="skip", reason=why)
            self.db.save_signal(sig)
            self.event("info", "signal", f"{et_key_to_ct(r['time_key']):%H:%M} CT 收盘确认 BUY {side} 信号，未开仓：{why}",
                       sig)
            return
        sig.update(action="enter", reason="")
        self.db.save_signal(sig)   # recorded before ordering: a crossover can never trade twice
        self.event("info", "signal", f"{et_key_to_ct(r['time_key']):%H:%M} CT 收盘确认 BUY {side} 信号"
                                     f"（EMA9 {r['ema']:.3f} / VWAP {r['vwap']:.3f}），开始选合约", sig)
        asyncio.create_task(self._enter(sig))

    def _realtime_problem(self) -> str | None:
        rights = self.app.status.rights or {}
        for k, name in (("us_qot_right", "美股"), ("us_option_qot_right", "美股期权")):
            if RIGHT_RANK.get(rights.get(k), 0) < RIGHT_RANK["LV1"]:
                return f"{name}行情权限为 {rights.get(k) or '未知'}（非实时），禁止自动开仓"
        if self.app.status.right_lost:
            return "最高行情权限被其他终端占用，行情可能非实时"
        if time.time() - self.last_push > 60:
            return "SPY 3 分钟K线超过 60 秒没有推送，行情可能延迟"
        return None

    def _entry_block(self, r: dict) -> str | None:
        s = self.session
        if self.state != "RUNNING":
            return "自动开仓未启动（Paused）" if self.state == "PAUSED" else "已紧急停止"
        if not s or not s.trading:
            return "今日休市"
        if s.date != r["session"] and not self.anytime:
            return "不是今日K线"
        ph = s.phase()
        if ph != "monitor":
            return PHASE_ZH.get(ph, ph)
        if self.trade:
            return f"已有持仓/挂单（{self.trade['code']}），持仓期间禁止重复开仓"
        rt = self._realtime_problem()
        if rt:
            return rt
        b = self.broker.ready()
        if b:
            return f"{self.broker.label}不可用：{b}"
        return None

    # ----------------------------------------------------------------- chain
    async def _ensure_chain(self) -> list[dict]:
        day = now_ct().date().isoformat()
        if self.chain_day == day and self.chain:
            return self.chain
        rows = await self.app.client.option_chain(self.underlying, day, day)
        self.chain = sorted([r for r in rows if r.get("strike_time") == day], key=lambda r: r.get("strike_price") or 0)
        self.chain_day = day
        if not self.chain:
            self.event("warn", "chain", f"{self.underlying} 今日（{day}）没有 0DTE 到期合约")
        return self.chain

    def _guess_level(self) -> float | None:
        if self.xsp and time.time() - self.xsp_ts < 90:
            return self.xsp
        spy = self._spy_price()
        return spy * self.ratio if spy else None

    def _spy_price(self) -> float | None:
        if self.forming and self.forming.get("close") is not None:
            return float(self.forming["close"])
        return self.rows[-1]["close"] if self.rows else None

    def _near_codes(self, level: float, n: int) -> list[str]:
        ks = sorted({float(r["strike_price"]) for r in self.chain})
        if not ks:
            return []
        i = min(range(len(ks)), key=lambda j: abs(ks[j] - level))
        keep = set(ks[max(0, i - n): i + n + 1])
        return [r["code"] for r in self.chain if float(r["strike_price"]) in keep]

    async def _snapshot_near(self, priority: int) -> list[dict]:
        await self._ensure_chain()
        guess = self._guess_level()
        if not self.chain or not guess:
            return []
        n = int((self.cfg().get("record_quotes") or {}).get("strikes_each_side", 8))
        recs = await self.app.client.snapshot(self._near_codes(guess, n), priority)
        qs = [quote_of(r) for r in recs]
        level = parity_level(qs, guess)
        if level:
            self.xsp, self.xsp_ts = level, time.time()
            spy = self._spy_price()
            if spy:
                self.ratio = level / spy
        self.quotes = {q["code"]: q for q in qs}
        for q in qs:
            if q.get("code"):
                self._merge_book(q["code"], q)
        return qs

    async def _maybe_record(self) -> None:
        s = self.session
        rc = self.cfg().get("record_quotes") or {}
        if not s or not s.trading or not rc.get("enabled", True):
            return
        ph = s.phase()
        if ph in ("pre", "after", "closed") and not self.anytime:
            return
        if time.monotonic() - self._t_rec < max(3, float(rc.get("interval_sec", 10))):
            return
        self._t_rec = time.monotonic()
        try:
            qs = await self._snapshot_near(Priority.POLL)
        except OpenDError as e:
            log.debug("paper recorder snapshot failed: %s", e)
            return
        if qs:
            self.db.put_quotes(ct_str(), s.date, qs, self.xsp, self._spy_price())

    # ----------------------------------------------------------------- entry
    async def _enter(self, sig: dict) -> None:
        async with self._lock:
            if self.trade:
                return
            c = self.cfg()
            try:
                qs = await self._snapshot_near(Priority.ORDER)
            except OpenDError as e:
                self._skip(sig, f"获取期权报价失败：{e.msg}")
                return
            if not qs or not self.xsp:
                self._skip(sig, "无法取得 XSP 0DTE 报价或推算 XSP 点位")
                return
            q, note = pick(qs, sig["side"], self.xsp, c.get("select_mode", "ATM"), float(c.get("target_delta", 0.5)),
                           float(c.get("target_premium", 1.0)))
            if q is None:
                self._skip(sig, note)
                return
            bad = check_tradable(q, float(c.get("max_spread_pct", 10)), 1)
            if bad:
                self._skip(sig, f"{q['code']} {bad}")
                return
            stale = stale_problem(q, ("bid", "ask"), time.time(), self._max_age())
            if stale:   # entries need a fresh two-sided book (per-side OpenD source timestamps)
                self._skip(sig, f"{q['code']} {stale}")
                return
            late = self._entry_block({"session": self.session.date if self.session else ""})
            if late:   # state may have changed while quotes were fetched (pause, emergency stop, cutoff)
                self._skip(sig, late)
                return
            broker = self.broker
            tid = uuid.uuid4().hex[:12]
            t = {"id": tid, "mode": broker.name, "side": sig["side"], "code": q["code"], "strike": q["strike"],
                 "expiry": self.chain_day, "qty": 1, "status": "entry_pending", "select_mode": c.get("select_mode"),
                 "select_note": note, "signal_time": sig["time_key"], "signal_ema": sig["ema"],
                 "signal_vwap": sig["vwap"], "spy_entry": sig["close"], "xsp_entry": round(self.xsp, 2),
                 "entry_submit_ct": ct_str(), "entry_limit": q["ask"], "entry_bid": q["bid"], "entry_ask": q["ask"],
                 "entry_order_id": None, "entry_fees": None, "exit_fees": None, "fees_status": broker.fees_status,
                 "created_ts": time.time(), "note": ""}
            # write-ahead: the trade exists BEFORE the order is sent, so a crash or a lost acknowledgement
            # can never lead to a second entry - the order is found again by its remark
            self.trade = t
            self.db.save_trade(t)
            self.db.save_signal({**sig, "action": "enter", "reason": "", "trade_id": tid})
            t["_inflight"] = True
            try:
                r = await broker.submit(q["code"], "BUY", 1, q["ask"], remark_for(tid, "E"))
            except BrokerError as e:
                t["_inflight"] = False
                if not e.sent:
                    t.update(status="cancelled", note=f"下单被拒绝（未发送）：{e}")
                    self._finish(t)
                    self._skip(sig, f"下单失败：{e}")
                    return
                t.update(note=f"下单结果未确认（{e}），按订单备注核对中；核对完成前不会再次开仓")
                t["_rc_empty"], t["_rc_ts"] = 0, 0.0
                self.db.save_trade(t)
                self.event("error", "order", f"BUY {q['code']} 下单结果未确认：{e}；按备注核对，期间禁止新开仓",
                           toast=True)
                await self._subscribe(q["code"], ["QUOTE", "ORDER_BOOK"], True)
                return
            t["entry_order_id"], t["_inflight"] = r["order_id"], False
            self.db.save_trade(t)
            self.event("info", "order", f"BUY {sig['side']} 1 张 {q['code']} 限价 {q['ask']:.2f}（{broker.label}；{note}；"
                                        f"买 {q['bid']:.2f} / 卖 {q['ask']:.2f}）", {"order": r}, toast=True)
            await self._subscribe(q["code"], ["QUOTE", "ORDER_BOOK"], True)

    def _skip(self, sig: dict, why: str) -> None:
        self.db.save_signal({**sig, "action": "skip", "reason": why})
        self.event("warn", "skip", f"BUY {sig['side']} 信号跳过：{why}")

    # -------------------------------------------------------------- managing
    def _quote(self, code: str) -> dict:
        d = self.app.store.get(code) or {}
        snap = self.quotes.get(code) or {}
        out = {k: d.get(k) if d.get(k) is not None else snap.get(k)
               for k in ("delta", "gamma", "theta", "vega", "iv")}
        b = self.books.get(code) or {}
        for k in ("bid", "ask", "bid_ts", "ask_ts", "bid_vol", "ask_vol"):
            out[k] = b.get(k)
        out["book_time"] = d.get("book_time")
        return out

    def _fresh_bid(self, t: dict) -> tuple[float | None, str | None]:
        """(bid, None) if the held contract has a positive bid with a fresh source timestamp, else (None, why)."""
        q = self._quote(t["code"])
        bad = side_problem(q, "bid", time.time(), self._max_age())
        return (None, bad) if bad else (float(q["bid"]), None)

    def _levels(self, t: dict) -> tuple[Decimal | None, Decimal | None]:
        """Take-profit (ceil to the penny) and stop-loss (floor to the penny) trigger prices."""
        c = self.cfg()
        e = t.get("entry_price")
        return tp_price(e, c.get("take_profit_pct", 20)), sl_price(e, c.get("stop_loss_pct", 20))

    def _pct(self, t: dict) -> float | None:
        bid = self._quote(t["code"]).get("bid")   # display only; exits use _fresh_bid
        if bid is None or not t.get("entry_price"):
            return None
        return (bid - t["entry_price"]) / t["entry_price"] * 100

    def _exit_reason(self, t: dict) -> str | None:
        c = self.cfg()
        bid, _ = self._fresh_bid(t)          # a stale / zero-timestamp bid never triggers TP / SL
        e = t.get("entry_price")
        if bid is not None and e:
            pct = (bid - e) / e * 100
            t["max_pct"] = pct if t.get("max_pct") is None else max(t["max_pct"], pct)
            t["min_pct"] = pct if t.get("min_pct") is None else min(t["min_pct"], pct)
            tp, sl = self._levels(t)
            b = dec(bid).quantize(PENNY)
            if tp is not None and b >= tp:
                return f"止盈（买价 {b} ≥ 止盈价 {tp}，{pct:+.1f}%）"
            if sl is not None and b <= sl:
                return f"止损（买价 {b} ≤ 止损价 {sl}，{pct:+.1f}%）"
            ts = c.get("trailing_stop") or {}
            if ts.get("enabled") and t["max_pct"] >= float(ts.get("activate_pct", 10)) \
                    and pct <= t["max_pct"] - float(ts.get("trail_pct", 5)):
                return f"移动止损（最高 {t['max_pct']:+.1f}%，回落至 {pct:+.1f}%）"
        s = self.session
        if s and s.trading and now_ct() >= s.force_ct:
            return f"收盘强制平仓（{s.force_ct:%H:%M} CT）"
        return None

    async def _manage(self) -> None:
        t = self.trade
        if not t:
            return
        if self.recovered:
            await self._recover(t)
            return
        if t["status"] == "unresolved":
            return   # needs a manual check in the moomoo paper account; never trades automatically
        broker = self.local if t["mode"] == "local" else self.official
        if t["status"] == "entry_pending":
            if not t.get("entry_order_id"):
                await self._reconcile(t, "E")
                return
            st = await broker.status(t["entry_order_id"])
            got = float(st.get("qty") or 0)
            if st["state"] in ("filled", "dead") and got > 0 and float(st.get("price") or 0) <= 0:
                return   # fill reported without a price: wait for the real one, never invent it
            if st["state"] == "filled" and got <= 0:
                return
            if st["state"] == "filled" or (st["state"] == "dead" and got > 0):
                qty = int(got) if st["state"] == "dead" else int(t["qty"])
                t.update(status="open", qty=qty, entry_price=round(st["price"], 4), entry_time=ct_str(),
                         entry_fees=st.get("fees"), max_pct=0.0, min_pct=0.0)
                self.db.save_trade(t)
                self.event("info", "fill", f"入场成交 {t['code']} {qty} 张 @ {st['price']:.2f}（实际成交价）", toast=True)
            elif st["state"] == "dead":
                t.update(status="cancelled", note=f"入场单未成交（{st.get('status')} {st.get('msg') or ''}）".strip())
                self._finish(t)
                self.event("warn", "cancel", f"入场单未成交，已取消：{t['note']}", toast=True)
            elif time.time() - t["created_ts"] > float(self.cfg().get("entry_timeout_sec", 15)) and not t.get("_cxl"):
                t["_cxl"] = True
                err = await broker.cancel(t["entry_order_id"], t["code"])
                self.event("warn", "cancel", f"入场单 {self.cfg().get('entry_timeout_sec', 15)} 秒未成交，撤单"
                                             + (f"（撤单失败：{err}）" if err else ""))
            return
        if t["status"] == "open":
            if self._after_close():
                self._mark_unresolved(t, f"收盘后仍持有 {t['code']}（{t.get('_exit_blocked') or '未能平仓'}）；"
                                         "收盘后不再提交平仓单，也不虚构成交，请在 moomoo 模拟账户中核对")
                return
            await self._fallback_quote(t)
            reason = self._exit_reason(t)
            if reason:
                await self._exit(reason)
            return
        if t["status"] == "exit_pending":
            if not t.get("exit_order_id"):
                await self._reconcile(t, f"X{int(t.get('exit_seq') or 0)}")
                return
            st = await broker.status(t["exit_order_id"])
            got = float(st.get("qty") or 0)
            if st["state"] == "filled" and (got <= 0 or float(st.get("price") or 0) <= 0):
                return   # FILLED without dealt qty / price yet: wait for the broker, never invent a fill
            if st["state"] == "dead" and got > 0 and float(st.get("price") or 0) <= 0:
                return
            if st["state"] in ("filled", "dead") and got > 0:
                self._add_exit_fill(t, st)
            sold = float(t.get("exit_filled_qty") or 0)
            if st["state"] in ("filled", "dead") and sold >= float(t["qty"]):
                self._close(t)
            elif st["state"] in ("filled", "dead"):
                left = int(round(float(t["qty"]) - sold))
                t.update(status="open", exit_order_id=None, _cxl=False)
                self.db.save_trade(t)
                if self._after_close():
                    self._mark_unresolved(t, f"平仓单未成交（{st.get('status')}），已收盘，剩余 {left} 张不再提交平仓单，"
                                             "请在 moomoo 模拟账户中核对")
                    return
                self.event("warn", "exit", f"平仓单未成交（{st.get('status')}，已成交 {sold:g} 张），"
                                           f"剩余 {left} 张按最新买价重新报价")
                await self._exit(t.get("exit_reason") or "重新报价", resubmit=True)
            elif time.time() - (t.get("_exit_ts") or time.time()) > float(self.cfg().get("exit_reprice_sec", 3)) \
                    and not t.get("_cxl") and st["state"] == "pending":
                t["_cxl"] = True
                err = await broker.cancel(t["exit_order_id"], t["code"])
                if err:
                    self.event("warn", "exit", f"平仓单撤单（重新报价）失败：{err}；继续等待原订单")

    def _after_close(self) -> bool:
        s = self.session
        return bool(s and s.trading and now_ct() >= s.close_ct)

    def _mark_unresolved(self, t: dict, note: str) -> None:
        t.update(status="unresolved", note=note)
        self.db.save_trade(t)
        self.event("error", "unresolved", f"{t['code']}：{note}", toast=True)

    def _add_exit_fill(self, t: dict, st: dict) -> None:
        """Accumulate the fills of one finished exit order (partial fills over several orders)."""
        q, px = float(st.get("qty") or 0), float(st.get("price") or 0)
        prev_q = float(t.get("exit_filled_qty") or 0)
        prev_px = float(t.get("exit_price") or 0)
        new_q = prev_q + q
        t["exit_price"] = round((prev_px * prev_q + px * q) / new_q, 4) if new_q else None
        t["exit_filled_qty"] = new_q
        fee = st.get("fees")
        if fee is None or (prev_q > 0 and t.get("exit_fees") is None):
            t["exit_fees"] = None              # unknown stays unknown, never 0
        else:
            t["exit_fees"] = round(float(t.get("exit_fees") or 0) + float(fee), 2)

    def _close(self, t: dict) -> None:
        qty = int(t["qty"])
        px, e = float(t["exit_price"]), float(t["entry_price"])
        gross = round((px - e) * 100 * qty, 2)
        local_fees = t["mode"] == "local" and t.get("entry_fees") is not None and t.get("exit_fees") is not None
        net = round(gross - float(t["entry_fees"]) - float(t["exit_fees"]), 2) if local_fees else None
        t.update(status="closed", exit_time=ct_str(), spy_exit=self._spy_price(), pnl_gross=gross, pnl_net=net,
                 pnl=net, fees_status="local_estimate" if local_fees else "unknown",
                 pnl_pct=round((px - e) / e * 100, 2))
        self._finish(t)
        tail = f"净 {net:+.2f} 美元（本地估算费用）" if net is not None else "官方费用未知，未计算净盈亏"
        self.event("info", "close", f"平仓成交 {t['code']} @ {px:.2f}（{t['exit_reason']}）：毛盈亏 {gross:+.2f} 美元，"
                                    f"{tail}，{t['pnl_pct']:+.1f}%", toast=True)

    async def _reconcile(self, t: dict, leg: str) -> None:
        """Find an order whose acknowledgement was lost (crash / timeout) by its remark. Fail closed."""
        if t.get("_inflight") or time.time() - float(t.get("_rc_ts") or 0) < 3.5:
            return
        t["_rc_ts"] = time.time()
        broker = self.local if t["mode"] == "local" else self.official
        remark = remark_for(t["id"], leg)
        try:
            found = await broker.find_by_remark(remark)
        except BrokerError as e:
            if not t.get("_rc_err"):
                t["_rc_err"] = True
                self.event("warn", "reconcile", f"核对订单 {remark} 失败：{e}；保持锁定，稍后重试")
            return
        t["_rc_err"] = False
        key = "entry_order_id" if leg == "E" else "exit_order_id"
        if len(found) == 1 and found[0].get("order_id") and found[0].get("code") in (None, "", t["code"]):
            t[key] = str(found[0]["order_id"])
            t["note"] = f"已按备注找回订单 {t[key]}"
            self.db.save_trade(t)
            self.event("info", "reconcile", f"已按备注 {remark} 找回订单 {t[key]}，继续跟踪")
            return
        if found:
            self._mark_unresolved(t, f"备注 {remark} 对应 {len(found)} 笔订单（或合约不符），无法确定，"
                                     "需在 moomoo 模拟账户中人工核对；期间不会自动开仓或平仓")
            return
        t["_rc_empty"] = int(t.get("_rc_empty") or 0) + 1
        need = max(1, int(self.cfg().get("reconcile_empty_checks", 3)))
        if t["_rc_empty"] < need:
            return
        if leg == "E":
            t.update(status="cancelled", note=f"券商未接受入场单：连续 {need} 次核对均未找到备注 {remark}")
            self._finish(t)
            self.event("warn", "reconcile", f"{t['code']} 入场单未被券商接受（{need} 次核对无此订单），已取消")
        else:
            t.update(status="open", exit_order_id=None)
            self.db.save_trade(t)
            self.event("warn", "reconcile", f"{t['code']} 平仓单未被券商接受（{need} 次核对无此订单），将重新报价")

    async def _refresh_book(self, code: str) -> bool:
        try:
            recs = await self.app.client.snapshot([code], Priority.ORDER)
        except OpenDError:
            return False
        for r in recs:
            self.app.store.update(r["code"], from_snapshot(r))
            self._merge_book(r["code"], quote_of(r))
        return bool(recs)

    async def _fallback_quote(self, t: dict) -> None:
        """No fresh order-book push (e.g. option quota full or old source timestamps): poll a snapshot."""
        stale = side_problem(self._quote(t["code"]), "bid", time.time(), self._max_age()) is not None \
            or t["code"] not in self._subscribed
        interval = 10 if t.get("_exit_blocked") else 2
        if not stale or time.monotonic() - self._t_poll_q < interval:
            return
        self._t_poll_q = time.monotonic()
        await self._refresh_book(t["code"])

    async def _exit(self, reason: str, resubmit: bool = False) -> None:
        if self._busy:
            return
        self._busy = True
        try:
            t = self.trade
            if not t or t["status"] != "open":
                return
            if self._after_close():
                self._mark_unresolved(t, f"已收盘，不再提交平仓单（{reason}），请在 moomoo 模拟账户中核对")
                return
            broker = self.local if t["mode"] == "local" else self.official
            bid, bad = self._fresh_bid(t)
            if bid is None:
                # bounded refresh: at most exit_refresh_max snapshots for this exit, >= 1 s apart
                cap = max(1, int(self.cfg().get("exit_refresh_max", 5)))
                n = int(t.get("_refresh_n") or 0)
                if n < cap and time.monotonic() - float(t.get("_refresh_t") or 0) >= 1.0:
                    t["_refresh_n"], t["_refresh_t"] = n + 1, time.monotonic()
                    await self._refresh_book(t["code"])
                    bid, bad = self._fresh_bid(t)
                if bid is None:
                    if not t.get("_nobid"):
                        t["_nobid"] = True
                        self.event("warn", "exit", f"{t['code']} 没有可成交的新鲜买价（{bad}），暂不提交卖出单"
                                                   f"（{reason}），继续刷新")
                    if int(t.get("_refresh_n") or 0) >= cap and not t.get("_exit_blocked"):
                        t["_exit_blocked"] = f"{reason}：{bad}"
                        self.event("error", "exit", f"{t['code']} 连续 {cap} 次刷新仍无有效买价，持仓保留未平"
                                                    f"（不虚构成交）；收到新鲜买价后立即卖出", toast=True)
                    return
            t.update(_refresh_n=0, _nobid=False, _exit_blocked=None)
            left = int(round(float(t["qty"]) - float(t.get("exit_filled_qty") or 0)))
            if left <= 0:
                return
            q = self._quote(t["code"])
            limit = float(dec(bid).quantize(PENNY))
            n = int(t.get("exit_seq") or 0) + 1
            # write-ahead (status first, order second) so a lost acknowledgement can never cause a second SELL
            t.update(status="exit_pending", exit_order_id=None, exit_seq=n, exit_reason=reason,
                     exit_submit_ct=ct_str(), exit_limit=limit, exit_bid=q.get("bid"), exit_ask=q.get("ask"),
                     _exit_ts=time.time(), _cxl=False, _rc_empty=0, _rc_ts=0.0)
            self.db.save_trade(t)
            t["_inflight"] = True
            try:
                r = await broker.submit(t["code"], "SELL", left, limit, remark_for(t["id"], f"X{n}"))
            except BrokerError as e:
                t["_inflight"] = False
                if not e.sent:
                    t.update(status="open", exit_order_id=None)
                    self.db.save_trade(t)
                    t["exit_failures"] = int(t.get("exit_failures") or 0) + 1
                    self.event("error", "exit", f"平仓下单失败（{reason}）：{e}", toast=t["exit_failures"] == 1)
                    return
                t["note"] = f"平仓单结果未确认（{e}），按备注核对中"
                self.db.save_trade(t)
                self.event("error", "exit", f"SELL {t['code']} 结果未确认：{e}；按备注核对，核对完成前不会重复卖出",
                           toast=True)
                return
            t["exit_order_id"], t["_inflight"] = r["order_id"], False
            self.db.save_trade(t)
            self.event("info", "order", f"SELL {left} 张 {t['code']} 限价 {limit:.2f}（{reason}{'，重新报价' if resubmit else ''}）")
        finally:
            self._busy = False

    def _finish(self, t: dict) -> None:
        self.db.save_trade(t)
        self.trade = None
        asyncio.create_task(self._unsubscribe(t["code"], ["QUOTE", "ORDER_BOOK"]))

    async def _recover(self, t: dict) -> None:
        """First management pass after a restart."""
        if t["mode"] == "official" and self.official.acc_id is None:
            return  # wait until the paper account is known
        today = now_ct().date().isoformat()
        if t.get("expiry") and t["expiry"] < today:
            self.recovered = False
            t.update(status="expired", note="程序未运行期间合约已到期，结果请在 moomoo 模拟账户中核对")
            self.db.save_trade(t)
            self.trade = None
            self.event("warn", "recover", f"{t['code']} 已过期，标记为“到期（未托管）”", toast=True)
            return
        k = {"entry_pending": "entry_order_id", "exit_pending": "exit_order_id"}.get(t["status"])
        if t["mode"] == "official" and k and t.get(k):
            # the live order must be in the paper account's list with our remark and contract
            if time.time() - float(t.get("_rc_ts") or 0) < 3.5:
                return
            t["_rc_ts"] = time.time()
            try:
                ok = await self.official.adopt(t[k], t["code"])
            except BrokerError as e:
                if not t.get("_rc_err"):
                    t["_rc_err"] = True
                    self.event("warn", "recover", f"重启后核对订单 {t[k]} 失败：{e}；保持锁定，稍后重试")
                return
            if not ok:
                self.recovered = False
                self._mark_unresolved(t, f"重启后在模拟账户中找不到订单 {t[k]}，或它不属于本策略；需人工核对")
                return
        self.recovered = False
        t["_rc_ts"], t["_rc_err"] = 0.0, False
        await self._subscribe(t["code"], ["QUOTE", "ORDER_BOOK"], True)
        self.event("info", "recover", f"已恢复管理 {t['code']}（{t['status']}）")

    # ------------------------------------------------------------- account
    async def _maybe_account(self) -> None:
        now = time.monotonic()
        if now - self._t_acc >= 30:
            self._t_acc = now
            try:
                self.account = await self.broker.account() if self.broker.ready() is None else {}
            except OpenDError as e:
                self.account = {"error": e.msg}
        if now - self._t_pos >= 60 and self.official.acc_id is not None:
            self._t_pos = now
            try:
                pos = await self.official.positions()
            except OpenDError:
                return
            mine = self.trade["code"] if self.trade and self.trade["mode"] == "official" else None
            self.unmanaged = [{"code": p.get("code"), "qty": p.get("qty"), "cost": p.get("cost_price")}
                              for p in pos if str(p.get("code", "")).startswith("US.XSP") and _f(p.get("qty"))
                              and p.get("code") != mine]

    # --------------------------------------------------------------- actions
    def set_state(self, action: str) -> dict:
        if action == "start":
            if self.state == "RUNNING":
                return self.view()
            self.state = "RUNNING"
            self.event("info", "state", "Start Trading：自动开仓已启动（每次交叉信号最多一笔）", toast=True)
        elif action == "pause":
            self.state = "PAUSED"
            self.event("info", "state", "Pause Trading：停止自动开仓；已有持仓仍按止盈止损管理", toast=True)
        return self.view()

    async def close_position(self, reason: str = "手动平仓") -> dict:
        t = self.trade
        if not t:
            raise UserError("当前没有策略持仓")
        if t["status"] == "entry_pending":
            if not t.get("entry_order_id"):
                self.event("warn", "cancel", f"{reason}：入场单结果仍在核对，暂不能撤单（核对完成后再处理）")
                return self.view()
            broker = self.local if t["mode"] == "local" else self.official
            err = await broker.cancel(t["entry_order_id"], t["code"])
            t["_cxl"] = True
            self.event("warn", "cancel", f"{reason}：撤销入场单" + (f"失败：{err}" if err else ""))
        elif t["status"] == "open":
            await self._exit(reason)
        elif t["status"] == "unresolved":
            self.event("warn", "cancel", f"{reason}：{t['code']} 处于待人工核对状态，引擎不会自动下单")
        return self.view()

    async def emergency_stop(self) -> dict:
        self.state = "STOPPED"
        self.event("error", "state", "Emergency Stop：自动开仓已停止，撤销挂单并平掉策略持仓", toast=True)
        if self.trade:
            if self.trade["status"] == "exit_pending":
                pass  # already exiting
            else:
                await self.close_position("紧急停止")
        return self.view()

    def update_settings(self, body: dict) -> dict:
        c = self.cfg()
        new = dict(c)
        num = {"target_delta": (0.05, 0.95), "target_premium": (0.05, 50.0), "max_spread_pct": (1.0, 50.0),
               "take_profit_pct": (1.0, 500.0), "stop_loss_pct": (1.0, 100.0), "entry_timeout_sec": (3, 300),
               "exit_reprice_sec": (1, 60)}
        for k, (lo, hi) in num.items():
            if k in body:
                try:
                    v = float(body[k])
                except (TypeError, ValueError):
                    raise UserError(f"{k} 必须是数字") from None
                if not lo <= v <= hi:
                    raise UserError(f"{k} 应在 {lo:g} 到 {hi:g} 之间")
                new[k] = int(v) if k.endswith("_sec") else v
        if "select_mode" in body:
            if body["select_mode"] not in MODES:
                raise UserError("未知的合约选择方式")
            new["select_mode"] = body["select_mode"]
        if "execution" in body:
            if body["execution"] not in ("official", "local"):
                raise UserError("执行方式只能是 official 或 local")
            if body["execution"] != c.get("execution") and self.trade:
                raise UserError("有未完成的策略交易时不能切换执行方式")
            new["execution"] = body["execution"]
        if "ema_exit" in body:
            new["ema_exit"] = bool(body["ema_exit"])
        if "trailing_stop" in body and isinstance(body["trailing_stop"], dict):
            ts = dict(c.get("trailing_stop") or {})
            ts["enabled"] = bool(body["trailing_stop"].get("enabled", ts.get("enabled")))
            for k in ("activate_pct", "trail_pct"):
                if k in body["trailing_stop"]:
                    ts[k] = float(body["trailing_stop"][k])
            new["trailing_stop"] = ts
        if "local_sim" in body and isinstance(body["local_sim"], dict):
            ls = dict(c.get("local_sim") or {})
            for k, (lo, hi) in {"slippage_ticks": (0, 20), "commission_per_contract": (0, 10),
                                "starting_cash": (100, 1e9)}.items():
                if k in body["local_sim"]:
                    v = float(body["local_sim"][k])
                    if not lo <= v <= hi:
                        raise UserError(f"{k} 应在 {lo:g} 到 {hi:g} 之间")
                    ls[k] = int(v) if k == "slippage_ticks" else v
            new["local_sim"] = ls
        if "record_quotes" in body and isinstance(body["record_quotes"], dict):
            rq = dict(c.get("record_quotes") or {})
            if "enabled" in body["record_quotes"]:
                rq["enabled"] = bool(body["record_quotes"]["enabled"])
            new["record_quotes"] = rq
        self.app.cfg.set(("paper_trading",), new)
        changed = {k: new[k] for k in new if new.get(k) != c.get(k)}
        self.event("info", "settings", f"设置已更新：{', '.join(changed) or '无变化'}", changed)
        return self.settings_view()

    # ----------------------------------------------------------------- views
    def settings_view(self) -> dict:
        return {**self.cfg(), "modes": MODES}

    def _bar_view(self, closed: bool = False) -> dict:
        prov = self._provisional()
        last = self.rows[-1] if self.rows else None
        return {"forming": self.forming if self.forming and self._keep(self.forming) else None,
                "forming_ind": prov, "closed": closed,
                "last": {"time_key": last["time_key"], **{k: self.bars[-1][k] for k in
                                                         ("open", "high", "low", "close", "volume")},
                         "ema": last["ema"], "vwap": last["vwap"]} if last and self.bars else None}

    def _position_view(self) -> dict | None:
        t = self.trade
        if not t:
            return None
        q = self._quote(t["code"])
        c = self.cfg()
        e = t.get("entry_price")
        pct = self._pct(t) if t["status"] in ("open", "exit_pending") else None
        held = None
        if t.get("entry_time"):
            held = int((now_ct() - dt.datetime.fromisoformat(t["entry_time"]).replace(tzinfo=CT)).total_seconds())
        tp, sl = self._levels(t)   # the same Decimal penny levels the exit logic uses
        now = time.time()
        return {**{k: v for k, v in t.items() if not k.startswith("_")}, "bid": q.get("bid"), "ask": q.get("ask"),
                "delta": q.get("delta"), "gamma": q.get("gamma"), "theta": q.get("theta"), "vega": q.get("vega"),
                "iv": q.get("iv"), "pct": round(pct, 2) if pct is not None else None,
                "unrealized": round((q["bid"] - e) * 100 * int(t["qty"]), 2) if e and q.get("bid") is not None else None,
                "tp_price": float(tp) if tp is not None else None, "sl_price": float(sl) if sl is not None else None,
                "bid_age": round(now - q["bid_ts"], 1) if q.get("bid_ts") else None,
                "ask_age": round(now - q["ask_ts"], 1) if q.get("ask_ts") else None,
                "bid_problem": side_problem(q, "bid", now, self._max_age()) if t["status"] in ("open", "exit_pending")
                else None, "exit_blocked": t.get("_exit_blocked"),
                "held_sec": held, "tp_pct": c.get("take_profit_pct", 20), "sl_pct": c.get("stop_loss_pct", 20)}

    def _signal_view(self) -> dict:
        last = self.rows[-1] if self.rows else None
        prov = self._provisional()
        nxt = (int(time.time() // BAR_SEC) + 1) * BAR_SEC
        sig = self.db.signals(limit=1)
        rel = None
        if last and last["ema"] is not None and last["vwap"] is not None:
            rel = "above" if last["ema"] > last["vwap"] else "below"
        if rel == "above":
            nxt_txt = "下一根已收盘 3 分钟K线 EMA9 < VWAP → BUY PUT"
        elif rel == "below":
            nxt_txt = "下一根已收盘 3 分钟K线 EMA9 > VWAP → BUY CALL"
        else:
            nxt_txt = "等待指标就绪"
        if last and self.rows and len(self.rows) > 1 and self.rows[-2]["session"] != last["session"]:
            nxt_txt += "（今日第一根K线不判断交叉）"
        block = None
        if self.trade:
            block = "持仓中：只管理止盈止损，不开新仓"
        elif self.state != "RUNNING":
            block = "自动开仓未启动：信号只记录不下单"
        return {"spy": self._spy_price(), "xsp": round(self.xsp, 2) if self.xsp else None,
                "xsp_age": round(time.time() - self.xsp_ts) if self.xsp_ts else None,
                "ema": last["ema"] if last else None, "vwap": last["vwap"] if last else None,
                "diff": (last["ema"] - last["vwap"]) if last and last["ema"] is not None and last["vwap"] is not None else None,
                "bar_time": last["time_key"] if last else None, "relation": rel,
                "forming_ema": prov and prov["ema"], "forming_vwap": prov and prov["vwap"],
                "next_close_ts": nxt, "last_signal": sig[0] if sig else None, "next": nxt_txt, "block": block,
                "push_age": round(time.time() - self.last_push) if self.last_push else None}

    def _closed(self, mode: str | None = None) -> list[dict]:
        return [with_pnl_basis(t) for t in self.db.trades(5000, ("closed",)) if mode is None or t["mode"] == mode]

    def _perf(self, mode: str | None = None, value: str = "pnl_gross") -> dict:
        trades = self._closed(mode)
        out = stats(trades, value=value)
        out["basis"] = value
        out["net_unknown"] = sum(1 for t in trades if t.get("pnl_net") is None)
        return out

    def overview(self) -> dict:
        c = self.cfg()
        mode = self.broker.name
        closed = self._closed(mode)
        today = now_ct().date().isoformat()
        is_today = [t for t in closed if str(t.get("exit_time") or "").startswith(today)]
        realized_today = sum(t["pnl_gross"] or 0 for t in is_today)
        pos = self._position_view()
        unreal = (pos or {}).get("unrealized") or 0.0
        cum = sum(t["pnl_gross"] or 0 for t in closed)
        net_unknown = sum(1 for t in closed if t.get("pnl_net") is None)
        cum_net = round(sum(t["pnl_net"] for t in closed), 2) if net_unknown == 0 else None
        wins = sum(1 for t in closed if (t["pnl_gross"] or 0) > 0)
        bal = dict(self.account)
        if mode == "local":
            start = float((c.get("local_sim") or {}).get("starting_cash", 100000))
            realized = cum_net if cum_net is not None else cum
            bal.update(total_assets=round(start + realized + unreal, 2), cash=round(start + realized, 2),
                       starting_cash=start)
        basis = ("毛盈亏 = (卖出成交价 − 买入成交价) × 100 × 张数，不含费用；"
                 + ("净盈亏扣除本地估算佣金" if mode == "local" else
                    "官方模拟账户费用未查询（未知，不按 0 计）；券商口径请以 moomoo 模拟账户资产为准"))
        return {"mode": mode, "mode_label": self.broker.label, "account_id": self.official.acc_info.get("acc_id")
                if mode == "official" else None, "acc_info": self.official.acc_info if mode == "official" else None,
                "acc_error": self.official.acc_error if mode == "official" else None,
                "balance": bal, "today_pnl": round(realized_today + unreal, 2), "today_realized": round(realized_today, 2),
                "cum_pnl": round(cum, 2), "cum_pnl_gross": round(cum, 2), "cum_pnl_net": cum_net,
                "net_unknown": net_unknown, "pnl_basis": basis,
                "win_rate": round(wins / len(closed) * 100, 1) if closed else None,
                "trades": len(closed), "trades_today": len(is_today)}

    def view(self) -> dict:
        s = self.session
        rt = self._realtime_problem() if self.warm else None
        return {
            "state": self.state, "state_label": STATE_ZH[self.state], "session": s.view() if s else None,
            "phase_label": PHASE_ZH.get(s.phase(), "") if s else "等待连接", "now_ct": ct_str(),
            "connection": self.app.gw.connection_state(), "warm": self.warm, "warm_error": self.warm_error,
            "realtime": rt is None, "realtime_problem": rt, "broker_ready": self.broker.ready(),
            "overview": self.overview(), "signal": self._signal_view(), "position": self._position_view(),
            "unmanaged": self.unmanaged, "anytime": self.anytime, "recording": self._recording(),
            "backtest_status": {k: self.backtest.get(k) for k in ("status", "progress", "finished", "error")},
        }

    def _recording(self) -> dict:
        if time.monotonic() - self._t_rec_stats > 30:
            self._t_rec_stats = time.monotonic()
            self._rec_stats = {**self.db.quote_stats(),
                               "enabled": bool((self.cfg().get("record_quotes") or {}).get("enabled", True))}
        return self._rec_stats

    def _publish(self) -> None:
        if time.monotonic() - self._t_pub < 1.0:
            return
        self._t_pub = time.monotonic()
        self.app.hub.publish("paper", self.view())

    def chart(self, days: int = 5) -> dict:
        days = max(1, min(int(days), 30))
        sess = sorted({ind.session_of(b["time_key"]) for b in self.bars})[-days:]
        if not sess:
            return {"bars": [], "markers": [], "trades": []}
        start = sess[0]
        out = [{"time_key": b["time_key"], "open": b["open"], "high": b["high"], "low": b["low"], "close": b["close"],
                "volume": b["volume"], "ema": r["ema"], "vwap": r["vwap"]}
               for b, r in zip(self.bars, self.rows) if b["time_key"] >= start]
        sigs = self.db.signals(start, 2000)
        trades = [with_pnl_basis(t) for t in self.db.trades(500) if (t.get("signal_time") or "") >= start]
        return {"bars": out, "signals": sigs, "trades": trades, "forming": self._bar_view()}

    def trades_view(self, limit: int = 500) -> dict:
        rows = [with_pnl_basis(t) for t in self.db.trades(limit)]
        # perf / perf_mode: GROSS (fees excluded, every closed trade). *_net: only trades whose net is known
        # (local commission estimate); official fees are unknown and never counted as 0.
        return {"trades": rows, "perf": self._perf(), "perf_mode": {m: self._perf(m) for m in ("official", "local")},
                "perf_net": self._perf(value="pnl_net"),
                "perf_mode_net": {m: self._perf(m, "pnl_net") for m in ("official", "local")}}

    # ---------------------------------------------------------------- export
    EXPORT_COLS = [("id", "编号"), ("mode", "执行方式"), ("side", "方向"), ("code", "合约"), ("strike", "行权价"),
                   ("signal_time", "信号K线（美东结束时间）"), ("entry_time", "入场时间（CT）"),
                   ("entry_price", "入场成交价"), ("exit_time", "出场时间（CT）"), ("exit_price", "出场成交价"),
                   ("qty", "张数"), ("entry_fees", "入场费用（空 = 未知）"), ("exit_fees", "出场费用（空 = 未知）"),
                   ("pnl", "盈亏（原始记录）"), ("pnl_gross", "毛盈亏（美元，不含费用）"),
                   ("pnl_net", "净盈亏（美元，空 = 费用未知）"), ("fees_status", "费用口径"), ("pnl_pct", "收益率 %"), ("hold", "持仓时长（秒）"), ("exit_reason", "平仓原因"), ("status", "状态"),
                   ("spy_entry", "SPY 入场"), ("spy_exit", "SPY 出场"), ("xsp_entry", "XSP 入场"),
                   ("select_note", "选合约说明"), ("note", "备注")]

    def _export_rows(self) -> list[list]:
        out = []
        for t in map(with_pnl_basis, self.db.trades(100000)):
            hold = None
            if t.get("entry_time") and t.get("exit_time"):
                hold = int((dt.datetime.fromisoformat(t["exit_time"]) - dt.datetime.fromisoformat(t["entry_time"])
                            ).total_seconds())
            t = {**t, "hold": hold}
            out.append([t.get(k) for k, _ in self.EXPORT_COLS])
        return out

    def export_csv(self) -> bytes:
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow([h for _, h in self.EXPORT_COLS])
        w.writerows(self._export_rows())
        return ("\ufeff" + buf.getvalue()).encode("utf-8")   # BOM so Excel opens the Chinese headers correctly

    def export_xlsx(self) -> bytes:
        from openpyxl import Workbook
        from openpyxl.styles import Font
        wb = Workbook()
        ws = wb.active
        ws.title = "Trades"
        ws.append([h for _, h in self.EXPORT_COLS])
        for c in ws[1]:
            c.font = Font(bold=True)
        for r in self._export_rows():
            ws.append(r)
        p, pn = self._perf(), self._perf(value="pnl_net")
        ws2 = wb.create_sheet("Performance")
        ws2.append(["metric", "gross (fees excluded)", "net (known fees only)"])
        for k in ("trades", "wins", "losses", "win_rate", "total", "avg_win", "avg_loss", "profit_factor",
                  "expectancy", "max_drawdown", "net_unknown"):
            ws2.append([k, p.get(k), pn.get(k)])
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()

    # -------------------------------------------------------------- backtest
    def start_backtest(self, days: int | None = None) -> dict:
        if self._bt_task and not self._bt_task.done():
            raise UserError("回测正在运行")
        days = int(days or self.cfg().get("backtest_days", 390))
        days = max(5, min(days, 390))
        self.backtest = {"status": "running", "progress": "准备中", "days_req": days}
        self._bt_task = asyncio.create_task(self._run_backtest(days))
        return self.backtest

    def _bt_progress(self, text: str) -> None:
        self.backtest["progress"] = text
        self.app.hub.publish("paper_backtest", {"status": "running", "progress": text})

    async def _run_backtest(self, n_days: int) -> None:
        try:
            today = now_ct().date()
            tdays: list[dict] = []
            d1 = today - dt.timedelta(days=1)
            while len(tdays) < n_days + 15 and d1 > today - dt.timedelta(days=900):
                d0 = d1 - dt.timedelta(days=360)
                chunk = await self.app.client.trading_days(d0.isoformat(), d1.isoformat(), Priority.BACKGROUND)
                tdays = list(chunk) + tdays
                d1 = d0 - dt.timedelta(days=1)
            types = {x["time"]: x.get("trade_date_type") or "WHOLE" for x in tdays}
            self.day_types = {**types, **self.day_types}
            want = sorted(types)[-n_days:]
            have = self.db.bar_days(self.code, "K_3M")
            runs: list[list[str]] = []     # consecutive missing trading days -> one request range each
            for d in want:
                if d in have:
                    continue
                if runs and want.index(runs[-1][1]) == want.index(d) - 1:
                    runs[-1][1] = d
                else:
                    runs.append([d, d])
            for a, b in runs:
                self._bt_progress(f"从 OpenD 下载 SPY 3 分钟历史K线：{a} 至 {b}（每页 1000 根）")
                await self._fetch_history(a, b, lambda p, n, a=a: self._bt_progress(
                    f"下载历史K线 {a} 起：第 {p} 页，累计 {n} 根"))
            bars = [b for b in self.db.bars(self.code, "K_3M", want[0], want[-1] + " 23:59:59") if self._keep(b)]
            got_days = sorted({b["time_key"][:10] for b in bars})
            self._bt_progress(f"计算 SPY 方向信号：{len(got_days)} 个交易日，{len(bars)} 根K线")
            await asyncio.sleep(0)
            spy_trades = spy_direction(bars, self._session_for)
            for t in spy_trades:
                t["pnl"] = t["points"]
            spy_stats = stats(spy_trades, value="points")
            spy_stats_pct = {k: v for k, v in stats(spy_trades, value="pct").items() if k != "curve"}
            # option replay on recorded snapshots
            replay: dict[str, list[dict]] = {"fixed": [], "ema": []}
            # only finished sessions: today's recording is still growing (mock mode replays every day it has)
            qdays = [d for d in self.db.quote_days() if self.anytime or d < today.isoformat()]
            for day in qdays:
                rec = self.db.quotes_of_day(day)
                warm_start = (dt.date.fromisoformat(day) - dt.timedelta(days=20)).isoformat()
                dbars = [b for b in self.db.bars(self.code, "K_3M", warm_start, day + " 23:59:59") if self._keep(b)]
                for rule in ("fixed", "ema"):
                    replay[rule] += replay_day(day, dbars, rec, self._session_for(day), self.cfg(), rule)
            res = {
                "status": "done", "finished": ct_str(), "days_req": n_days, "days": len(got_days),
                "first_day": got_days[0] if got_days else None, "last_day": got_days[-1] if got_days else None,
                "bars": len(bars),
                "spy": {"label": "SPY 方向信号回测（仅 SPY 点位变化，不是期权收益）", "exit": "EMA9 反向穿越 VWAP + 收盘强制平仓",
                        "stats_points": spy_stats, "stats_pct": spy_stats_pct, "trades": spy_trades[-400:]},
                "spy_fixed_note": "固定 ±20% 止盈止损以期权成交价为基准，需要历史期权盘口；OpenD 不提供 XSP 历史期权盘口"
                                  "（期权也不支持 3 分钟历史K线），因此不能用 SPY 数据回测，只能用下方的录制盘口回放。",
                "replay": {"days": qdays, "label": "XSP 0DTE 录制盘口回放（本地录制的 OpenD 快照：买入用卖价、卖出用买价，含滑点与手续费）",
                           "fixed": {"stats": stats(replay["fixed"]), "trades": replay["fixed"][-400:]},
                           "ema": {"stats": stats(replay["ema"]), "trades": replay["ema"][-400:]}},
                "settings": {k: self.cfg().get(k) for k in ("take_profit_pct", "stop_loss_pct", "select_mode",
                                                             "max_spread_pct", "local_sim")},
            }
            if len(got_days) < n_days:
                res["note"] = f"请求 {n_days} 个交易日，OpenD 实际返回 {len(got_days)} 个交易日的 3 分钟K线"
            self.backtest = res
            self.db.set("backtest_last", res)
            self.event("info", "backtest", f"回测完成：SPY {len(got_days)} 个交易日 {len(spy_trades)} 笔信号交易；"
                                           f"录制盘口 {len(qdays)} 天", toast=True)
        except Exception as e:  # noqa: BLE001 - report every failure to the UI
            log.exception("backtest failed")
            msg = getattr(e, "msg", None) or str(e)
            self.backtest = {"status": "error", "error": msg, "finished": ct_str()}
            self.event("error", "backtest", f"回测失败：{msg}", toast=True)
        self.app.hub.publish("paper_backtest", {k: self.backtest.get(k) for k in ("status", "progress", "error")})
