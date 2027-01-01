"""Current time. The simulator can skip ahead; live mode never does."""

from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

_offset = timedelta(0)


def now() -> datetime:
    return (datetime.now(timezone.utc) + _offset).replace(microsecond=0)


def skip_to(target: datetime) -> None:
    global _offset
    ahead = target - now()
    if ahead > timedelta(0):
        _offset += ahead


def reset() -> None:
    global _offset
    _offset = timedelta(0)


def iso(dt: datetime) -> str:
    """UTC text that sorts in time order."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def polite_time(dt: datetime, tz_name: str, start_hour: int = 9, end_hour: int = 20) -> datetime:
    """dt itself if it is between 9 AM and 8 PM local time, else the next 9 AM."""
    tz = ZoneInfo(tz_name)
    local = dt.astimezone(tz)
    if start_hour <= local.hour < end_hour:
        return dt
    day = local.date() if local.hour < start_hour else local.date() + timedelta(days=1)
    return datetime.combine(day, time(start_hour), tz).astimezone(timezone.utc)
