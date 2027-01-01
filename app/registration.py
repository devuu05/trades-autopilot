"""Everything Twilio's A2P 10DLC form asks for, written from how this app really behaves.

Sample texts are produced by running the real booking and review code on a throwaway database,
so they can't drift away from what customers receive.
"""

import re
import tempfile
from datetime import timedelta
from pathlib import Path

from . import booking, calls, clock, owner, reviews
from .db import Database, many, one

POLICY_DATE = "January 1, 2027"
DETAILS = {"legal_name": "Legal business name", "address": "Business address", "public_phone": "Public phone number",
           "contact_email": "Contact email", "website": "Website"}
VERBAL_SCRIPT = ("Is it OK if {name} texts you one link to leave us a Google review? Message and data rates may apply, "
                 "and you can reply STOP to opt out.")
COLUMNS = ("name", "timezone", "business_number", "owner_phone", "work_days", "day_start", "day_end", "slot_minutes",
           "notice_minutes", "review_url")


def missing_details(biz) -> list[str]:
    return [label for key, label in DETAILS.items() if not biz[key]]


def links(biz, public_url: str) -> dict:
    base = f"{public_url}/p/{biz['slug']}"
    return {"privacy": biz["privacy_url"] or f"{base}/privacy", "terms": biz["terms_url"] or f"{base}/terms",
            "consent": f"{base}/texting"}


def sample_texts(biz) -> list[dict]:
    """One booking and one review, run for real, with the changing parts shown in [brackets]."""
    customer = "+12025550143"
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        db = Database(str(Path(folder) / "samples.db"))
        with db.tx() as c:
            c.execute(f"INSERT INTO businesses ({', '.join(COLUMNS)}) VALUES ({', '.join('?' * len(COLUMNS))})",
                      tuple(biz[k] for k in COLUMNS))
            copy = one(c, "SELECT * FROM businesses")
            calls.record(c, copy, "SAMPLE", customer)
            calls.mark_missed(c, "SAMPLE", agreed=True)
            for text in ("1", "[name, address and problem]"):
                booking.handle_text(c, copy, booking.get_contact(c, copy, customer), text)
            reviews.complete_job(c, copy, one(c, "SELECT * FROM appointments"))
            rows = many(c, "SELECT kind, body FROM messages WHERE direction = 'out' ORDER BY id")
    bodies = [(r["kind"], _bracket(r["body"])) for r in rows]
    customer_texts = [b for kind, b in bodies if kind != "owner"]
    alert = next(b for kind, b in bodies if kind == "owner")
    titles = ["After a missed call", "Booking confirmed", "Details received", "After the job"]
    return [{"title": t, "body": b} for t, b in zip(titles, customer_texts)] + [
        {"title": "Alert to the business owner", "body": alert}]


def _bracket(body: str) -> str:
    body = re.sub(r"[A-Z][a-z]{2} [A-Z][a-z]{2} \d{1,2}, [\d:]+ [AP]M-[\d:]+ [AP]M", "[day and time]", body)
    return body.replace("(202) 555-0143", "[customer phone]")


def answers(biz, public_url: str) -> dict:
    """These must describe what the app does with the current setting: a false answer can end the registration."""
    name, url = biz["name"], links(biz, public_url)
    if biz["text_consent"] == "press_1":
        callers = f"who called {name} and agreed to be texted"
        by_phone = (f"a recorded message says: \"{calls.consent_script(name)}\" Only callers who press 1 are texted. Callers "
                    "who don't press 1 get no text. The time, phone number and key press are saved as the record of consent. ")
    else:
        callers = f"who called {name} and could not be answered"
        by_phone = (f"a recorded message says: \"{calls.TEXTING_NOW}\" We then text the number that called, in reply to that "
                    "call. The caller is told about the text but is not asked to press a key. Several calls in a row get one "
                    "text. The first text names the business and says how to opt out. The time and phone number of the call "
                    "are saved. ")
    description = (
        f"{name} is a home-service business. This campaign sends texts to its own customers in the United States {callers}, "
        "or who had a job done and agreed to be texted. The texts let a customer book, move "
        "or call off a visit, confirm the visit, and, after the job is finished, ask once for an honest Google review. "
        f"The owner of {name} also gets booking alerts on their own cell phone from the same number. "
        "No promotions, no purchased lists, and nothing is offered in return for a review.")
    flow = (
        f"1) BY PHONE. A customer calls {name}. If nobody answers, {by_phone}"
        f"2) IN PERSON. After finishing a job, {name} asks the customer: \"{VERBAL_SCRIPT.format(name=name)}\" "
        "The customer's number is entered only if they say yes. "
        f"3) BY TEXT. A customer may text {name} first, and we reply to that conversation. "
        f"The owner of {name} agreed to get booking alerts when signing up for this service. "
        f"The full wording is public at {url['consent']}. Consent is not a condition of purchase. "
        "Message frequency varies. Message and data rates may apply. Reply STOP to opt out or HELP for help. "
        f"Privacy policy: {url['privacy']} Terms: {url['terms']}")
    return {"description": description, "flow": flow, "samples": sample_texts(biz), **url}
