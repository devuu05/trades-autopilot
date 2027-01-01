"""Feature 1, part 2: the customer books, moves or cancels a visit by text."""

import json
import re
from datetime import timedelta
from zoneinfo import ZoneInfo

from . import clock, outbox, slots, timeparse
from .db import one
from .phones import pretty

# Keywords Twilio itself treats as opt-out. CANCEL is one of them, so our texts never ask for it.
STOP_WORDS = {"STOP", "STOPALL", "STOP ALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT", "REVOKE", "OPTOUT", "OPT OUT"}
START_WORDS = {"START", "UNSTOP"}
TWILIO_ANSWERS = {"HELP", "INFO"}
SMALL_TALK = {"OK", "OKAY", "K", "KK", "THANKS", "THANK YOU", "THANK U", "THX", "TY", "GREAT", "PERFECT", "COOL",
              "GOT IT", "SOUNDS GOOD", "OK THANKS", "OK THANK YOU", "GREAT THANKS", "SEE YOU THEN"}
OFFER_HOURS = 48  # a number reply to an older list gets a fresh list
WORD_NUMBERS = {"ONE": 1, "TWO": 2, "THREE": 3}


def get_contact(c, biz, phone: str):
    c.execute("""INSERT INTO contacts (business_id, phone, created_at) VALUES (?, ?, ?)
                 ON CONFLICT (business_id, phone) DO NOTHING""", (biz["id"], phone, clock.iso(clock.now())))
    return one(c, "SELECT * FROM contacts WHERE business_id = ? AND phone = ?", biz["id"], phone)


def who(contact) -> str:
    return f"{contact['name']} {pretty(contact['phone'])}".strip()


def upcoming(c, contact):
    return one(c, """SELECT * FROM appointments WHERE contact_id = ? AND status = 'booked' AND ends_at > ?
                     ORDER BY starts_at LIMIT 1""", contact["id"], clock.iso(clock.now()))


def _set_state(c, contact, state, offers=()):
    c.execute("UPDATE contacts SET state = ?, offers = ?, offered_at = ? WHERE id = ?",
              (state, json.dumps([clock.iso(s) for s, _ in offers]), clock.iso(clock.now()), contact["id"]))


def _offer(c, biz, contact, intro, found, state, kind="offer", closing="", dedupe=None):
    _set_state(c, contact, state, found)
    lines = [intro] + [f"{i}) {slots.label(s, e, biz['timezone'])}" for i, (s, e) in enumerate(found, start=1)]
    lines.append(("Reply 1" if len(found) == 1 else f"Reply 1-{len(found)}") + " to book, or MORE for other times."
                 + closing)
    outbox.to_contact(c, biz, contact, "\n".join(lines), kind, dedupe=dedupe)


def _next_slots(c, biz, after=None, ignore=None):
    found = slots.open_slots(c, biz, clock.now(), after=after, ignore_appointment=ignore)
    return slots.pick(found, biz["timezone"])


def greet_missed_caller(c, biz, contact, dedupe):
    name = biz["name"]
    booked = upcoming(c, contact)
    if booked:
        when = slots.appointment_label(booked, biz)
        outbox.to_contact(c, biz, contact,
                          f"Hi, this is {name}. Sorry we missed your call! Your visit is booked for {when}. Reply CHANGE "
                          "for another time, X to call it off, or text us your question. Reply STOP to opt out.",
                          "missed_call", dedupe=dedupe)
        return
    found = _next_slots(c, biz)
    if not found:
        _set_state(c, contact, "idle")
        outbox.to_contact(c, biz, contact,
                          f"Hi, this is {name}. Sorry we missed your call! Reply with your name and what you need, and "
                          "we'll get back to you. Reply STOP to opt out.", "missed_call", dedupe=dedupe)
        return
    _offer(c, biz, contact, f"Hi, this is {name}. Sorry we missed your call! Want to book a visit?", found, "offered",
           kind="missed_call", closing=" Reply STOP to opt out.", dedupe=dedupe)


def parse_choice(text: str):
    """'2', '#2', 'option 2', '2 please' -> 2. '2pm' or '2 leaks' -> None."""
    t = re.sub(r"[^A-Z0-9# ]", " ", text.upper())
    t = re.sub(r"\s+", " ", t).strip()
    m = re.fullmatch(r"(?:OPTION |NUMBER |NO |BOOK )?#? ?(\d|ONE|TWO|THREE)(?: (?:PLEASE|PLS|THANKS|THANK YOU|WORKS))?", t)
    if not m:
        return None
    return WORD_NUMBERS.get(m.group(1)) or int(m.group(1))


def handle_text(c, biz, contact, text: str) -> None:
    """One text from a customer."""
    now = clock.now()
    words = re.sub(r"[^A-Z0-9 ]", " ", text.upper())
    keyword = re.sub(r"\s+", " ", words).strip()
    booked = upcoming(c, contact)

    if keyword in STOP_WORDS:
        _opted_out(c, biz, contact, booked, keyword)
        return
    if keyword in START_WORDS or (contact["opted_out"] and keyword == "YES"):
        c.execute("UPDATE contacts SET opted_out = 0, consent_at = ?, consent_how = ? WHERE id = ?",
                  (clock.iso(now), f"Texted {keyword}", contact["id"]))
        return  # Twilio sends the confirmation
    if contact["opted_out"]:
        _tell_owner(c, biz, contact, text, " They opted out of texts, so please call.")
        return
    if keyword in TWILIO_ANSWERS:
        return

    if keyword == "X":
        if booked:
            cancel(c, biz, contact, booked)
        else:
            outbox.to_contact(c, biz, contact, "You have no visit booked right now. Reply MORE to see open times.",
                              "confirm")
        return
    if booked and contact["state"] != "details" and re.search(r"\bCANCEL\b", words):
        outbox.to_contact(c, biz, contact, "Do you want to call off your visit on "
                          f"{slots.appointment_label(booked, biz)}? Reply X to call it off or CHANGE to move it.", "confirm")
        return
    choosing = contact["state"] in ("offered", "rescheduling")
    if booked and (keyword == "CHANGE" or "RESCHEDUL" in keyword or (keyword == "MORE" and not choosing)):
        found = _next_slots(c, biz, ignore=booked["id"])
        if found:
            _offer(c, biz, contact, "No problem. Which time is better?", found, "rescheduling")
        else:
            _tell_owner(c, biz, contact, text, " They want to move their visit, but no times are open.")
            _acknowledge(c, biz, contact)
        return

    choice = parse_choice(text)
    if choice is not None and choosing:
        _choose(c, biz, contact, choice, booked)
        return
    if choice is not None and booked:
        outbox.to_contact(c, biz, contact, f"You're booked for {slots.appointment_label(booked, biz)}. "
                          "Reply CHANGE for another time or X to call it off.", "confirm")
        return
    if keyword in SMALL_TALK:
        return
    if contact["state"] == "details" and booked:
        _save_details(c, biz, contact, booked, text)
        return
    if (keyword in ("MORE", "CHANGE") or choice is not None) and (choosing or not booked):
        _more(c, biz, contact, booked)
        return
    if choosing or not booked:
        if _offer_requested_time(c, biz, contact, text, booked):
            if len(keyword.split()) > 6:  # more than just a time: the owner should see it too
                _tell_owner(c, biz, contact, text)
            return

    _tell_owner(c, biz, contact, text)
    if choosing or booked or _recent_job(c, contact, now):
        _acknowledge(c, biz, contact, " To book, reply with a number from the list, or MORE." if choosing else "")
        return
    found = _next_slots(c, biz)
    if found:
        _offer(c, biz, contact, f"Thanks for texting {biz['name']}, we've got your message. Want to book a visit?",
               found, "offered", closing=" Reply STOP to opt out.")
    else:
        _acknowledge(c, biz, contact)


def _opted_out(c, biz, contact, booked, keyword):
    outbox.opt_out(c, contact["id"])
    if not booked:
        return
    when = slots.appointment_label(booked, biz)
    if keyword == "CANCEL":
        c.execute("UPDATE appointments SET status = 'cancelled' WHERE id = ?", (booked["id"],))
        outbox.to_owner(c, biz, f"Cancelled: {who(contact)}, {when}. They also can't get our texts now.")
    else:
        outbox.to_owner(c, biz, f"{who(contact)} opted out of texts. Their visit on {when} is still booked. "
                                "Please call to confirm it.")


def _tell_owner(c, biz, contact, text, extra=""):
    outbox.to_owner(c, biz, f"Text from {who(contact)}: {text.strip()[:600]}{extra}")


def _acknowledge(c, biz, contact, extra=""):
    """At most one 'passed it on' reply an hour, so we never ping-pong."""
    since = clock.iso(clock.now() - timedelta(hours=1))
    if not one(c, "SELECT 1 FROM messages WHERE contact_id = ? AND kind = 'ack' AND created_at > ?", contact["id"], since):
        outbox.to_contact(c, biz, contact, f"Thanks, we've passed your message to {biz['name']}.{extra}", "ack")


def _recent_job(c, contact, now) -> bool:
    return one(c, """SELECT 1 FROM appointments WHERE contact_id = ? AND status IN ('done', 'booked') AND ends_at > ?""",
               contact["id"], clock.iso(now - timedelta(days=14))) is not None


def _more(c, biz, contact, booked):
    offers = json.loads(contact["offers"])
    after = clock.parse(offers[-1]) if offers else None
    ignore = booked["id"] if booked else None
    state = "rescheduling" if booked else "offered"
    found = _next_slots(c, biz, after=after, ignore=ignore)
    intro = "Here are more times:"
    if not found:
        found = _next_slots(c, biz, ignore=ignore)
        intro = "That's everything in the next two weeks. The earliest times are:"
    if found:
        _offer(c, biz, contact, intro, found, state)
    else:
        _tell_owner(c, biz, contact, "(wants a visit)", " No times are open in the next two weeks.")
        _acknowledge(c, biz, contact)


def _offer_requested_time(c, biz, contact, text, booked) -> bool:
    now = clock.now()
    today = now.astimezone(ZoneInfo(biz["timezone"])).date()
    day = timeparse.parse_day(text, today)
    hours = timeparse.parse_hours(text, biz["slot_minutes"] / 60)
    if day is None and hours is None:
        return False
    ignore = booked["id"] if booked else None
    state = "rescheduling" if booked else "offered"
    found = slots.open_slots(c, biz, now, day=day, hours=hours, ignore_appointment=ignore)
    intro = "Here's what's open:"
    if not found and day and hours:
        found = slots.open_slots(c, biz, now, day=day, ignore_appointment=ignore)
        intro = "That time isn't open, but these are:"
    if found:
        _offer(c, biz, contact, intro, slots.pick(found, biz["timezone"], per_day=None if day else 1), state)
        return True
    found = _next_slots(c, biz, ignore=ignore)
    if not found:
        return False
    _offer(c, biz, contact, "Sorry, nothing is open then. The next times are:", found, state)
    return True


def _choose(c, biz, contact, choice, booked):
    now = clock.now()
    offers = json.loads(contact["offers"])
    ignore = booked["id"] if booked else None
    state = "rescheduling" if booked else "offered"
    fresh = contact["offered_at"] and clock.parse(contact["offered_at"]) > now - timedelta(hours=OFFER_HOURS)
    if fresh and not 1 <= choice <= len(offers):
        outbox.to_contact(c, biz, contact, f"Please reply with a number from 1 to {len(offers)}, or MORE for other times."
                          if len(offers) > 1 else "Please reply 1 to book that time, or MORE for other times.", "offer")
        return
    still_open = {clock.iso(s): (s, e) for s, e in slots.open_slots(c, biz, now, ignore_appointment=ignore)}
    picked = still_open.get(offers[choice - 1]) if fresh else None
    if picked is None:
        found = _next_slots(c, biz, ignore=ignore)
        if found:
            _offer(c, biz, contact, "Sorry, that time is no longer open. The next times are:", found, state)
        else:
            _tell_owner(c, biz, contact, "(wants a visit)", " No times are open in the next two weeks.")
            _acknowledge(c, biz, contact)
        return
    start, end = picked
    when = slots.label(start, end, biz["timezone"])
    if booked:
        old = slots.appointment_label(booked, biz)
        c.execute("UPDATE appointments SET starts_at = ?, ends_at = ? WHERE id = ?",
                  (clock.iso(start), clock.iso(end), booked["id"]))
        _set_state(c, contact, "idle" if booked["details"] else "details")
        outbox.to_contact(c, biz, contact, f"Done, your visit is moved to {when}. See you then!", "confirm")
        outbox.to_owner(c, biz, f"Moved: {who(contact)}, from {old} to {when}.")
        return
    c.execute("""INSERT INTO appointments (business_id, contact_id, starts_at, ends_at, created_at)
                 VALUES (?, ?, ?, ?, ?)""",
              (biz["id"], contact["id"], clock.iso(start), clock.iso(end), clock.iso(now)))
    _set_state(c, contact, "details")
    outbox.to_contact(c, biz, contact, f"You're booked with {biz['name']} for {when}. Please reply with your name, "
                      "address and what needs fixing.", "confirm")
    outbox.to_owner(c, biz, f"New booking: {who(contact)}, {when}. We've asked for their address and the problem.")


def _save_details(c, biz, contact, booked, text):
    c.execute("UPDATE appointments SET details = ? WHERE id = ?", (text.strip()[:1000], booked["id"]))
    _set_state(c, contact, "idle")
    when = slots.appointment_label(booked, biz)
    outbox.to_contact(c, biz, contact, f"Got it, thank you. See you {when}. Reply CHANGE for another time or X to call "
                      "it off.", "confirm")
    outbox.to_owner(c, biz, f"Details for {when}, {who(contact)}: {text.strip()[:600]}")


def erase(c, biz, contact) -> None:
    """Delete what we hold about a customer. An opt-out is kept, so they are never texted by mistake."""
    c.execute("DELETE FROM messages WHERE contact_id = ?", (contact["id"],))
    c.execute("DELETE FROM messages WHERE business_id = ? AND contact_id IS NULL AND (instr(body, ?) OR instr(body, ?))",
              (biz["id"], pretty(contact["phone"]), contact["phone"][2:]))
    c.execute("DELETE FROM appointments WHERE contact_id = ?", (contact["id"],))
    c.execute("DELETE FROM calls WHERE business_id = ? AND phone = ?", (biz["id"], contact["phone"]))
    if contact["opted_out"]:
        c.execute("UPDATE contacts SET name = '', offers = '[]', state = 'idle' WHERE id = ?", (contact["id"],))
    else:
        c.execute("DELETE FROM contacts WHERE id = ?", (contact["id"],))


def cancel(c, biz, contact, appt, by_owner=False):
    cur = c.execute("UPDATE appointments SET status = 'cancelled' WHERE id = ? AND status = 'booked'", (appt["id"],))
    if cur.rowcount == 0:
        return
    _set_state(c, contact, "idle")
    when = slots.appointment_label(appt, biz)
    if by_owner:
        outbox.to_contact(c, biz, contact, f"Hi, this is {biz['name']}. We're sorry, we have to cancel your visit on "
                          f"{when}. Reply MORE to pick another time.", "confirm")
    else:
        outbox.to_contact(c, biz, contact, f"Your visit on {when} is called off. Reply MORE any time to book again.",
                          "confirm")
        outbox.to_owner(c, biz, f"Cancelled: {who(contact)}, {when}. That time is open again.")
