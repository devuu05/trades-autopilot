"""SQLite storage. Every change runs in one write-locked transaction."""

import os
import re
import sqlite3
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS businesses (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    timezone TEXT NOT NULL,
    business_number TEXT NOT NULL UNIQUE,      -- the Twilio number
    owner_phone TEXT NOT NULL,
    call_mode TEXT NOT NULL DEFAULT 'forwarded' CHECK (call_mode IN ('forwarded', 'ring_first')),
    ring_seconds INTEGER NOT NULL DEFAULT 15,
    work_days TEXT NOT NULL DEFAULT '0,1,2,3,4',  -- Monday is 0
    day_start INTEGER NOT NULL DEFAULT 8,
    day_end INTEGER NOT NULL DEFAULT 18,
    slot_minutes INTEGER NOT NULL DEFAULT 120,
    notice_minutes INTEGER NOT NULL DEFAULT 120,
    review_url TEXT NOT NULL,
    review_delay_minutes INTEGER NOT NULL DEFAULT 30,
    active INTEGER NOT NULL DEFAULT 1,
    owner_opted_out INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS contacts (
    id INTEGER PRIMARY KEY,
    business_id INTEGER NOT NULL REFERENCES businesses(id),
    phone TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    opted_out INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'idle',         -- idle, offered, rescheduling, details
    offers TEXT NOT NULL DEFAULT '[]',          -- start times last offered, in order
    offered_at TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (business_id, phone)
);
CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY,
    business_id INTEGER NOT NULL REFERENCES businesses(id),
    call_sid TEXT NOT NULL UNIQUE,
    phone TEXT,
    outcome TEXT NOT NULL DEFAULT 'ringing',    -- ringing, answered, missed
    follow_up TEXT NOT NULL DEFAULT '',         -- what we did about a missed call
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS appointments (
    id INTEGER PRIMARY KEY,
    business_id INTEGER NOT NULL REFERENCES businesses(id),
    contact_id INTEGER NOT NULL REFERENCES contacts(id),
    starts_at TEXT NOT NULL,
    ends_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'booked',      -- booked, done, not_done, cancelled
    details TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'sms',         -- sms, walk_in
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_booking_per_slot
    ON appointments (business_id, starts_at) WHERE status = 'booked';
CREATE TABLE IF NOT EXISTS blocks (
    id INTEGER PRIMARY KEY,
    business_id INTEGER NOT NULL REFERENCES businesses(id),
    starts_at TEXT NOT NULL,
    ends_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    business_id INTEGER NOT NULL REFERENCES businesses(id),
    contact_id INTEGER REFERENCES contacts(id), -- empty for messages with the owner
    direction TEXT NOT NULL CHECK (direction IN ('in', 'out')),
    phone TEXT NOT NULL,
    body TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,  -- received | queued, sending, sent, delivered, failed, unknown, dropped
    send_after TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    claimed_at TEXT,
    provider_sid TEXT UNIQUE,
    dedupe_key TEXT UNIQUE,
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_due ON messages (status, send_after);
CREATE INDEX IF NOT EXISTS messages_contact ON messages (contact_id, id);
"""

# Added after the first version, so existing databases get them too.
NEW_COLUMNS = {
    "businesses": {
        "text_consent": "TEXT NOT NULL DEFAULT 'automatic'",  # automatic, press_1
        "slug": "TEXT NOT NULL DEFAULT ''",                   # never changes: policy links are registered with it
        "legal_name": "TEXT NOT NULL DEFAULT ''",
        "address": "TEXT NOT NULL DEFAULT ''",
        "public_phone": "TEXT NOT NULL DEFAULT ''",
        "contact_email": "TEXT NOT NULL DEFAULT ''",
        "website": "TEXT NOT NULL DEFAULT ''",
        "privacy_url": "TEXT NOT NULL DEFAULT ''",
        "terms_url": "TEXT NOT NULL DEFAULT ''",
    },
    "contacts": {
        "consent_at": "TEXT",
        "consent_how": "TEXT NOT NULL DEFAULT ''",
    },
}


def set_slugs(c) -> None:
    for row in c.execute("SELECT id, name FROM businesses WHERE slug = ''").fetchall():
        base = re.sub(r"[^a-z0-9]+", "-", row["name"].lower().replace("'", "")).strip("-") or "business"
        slug, n = base, 1
        while c.execute("SELECT 1 FROM businesses WHERE slug = ?", (slug,)).fetchone():
            n += 1
            slug = f"{base}-{n}"
        c.execute("UPDATE businesses SET slug = ? WHERE id = ?", (slug, row["id"]))


class Database:
    def __init__(self, path: str):
        self.path = path
        folder = os.path.dirname(path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        conn = self._connect()
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        for table, columns in NEW_COLUMNS.items():
            have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
            for column, kind in columns.items():
                if column not in have:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
        conn.close()
        with self.tx() as c:
            set_slugs(c)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=15, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def tx(self):
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def one(c, sql, *args):
    return c.execute(sql, args).fetchone()


def many(c, sql, *args):
    return c.execute(sql, args).fetchall()
