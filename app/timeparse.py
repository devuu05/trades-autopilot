"""Understand 'tomorrow morning', 'Thursday 2pm', 'Jan 5' or '1/5' (US month/day)."""

import re
from datetime import date, timedelta

WEEKDAYS = {"monday": 0, "mon": 0, "tuesday": 1, "tue": 1, "tues": 1, "wednesday": 2, "wed": 2, "weds": 2,
            "thursday": 3, "thu": 3, "thur": 3, "thurs": 3, "friday": 4, "fri": 4, "saturday": 5, "sat": 5,
            "sunday": 6, "sun": 6}
MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}


def _month_day(today: date, month: int, day: int):
    for year in (today.year, today.year + 1):
        try:
            found = date(year, month, day)
        except ValueError:
            continue
        if found >= today:
            return found
    return None


def parse_day(text: str, today: date):
    t = text.lower()
    if re.search(r"\b(tomorrow|tmrw|tmr|tomorow|tommorow|tommorrow)\b", t):
        return today + timedelta(days=1)
    if re.search(r"\b(today|tonight|asap)\b", t):
        return today
    m = re.search(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b", t)
    if m:
        return _month_day(today, MONTHS[m.group(1)], int(m.group(2)))
    m = re.search(r"(?<![\d/])(\d{1,2})/(\d{1,2})(?:/\d{2,4})?(?![\d/])", t)
    if m and 1 <= int(m.group(1)) <= 12:
        return _month_day(today, int(m.group(1)), int(m.group(2)))
    m = re.search(r"\b(next\s+)?(" + "|".join(sorted(WEEKDAYS, key=len, reverse=True)) + r")\b", t)
    if m:
        ahead = (WEEKDAYS[m.group(2)] - today.weekday()) % 7
        if m.group(1) and ahead == 0:
            ahead = 7
        return today + timedelta(days=ahead)
    return None


def parse_clock(text: str):
    """An exact local hour such as 14.0 for '2pm', or None."""
    m = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm|a\.m|p\.m)\b", text.lower())
    if not m or not 1 <= int(m.group(1)) <= 12 or int(m.group(2) or 0) > 59:
        return None
    return int(m.group(1)) % 12 + (12 if m.group(3).startswith("p") else 0) + int(m.group(2) or 0) / 60


def parse_hours(text: str, slot_hours: float = 2):
    """A (from, to) range of start hours that suits the text, or None."""
    at = parse_clock(text)
    if at is not None:
        return (at - slot_hours + 0.01, at + 0.01)  # the visit window that contains that time
    t = text.lower()
    if re.search(r"\bmornings?\b", t):
        return (0, 12)
    if re.search(r"\bafternoons?\b", t):
        return (12, 17)
    if re.search(r"\b(evenings?|tonight)\b", t):
        return (16, 24)
    return None
