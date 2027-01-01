"""Feature 1, part 1: a missed call gets a text back."""

from datetime import timedelta

from . import booking, clock, outbox
from .db import one
from .phones import is_toll_free, normalize, pretty

REPEAT_HOURS = 4  # several calls in a row get one text


# Played when the text goes out automatically. Also quoted in the registration and on the public page.
TEXTING_NOW = "Sorry we missed your call. We're sending you a text message now, so you can book a visit. Goodbye."


def consent_script(name: str) -> str:
    """Played after a missed call when callers must agree first. Also quoted in the carrier registration."""
    return (f"Sorry we missed your call to {name}. To get text messages from {name} to book and manage a visit, and one "
            "review request after the job, press 1. Message frequency varies. Message and data rates may apply. "
            "Reply STOP to opt out, or HELP for help.")


def save_consent(c, contact_id: int, how: str) -> None:
    c.execute("UPDATE contacts SET consent_at = ?, consent_how = ? WHERE id = ?",
              (clock.iso(clock.now()), how, contact_id))


def must_ask(c, biz, call_sid: str) -> bool:
    """True if this caller has to press 1 before we may text them."""
    call = one(c, "SELECT phone, outcome FROM calls WHERE call_sid = ?", call_sid)
    if (biz["text_consent"] != "press_1" or call is None or call["outcome"] != "ringing" or not call["phone"]
            or is_toll_free(call["phone"]) or call["phone"] in (biz["owner_phone"], biz["business_number"])):
        return False
    contact = one(c, "SELECT opted_out, consent_at FROM contacts WHERE business_id = ? AND phone = ?",
                  biz["id"], call["phone"])
    return contact is None or not (contact["opted_out"] or contact["consent_at"])


def close_forgotten(c) -> None:
    """If Twilio's end-of-call report never came, the caller is still not forgotten."""
    cutoff = clock.iso(clock.now() - timedelta(minutes=10))
    for row in c.execute("SELECT call_sid FROM calls WHERE outcome = 'ringing' AND created_at < ?", (cutoff,)).fetchall():
        mark_missed(c, row["call_sid"])


def record(c, biz, call_sid: str, raw_from: str):
    c.execute(
        """INSERT INTO calls (business_id, call_sid, phone, created_at) VALUES (?, ?, ?, ?)
           ON CONFLICT (call_sid) DO NOTHING""",
        (biz["id"], call_sid, normalize(raw_from), clock.iso(clock.now())),
    )


def mark_answered(c, call_sid: str) -> None:
    c.execute("UPDATE calls SET outcome = 'answered' WHERE call_sid = ? AND outcome = 'ringing'", (call_sid,))


def was_texted(c, call_sid: str) -> bool:
    row = one(c, "SELECT follow_up FROM calls WHERE call_sid = ?", call_sid)
    return row is not None and row["follow_up"] == "Texted"


def was_answered(c, call_sid: str) -> bool:
    row = one(c, "SELECT outcome FROM calls WHERE call_sid = ?", call_sid)
    return row is not None and row["outcome"] == "answered"


def mark_missed(c, call_sid: str, agreed: bool = False) -> None:
    """Safe to call more than once: only the first time sends anything."""
    cur = c.execute("UPDATE calls SET outcome = 'missed' WHERE call_sid = ? AND outcome = 'ringing'", (call_sid,))
    if cur.rowcount == 0:
        return
    call = one(c, "SELECT * FROM calls WHERE call_sid = ?", call_sid)
    biz = one(c, "SELECT * FROM businesses WHERE id = ?", call["business_id"])
    c.execute("UPDATE calls SET follow_up = ? WHERE id = ?", (_text_back(c, biz, call, agreed), call["id"]))


def _text_back(c, biz, call, agreed) -> str:
    phone = call["phone"]
    if phone is None:
        return "Hidden or non-US number, can't text"
    if phone in (biz["owner_phone"], biz["business_number"]):
        return "Owner's own number"
    if is_toll_free(phone):
        return "Toll-free number, not texted"
    contact = booking.get_contact(c, biz, phone)
    if contact["opted_out"]:
        outbox.to_owner(c, biz, f"Missed call from {pretty(phone)}. They opted out of texts, so please call them back.",
                        dedupe=f"optedout-call:{call['id']}")
        return "Opted out, owner told to call"
    if agreed:
        save_consent(c, contact["id"], f"Pressed 1 on call {call['call_sid']}")
    elif biz["text_consent"] == "press_1" and not contact["consent_at"]:
        outbox.to_owner(c, biz, f"Missed call from {pretty(phone)}. They didn't ask for a text, so please call them back.",
                        dedupe=f"noconsent:{contact['id']}:{clock.iso(clock.now())[:10]}")
        return "Didn't press 1, owner told to call"
    since = clock.iso(clock.now() - timedelta(hours=REPEAT_HOURS))
    # A call after a visit was finished or called off is a new enquiry, so that one is answered.
    if one(c, """SELECT 1 FROM messages m WHERE contact_id = ? AND kind = 'missed_call' AND created_at > ?
                 AND status NOT IN ('failed', 'unknown', 'dropped') AND NOT EXISTS
                 (SELECT 1 FROM appointments a WHERE a.contact_id = m.contact_id AND a.status != 'booked'
                  AND a.created_at >= m.created_at)""", contact["id"], since):
        return "Already texted for an earlier call"
    booking.greet_missed_caller(c, biz, contact, dedupe=f"missed:{call['call_sid']}")
    return "Texted"
