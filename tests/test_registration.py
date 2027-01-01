import re
import sqlite3

import pytest

from app import calls, registration
from app.db import Database, one
from tests.conftest import BIZ, MARIA, OWNER
from tests.test_http import URL, hook, live, query, sign_in, texts_to  # noqa: F401

DETAILS = {"legal_name": "Joe & Sons LLC", "address": "1 Main St, Miami, FL 33101", "public_phone": "+13055550188",
           "contact_email": "joe@example.com", "website": "https://joe.example.com", "text_consent": "press_1"}


def update(client, **values):
    with client.app.state.db.tx() as c:
        for key, value in values.items():
            c.execute(f"UPDATE businesses SET {key} = ?", (value,))


@pytest.fixture
def press(live):  # noqa: F811
    update(live, **DETAILS)
    return live


def call(client, sid="CA1", phone=MARIA):
    return hook(client, "/twilio/voice", CallSid=sid, From=phone, To=BIZ).text


def follow_up(client):
    return query(client, "SELECT follow_up FROM calls ORDER BY id DESC LIMIT 1")[0][0]


def test_pressing_1_records_consent_and_sends_the_text(press):
    greeting = call(press)
    assert "press 1" in greeting and "/twilio/consent?call=CA1" in greeting and "sending you a text" not in greeting
    assert texts_to(press, MARIA) == []
    assert "sending you a text" in hook(press, "/twilio/consent?call=CA1", CallSid="CA1", Digits="1").text
    hook(press, "/twilio/call-status", CallSid="CA1", CallStatus="completed")
    assert len(texts_to(press, MARIA)) == 1
    assert query(press, "SELECT consent_how FROM contacts") == [("Pressed 1 on call CA1",)]


def test_consent_webhook_needs_a_signature(press):
    call(press)
    assert press.post("/twilio/consent?call=CA1", data={"Digits": "1"}).status_code == 403


@pytest.mark.parametrize("digits", [None, "2"])
def test_without_1_nobody_is_texted_and_the_owner_calls_back(press, digits):
    call(press)
    if digits:
        hook(press, "/twilio/consent?call=CA1", CallSid="CA1", Digits=digits)
    hook(press, "/twilio/call-status", CallSid="CA1", CallStatus="completed")
    assert texts_to(press, MARIA) == []
    assert "please call them back" in texts_to(press, OWNER)[0]
    assert follow_up(press) == "Didn't press 1, owner told to call"


def test_a_lost_call_report_is_picked_up_later(press, at):
    from datetime import timedelta
    from tests.conftest import MONDAY_10AM
    call(press)
    at(MONDAY_10AM + timedelta(minutes=11))
    assert "please call them back" in texts_to(press, OWNER)[0]


def test_someone_who_agreed_before_is_not_asked_again_until_they_stop(press):
    call(press)
    hook(press, "/twilio/consent?call=CA1", CallSid="CA1", Digits="1")
    assert "press 1" not in call(press, "CA2")
    hook(press, "/twilio/sms", MessageSid="SM1", From=MARIA, To=BIZ, Body="STOP")
    assert query(press, "SELECT consent_at FROM contacts") == [(None,)]
    sent = len(texts_to(press, MARIA))
    assert "press 1" not in call(press, "CA3") and len(texts_to(press, MARIA)) == sent
    hook(press, "/twilio/sms", MessageSid="SM2", From=MARIA, To=BIZ, Body="START")
    assert query(press, "SELECT consent_how FROM contacts") == [("Texted START",)]


def test_ring_first_also_asks(press):
    update(press, call_mode="ring_first")
    call(press)
    r = hook(press, "/twilio/after-dial", CallSid="CA1", DialCallStatus="no-answer")
    assert "press 1" in r.text and texts_to(press, MARIA) == []


def test_answers_fit_twilios_limits_and_use_real_texts(press):
    with press.app.state.db.tx() as c:
        biz = one(c, "SELECT * FROM businesses")
    a = registration.answers(biz, URL)
    assert 40 <= len(a["description"]) <= 4096 and 40 <= len(a["flow"]) <= 2048
    assert calls.consent_script(biz["name"]) in a["flow"]
    assert len(a["samples"]) == 5 and all(20 <= len(s["body"]) <= 1024 for s in a["samples"])
    assert all("Joe & Sons" in s["body"] for s in a["samples"][:2])
    assert "STOP" in a["samples"][0]["body"] and "https://g.page/r/abc/review" in a["samples"][3]["body"]
    joined = " ".join(s["body"] for s in a["samples"])
    assert "[day and time]" in joined and not re.search(r"\d [AP]M", joined) and "555-0143" not in joined
    call(press)  # the sample is the text a customer really gets
    hook(press, "/twilio/consent?call=CA1", CallSid="CA1", Digits="1")
    assert registration._bracket(texts_to(press, MARIA)[0]) == a["samples"][0]["body"]


def test_longest_business_name_still_fits(press):
    update(press, name="N" * 60)
    with press.app.state.db.tx() as c:
        assert len(registration.answers(one(c, "SELECT * FROM businesses"), "https://" + "d" * 60 + ".com")["flow"]) <= 2048


def test_policy_pages_are_public_and_say_what_carriers_require(press):
    privacy, terms, texting = (press.get(f"/p/joe-sons/{p}") for p in ("privacy", "terms", "texting"))
    assert {privacy.status_code, terms.status_code, texting.status_code} == {200}
    assert "do not sell, rent or share mobile phone numbers" in privacy.text
    for page in (privacy.text, terms.text, texting.text):
        assert "essage and data rates may apply" in page and "frequency varies" in page
        assert "STOP" in page and "HELP" in page and "Joe &amp; Sons LLC" in page and "joe@example.com" in page
    assert "press 1" in texting.text


def test_policy_pages_hide_until_details_are_complete(live):  # noqa: F811
    assert live.get("/p/joe-sons/privacy").status_code == 404
    assert live.get("/p/nobody/privacy").status_code == 404


def test_registration_page_flags_what_is_missing(live):  # noqa: F811
    assert live.get("/b/1/registration").status_code == 303
    sign_in(live)
    page = live.get("/b/1/registration").text
    assert "Fix before you submit" in page and "legal business name" in page
    update(live, **{k: v for k, v in DETAILS.items() if k != "text_consent"})
    page = live.get("/b/1/registration").text
    assert "Twilio may refuse this" in page and "These answers match the current settings" in page
    live.post("/b/1/registration/press-1")
    assert "Twilio may refuse this" not in live.get("/b/1/registration").text


def test_automatic_texting_is_described_truthfully_everywhere(press):
    update(press, text_consent="automatic")
    greeting = call(press)
    assert calls.TEXTING_NOW in greeting and len(texts_to(press, MARIA)) == 1
    with press.app.state.db.tx() as c:
        a = registration.answers(one(c, "SELECT * FROM businesses"), URL)
    assert calls.TEXTING_NOW in a["flow"] and "not asked to press a key" in a["flow"] and len(a["flow"]) <= 2048
    pages = [press.get(f"/p/joe-sons/{p}").text for p in ("privacy", "terms", "texting")]
    assert "sending you a text message now" in pages[2] and "a text is coming" in pages[1]
    for text in (a["flow"], a["description"], *pages):
        assert "press 1" not in text and "called Joe & Sons and agreed" not in text and "only text people who agreed" not in text


def test_erasing_a_customer_keeps_only_an_opt_out(press):
    call(press)
    hook(press, "/twilio/consent?call=CA1", CallSid="CA1", Digits="1")
    for i, body in enumerate(("1", "Maria, 12 Oak St, leak", "STOP")):
        hook(press, "/twilio/sms", MessageSid=f"SM{i}", From=MARIA, To=BIZ, Body=body)
    sign_in(press)
    assert press.post("/b/1/contacts/1/erase").status_code == 303
    for table in ("messages", "appointments", "calls"):
        assert query(press, f"SELECT COUNT(*) FROM {table}") == [(0,)]
    assert query(press, "SELECT phone, opted_out, name FROM contacts") == [(MARIA, 1, "")]


def test_unsafe_links_are_refused_in_settings(live):  # noqa: F811
    sign_in(live)
    r = live.post("/new", data={"name": "X", "website": "javascript:alert(1)", "contact_email": "nope"})
    assert "website must be a full https" in r.text and "email doesn&#39;t look right" in r.text


def test_a_database_from_the_first_version_is_upgraded(tmp_path):
    path = str(tmp_path / "old.db")
    old = sqlite3.connect(path)
    old.executescript("""CREATE TABLE businesses (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
                         INSERT INTO businesses (name) VALUES ('Joe''s Plumbing'), ('Joes Plumbing');""")
    old.close()
    for _ in range(2):
        with Database(path).tx() as c:
            rows = c.execute("SELECT slug, text_consent FROM businesses ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [("joes-plumbing", "automatic"), ("joes-plumbing-2", "automatic")]
