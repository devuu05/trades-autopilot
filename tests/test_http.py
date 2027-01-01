import threading

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, load_settings
from app.db import set_slugs
from app.provider import twilio_signature
from app.web import create_app, tick
from tests.conftest import BIZ, DAVE, MARIA, OWNER, Scripted

URL, TOKEN, PASSWORD = "https://pilot.example.com", "secret-token", "a-long-password"


@pytest.fixture
def live(tmp_path, at):
    settings = Settings(sms_provider="twilio", database_path=str(tmp_path / "live.db"), public_url=URL,
                        admin_password=PASSWORD, secret_key="k" * 40, twilio_account_sid="AC1", twilio_auth_token=TOKEN)
    assert settings.problems() == []
    app = create_app(settings, sender=Scripted(), run_worker=False)
    with app.state.db.tx() as c:
        c.execute("""INSERT INTO businesses (name, timezone, business_number, owner_phone, review_url)
                     VALUES ('Joe & Sons', 'America/New_York', ?, ?, 'https://g.page/r/abc/review')""", (BIZ, OWNER))
        set_slugs(c)
    with TestClient(app, base_url=URL, follow_redirects=False) as client:
        yield client


def hook(client, path, **fields):
    signature = twilio_signature(TOKEN, URL + path, list(fields.items()))
    return client.post(path, data=fields, headers={"x-twilio-signature": signature})


def query(client, sql):
    with client.app.state.db.tx() as c:
        return [tuple(r) for r in c.execute(sql).fetchall()]


def texts_to(client, phone):
    tick(client.app.state.db, client.app.state.sender)
    return [body for to, body in client.app.state.sender.calls if to == phone]


@pytest.mark.parametrize("path", ["/twilio/voice", "/twilio/sms", "/twilio/after-dial", "/twilio/call-status",
                                  "/twilio/whisper?parent=x", "/twilio/accept?parent=x", "/twilio/sms-status?m=1"])
def test_unsigned_webhooks_are_refused(live, path):
    assert live.post(path, data={"From": MARIA, "To": BIZ}).status_code == 403
    assert live.post(path, data={"From": MARIA}, headers={"x-twilio-signature": "wrong"}).status_code == 403


def test_forwarded_call_is_missed_and_texted_once(live):
    for _ in range(2):
        r = hook(live, "/twilio/voice", CallSid="CA1", From=MARIA, To=BIZ)
        assert r.status_code == 200 and "Sorry we missed your call" in r.text
    assert hook(live, "/twilio/call-status", CallSid="CA1", CallStatus="completed").status_code == 204
    assert len(texts_to(live, MARIA)) == 1


def test_greeting_only_promises_a_text_when_one_is_sent(live):
    def greeting(sid, number):
        return hook(live, "/twilio/voice", CallSid=sid, From=number, To=BIZ).text
    assert "sending you a text" in greeting("CA1", MARIA)
    assert "get back to you" in greeting("CA2", MARIA)
    assert "number showing" in greeting("CA3", "anonymous")


def test_booking_through_the_webhook(live):
    hook(live, "/twilio/voice", CallSid="CA1", From=MARIA, To=BIZ)
    assert hook(live, "/twilio/sms", MessageSid="SM1", From=MARIA, To=BIZ, Body="1", NumMedia="0").status_code == 200
    assert query(live, "SELECT status FROM appointments") == [("booked",)]


def ring_first(live):
    with live.app.state.db.tx() as c:
        c.execute("UPDATE businesses SET call_mode = 'ring_first'")
    r = hook(live, "/twilio/voice", CallSid="CA1", From=MARIA, To=BIZ)
    assert OWNER in r.text and 'answerOnBridge="true"' in r.text and "parent=CA1" in r.text


def test_ring_first_answered_call_sends_nothing(live):
    ring_first(live)
    assert "Joe &amp; Sons" in hook(live, "/twilio/whisper?parent=CA1", CallSid="CA2").text
    hook(live, "/twilio/accept?parent=CA1", CallSid="CA2", Digits="1")
    assert "Sorry" not in hook(live, "/twilio/after-dial", CallSid="CA1", DialCallStatus="completed").text
    hook(live, "/twilio/call-status", CallSid="CA1", CallStatus="completed")
    assert texts_to(live, MARIA) == []


def test_ring_first_voicemail_pickup_counts_as_missed(live):
    ring_first(live)
    hook(live, "/twilio/whisper?parent=CA1", CallSid="CA2")
    r = hook(live, "/twilio/after-dial", CallSid="CA1", DialCallStatus="completed")
    assert "Sorry we missed" in r.text and len(texts_to(live, MARIA)) == 1


def test_ring_first_caller_hangs_up_while_ringing(live):
    ring_first(live)
    hook(live, "/twilio/call-status", CallSid="CA1", CallStatus="completed")
    assert len(texts_to(live, MARIA)) == 1


def test_unknown_or_paused_number_is_rejected(live):
    assert "<Reject/>" in hook(live, "/twilio/voice", CallSid="CA1", From=MARIA, To="+13055550999").text
    with live.app.state.db.tx() as c:
        c.execute("UPDATE businesses SET active = 0")
    assert "<Reject/>" in hook(live, "/twilio/voice", CallSid="CA2", From=MARIA, To=BIZ).text


def test_simultaneous_replies_book_the_time_once(live):
    for i, phone in enumerate((MARIA, DAVE)):
        hook(live, "/twilio/voice", CallSid=f"CA{i}", From=phone, To=BIZ)
    threads = [threading.Thread(target=hook, args=(live, "/twilio/sms"),
                                kwargs=dict(MessageSid=f"SM{i}", From=p, To=BIZ, Body="1"))
               for i, p in enumerate((MARIA, DAVE))]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert query(live, "SELECT COUNT(*) FROM appointments") == [(1,)]


def test_dashboard_needs_sign_in(live):
    for path in ("/", "/b/1", "/b/1/settings", "/new"):
        r = live.get(path)
        assert r.status_code == 303 and r.headers["location"] == "/login"
    assert live.post("/b/1/walk-in", data={"phone": MARIA}).status_code == 401
    live.cookies.set("session", "9999999999.forged")
    assert live.get("/b/1").status_code == 303


def sign_in(live):
    r = live.post("/login", data={"password": PASSWORD})
    assert r.status_code == 303 and "HttpOnly" in r.headers["set-cookie"] and "Secure" in r.headers["set-cookie"]


def test_dashboard_pages_and_actions(live):
    hook(live, "/twilio/voice", CallSid="CA1", From=MARIA, To=BIZ)
    hook(live, "/twilio/sms", MessageSid="SM1", From=MARIA, To=BIZ, Body="1")
    hook(live, "/twilio/sms", MessageSid="SM2", From=MARIA, To=BIZ, Body="<script>alert(1)</script>")
    sign_in(live)
    page = live.get("/b/1").text
    assert "Mon Jan 4, 12 PM-2 PM" in page and "<script>alert(1)" not in page and "&lt;script&gt;" in page
    for path in ("/b/1/contacts/1", "/b/1/settings", "/new"):
        assert live.get(path).status_code == 200
    assert live.post("/b/1/visits/1/cancel").status_code == 303
    assert any("have to cancel" in t for t in texts_to(live, MARIA))
    live.post("/b/1/blocks", data={"day": "2027-01-06", "from": "09:00", "to": "12:00"})
    assert query(live, "SELECT starts_at, ends_at FROM blocks") == [("2027-01-06T14:00:00Z", "2027-01-06T17:00:00Z")]


def test_cross_site_post_is_refused(live):
    sign_in(live)
    r = live.post("/b/1/walk-in", data={"phone": MARIA}, headers={"origin": "https://evil.example"})
    assert r.status_code == 403 and query(live, "SELECT COUNT(*) FROM contacts") == [(0,)]


def test_password_guessing_is_slowed(live):
    codes = [live.post("/login", data={"password": "nope"}).status_code for _ in range(11)]
    assert codes[0] == 401 and codes[-1] == 429


def test_settings_are_checked(live):
    sign_in(live)
    good = {"name": "Cool Air HVAC", "timezone": "America/Chicago", "business_number": "312-555-0100",
            "owner_phone": "312-555-0111", "call_mode": "ring_first", "ring_seconds": "15", "day0": "on", "day5": "on",
            "day_start": "9", "day_end": "17", "slot_minutes": "60", "notice_minutes": "60",
            "review_url": "https://g.page/r/xyz/review", "review_delay_minutes": "0", "active": "on"}
    assert live.post("/new", data=good).status_code == 303
    assert query(live, "SELECT work_days FROM businesses WHERE id = 2") == [("0,5",)]
    assert "already uses" in live.post("/new", data=good).text
    bad = live.post("/new", data={**good, "owner_phone": "123", "review_url": "https://evil.example", "slot_minutes": "x"})
    assert bad.status_code == 400 and bad.text.count("must be") >= 3


def test_pausing_drops_waiting_texts(live):
    sign_in(live)
    live.post("/b/1/walk-in", data={"phone": MARIA, "name": "Maria"})
    form = {"name": "Joe", "timezone": "America/New_York", "business_number": BIZ, "owner_phone": OWNER,
            "call_mode": "forwarded", "ring_seconds": "15", "day0": "on", "day_start": "8", "day_end": "18",
            "slot_minutes": "120", "notice_minutes": "0", "review_url": "https://g.page/r/a/review", "review_delay_minutes": "0"}
    assert live.post("/b/1/settings", data=form).status_code == 303
    assert query(live, "SELECT DISTINCT status FROM messages") == [("dropped",)]


def test_simulator_is_off_in_live_mode(live):
    sign_in(live)
    for path in ("/simulator", "/simulator/state?customer=%2B13055550123"):
        assert live.get(path).status_code == 404
    for action in ("call", "text", "skip", "reset"):
        assert live.post(f"/simulator/{action}", data={"customer": MARIA}).status_code == 404


def test_hosted_demo_knows_its_address_and_needs_a_password(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PUBLIC_URL", raising=False)
    for key, value in {"SMS_PROVIDER": "simulator", "HOST": "0.0.0.0", "PORT": "10000", "SECRET_KEY": "k" * 44,
                       "ADMIN_PASSWORD": PASSWORD, "RENDER_EXTERNAL_URL": "https://demo.onrender.com"}.items():
        monkeypatch.setenv(key, value)
    settings = load_settings()
    assert settings.problems() == [] and settings.public_url == "https://demo.onrender.com" and settings.port == 10000
    with TestClient(create_app(settings, run_worker=False), base_url=settings.public_url, follow_redirects=False) as client:
        assert client.get("/health").status_code == 200
        for path in ("/", "/simulator", "/b/1"):
            assert client.get(path).headers["location"] == "/login"
        assert client.post("/simulator/call", data={"customer": MARIA}).status_code == 401
        client.post("/login", data={"password": PASSWORD})
        r = client.post("/simulator/call", data={"customer": MARIA}, headers={"origin": settings.public_url})
        assert r.json()["outcome"] == "missed"


def test_unsafe_settings_refuse_to_start():
    assert Settings().problems() == []
    assert Settings(host="0.0.0.0").problems()
    assert len(Settings(sms_provider="twilio").problems()) == 4
