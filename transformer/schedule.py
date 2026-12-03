"""When a job should run. A customer sets it; there is no default, and a job without one is reported everywhere.

Forms (time of day in 24 hours; a time zone name from the IANA list may follow, otherwise UTC):
  hourly
  daily 03:00
  daily 03:00 Europe/Rome
  weekly mon 03:00
  every 6h          (also every 30m, not less than 5m)
"""
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .schemas import ConfigError

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
_TIME = r"([01]?\d|2[0-3]):([0-5]\d)"


@dataclass(frozen=True)
class Schedule:
    text: str
    kind: str  # hourly | daily | weekly | interval
    at: time | None = None
    weekday: int | None = None
    every: timedelta | None = None
    tz: ZoneInfo | None = None


def parse_schedule(text: str) -> Schedule:
    t = " ".join(str(text).strip().split())
    tzname = None
    parts = t.split(" ")
    if len(parts) > 1 and "/" in parts[-1]:
        tzname, t = parts[-1], " ".join(parts[:-1])
    try:
        tz = ZoneInfo(tzname) if tzname else ZoneInfo("UTC")
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise ConfigError(f"unknown time zone {tzname!r} in schedule {text!r}") from e
    if t.lower() == "hourly":
        return Schedule(text, "hourly", tz=tz)
    m = re.fullmatch(rf"daily {_TIME}", t, re.I)
    if m:
        return Schedule(text, "daily", time(int(m[1]), int(m[2])), tz=tz)
    m = re.fullmatch(rf"weekly ({'|'.join(DAYS)}) {_TIME}", t, re.I)
    if m:
        return Schedule(text, "weekly", time(int(m[2]), int(m[3])), DAYS.index(m[1].lower()), tz=tz)
    m = re.fullmatch(r"every (\d+)([hm])", t, re.I)
    if m:
        every = timedelta(hours=int(m[1])) if m[2].lower() == "h" else timedelta(minutes=int(m[1]))
        if every < timedelta(minutes=5):
            raise ConfigError(f"schedule {text!r}: not more often than every 5m")
        return Schedule(text, "interval", every=every, tz=tz)
    raise ConfigError(f"cannot read schedule {text!r}; use hourly, daily HH:MM, weekly mon HH:MM, or every 6h (optionally followed by a time zone like Europe/Rome)")


def min_gap(s: Schedule) -> timedelta:
    """The shortest time between two runs this schedule asks for."""
    return {"hourly": timedelta(hours=1), "daily": timedelta(days=1), "weekly": timedelta(days=7)}.get(s.kind) or s.every


def latest_slot(s: Schedule, now: datetime) -> datetime:
    """The most recent moment, not after `now`, at which the schedule says the job should have started."""
    local = now.astimezone(s.tz)
    if s.kind == "hourly":
        return local.replace(minute=0, second=0, microsecond=0)
    day = local.date()
    for _ in range(8):
        slot = datetime.combine(day, s.at, tzinfo=s.tz)
        if slot <= local and (s.kind == "daily" or day.weekday() == s.weekday):
            return slot
        day -= timedelta(days=1)
    raise ValueError("no slot found")  # cannot happen for a valid schedule


def is_due(s: Schedule, last_run: datetime | None, now: datetime) -> bool:
    """Due when no run has happened since the latest slot. A job that never ran is due at once."""
    if last_run is None:
        return True
    if s.kind == "interval":
        return now - last_run >= s.every
    return last_run < latest_slot(s, now)


def parse_time(iso: str) -> datetime:
    d = datetime.fromisoformat(iso)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
