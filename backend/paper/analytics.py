"""Performance statistics shared by live paper trades and backtests."""
from __future__ import annotations

from typing import Any

BUCKETS = [("08:30", "09:30"), ("09:30", "10:30"), ("10:30", "11:30"), ("11:30", "12:30"), ("12:30", "13:30"),
           ("13:30", "14:30"), ("14:30", "15:00")]


def _bucket(ct_time: str | None) -> str | None:
    if not ct_time:
        return None
    t = str(ct_time)[11:16] if len(str(ct_time)) > 10 else str(ct_time)[:5]
    for a, b in BUCKETS:
        if a <= t < b:
            return f"{a}–{b}"
    return None


def with_pnl_basis(t: dict) -> dict:
    """Return a copy of a trade row with pnl_gross / pnl_net / fees_status filled in.

    New rows store them. Rows written before these columns existed (fees_status NULL) are
    interpreted on read only - the database row is never rewritten:
    * gross = (exit - entry) x 100 x qty from the recorded fill prices
    * local mode: net = the stored pnl (it already subtracted the local commission ESTIMATE)
    * official mode: the stored fees were a placeholder 0, not broker fees -> net unknown (None)
    """
    t = dict(t)
    if t.get("fees_status"):
        return t
    e, x, q = t.get("entry_price"), t.get("exit_price"), t.get("qty") or 1
    gross = round((float(x) - float(e)) * 100 * float(q), 2) if e is not None and x is not None else None
    t["pnl_gross"] = gross
    if t.get("mode") == "local":
        t["pnl_net"], t["fees_status"] = t.get("pnl"), "local_estimate"
    else:
        t["pnl_net"], t["fees_status"] = None, "unknown"
        t["entry_fees"] = t["exit_fees"] = None
    return t


def summarize(pnls: list[float]) -> dict[str, Any]:
    n = len(pnls)
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    gross_win, gross_loss = sum(wins), -sum(losses)
    return {
        "trades": n, "wins": len(wins), "losses": len(losses),
        "win_rate": round(len(wins) / n * 100, 2) if n else None,
        "total": round(sum(pnls), 4),
        "avg_win": round(gross_win / len(wins), 4) if wins else None,
        "avg_loss": round(-gross_loss / len(losses), 4) if losses else None,
        "profit_factor": round(gross_win / gross_loss, 3) if gross_loss > 0 else None,   # None = no losing trade
        "expectancy": round(sum(pnls) / n, 4) if n else None,
    }


def stats(trades: list[dict], value: str = "pnl", time_field: str = "entry_time",
          exit_field: str = "exit_time") -> dict[str, Any]:
    """trades: closed trades with numeric `value` (USD for live trades, points / % for backtests)."""
    closed = sorted([t for t in trades if t.get(value) is not None], key=lambda t: str(t.get(exit_field) or ""))
    pnls = [float(t[value]) for t in closed]
    out = summarize(pnls)
    eq, peak, mdd, curve = 0.0, 0.0, 0.0, []
    for t, p in zip(closed, pnls):
        eq += p
        peak = max(peak, eq)
        mdd = max(mdd, peak - eq)
        curve.append({"t": t.get(exit_field), "equity": round(eq, 4), "pnl": round(p, 4)})
    out["max_drawdown"] = round(mdd, 4)
    out["curve"] = curve
    out["by_side"] = {s: summarize([float(t[value]) for t in closed if t.get("side") == s]) for s in ("CALL", "PUT")}
    by_time: dict[str, list[float]] = {}
    for t in closed:
        b = _bucket(t.get(time_field))
        if b:
            by_time.setdefault(b, []).append(float(t[value]))
    out["by_time"] = [{"bucket": f"{a}–{b}", **summarize(by_time.get(f"{a}–{b}", []))} for a, b in BUCKETS]
    return out
