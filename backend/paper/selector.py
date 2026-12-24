"""0DTE contract selection and validation. Pure functions over OpenD snapshot records.

New trades use same-day SPY ETF options; the strike is chosen from the SPY price itself, taken from a
snapshot with a fresh OpenD source time (spot_problem). contract_problem checks root, expiry, side and strike.
"""
from __future__ import annotations

import datetime as dt
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from typing import Any

from ..gateway.base import parse_option_code
from ..timeutil import ET

SPY = "US.SPY"                   # root of every new trade, and the only one shown, counted, exported or replayed
XSP = "US.XSP"                   # contracts used before 2026-12-22: only to warn about one that is still outstanding
PENNY = Decimal("0.01")
DEFAULT_QUOTE_MAX_AGE = 10.0     # seconds between the OpenD SOURCE timestamp and now
FUTURE_SKEW = 5.0                # a source timestamp this far in the future is rejected too

MODES = {"ATM": "ATM（最接近现价）", "ITM1": "实值 1 档", "OTM1": "虚值 1 档", "OTM2": "虚值 2 档",
         "DELTA": "目标 Delta", "PREMIUM": "目标权利金"}


def _f(v: Any) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x else None


def src_ts(v: Any) -> float | None:
    """OpenD source timestamp ('YYYY-MM-DD HH:MM:SS[.fff]' US Eastern, or epoch seconds) -> epoch.

    Empty, zero, unparsable or pre-2000 values -> None (OpenD can report '' / 0 for a side with no
    update). Local receive time is never used as a substitute.
    """
    if v is None or v == "" or v == 0 or v == "0":
        return None
    if isinstance(v, (int, float)):
        x = float(v)
        if x > 1e12:      # milliseconds
            x /= 1000.0
        return x if x > 946684800 else None
    s = str(v).strip()
    try:
        x = float(s)
        return src_ts(x)
    except ValueError:
        pass
    try:
        t = dt.datetime.fromisoformat(s.replace("/", "-"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=ET)
    x = t.timestamp()
    return x if x > 946684800 else None


def side_problem(q: dict, side: str, now: float, max_age: float = DEFAULT_QUOTE_MAX_AGE) -> str | None:
    """None if q[side] ('bid' / 'ask') is a positive price with a fresh SOURCE timestamp q[side+'_ts']."""
    px, ts = q.get(side), q.get(f"{side}_ts")
    name = "买价" if side == "bid" else "卖价"
    if px is None or px <= 0:
        return f"{name}无效（{px}）"
    if ts is None:
        return f"{name}缺少 OpenD 源时间戳（为空或 0），视为过期"
    age = now - ts
    if age < -FUTURE_SKEW:
        return f"{name}源时间戳在未来 {-age:.0f} 秒，视为无效"
    if age > max_age:
        return f"{name}源时间戳已 {age:.0f} 秒未更新（上限 {max_age:g} 秒），视为过期"
    return None


def stale_problem(q: dict, sides: tuple[str, ...], now: float, max_age: float = DEFAULT_QUOTE_MAX_AGE) -> str | None:
    for s in sides:
        p = side_problem(q, s, now, max_age)
        if p:
            return p
    return None


def spot_problem(px: float | None, ts: float | None, now: float, max_age: float = DEFAULT_QUOTE_MAX_AGE) -> str | None:
    """None if the SPY price has a fresh OpenD source time."""
    if px is None or px <= 0 or ts is None:
        return "SPY 现价缺失或没有源时间戳"
    if not -FUTURE_SKEW <= now - ts <= max_age:
        return f"SPY 现价源时间戳相差 {now - ts:.0f} 秒（上限 {max_age:g} 秒），视为过期"
    return None


def option_root(code: Any) -> str | None:
    """'US.SPY261222C680000' -> 'US.SPY', from the contract itself (never from the settings)."""
    p = parse_option_code(str(code or ""))
    return p["underlying"] if p else None


def contract_problem(code: Any, day: str, side: Any, strike: Any) -> str | None:
    """None if `code` is a SPY option expiring on `day` whose code agrees with the reported side and strike."""
    p = parse_option_code(str(code or ""))
    if not p or p["underlying"] != SPY:
        return f"{code} 不是 SPY 期权"
    if p["expiry"] != day:
        return f"{code} 不是今日（{day}）到期"
    if p["option_type"] != side or _f(strike) != p["strike"]:
        return f"{code} 与行情返回的方向或行权价不一致"
    return None


def dec(v: Any) -> Decimal | None:
    try:
        return Decimal(str(v)) if v is not None else None
    except (InvalidOperation, ValueError):
        return None


def tp_price(entry: Any, pct: Any) -> Decimal | None:
    """Take-profit trigger: entry x (1 + pct%), rounded UP to the next penny (0.16 / 20 % -> 0.20)."""
    e, p = dec(entry), dec(pct)
    if e is None or p is None or e <= 0:
        return None
    return (e * (Decimal(1) + p / Decimal(100))).quantize(PENNY, rounding=ROUND_CEILING)


def sl_price(entry: Any, pct: Any) -> Decimal | None:
    """Stop-loss trigger: entry x (1 - pct%), rounded DOWN to the penny (0.16 / 20 % -> 0.12)."""
    e, p = dec(entry), dec(pct)
    if e is None or p is None or e <= 0:
        return None
    return max(PENNY, (e * (Decimal(1) - p / Decimal(100))).quantize(PENNY, rounding=ROUND_FLOOR))


def quote_of(rec: dict) -> dict:
    """Normalize an OpenD option snapshot record.

    A snapshot carries one source time (update_time) for the whole record, so both sides get it;
    order-book pushes carry svr_recv_time_bid / svr_recv_time_ask per side (see engine.on_book).
    """
    ts = src_ts(rec.get("update_time"))
    return {
        "bid_ts": ts, "ask_ts": ts,
        "code": rec.get("code"), "strike": _f(rec.get("option_strike_price") or rec.get("strike_price")),
        "type": rec.get("option_type"), "bid": _f(rec.get("bid_price")), "ask": _f(rec.get("ask_price")),
        "bid_vol": _f(rec.get("bid_vol")), "ask_vol": _f(rec.get("ask_vol")), "last": _f(rec.get("last_price")),
        "volume": _f(rec.get("volume")), "oi": _f(rec.get("option_open_interest")),
        "iv": _f(rec.get("option_implied_volatility")), "delta": _f(rec.get("option_delta")),
        "gamma": _f(rec.get("option_gamma")), "theta": _f(rec.get("option_theta")),
        "vega": _f(rec.get("option_vega")), "update_time": rec.get("update_time"),
    }


def mid(q: dict) -> float | None:
    b, a = q.get("bid"), q.get("ask")
    if b is None or a is None or a <= 0 or b < 0 or a < b:
        return None
    return (a + b) / 2


def spread_pct(q: dict) -> float | None:
    m = mid(q)
    if not m:
        return None
    return (q["ask"] - q["bid"]) / m * 100


def strikes(quotes: list[dict]) -> list[float]:
    return sorted({q["strike"] for q in quotes if q.get("strike") is not None})


def pick(quotes: list[dict], side: str, level: float, mode: str = "ATM", target_delta: float = 0.5,
         target_premium: float = 1.0) -> tuple[dict | None, str]:
    """Choose one contract of `side` ('CALL' / 'PUT'). Returns (quote, explanation)."""
    typ = "CALL" if side == "CALL" else "PUT"
    side_q = [q for q in quotes if q.get("type") == typ and q.get("strike") is not None]
    if not side_q:
        return None, "期权链中没有可用合约"
    ks = strikes(side_q)
    atm_i = min(range(len(ks)), key=lambda i: (abs(ks[i] - level), ks[i]))
    if mode in ("ATM", "ITM1", "OTM1", "OTM2"):
        # OTM = higher strike for calls, lower strike for puts
        step = {"ATM": 0, "ITM1": -1, "OTM1": 1, "OTM2": 2}[mode] * (1 if typ == "CALL" else -1)
        j = atm_i + step
        if not 0 <= j < len(ks):
            return None, f"{MODES[mode]} 超出已获取的行权价范围"
        k = ks[j]
        q = next(x for x in side_q if x["strike"] == k)
        return q, f"{MODES[mode]}：SPY {level:.2f}，行权价 {k:g}"
    if mode == "DELTA":
        cand = [q for q in side_q if q.get("delta") is not None]
        if not cand:
            return None, "合约缺少 Delta"
        q = min(cand, key=lambda x: abs(abs(x["delta"]) - target_delta))
        return q, f"目标 Delta {target_delta:.2f}：选中 Delta {q['delta']:.3f}，行权价 {q['strike']:g}"
    if mode == "PREMIUM":
        cand = [q for q in side_q if q.get("ask") and q["ask"] > 0]
        if not cand:
            return None, "合约缺少卖价"
        q = min(cand, key=lambda x: abs(x["ask"] - target_premium))
        return q, f"目标权利金 {target_premium:.2f}：选中卖价 {q['ask']:.2f}，行权价 {q['strike']:g}"
    return None, f"未知选择方式 {mode}"


def check_tradable(q: dict, max_spread_pct: float, qty: int = 1) -> str | None:
    """None if the contract may be bought now, else the reason it may not."""
    b, a = q.get("bid"), q.get("ask")
    if b is None or a is None or b <= 0 or a <= 0:
        return f"买卖价无效（买 {b}，卖 {a}）"
    if a < b:
        return f"卖价低于买价（买 {b}，卖 {a}）"
    sp = spread_pct(q)
    if sp is None or sp > max_spread_pct:
        return f"相对买卖价差 {sp:.1f}% 超过上限 {max_spread_pct:g}%"
    if q.get("ask_vol") is not None and q["ask_vol"] < qty:
        return f"卖一挂单量 {q['ask_vol']:g} 不足 {qty} 张"
    return None
