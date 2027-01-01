"""Feature 2: after every finished job, ask for an honest Google review.

Every customer gets the same message. We never ask first whether they were happy, because Google bars
asking only satisfied customers, and we never offer anything in return.
"""

from datetime import timedelta
from urllib.parse import urlparse

from . import booking, clock, outbox, slots
from .db import many, one

REPEAT_DAYS = 30  # a customer with several jobs in a month is asked once
GOOGLE_HOSTS = ("g.page", "google.com", "maps.app.goo.gl", "goo.gl")


def valid_review_url(url: str) -> bool:
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and any(host == h or host.endswith("." + h) for h in GOOGLE_HOSTS)


def complete_job(c, biz, appt) -> str:
    """Mark a job done and queue the review request. Returns a short result for the owner."""
    cur = c.execute("UPDATE appointments SET status = 'done' WHERE id = ? AND status = 'booked'", (appt["id"],))
    if cur.rowcount == 0:
        return "That job was already closed."
    return _request_review(c, biz, appt)


def walk_in(c, biz, phone: str, name: str) -> str:
    """A finished job that wasn't booked through us."""
    contact = booking.get_contact(c, biz, phone)
    if name:
        c.execute("UPDATE contacts SET name = ? WHERE id = ?", (name[:60], contact["id"]))
    now = clock.iso(clock.now())
    if not contact["opted_out"] and not contact["consent_at"]:
        c.execute("UPDATE contacts SET consent_at = ?, consent_how = 'Agreed in person, entered by the business' "
                  "WHERE id = ?", (now, contact["id"]))
    cur = c.execute("""INSERT INTO appointments (business_id, contact_id, starts_at, ends_at, status, source, created_at)
                       VALUES (?, ?, ?, ?, 'done', 'walk_in', ?)""", (biz["id"], contact["id"], now, now, now))
    return _request_review(c, biz, one(c, "SELECT * FROM appointments WHERE id = ?", cur.lastrowid))


def _request_review(c, biz, appt) -> str:
    contact = one(c, "SELECT * FROM contacts WHERE id = ?", appt["contact_id"])
    person = booking.who(contact)
    if contact["opted_out"]:
        return f"Job done. {person} opted out of texts, so no review request was sent."
    now = clock.now()
    if one(c, """SELECT 1 FROM messages WHERE contact_id = ? AND kind = 'review' AND created_at > ?
                 AND status NOT IN ('failed', 'dropped')""", contact["id"], clock.iso(now - timedelta(days=REPEAT_DAYS))):
        return f"Job done. {person} was already asked for a review in the last {REPEAT_DAYS} days, so we won't ask again."
    send_at = clock.polite_time(now + timedelta(minutes=biz["review_delay_minutes"]), biz["timezone"])
    hello = f"Hi {contact['name'].split()[0]}" if contact["name"].strip() else "Hi"
    outbox.to_contact(
        c, biz, contact,
        f"{hello}, thanks for choosing {biz['name']}. Would you leave us an honest Google review? It helps your "
        f"neighbors find us: {biz['review_url']} Reply STOP to opt out.",
        "review", send_after=send_at, dedupe=f"review:{appt['id']}")
    return f"Job done. {person} will get the Google review link."


def job_check_time(biz, appt):
    """When to ask the owner whether a job is finished."""
    return clock.polite_time(clock.parse(appt["ends_at"]) + timedelta(minutes=15), biz["timezone"], 8, 20)


def ask_owner_about_finished_jobs(c) -> None:
    """Ask once after the visit, and once more the next day if there's no answer."""
    now = clock.now()
    rows = many(c, "SELECT * FROM appointments WHERE status = 'booked' AND ends_at <= ? ORDER BY starts_at",
                clock.iso(now))
    for appt in rows:
        biz = one(c, "SELECT * FROM businesses WHERE id = ?", appt["business_id"])
        if not biz["active"]:
            continue
        first = job_check_time(biz, appt)
        contact = one(c, "SELECT * FROM contacts WHERE id = ?", appt["contact_id"])
        question = (f"Did you finish the job for {booking.who(contact)} ({slots.appointment_label(appt, biz)})? "
                    f"Reply DONE {appt['id']} and we'll ask them for a Google review, or NO {appt['id']} if it "
                    "didn't happen.")
        if now >= first:
            outbox.to_owner(c, biz, question, dedupe=f"jobcheck:{appt['id']}")
        if now >= clock.polite_time(first + timedelta(hours=20), biz["timezone"], 8, 20):
            outbox.to_owner(c, biz, "Reminder: " + question, dedupe=f"jobcheck2:{appt['id']}")
