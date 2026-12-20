"""EMA9 / session VWAP / crossover signal on 3-minute candles. Pure functions, no I/O.

Why these are computed here and not taken from OpenD (checked against live OpenD 10.12.7208, 2026-12-17):
* VWAP: OpenD's built-in VWAP indicator (get_indicator_list, MyLang) is
  ``TOTALAMOUNT / TOTALVOL`` (turnover / volume), and the quote field ``avg_price``
  is the same turnover-based average. The strategy needs Anchor = Session,
  Source = OHLC4, so neither matches; VWAP is computed from the K_3M candles:
  VWAP = cumulative(OHLC4 x volume) / cumulative(volume), reset at the regular-session open.
* EMA9: OpenD offers EMA(CLOSE, N) only through request_indicator_calc_async, which needs
  the candles uploaded and answers by push. It is the textbook EMA, so the same formula
  is used locally on the same OpenD candles (alpha = 2 / (N + 1), seeded with the SMA of the
  first N closes, warmed up on history so the seed has no effect).

Candles use OpenD's convention: ``time_key`` is the bar END time in US Eastern time.
"""
from __future__ import annotations

from typing import Iterable

EMA_LEN = 9
RTH_OPEN = "09:30:00"


def ohlc4(b: dict) -> float:
    return (float(b["open"]) + float(b["high"]) + float(b["low"]) + float(b["close"])) / 4.0


def session_of(time_key: str) -> str:
    """Session id of a bar = its US Eastern date (bars end strictly after 09:30)."""
    return str(time_key)[:10]


def is_rth_bar(time_key: str, close_hhmmss: str = "16:00:00") -> bool:
    t = str(time_key)[11:19]
    return RTH_OPEN < t <= close_hhmmss


def compute(bars: list[dict], ema_len: int = EMA_LEN) -> list[dict]:
    """Return one row per bar: time_key, close, ema, vwap (None until available).

    bars must be sorted by time_key and contain only the bars that belong to the
    signal's sessions (regular hours). EMA runs continuously across sessions;
    VWAP restarts with the first bar of every session.
    """
    out: list[dict] = []
    alpha = 2.0 / (ema_len + 1)
    ema: float | None = None
    seed: list[float] = []
    sess = None
    cum_pv = cum_v = 0.0
    for b in bars:
        c = float(b["close"])
        if ema is None:
            seed.append(c)
            if len(seed) == ema_len:
                ema = sum(seed) / ema_len
        else:
            ema = alpha * c + (1 - alpha) * ema
        s = session_of(b["time_key"])
        if s != sess:
            sess, cum_pv, cum_v = s, 0.0, 0.0
        v = float(b.get("volume") or 0.0)
        cum_pv += ohlc4(b) * v
        cum_v += v
        vwap = cum_pv / cum_v if cum_v > 0 else None
        out.append({"time_key": b["time_key"], "close": c, "ema": ema, "vwap": vwap, "session": s})
    return out


def cross_at(rows: list[dict], i: int) -> str | None:
    """Crossover confirmed on bar i (a CLOSED bar) against bar i-1 of the same session.

    BUY CALL: prev EMA9 <= prev VWAP and cur EMA9 > cur VWAP
    BUY PUT:  prev EMA9 >= prev VWAP and cur EMA9 < cur VWAP
    """
    if i <= 0 or i >= len(rows):
        return None
    p, c = rows[i - 1], rows[i]
    if p["session"] != c["session"]:
        return None  # VWAP restarts each session: the first bar of a day has no comparable previous VWAP
    if None in (p["ema"], p["vwap"], c["ema"], c["vwap"]):
        return None
    if p["ema"] <= p["vwap"] and c["ema"] > c["vwap"]:
        return "CALL"
    if p["ema"] >= p["vwap"] and c["ema"] < c["vwap"]:
        return "PUT"
    return None


def signals(rows: list[dict]) -> Iterable[tuple[int, str]]:
    for i in range(1, len(rows)):
        s = cross_at(rows, i)
        if s:
            yield i, s


def merge_bars(old: list[dict], new: Iterable[dict]) -> list[dict]:
    """Merge candles by time_key (newer values win), sorted."""
    by = {b["time_key"]: b for b in old}
    for b in new:
        if b.get("time_key"):
            by[str(b["time_key"])] = {"time_key": str(b["time_key"]), "open": float(b["open"]),
                                      "high": float(b["high"]), "low": float(b["low"]),
                                      "close": float(b["close"]), "volume": float(b.get("volume") or 0.0)}
    return [by[k] for k in sorted(by)]
