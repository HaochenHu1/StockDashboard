"""Check the Paper Trading indicators against OpenD (run while OpenD is running and logged in).

1. EMA9: the local EMA (backend/paper/indicators.py) vs OpenD's own EMA indicator
   (request_indicator_calc_async, MyLang 'EMA(CLOSE, 9)') on the same SPY K_3M candles.
2. VWAP: OpenD's quote field avg_price (and its VWAP indicator = TOTALAMOUNT / TOTALVOL) vs the
   strategy definition (session anchored, OHLC4 x volume). Shows why OpenD's value cannot be used.

    .venv\\Scripts\\python.exe scripts\\verify_paper_indicators.py
"""
from __future__ import annotations

import datetime as dt
import os
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from moomoo import RET_OK, AuType, IndicatorCalcHandlerBase, KLType, OpenQuoteContext  # noqa: E402

from backend.paper import indicators as ind  # noqa: E402

CODE = "US.SPY"


def main() -> None:
    q = OpenQuoteContext(host="127.0.0.1", port=11111)
    try:
        start = (dt.date.today() - dt.timedelta(days=14)).isoformat()
        recs, key = [], None
        while True:   # all pages up to today
            ret, df, key = q.request_history_kline(CODE, start=start, ktype=KLType.K_3M, autype=AuType.NONE,
                                                   max_count=1000, extended_time=False, page_req_key=key)
            if ret != RET_OK:
                print("request_history_kline failed:", df)
                return
            recs += df.to_dict("records")
            if not key:
                break
        bars = ind.merge_bars([], recs)
        bars = [b for b in bars if ind.is_rth_bar(b["time_key"])]
        rows = ind.compute(bars)
        print(f"{len(bars)} SPY K_3M candles, {bars[0]['time_key']} .. {bars[-1]['time_key']}")

        # 1. EMA9 vs OpenD indicator calc
        result: dict = {}
        done = threading.Event()

        class H(IndicatorCalcHandlerBase):
            def on_recv_rsp(self, rsp_pb):
                rc, content = super().on_recv_rsp(rsp_pb)
                result["rc"], result["content"] = rc, content
                done.set()
                return rc, content

        q.set_handler(H())
        kl = [{"time_key": b["time_key"], "open": b["open"], "high": b["high"], "low": b["low"], "close": b["close"],
               "volume": b["volume"]} for b in bars]
        ret, calc_id = q.request_indicator_calc_async("EMA", 1, CODE, KLType.K_3M, kl,
                                                      input_params=[{"index": 0, "value": "9"}])
        print("request_indicator_calc_async:", ret, calc_id)
        if ret == RET_OK and done.wait(20) and result.get("rc") == RET_OK:
            out = result["content"].get("output_rows") or []
            api = []
            for r in out:
                vals = r.get("values") if isinstance(r, dict) else None
                api.append(vals[0] if vals else None)
            pairs = [(a, r["ema"]) for a, r in zip(api, rows) if a is not None and r["ema"] is not None]
            tail = pairs[-300:]   # after warm-up the seed no longer matters
            if tail:
                diff = max(abs(float(a) - b) for a, b in tail)
                print(f"EMA9: OpenD vs local, last {len(tail)} bars, max |diff| = {diff:.6f}")
            else:
                print("EMA9: OpenD returned rows in an unexpected shape:", str(out[:2])[:300])
        else:
            print("EMA9: no indicator result from OpenD:", result or "timeout")

        # 2. avg_price vs session OHLC4 VWAP
        ret, snap = q.get_market_snapshot([CODE])
        if ret == RET_OK:
            avg = float(snap["avg_price"][0])
            last = rows[-1]
            print(f"VWAP: OpenD avg_price = {avg:.4f} (turnover / volume)  vs  session OHLC4 VWAP = "
                  f"{last['vwap']:.4f} (bar {last['time_key']})  diff = {avg - last['vwap']:+.4f}")
            print("      -> different definitions; the strategy computes VWAP itself (Anchor=Session, Source=OHLC4)")
    finally:
        q.close()
        os._exit(0)


if __name__ == "__main__":
    main()
