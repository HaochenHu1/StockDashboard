"""SQLite persistence for the Paper Trading tab (data/<live|mock>/paper_trading.db).

Tables
* trades        one row per strategy trade (entry -> exit), the source of history and analytics
* signals       every confirmed crossover and what the engine did with it (one trade per cross)
* events        engine log shown in the UI
* bars          OpenD candles cache (SPY K_3M) for warm-up, the chart and backtests
* option_quotes recorded 0DTE option snapshots (bid / ask / sizes / greeks) for replay; `spy` = SPY price
* kv            small engine state (e.g. the last processed bar)

Rows recorded before 2026-12-22 belong to XSP options (trades, quotes, the xsp columns). They stay in the file
unchanged; readers pass root="US.SPY" so that nothing shown, counted, exported or replayed includes them.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
  id TEXT PRIMARY KEY, mode TEXT, side TEXT, code TEXT, strike REAL, expiry TEXT, qty INTEGER,
  status TEXT, select_mode TEXT, select_note TEXT,
  signal_time TEXT, signal_ema REAL, signal_vwap REAL, spy_entry REAL, xsp_entry REAL,
  entry_order_id TEXT, entry_submit_ct TEXT, entry_limit REAL, entry_bid REAL, entry_ask REAL,
  entry_time TEXT, entry_price REAL, entry_fees REAL DEFAULT 0,
  exit_order_id TEXT, exit_submit_ct TEXT, exit_limit REAL, exit_bid REAL, exit_ask REAL,
  exit_time TEXT, exit_price REAL, exit_fees REAL DEFAULT 0, exit_reason TEXT, spy_exit REAL,
  pnl REAL, pnl_pct REAL, max_pct REAL, min_pct REAL, note TEXT, created_ts REAL, updated_ts REAL
);
CREATE TABLE IF NOT EXISTS signals (
  time_key TEXT PRIMARY KEY, side TEXT, close REAL, ema_prev REAL, vwap_prev REAL, ema REAL, vwap REAL,
  action TEXT, reason TEXT, trade_id TEXT, ts REAL
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, ct TEXT, level TEXT, kind TEXT, text TEXT, data TEXT
);
CREATE TABLE IF NOT EXISTS bars (
  code TEXT, ktype TEXT, time_key TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL,
  PRIMARY KEY (code, ktype, time_key)
);
CREATE TABLE IF NOT EXISTS option_quotes (
  ts TEXT, day TEXT, code TEXT, type TEXT, strike REAL, bid REAL, ask REAL, bid_vol REAL, ask_vol REAL,
  last REAL, volume REAL, oi REAL, iv REAL, delta REAL, gamma REAL, theta REAL, vega REAL, xsp REAL, spy REAL
);
CREATE INDEX IF NOT EXISTS ix_oq_day ON option_quotes (day, ts);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
"""

TRADE_COLS = ["id", "mode", "side", "code", "strike", "expiry", "qty", "status", "select_mode", "select_note",
              "signal_time", "signal_ema", "signal_vwap", "spy_entry", "xsp_entry", "entry_order_id",
              "entry_submit_ct", "entry_limit", "entry_bid", "entry_ask", "entry_time", "entry_price", "entry_fees",
              "exit_order_id", "exit_submit_ct", "exit_limit", "exit_bid", "exit_ask", "exit_time", "exit_price",
              "exit_fees", "exit_reason", "spy_exit", "pnl", "pnl_pct", "max_pct", "min_pct", "note",
              "created_ts", "updated_ts",
              # added later (ALTER TABLE ADD COLUMN; old rows keep NULL and are interpreted as legacy)
              "pnl_gross", "pnl_net", "fees_status", "exit_seq", "exit_filled_qty",
              # bounded entry repricing: created_ts = first submit, entry_limit = latest limit, entry_orders = JSON
              # list of every entry order (leg, id, limit, ts), entry_abort = "kind:reason"
              "entry_seq", "entry_first_limit", "entry_first_bid", "entry_leg_ts", "entry_deadline",
              "entry_abort", "entry_orders",
              # trend-assisted stop (stops.py): the one grace window, grace_end = "kind:reason"
              "grace_start", "grace_deadline", "grace_bar", "grace_end", "grace_end_ts"]
MIGRATE_COLS = {"pnl_gross": "REAL", "pnl_net": "REAL", "fees_status": "TEXT", "exit_seq": "INTEGER",
                "exit_filled_qty": "REAL", "entry_seq": "INTEGER", "entry_first_limit": "REAL",
                "entry_first_bid": "REAL", "entry_leg_ts": "REAL", "entry_deadline": "REAL", "entry_abort": "TEXT",
                "entry_orders": "TEXT", "grace_start": "REAL", "grace_deadline": "REAL", "grace_bar": "TEXT",
                "grace_end": "TEXT", "grace_end_ts": "REAL"}
ACTIVE_STATUSES = ("entry_pending", "open", "exit_pending", "unresolved")


class PaperStore:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._lock = threading.RLock()
        with self._lock:
            self._db.executescript(SCHEMA)
            have = {r[1] for r in self._db.execute("PRAGMA table_info(trades)")}
            for col, typ in MIGRATE_COLS.items():
                if col not in have:   # additive only: existing history is never rewritten
                    self._db.execute(f"ALTER TABLE trades ADD COLUMN {col} {typ}")

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _x(self, sql: str, args: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._db.execute(sql, tuple(args))

    # ---------------------------------------------------------------- trades
    def save_trade(self, t: dict) -> None:
        t["updated_ts"] = time.time()
        cols = [c for c in TRADE_COLS if c in t]
        self._x(f"INSERT OR REPLACE INTO trades ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                [t[c] for c in cols])

    def trades(self, limit: int = 2000, statuses: tuple[str, ...] | None = None, root: str | None = None) -> list[dict]:
        """Newest first. root = "US.SPY": only options of that underlying (filtered before the limit)."""
        where, args = [], []
        if statuses:
            where.append(f"status IN ({','.join('?' * len(statuses))})")
            args += statuses
        if root:
            where.append("code GLOB ?")
            args.append(root + "[0-9]*")
        cond = f"WHERE {' AND '.join(where)} " if where else ""
        return [dict(r) for r in self._x(f"SELECT * FROM trades {cond}ORDER BY created_ts DESC LIMIT ?", [*args, limit])]

    def active_trade(self) -> dict | None:
        r = self._x(f"SELECT * FROM trades WHERE status IN ({','.join('?' * len(ACTIVE_STATUSES))}) "
                    "ORDER BY created_ts DESC LIMIT 1", ACTIVE_STATUSES).fetchone()
        return dict(r) if r else None

    # --------------------------------------------------------------- signals
    def signal_seen(self, time_key: str) -> bool:
        return self._x("SELECT 1 FROM signals WHERE time_key=?", [time_key]).fetchone() is not None

    def save_signal(self, s: dict) -> None:
        self._x("INSERT OR REPLACE INTO signals (time_key, side, close, ema_prev, vwap_prev, ema, vwap, action, reason,"
                " trade_id, ts) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                [s["time_key"], s["side"], s.get("close"), s.get("ema_prev"), s.get("vwap_prev"), s.get("ema"),
                 s.get("vwap"), s.get("action"), s.get("reason"), s.get("trade_id"), time.time()])

    def signals(self, since_key: str = "", limit: int = 500, root: str | None = None, hide: str = "") -> list[dict]:
        """Newest first. root: without signals that led to a trade in another underlying; hide: without signals
        whose reason contains this text."""
        cond, args = "time_key>=?", [since_key]
        if root:
            cond += " AND COALESCE(trade_id,'') NOT IN (SELECT id FROM trades WHERE code NOT GLOB ?)"
            args.append(root + "[0-9]*")
        if hide:
            cond += " AND instr(COALESCE(reason,''), ?) = 0"
            args.append(hide)
        return [dict(r) for r in self._x(f"SELECT * FROM signals WHERE {cond} ORDER BY time_key DESC LIMIT ?",
                                         [*args, limit])]

    # ---------------------------------------------------------------- events
    def add_event(self, level: str, kind: str, text: str, ct: str, data: Any = None) -> dict:
        ts = time.time()
        cur = self._x("INSERT INTO events (ts, ct, level, kind, text, data) VALUES (?,?,?,?,?,?)",
                      [ts, ct, level, kind, text, json.dumps(data, ensure_ascii=False, default=str) if data else None])
        return {"id": cur.lastrowid, "ts": ts, "ct": ct, "level": level, "kind": kind, "text": text}

    def events(self, limit: int = 200, hide: str = "", keep: Iterable[str] = ()) -> list[dict]:
        """Newest first. hide: without events containing this text, unless they also contain one of `keep`."""
        cond, args = "", []
        if hide:
            args = [hide, *keep]
            cond = f"WHERE instr(text, ?) = 0{' OR instr(text, ?) > 0' * (len(args) - 1)} "
        return [dict(r) for r in self._x(f"SELECT id, ts, ct, level, kind, text FROM events {cond}ORDER BY id DESC LIMIT ?",
                                         [*args, limit])]

    # ------------------------------------------------------------------ bars
    def put_bars(self, code: str, ktype: str, bars: Iterable[dict]) -> int:
        rows = [(code, ktype, b["time_key"], b["open"], b["high"], b["low"], b["close"], b.get("volume") or 0.0)
                for b in bars]
        if rows:
            with self._lock:
                self._db.execute("BEGIN")
                self._db.executemany("INSERT OR REPLACE INTO bars VALUES (?,?,?,?,?,?,?,?)", rows)
                self._db.execute("COMMIT")
        return len(rows)

    def bars(self, code: str, ktype: str, start_key: str = "", end_key: str = "9999") -> list[dict]:
        return [dict(r) for r in self._x(
            "SELECT time_key, open, high, low, close, volume FROM bars WHERE code=? AND ktype=? AND time_key>? "
            "AND time_key<=? ORDER BY time_key", [code, ktype, start_key, end_key])]

    def bar_days(self, code: str, ktype: str) -> set[str]:
        return {r[0] for r in self._x("SELECT DISTINCT substr(time_key,1,10) FROM bars WHERE code=? AND ktype=?",
                                      [code, ktype])}

    # --------------------------------------------------------- option quotes
    def put_quotes(self, ts: str, day: str, quotes: list[dict], xsp: float | None, spy: float | None) -> None:
        rows = [(ts, day, q["code"], q.get("type"), q.get("strike"), q.get("bid"), q.get("ask"), q.get("bid_vol"),
                 q.get("ask_vol"), q.get("last"), q.get("volume"), q.get("oi"), q.get("iv"), q.get("delta"),
                 q.get("gamma"), q.get("theta"), q.get("vega"), xsp, spy) for q in quotes]
        if rows:
            with self._lock:
                self._db.execute("BEGIN")
                self._db.executemany("INSERT INTO option_quotes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
                self._db.execute("COMMIT")

    # `root` = "US.SPY": the digit after it keeps longer symbols out
    def quote_days(self, root: str) -> list[str]:
        return [r[0] for r in self._x("SELECT DISTINCT day FROM option_quotes WHERE code GLOB ? ORDER BY day",
                                      [root + "[0-9]*"])]

    def quotes_of_day(self, day: str, root: str) -> list[dict]:
        return [dict(r) for r in self._x("SELECT * FROM option_quotes WHERE day=? AND code GLOB ? ORDER BY ts",
                                         [day, root + "[0-9]*"])]

    def quote_stats(self, root: str) -> dict:
        r = self._x("SELECT COUNT(*), COUNT(DISTINCT day), MIN(ts), MAX(ts) FROM option_quotes WHERE code GLOB ?",
                    [root + "[0-9]*"]).fetchone()
        return {"rows": r[0], "days": r[1], "first": r[2], "last": r[3]}

    # -------------------------------------------------------------------- kv
    def get(self, k: str, default: Any = None) -> Any:
        r = self._x("SELECT v FROM kv WHERE k=?", [k]).fetchone()
        return json.loads(r[0]) if r else default

    def set(self, k: str, v: Any) -> None:
        self._x("INSERT OR REPLACE INTO kv VALUES (?,?)", [k, json.dumps(v, default=str)])
