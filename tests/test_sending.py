from datetime import timedelta

import httpx
import pytest

from app import outbox
from app.provider import SendResult, Twilio
from tests.conftest import MARIA, MONDAY_10AM, OWNER, Scripted

# Characters that fit the cheap 7-bit SMS alphabet. Anything else makes texts cost about double.
GSM = set("@$\n !\"#%&'()*+,-./0123456789:;<=>?ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_")


def status(world):
    return [r["status"] for r in world.rows("SELECT status FROM messages WHERE contact_id IS NOT NULL ORDER BY id")]


def test_network_trouble_is_retried_then_sent(world, at):
    world.sender = Scripted(SendResult("retry", error="down"))
    world.missed_call()
    assert status(world) == ["queued"]
    at(MONDAY_10AM + timedelta(seconds=10))
    world.tick()
    assert status(world) == ["sent"] and len(world.sender.calls) == 2


def test_giving_up_tells_the_owner(world, at):
    world.sender = Scripted(*[SendResult("retry", error="down")] * 5)
    world.missed_call()
    for minutes in (1, 3, 8, 30):
        at(MONDAY_10AM + timedelta(minutes=minutes))
        world.tick()
    assert status(world) == ["failed"]
    assert "call them back" in world.last(OWNER)


def test_uncertain_send_is_never_repeated(world, at):
    world.sender = Scripted(SendResult("unknown", error="timeout"))
    world.missed_call()
    at(MONDAY_10AM + timedelta(hours=1))
    world.tick()
    assert sum(to == MARIA for to, _ in world.sender.calls) == 1
    assert "call them back" in world.last(OWNER)


def test_crash_mid_send_is_flagged_not_resent(world, at):
    class Crash:
        def send(self, *a):
            raise RuntimeError("power cut")
    good, world.sender = world.sender, Crash()
    with pytest.raises(RuntimeError):
        world.missed_call()
    world.sender = good
    at(MONDAY_10AM + timedelta(minutes=5))
    world.tick()
    assert status(world) == ["unknown"] and "call them back" in world.last(OWNER)


def test_delivery_reports_only_move_forward_and_failures_alert_once(world):
    world.sender = Scripted()
    world.missed_call()
    row = world.rows("SELECT id, provider_sid FROM messages")[0]

    def report(state, code="", sid=row["provider_sid"]):
        with world.db.tx() as c:
            outbox.delivery_report(c, row["id"], sid, state, code)
    report("undelivered", "30006", sid="SOMEONE-ELSE")
    assert status(world) == ["sent"]
    report("undelivered", "30006")
    report("failed", "30006")
    report("sent")
    world.tick()
    assert status(world) == ["failed"] and len(world.sent(OWNER)) == 1


def test_twilio_block_code_marks_opt_out(world):
    world.sender = Scripted(SendResult("failed", error="blocked", error_code="21610"))
    world.missed_call()
    assert world.rows("SELECT opted_out FROM contacts")[0]["opted_out"] == 1


def test_every_text_uses_the_cheap_alphabet(world, at):
    world.missed_call()
    for t in ("MORE", "saturday", "9", "1", "Maria, 1 Oak St, leak", "CHANGE", "2", "I want to cancel", "hello there", "X"):
        world.text(t)
    for t in ("LIST", "BLOCK", "BLOCK FRI", "??", "DONE", "DONE 3055550177 Dave"):
        world.text(t, OWNER)
    for row in world.rows("SELECT body FROM messages WHERE direction = 'out'"):
        assert set(row["body"]) <= GSM, row["body"]


@pytest.mark.parametrize("reply,outcome", [
    (httpx.Response(201, json={"sid": "SM1"}), "sent"),
    (httpx.Response(400, json={"code": 21211, "message": "bad number"}), "failed"),
    (httpx.Response(429, json={}), "retry"), (httpx.Response(503, text="oops"), "unknown"),
    (httpx.ConnectError("x"), "retry"), (httpx.ReadTimeout("x"), "unknown")])
def test_twilio_answers(reply, outcome):
    seen = {}

    def handler(request):
        seen["body"] = request.content.decode()
        if isinstance(reply, Exception):
            raise reply
        return reply
    client = httpx.Client(transport=httpx.MockTransport(handler))
    result = Twilio("AC1", "t", "https://x.example.com", client).send("+13055550100", MARIA, "hi", 7)
    assert result.outcome == outcome
    assert "sms-status%3Fm%3D7" in seen["body"]
