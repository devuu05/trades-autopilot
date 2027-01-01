from datetime import timedelta

import pytest

from app import clock
from app.phones import normalize
from tests.conftest import BIZ, DAVE, LANDLINE, MARIA, MONDAY_10AM, OWNER


def test_missed_call_gets_one_text_with_times_and_opt_out(world):
    world.missed_call()
    assert world.sent() == [
        "Hi, this is Joe's Plumbing. Sorry we missed your call! Want to book a visit?\n"
        "1) Mon Jan 4, 12 PM-2 PM\n2) Mon Jan 4, 2 PM-4 PM\n3) Tue Jan 5, 8 AM-10 AM\n"
        "Reply 1-3 to book, or MORE for other times. Reply STOP to opt out."]


def test_same_call_reported_twice_sends_one_text(world):
    world.missed_call(sid="CA-same")
    world.missed_call(sid="CA-same")
    assert len(world.sent()) == 1


def test_calls_in_a_row_get_one_text_but_a_later_call_gets_another(world, at):
    world.missed_call()
    at(MONDAY_10AM + timedelta(minutes=5))
    world.missed_call()
    assert len(world.sent()) == 1
    at(MONDAY_10AM + timedelta(hours=5))
    world.missed_call()
    assert len(world.sent()) == 2


def test_calling_again_after_cancelling_gets_a_new_text_once(world, at):
    world.missed_call()
    world.text("1")
    world.text("X")
    at(MONDAY_10AM + timedelta(minutes=5))
    world.missed_call()
    assert "Want to book a visit?" in world.last()
    before = len(world.sent())
    world.missed_call()
    assert len(world.sent()) == before


@pytest.mark.parametrize("phone", ["anonymous", "", "+442071234567", "+18005551212", OWNER, BIZ])
def test_numbers_we_must_not_text(world, phone):
    world.missed_call(phone)
    assert world.rows("SELECT * FROM messages") == []
    assert world.rows("SELECT follow_up FROM calls")[0]["follow_up"]


def test_landline_makes_the_owner_call_back(world):
    world.missed_call(LANDLINE)
    assert "couldn't text (305) 555-0199" in world.last(OWNER)
    assert "not delivered" in world.rows("SELECT follow_up FROM calls")[0]["follow_up"]


def test_caller_with_a_booking_is_told_about_it(world, at):
    world.missed_call()
    world.text("3")
    at(MONDAY_10AM + timedelta(hours=5))
    world.missed_call()
    assert "Your visit is booked for Tue Jan 5, 8 AM-10 AM" in world.last()
    assert len(world.visits()) == 1


def test_opted_out_caller_is_not_texted_but_owner_is_told(world):
    world.missed_call()
    world.text("STOP")
    before = len(world.sent())
    world.missed_call()
    assert len(world.sent()) == before
    assert "opted out of texts" in world.last(OWNER)


def test_fully_blocked_calendar_still_answers_the_caller(world):
    with world.db.tx() as c:
        c.execute("INSERT INTO blocks (business_id, starts_at, ends_at) VALUES (1, ?, ?)",
                  (clock.iso(MONDAY_10AM), clock.iso(MONDAY_10AM + timedelta(days=30))))
    world.missed_call()
    assert "Reply with your name and what you need" in world.last()
    world.text("Dave, leaking pipe")
    assert "Dave, leaking pipe" in world.last(OWNER)


def test_two_callers_are_kept_apart(world):
    world.missed_call(MARIA)
    world.missed_call(DAVE)
    assert len(world.sent(MARIA)) == len(world.sent(DAVE)) == 1


@pytest.mark.parametrize("raw,want", [
    ("(305) 555-0123", MARIA), ("305.555.0123", MARIA), ("1-305-555-0123", MARIA), ("+13055550123", MARIA),
    ("+443055550123", None), ("555-0123", None), ("1055550123", None), (None, None)])
def test_normalize(raw, want):
    assert normalize(raw) == want
