"""Bounded repricing of an unfilled Paper Trading ENTRY order. Pure functions, no I/O.

The limits are constants on purpose: only the on/off switch (paper_trading.entry_chase.enabled) is
configurable, so no setting can turn this into an unbounded chase.

All checks fail closed: missing, repeated or stale data refuses the replacement.
"""
from __future__ import annotations

from decimal import ROUND_FLOOR, Decimal
from typing import Any

from .selector import FUTURE_SKEW, PENNY, check_tradable, dec, sl_price, stale_problem

MAX_LEGS = 3                       # first order + at most 2 replacements
MIN_LEG_SEC = 5.0                  # an order rests at least this long before an early cancel
LEG_TIMEOUT_SEC = 15.0             # an order rests at most this long
TOTAL_SEC = 45.0                   # from the first submit, for all orders together
MIN_LEFT_SEC = 15.0                # no replacement with less time than this left
MAX_CHASE_PCT = Decimal("10")      # cap over the FIRST limit, whichever of the two is lower
MAX_CHASE_ABS = Decimal("0.05")
FRESH_SEC = 3.0                    # maximum age of every source timestamp used as evidence
SPY_MIN_SAMPLES = 3
SPY_MIN_SPAN_SEC = 3.0
SPY_WINDOW_SEC = 15.0
SPY_MAX_PULLBACK = 0.05
ASK_MIN_GAP_SEC = 1.0


def leg_name(seq: int) -> str:
    """Order remark leg: E, E2, E3 (the first one keeps its original name)."""
    return "E" if seq <= 1 else f"E{seq}"


def price_cap(first_limit: Any) -> Decimal | None:
    """floor_to_penny(min(first x 1.10, first + 0.05)): 1.14 -> 1.19, 0.49 -> 0.53."""
    f = dec(first_limit)
    if f is None or f <= 0:
        return None
    return min(f * (1 + MAX_CHASE_PCT / 100), f + MAX_CHASE_ABS).quantize(PENNY, rounding=ROUND_FLOOR)


def next_limit(ask: Any, last_limit: Any, first_limit: Any) -> tuple[Decimal | None, str]:
    a, last, cap = dec(ask), dec(last_limit), price_cap(first_limit)
    if a is None or last is None or cap is None or a <= 0:
        return None, "价格无效"
    if a <= last:
        return None, f"卖价 {a} 未高于当前限价 {last}"
    if a > cap:
        return None, f"卖价 {a} 超过追价上限 {cap}"
    new = min((a + PENNY).quantize(PENNY, rounding=ROUND_FLOOR), cap)
    if new <= last:
        return None, f"新限价 {new} 未高于当前限价 {last}"
    return new, ""


def time_problem(now: float, deadline: float | None, seq: int) -> str | None:
    if seq >= MAX_LEGS:
        return f"已达到最多 {MAX_LEGS} 笔入场单"
    if deadline is None or deadline - now < MIN_LEFT_SEC:
        return f"距离入场总时限不足 {MIN_LEFT_SEC:g} 秒"
    return None


def signal_problem(side: str, closed: dict | None, forming: dict | None, signal_gap: float | None) -> str | None:
    """The latest CLOSED bar must keep the signal's direction; the forming bar can only veto."""
    sign = 1 if side == "CALL" else -1
    if not closed or closed.get("ema") is None or closed.get("vwap") is None:
        return "缺少已收盘K线指标"
    if sign * (closed["ema"] - closed["vwap"]) <= 0:
        return "最新已收盘K线的 EMA9 / VWAP 方向已改变"
    if not forming or forming.get("ema") is None or forming.get("vwap") is None or signal_gap is None:
        return "缺少未收盘K线指标，无法确认方向"
    gap = sign * (forming["ema"] - forming["vwap"])
    if gap <= 0 or gap < sign * signal_gap:
        return "未收盘K线的 EMA9 / VWAP 差距在收窄"
    return None


def spy_problem(side: str, samples: list[tuple[float, float]], now: float, signal_close: float | None,
                submit_px: float | None) -> str | None:
    """samples: (OpenD source time, SPY price), strictly increasing source times."""
    sign = 1 if side == "CALL" else -1
    s = [x for x in samples if now - x[0] <= SPY_WINDOW_SEC]
    if len(s) < SPY_MIN_SAMPLES or s[-1][0] - s[0][0] < SPY_MIN_SPAN_SEC:
        return "SPY 独立报价不足（至少 3 次、跨 3 秒）"
    if not -FUTURE_SKEW <= now - s[-1][0] <= FRESH_SEC:
        return "SPY 报价已过期"
    if signal_close is None or submit_px is None:
        return "缺少 SPY 参考价"
    last = s[-1][1]
    if sign * (last - signal_close) <= 0:
        return "SPY 未保持在信号方向"
    if sign * (last - submit_px) < 0:
        return "SPY 相对上次下单时已回落"
    best = max(sign * p for _, p in s)
    if round(best - sign * last, 4) > SPY_MAX_PULLBACK:
        return f"SPY 回撤超过 {SPY_MAX_PULLBACK:.2f}"
    return None


def option_problem(book: dict, samples: list[dict], now: float, last_limit: Any, first_bid: Any,
                   max_spread_pct: float, qty: int) -> str | None:
    """The whole market must have moved up (bid too), seen at two source times >= 1 s apart."""
    bad = stale_problem(book, ("bid", "ask"), now, FRESH_SEC) or check_tradable(book, max_spread_pct, qty)
    if bad:
        return bad
    limit, fb, bid, ask = dec(last_limit), dec(first_bid), dec(book["bid"]), dec(book["ask"])
    if limit is None or fb is None:
        return "缺少首单价格"
    if ask <= limit:
        return f"卖价 {ask} 未高于当前限价 {limit}"
    if bid <= fb:
        return "买价没有同步上涨（只是价差扩大）"
    prev = next((s for s in reversed(samples) if s["ask_ts"] <= book["ask_ts"] - ASK_MIN_GAP_SEC), None)
    if prev is None or now - prev["ask_ts"] > SPY_WINDOW_SEC:
        return "卖价上涨尚未得到第二个独立报价确认"
    if not (dec(prev["ask"]) > limit and dec(prev["bid"]) > fb and ask >= dec(prev["ask"])):
        return "卖价没有持续上涨"
    return None


def stop_problem(limit: Decimal, bid: Any, stop_loss_pct: Any) -> str | None:
    sl = sl_price(limit, stop_loss_pct)
    return "买价已在新限价对应的止损价以下" if sl is not None and dec(bid) <= sl else None
