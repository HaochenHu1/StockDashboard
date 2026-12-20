"""Trading-session clock for the Paper Trading tab. All strategy times are America/Chicago.

Holidays and early closes come from OpenD request_trading_days (US market):
'WHOLE' = normal day (regular close 15:00 CT), 'MORNING' = early close (12:00 CT).
On an early-close day the entry cutoff / forced close keep the same distance to the
close as on a normal day (10 and 5 minutes before the close by default).
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from ..timeutil import ET

CT = ZoneInfo("America/Chicago")
NORMAL_CLOSE_CT = dt.time(15, 0)
EARLY_CLOSE_CT = dt.time(12, 0)


def now_ct() -> dt.datetime:
    return dt.datetime.now(CT)


def hhmm(text: str) -> dt.time:
    h, m = str(text).strip().split(":")[:2]
    return dt.time(int(h), int(m))


def et_key_to_ct(time_key: str) -> dt.datetime:
    """OpenD US time_key ('YYYY-MM-DD HH:MM:SS', US Eastern) -> aware Chicago datetime."""
    return dt.datetime.fromisoformat(str(time_key)[:19]).replace(tzinfo=ET).astimezone(CT)


def ct_str(t: dt.datetime | None = None) -> str:
    return (t or now_ct()).astimezone(CT).strftime("%Y-%m-%d %H:%M:%S")


@dataclass
class Session:
    date: str                 # US Eastern / Chicago calendar date (same day for RTH)
    trading: bool             # False on weekends and holidays
    early_close: bool
    open_ct: dt.datetime      # 08:30 CT
    close_ct: dt.datetime     # 15:00 CT or 12:00 CT
    monitor_ct: dt.datetime   # start monitoring
    cutoff_ct: dt.datetime    # no new positions from here
    force_ct: dt.datetime     # close everything from here

    @property
    def close_et_hhmmss(self) -> str:
        return self.close_ct.astimezone(ET).strftime("%H:%M:%S")

    def phase(self, now: dt.datetime | None = None) -> str:
        """closed | pre | monitor | no_new | force | after"""
        now = (now or now_ct()).astimezone(CT)
        if not self.trading:
            return "closed"
        if now < self.monitor_ct:
            return "pre"
        if now < self.cutoff_ct:
            return "monitor"
        if now < self.force_ct:
            return "no_new"
        if now < self.close_ct:
            return "force"
        return "after"

    def view(self) -> dict:
        f = "%H:%M"
        return {"date": self.date, "trading": self.trading, "early_close": self.early_close,
                "open": self.open_ct.strftime(f), "close": self.close_ct.strftime(f),
                "monitor": self.monitor_ct.strftime(f), "cutoff": self.cutoff_ct.strftime(f),
                "force": self.force_ct.strftime(f), "phase": self.phase()}


def build_session(date: dt.date, day_type: str | None, monitor: str = "08:30", cutoff: str = "14:50",
                  force: str = "14:55") -> Session:
    """day_type: None = not a trading day, else 'WHOLE' / 'MORNING' / 'AFTERNOON' from OpenD."""
    early = day_type == "MORNING"
    close_t = EARLY_CLOSE_CT if early else NORMAL_CLOSE_CT

    def at(t: dt.time) -> dt.datetime:
        return dt.datetime.combine(date, t, CT)

    close = at(close_t)
    # offsets to the close are taken from the configured normal-day times
    cut_off = at(NORMAL_CLOSE_CT) - at(hhmm(cutoff))
    force_off = at(NORMAL_CLOSE_CT) - at(hhmm(force))
    return Session(date=date.isoformat(), trading=day_type is not None, early_close=early,
                   open_ct=at(dt.time(8, 30)), close_ct=close, monitor_ct=at(hhmm(monitor)),
                   cutoff_ct=close - cut_off, force_ct=close - force_off)
