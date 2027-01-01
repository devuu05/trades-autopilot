from datetime import datetime, timezone

import pytest

from app import booking, calls, clock, outbox, owner
from app.db import Database, many, one
from app.provider import SendResult, Simulator

# Monday Jan 4 2027, 10:00 AM in New York
MONDAY_10AM = datetime(2027, 1, 4, 15, 0, tzinfo=timezone.utc)
OWNER, BIZ, MARIA, DAVE, LANDLINE = "+13055550111", "+13055550100", "+13055550123", "+13055550177", "+13055550199"


class World:
    """A business, a pretend phone network, and a clock we control."""

    def __init__(self, db):
        self.db, self.sender, self.n = db, Simulator(), 0
        with db.tx() as c:
            c.execute("""INSERT INTO businesses (name, timezone, business_number, owner_phone, review_url)
                         VALUES ('Joe''s Plumbing', 'America/New_York', ?, ?, 'https://g.page/r/abc/review')""", (BIZ, OWNER))

    def biz(self, c):
        return one(c, "SELECT * FROM businesses WHERE id = 1")

    def set_biz(self, **values):
        with self.db.tx() as c:
            for key, value in values.items():
                c.execute(f"UPDATE businesses SET {key} = ? WHERE id = 1", (value,))

    def tick(self):
        from app.web import tick
        tick(self.db, self.sender)

    def missed_call(self, phone=MARIA, sid=None):
        self.n += 1
        with self.db.tx() as c:
            sid = sid or f"CA{self.n}"
            calls.record(c, self.biz(c), sid, phone)
            calls.mark_missed(c, sid)
        self.tick()

    def text(self, body, phone=MARIA, sid=None):
        self.n += 1
        with self.db.tx() as c:
            biz = self.biz(c)
            contact = None if phone == OWNER else booking.get_contact(c, biz, phone)
            if outbox.record_inbound(c, biz, contact, phone, body, sid or f"SM{self.n}"):
                if contact is None:
                    owner.handle_text(c, biz, body)
                else:
                    booking.handle_text(c, biz, contact, body)
        self.tick()

    def rows(self, sql, *args):
        with self.db.tx() as c:
            return many(c, sql, *args)

    def sent(self, phone=MARIA):
        return [r["body"] for r in self.rows(
            "SELECT body FROM messages WHERE direction = 'out' AND phone = ? AND status IN ('sent', 'delivered') ORDER BY id", phone)]

    def last(self, phone=MARIA):
        return self.sent(phone)[-1]

    def visits(self, status="booked"):
        return self.rows("SELECT * FROM appointments WHERE status = ? ORDER BY starts_at", status)


@pytest.fixture
def at(monkeypatch):
    current = {"now": MONDAY_10AM}
    monkeypatch.setattr(clock, "now", lambda: current["now"])

    def move(dt):
        current["now"] = dt
    return move


@pytest.fixture
def world(tmp_path, at):
    return World(Database(str(tmp_path / "test.db")))


class Scripted:
    """Returns the given results in order, then succeeds."""

    def __init__(self, *results):
        self.results, self.calls = list(results), []

    def send(self, sender, to, body, message_id):
        self.calls.append((to, body))
        return self.results.pop(0) if self.results else SendResult("sent", sid=f"OK{len(self.calls)}")
