"""Texts from the business owner: DONE, NO, LIST and BLOCK."""

import re
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from . import booking, clock, outbox, reviews, slots, timeparse
from .db import many, one
from .phones import normalize

COMMANDS = ("Commands:\nDONE 12 - job 12 is finished\nNO 12 - job 12 didn't happen\n"
            "DONE 305-555-0123 Maria - finished a job we didn't book (only if they agreed to a text)\nLIST - next visits\n"
            "BLOCK FRI or BLOCK FRI 2PM - keep time free")


def handle_text(c, biz, text: str) -> None:
    upper = re.sub(r"\s+", " ", text.strip().upper())
    bare = upper.strip(" .!")
    if bare in booking.STOP_WORDS:
        c.execute("UPDATE businesses SET owner_opted_out = 1 WHERE id = ?", (biz["id"],))
        return
    if bare in booking.START_WORDS or (bare == "YES" and biz["owner_opted_out"]):
        c.execute("UPDATE businesses SET owner_opted_out = 0 WHERE id = ?", (biz["id"],))
        return
    if bare in booking.TWILIO_ANSWERS:
        return
    outbox.to_owner(c, biz, _reply(c, biz, text.strip(), bare))


def _reply(c, biz, text, bare) -> str:
    m = re.fullmatch(r"(Y|YES|DONE|N|NO)(?: #?(\d{1,6}))?", bare)
    if m:
        return _close_job(c, biz, m.group(1) in ("Y", "YES", "DONE"), m.group(2))
    m = re.fullmatch(r"done[ :]+(\+?[\d\s().-]{10,20})(.*)", text, re.IGNORECASE | re.DOTALL)
    if m:
        phone = normalize(m.group(1))
        if phone is None:
            return "That doesn't look like a US phone number. Try: DONE 305-555-0123 Maria"
        if phone == biz["owner_phone"]:
            return "That's your own number. Send the customer's number, like: DONE 305-555-0123 Maria"
        return reviews.walk_in(c, biz, phone, re.sub(r"[^\w .'-]", "", m.group(2)).strip())
    if bare == "LIST":
        return _list(c, biz)
    if bare.startswith("BLOCK"):
        return _block(c, biz, bare[5:])
    return COMMANDS


def _close_job(c, biz, done: bool, number) -> str:
    now = clock.iso(clock.now())
    if number:
        appt = one(c, "SELECT * FROM appointments WHERE id = ? AND business_id = ?", int(number), biz["id"])
        if appt is None:
            return f"There is no job {number}. Reply LIST to see your visits."
        if appt["status"] != "booked":
            return f"Job {number} is already closed."
        if appt["starts_at"] > now:
            return f"Job {number} isn't until {slots.appointment_label(appt, biz)}."
    else:
        waiting = many(c, """SELECT a.*, k.phone, k.name FROM appointments a JOIN contacts k ON k.id = a.contact_id
                             WHERE a.business_id = ? AND a.status = 'booked' AND a.starts_at <= ?
                             ORDER BY a.starts_at""", biz["id"], now)
        if not waiting:
            return "No jobs are waiting to be closed. For a job we didn't book, reply: DONE 305-555-0123 Maria"
        if len(waiting) > 1:
            word = "DONE" if done else "NO"
            return "Which job?\n" + "\n".join(
                f"{word} {a['id']} - {booking.who(a)}, {slots.appointment_label(a, biz)}" for a in waiting[:6])
        appt = waiting[0]
    if done:
        return reviews.complete_job(c, biz, appt)
    c.execute("UPDATE appointments SET status = 'not_done' WHERE id = ?", (appt["id"],))
    return f"OK, job {appt['id']} is closed without a review request."


def _list(c, biz) -> str:
    rows = many(c, """SELECT a.*, k.phone, k.name FROM appointments a JOIN contacts k ON k.id = a.contact_id
                      WHERE a.business_id = ? AND a.status = 'booked' AND a.ends_at > ? ORDER BY a.starts_at LIMIT 5""",
                biz["id"], clock.iso(clock.now()))
    if not rows:
        return "No visits are booked."
    return "Next visits:\n" + "\n".join(
        f"{a['id']}: {slots.appointment_label(a, biz)}, {booking.who(a)}" for a in rows)


def _block(c, biz, when: str) -> str:
    tz = ZoneInfo(biz["timezone"])
    day = timeparse.parse_day(when, clock.now().astimezone(tz).date())
    if day is None:
        return "Which day? Try: BLOCK FRI, BLOCK FRI 2PM or BLOCK 1/15"
    at = timeparse.parse_clock(when)
    if at is not None:
        start = datetime.combine(day, time(int(at), round(at % 1 * 60)), tz)
        end = (start.astimezone(timezone.utc) + timedelta(minutes=biz["slot_minutes"]))
        name = slots.label(start, end, biz["timezone"])
    else:
        start = datetime.combine(day, time(0), tz)
        end = datetime.combine(day + timedelta(days=1), time(0), tz)
        name = f"all of {day:%a %b} {day.day}"
    return add_block(c, biz, start, end, name)


def add_block(c, biz, start, end, name) -> str:
    s, e = clock.iso(start), clock.iso(end)
    c.execute("INSERT INTO blocks (business_id, starts_at, ends_at) VALUES (?, ?, ?)", (biz["id"], s, e))
    clash = one(c, """SELECT COUNT(*) AS n FROM appointments WHERE business_id = ? AND status = 'booked'
                      AND starts_at < ? AND ends_at > ?""", biz["id"], e, s)["n"]
    note = f" {clash} visit(s) already booked then are still on." if clash else ""
    return f"Blocked {name}. No new bookings will be taken then.{note}"
