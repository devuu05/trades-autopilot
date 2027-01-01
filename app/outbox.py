"""Outgoing texts. They are saved first, then sent by the worker, so none are lost or doubled."""

from datetime import timedelta

from . import clock
from .db import one
from .phones import pretty

RETRY_SECONDS = [10, 30, 120, 600]
# If one of these never arrives, a lead could be lost, so the owner is told to call.
LEAD_KINDS = {"missed_call", "offer", "confirm"}
RANK = {"queued": 0, "sending": 1, "unknown": 1, "sent": 2, "delivered": 3, "failed": 3}


def enqueue(c, biz, phone, body, kind, contact=None, send_after=None, dedupe=None):
    """Queue a text. Returns its id, or None if it must not be sent (opted out or duplicate)."""
    if contact is not None:
        fresh = one(c, "SELECT opted_out FROM contacts WHERE id = ?", contact["id"])
        if fresh["opted_out"]:
            return None
    now = clock.now()
    cur = c.execute(
        """INSERT INTO messages (business_id, contact_id, direction, phone, body, kind, status,
                                 send_after, dedupe_key, created_at)
           VALUES (?, ?, 'out', ?, ?, ?, 'queued', ?, ?, ?) ON CONFLICT (dedupe_key) DO NOTHING""",
        (biz["id"], contact["id"] if contact is not None else None, phone, body, kind,
         clock.iso(send_after or now), dedupe, clock.iso(now)),
    )
    return cur.lastrowid if cur.rowcount else None


def to_contact(c, biz, contact, body, kind, send_after=None, dedupe=None):
    return enqueue(c, biz, contact["phone"], body, kind, contact, send_after, dedupe)


def to_owner(c, biz, body, dedupe=None):
    return enqueue(c, biz, biz["owner_phone"], body, "owner", None, None, dedupe)


def record_inbound(c, biz, contact, phone, body, sid) -> bool:
    """False if this exact text was already handled."""
    cur = c.execute(
        """INSERT INTO messages (business_id, contact_id, direction, phone, body, kind, status, provider_sid, created_at)
           VALUES (?, ?, 'in', ?, ?, 'inbound', 'received', ?, ?) ON CONFLICT (provider_sid) DO NOTHING""",
        (biz["id"], contact["id"] if contact is not None else None, phone, body, sid, clock.iso(clock.now())),
    )
    return cur.rowcount == 1


def opt_out(c, contact_id: int) -> None:
    c.execute("UPDATE contacts SET opted_out = 1, state = 'idle', offers = '[]', consent_at = NULL, consent_how = '' WHERE id = ?", (contact_id,))
    c.execute("UPDATE messages SET status = 'dropped', error = 'Opted out' WHERE contact_id = ? AND status = 'queued'",
              (contact_id,))


def _failed(c, msg, error, code, status="failed"):
    c.execute("UPDATE messages SET status = ?, error = ? WHERE id = ?",
              (status, f"{error} ({code})" if code else error, msg["id"]))
    if code == "21610":  # Twilio says this person replied STOP
        if msg["contact_id"]:
            opt_out(c, msg["contact_id"])
        else:
            c.execute("UPDATE businesses SET owner_opted_out = 1 WHERE id = ?", (msg["business_id"],))
    if msg["kind"] == "missed_call":
        c.execute("UPDATE calls SET follow_up = 'Text not delivered, owner told to call' WHERE call_sid = ?",
                  ((msg["dedupe_key"] or "").removeprefix("missed:"),))
    if msg["contact_id"] and msg["kind"] in LEAD_KINDS:
        biz = one(c, "SELECT * FROM businesses WHERE id = ?", msg["business_id"])
        to_owner(c, biz, f"We couldn't text {pretty(msg['phone'])}, it may be a landline. "
                         "Please call them back so you don't lose the job.", dedupe=f"undelivered:{msg['id']}")


def send_due(db, provider) -> int:
    """Send everything that is due. Returns how many texts were attempted."""
    count = 0
    while True:
        with db.tx() as c:
            now = clock.now()
            msg = one(c, """SELECT m.*, b.business_number, b.active FROM messages m
                            JOIN businesses b ON b.id = m.business_id
                            WHERE m.status = 'queued' AND m.send_after <= ? AND b.active = 1
                            ORDER BY m.send_after, m.id LIMIT 1""", clock.iso(now))
            if msg is None:
                return count
            c.execute("UPDATE messages SET status = 'sending', attempts = attempts + 1, claimed_at = ? WHERE id = ?",
                      (clock.iso(now), msg["id"]))
        result = provider.send(msg["business_number"], msg["phone"], msg["body"], msg["id"])
        count += 1
        with db.tx() as c:
            if result.outcome == "sent":
                c.execute("UPDATE messages SET provider_sid = ? WHERE id = ?", (result.sid, msg["id"]))
                _advance(c, msg["id"], result.status)
            elif result.outcome == "retry" and msg["attempts"] < len(RETRY_SECONDS):
                later = clock.now() + timedelta(seconds=RETRY_SECONDS[msg["attempts"]])
                c.execute("UPDATE messages SET status = 'queued', send_after = ?, error = ? WHERE id = ?",
                          (clock.iso(later), result.error, msg["id"]))
            else:
                status = "unknown" if result.outcome == "unknown" else "failed"
                _failed(c, msg, result.error, result.error_code, status)


def _advance(c, message_id, status):
    """Move a status forward only: a late 'sent' must not overwrite 'delivered'."""
    current = one(c, "SELECT status FROM messages WHERE id = ?", message_id)
    if current and RANK[status] > RANK.get(current["status"], 9):
        c.execute("UPDATE messages SET status = ? WHERE id = ?", (status, message_id))


def delivery_report(c, message_id: int, sid: str, status: str, code: str) -> None:
    """Twilio's delivery update for a text we sent."""
    msg = one(c, "SELECT * FROM messages WHERE id = ? AND direction = 'out'", message_id)
    if msg is None or (msg["provider_sid"] and msg["provider_sid"] != sid):
        return
    if status in ("sent", "delivered"):
        _advance(c, message_id, status)
    elif status in ("failed", "undelivered") and msg["status"] not in ("failed", "delivered"):
        _failed(c, msg, "Not delivered", code)


def recover_stuck(c) -> None:
    """Texts caught mid-send by a crash may have gone out, so they are flagged and not resent."""
    cutoff = clock.iso(clock.now() - timedelta(minutes=2))
    for msg in c.execute("SELECT * FROM messages WHERE status = 'sending' AND claimed_at < ?", (cutoff,)).fetchall():
        _failed(c, msg, "Interrupted while sending", "", "unknown")
