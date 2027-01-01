"""Which visit times are open, in the business's own time zone."""

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from . import clock
from .db import many

DAYS_AHEAD = 14


def label(start: datetime, end: datetime, tz_name: str) -> str:
    """'Tue Jan 5, 8 AM-10 AM'"""
    tz = ZoneInfo(tz_name)
    s, e = start.astimezone(tz), end.astimezone(tz)
    return f"{s:%a %b} {s.day}, {_hour(s)}-{_hour(e)}"


def _hour(dt: datetime) -> str:
    minutes = f":{dt.minute:02d}" if dt.minute else ""
    return f"{dt.hour % 12 or 12}{minutes} {'AM' if dt.hour < 12 else 'PM'}"


def appointment_label(appt, biz) -> str:
    return label(clock.parse(appt["starts_at"]), clock.parse(appt["ends_at"]), biz["timezone"])


def open_slots(c, biz, now, after=None, day: date | None = None, hours=None, ignore_appointment=None):
    """Open (start, end) pairs in UTC. `hours` is a (from, to) range of local start hours."""
    tz = ZoneInfo(biz["timezone"])
    length = timedelta(minutes=biz["slot_minutes"])
    earliest = now + timedelta(minutes=biz["notice_minutes"])
    work_days = {int(d) for d in biz["work_days"].split(",") if d != ""}
    today = now.astimezone(tz).date()
    horizon = clock.iso(now + timedelta(days=DAYS_AHEAD + 2))
    busy = [(r["starts_at"], r["ends_at"]) for r in many(
        c, """SELECT starts_at, ends_at FROM appointments
              WHERE business_id = ? AND status = 'booked' AND id IS NOT ? AND ends_at > ? AND starts_at < ?
              UNION ALL SELECT starts_at, ends_at FROM blocks
              WHERE business_id = ? AND ends_at > ? AND starts_at < ?""",
        biz["id"], ignore_appointment, clock.iso(now), horizon, biz["id"], clock.iso(now), horizon)]
    found = []
    for offset in range(DAYS_AHEAD + 1):
        current = today + timedelta(days=offset)
        if current.weekday() not in work_days or (day and current != day):
            continue
        minute = biz["day_start"] * 60
        while minute + biz["slot_minutes"] <= biz["day_end"] * 60:
            local = datetime.combine(current, time(minute // 60, minute % 60), tz)
            minute += biz["slot_minutes"]
            start = local.astimezone(timezone.utc)
            end = start + length
            if start < earliest or (after and start <= after):
                continue
            if hours and not hours[0] <= local.hour + local.minute / 60 < hours[1]:
                continue
            s, e = clock.iso(start), clock.iso(end)
            if any(s < b_end and e > b_start for b_start, b_end in busy):
                continue
            found.append((start, end))
    return found


def pick(slots, tz_name: str, count: int = 3, per_day: int | None = 2):
    """The first few, spread over at least two days so people have a real choice."""
    tz, chosen, used = ZoneInfo(tz_name), [], {}
    for slot in slots:
        day = slot[0].astimezone(tz).date()
        if per_day and used.get(day, 0) >= per_day:
            continue
        used[day] = used.get(day, 0) + 1
        chosen.append(slot)
        if len(chosen) == count:
            break
    return chosen
