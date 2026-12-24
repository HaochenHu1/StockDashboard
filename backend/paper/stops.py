"""Trend-assisted stop of the Paper Trading tab. Pure rules, shared by the live engine and the replay.

stop_mode "fixed": every fresh bid at or below the stop level sells (the original rule).
stop_mode "trend": the first such bid may open ONE grace window if the latest closed 3-minute bar still has
EMA9 on the held side of VWAP and the data is fresh. The window ends at the first of: 180 seconds after the first
breach, the next confirmed closed bar, a reversal, missing / stale data, the hard stop. It is a fixed deadline: a
recovery neither pauses nor resets it, and there is never a second window. Once it has ended, the plain stop
applies for the rest of the trade.

A closed bar against the position sells only if it ends an OPEN window (the stop had already triggered), then at
any fresh bid, recovered or not. Before a breach and after the window, a reversal alone never sells.

The limits are constants on purpose: no setting can turn the wait into an open-ended one. The hard stop is a
trigger on the bid, not a guaranteed maximum loss.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any

from ..timeutil import ET
from .selector import sl_price

MODES = {"trend": "趋势辅助止损（最多宽限 180 秒，−35% 硬止损）", "fixed": "固定止损（触及即卖出）"}
GRACE_SEC = 180.0
HARD_STOP_PCT = 35
BAR_SEC = 180
BAR_LAG_SEC = 10.0       # a closed bar must be confirmed this soon after its end, else the trend is unknown


def grid_key(epoch: float) -> str:
    """ET time_key of the 3-minute bar that ENDS at or before `epoch`."""
    end = int(epoch // BAR_SEC) * BAR_SEC
    return dt.datetime.fromtimestamp(end, ET).strftime("%Y-%m-%d %H:%M:%S")


def hard_price(entry: Any, stop_loss_pct: Any) -> Decimal | None:
    """Hard stop level (floor to the penny). Never above the normal stop, so a wider setting stays in charge."""
    hard, sl = sl_price(entry, HARD_STOP_PCT), sl_price(entry, stop_loss_pct)
    return None if hard is None or sl is None else min(hard, sl)


def trend_problem(side: str, row: dict | None, now: float) -> tuple[str, str] | None:
    """(kind, why) unless the latest closed bar is current, of this session and on the held side."""
    today = dt.datetime.fromtimestamp(now, ET).strftime("%Y-%m-%d")
    if not row or row.get("ema") is None or row.get("vwap") is None or row.get("session") != today:
        return "stale", "缺少当日已收盘K线指标"
    if row["time_key"] < grid_key(now - BAR_LAG_SEC):
        return "stale", "最新已收盘K线未按时取得"
    if (row["ema"] - row["vwap"]) * (1 if side == "CALL" else -1) <= 0:
        return "reversal", "已收盘K线的 EMA9 / VWAP 方向不再支持持仓"
    return None


def end(t: dict, kind: str, why: str, now: float) -> None:
    t.update(grace_end=f"{kind}:{why}", grace_end_ts=now)


def reversed_in_window(t: dict) -> bool:
    """The closed trend turned against the position while its grace window was open: sell at any fresh bid."""
    return str(t.get("grace_end") or "").startswith("reversal:")


def update(t: dict, breached: bool, row: dict | None, now: float, data_problem: str | None) -> tuple[str, str] | None:
    """Advance the grace window kept in t["grace_*"]. Returns (what, why) when it opened ("start") or ended."""
    if t.get("grace_end") or not (t.get("grace_start") or breached):
        return None
    bad = trend_problem(t["side"], row, now) or (("stale", data_problem) if data_problem else None)
    if not t.get("grace_start"):
        t.update(grace_start=now, grace_deadline=now + GRACE_SEC, grace_bar=(row or {}).get("time_key"))
        if not bad:
            return "start", "已收盘K线趋势仍支持持仓"
        if bad[0] == "reversal":
            bad = "opposite", bad[1]        # no window was ever open: only the plain stop applies
    elif not bad:
        if row["time_key"] > t["grace_bar"]:
            bad = "bar", "下一根K线已收盘确认"
        elif not t["grace_start"] <= now < t["grace_deadline"]:
            bad = "time", f"已满 {GRACE_SEC:g} 秒"
    if bad:
        end(t, *bad, now)
    return bad
