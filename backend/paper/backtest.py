"""Backtests of the EMA9 / VWAP crossover. Pure functions over stored data.

Two kinds, both reported separately and labelled in the UI:

1. SPY direction backtest (all cached SPY K_3M history, up to 390 trading days).
   OpenD has no historical XSP option quotes (and no 3-minute candles for options at all:
   "期权不支持3分K"), so this only measures the SPY move between entry and exit in SPY
   points / percent. It is NOT an option return and is never converted into one.
   Exit rule evaluated: the original video exit (EMA9 crosses back over VWAP) plus the
   forced close. The fixed +-20 % option exit cannot be evaluated without option prices.

2. Option replay (days with recorded XSP 0DTE snapshots from the live recorder).
   Both exit rules (fixed +-20 % and EMA9 reverse cross) are replayed on the recorded
   OpenD bid / ask: buy at the ask, sell at the bid, with the configured slippage and
   commission. Snapshots are taken every few seconds, so fills happen at the first
   recorded bid past the threshold, never at exactly +-20 %.

Both use only closed bars and information available at that time (no look-ahead):
a signal on the bar ending at T is acted on at T (SPY: that bar's close; replay: the first
snapshot at or after T).
"""
from __future__ import annotations

import datetime as dt
from typing import Any, Callable

from . import indicators as ind
from .calendar import CT, Session, et_key_to_ct
from .selector import PENNY, check_tradable, dec, parity_level, pick, sl_price, tp_price


def _dir(side: str) -> int:
    return 1 if side == "CALL" else -1


def spy_direction(bars: list[dict], session_of_day: Callable[[str], Session]) -> list[dict]:
    """EMA9-reverse-cross exit on SPY. One position at a time, one trade per crossover."""
    rows = ind.compute(bars)
    trades: list[dict] = []
    pos: dict | None = None
    for i, r in enumerate(rows):
        t_end = et_key_to_ct(r["time_key"])
        sess = session_of_day(r["session"])
        nxt_same = i + 1 < len(rows) and rows[i + 1]["session"] == r["session"] \
            and et_key_to_ct(rows[i + 1]["time_key"]) <= sess.force_ct
        sig = ind.cross_at(rows, i)
        exited_now = False
        if pos:
            reason = None
            if sig and sig != pos["side"]:
                reason = "EMA9 反向穿越 VWAP"
            elif not nxt_same:
                reason = "收盘强制平仓"
            if reason:
                pts = (r["close"] - pos["entry"]) * _dir(pos["side"])
                trades.append({**pos, "exit_time": t_end.strftime("%Y-%m-%d %H:%M:%S"), "exit": r["close"],
                               "exit_reason": reason, "points": round(pts, 4),
                               "pct": round(pts / pos["entry"] * 100, 4)})
                pos, exited_now = None, True
        if pos is None and not exited_now and sig and t_end < sess.cutoff_ct and nxt_same:
            pos = {"side": sig, "signal_time": r["time_key"], "entry_time": t_end.strftime("%Y-%m-%d %H:%M:%S"),
                   "entry": r["close"]}
    return trades


def _group_snapshots(rows: list[dict]) -> list[tuple[dt.datetime, list[dict]]]:
    by: dict[str, list[dict]] = {}
    for q in rows:
        by.setdefault(q["ts"], []).append(q)
    return [(dt.datetime.fromisoformat(k).replace(tzinfo=CT), v) for k, v in sorted(by.items())]


def replay_day(day: str, bars: list[dict], quotes: list[dict], sess: Session, cfg: dict[str, Any],
               exit_rule: str) -> list[dict]:
    """exit_rule: 'fixed' (TP / SL on the bid) or 'ema' (EMA9 reverse cross). bars must include warm-up days."""
    rows = ind.compute(bars)
    day_rows = [(i, r) for i, r in enumerate(rows) if r["session"] == day]
    snaps = _group_snapshots(quotes)
    if not snaps or not day_rows:
        return []
    tp, sl = float(cfg.get("take_profit_pct", 20)), float(cfg.get("stop_loss_pct", 20))
    loc = cfg.get("local_sim") or {}
    slip = int(loc.get("slippage_ticks", 1)) * 0.01
    fee = float(loc.get("commission_per_contract", 0.65))
    mode = cfg.get("select_mode", "ATM")
    max_sp = float(cfg.get("max_spread_pct", 10))
    trades: list[dict] = []
    pos: dict | None = None
    si = 0  # snapshot cursor

    def snap_at(t: dt.datetime, start: int) -> int:
        j = start
        while j < len(snaps) and snaps[j][0] < t:
            j += 1
        return j

    def close_pos(j: int, reason: str) -> None:
        nonlocal pos
        q = next((x for x in snaps[j][1] if x["code"] == pos["code"]), None) if j < len(snaps) else None
        if q is None or not q.get("bid"):
            return
        px = max(0.0, q["bid"] - slip)
        pnl = (px - pos["entry_price"]) * 100 - 2 * fee
        trades.append({**pos, "exit_time": snaps[j][0].strftime("%Y-%m-%d %H:%M:%S"), "exit_price": round(px, 2),
                       "exit_reason": reason, "pnl": round(pnl, 2),
                       "pnl_pct": round((px - pos["entry_price"]) / pos["entry_price"] * 100, 2)})
        pos = None

    for i, r in day_rows:
        t_end = et_key_to_ct(r["time_key"])
        # walk snapshots up to this bar's end: TP / SL and the forced close happen between bar closes
        j_end = snap_at(t_end, si)
        if pos:
            for j in range(si, j_end):
                if snaps[j][0] >= sess.force_ct:
                    close_pos(j, "收盘强制平仓")
                    break
                if exit_rule == "fixed":
                    q = next((x for x in snaps[j][1] if x["code"] == pos["code"]), None)
                    if q and q.get("bid"):
                        # same Decimal penny levels as the live engine (TP ceil, SL floor)
                        b = dec(q["bid"]).quantize(PENNY)
                        tp_px, sl_px = tp_price(pos["entry_price"], tp), sl_price(pos["entry_price"], sl)
                        if tp_px is not None and b >= tp_px:
                            close_pos(j, f"止盈 +{tp:g}%")
                            break
                        if sl_px is not None and b <= sl_px:
                            close_pos(j, f"止损 -{sl:g}%")
                            break
        si = j_end
        sig = ind.cross_at(rows, i)
        if pos and exit_rule == "ema" and sig and sig != pos["side"]:
            close_pos(si, "EMA9 反向穿越 VWAP")
            continue
        if pos is None and sig and t_end < sess.cutoff_ct and si < len(snaps):
            qs = [{**q, "type": q["type"]} for q in snaps[si][1]]
            level = snaps[si][1][0].get("xsp") or parity_level(qs)
            if not level:
                continue
            q, note = pick(qs, sig, level, mode, float(cfg.get("target_delta", 0.5)),
                           float(cfg.get("target_premium", 1.0)))
            if q is None or check_tradable(q, max_sp):
                continue
            pos = {"day": day, "side": sig, "code": q["code"], "strike": q["strike"], "signal_time": r["time_key"],
                   "entry_time": snaps[si][0].strftime("%Y-%m-%d %H:%M:%S"), "entry_price": round(q["ask"] + slip, 2),
                   "select_note": note}
    if pos:  # day ended inside the data: close at the last recorded snapshot
        close_pos(len(snaps) - 1, "数据结束平仓")
    return trades
