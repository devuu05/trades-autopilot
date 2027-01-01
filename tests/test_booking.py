from datetime import date, datetime, timedelta, timezone

import pytest

from app import booking, clock, slots, timeparse
from tests.conftest import DAVE, MARIA, MONDAY_10AM, OWNER


def test_full_booking_by_text(world):
    world.missed_call()
    world.text("2")
    visit = world.visits()[0]
    assert visit["starts_at"] == "2027-01-04T19:00:00Z"  # 2 PM in New York
    assert "You're booked with Joe's Plumbing for Mon Jan 4, 2 PM-4 PM" in world.last()
    assert "New booking: (305) 555-0123, Mon Jan 4, 2 PM-4 PM" in world.last(OWNER)
    world.text("Maria Lopez, 12 Oak St, change the kitchen faucet tomorrow if you can")
    assert world.visits()[0]["details"].startswith("Maria Lopez, 12 Oak St")
    assert "See you Mon Jan 4" in world.last()
    assert "12 Oak St" in world.last(OWNER)


def test_same_text_delivered_twice_books_once(world):
    world.missed_call()
    world.text("1", sid="SM-same")
    sent = len(world.sent())
    world.text("1", sid="SM-same")
    assert len(world.visits()) == 1 and len(world.sent()) == sent


def test_two_people_cannot_take_the_same_time(world):
    world.missed_call(MARIA)
    world.missed_call(DAVE)
    world.text("1", MARIA)
    world.text("1", DAVE)
    assert len(world.visits()) == 1
    assert "no longer open" in world.last(DAVE)
    assert "12 PM-2 PM" not in world.last(DAVE)
    world.text("1", DAVE)
    assert len({v["starts_at"] for v in world.visits()}) == 2


def test_tapping_the_number_again_does_not_change_the_booking(world):
    world.missed_call()
    world.text("1")
    world.text("2")
    assert [v["starts_at"] for v in world.visits()] == ["2027-01-04T17:00:00Z"]
    assert world.visits()[0]["details"] == ""


@pytest.mark.parametrize("text,want", [
    ("1", 1), (" 2. ", 2), ("#3", 3), ("Option 2", 2), ("two", 2), ("1 please", 1), ("3 works!", 3),
    ("2pm", None), ("1/5", None), ("3 leaks in my kitchen", None), ("12", None), ("yes", None)])
def test_parse_choice(text, want):
    assert booking.parse_choice(text) == want


def test_wrong_number_asks_again(world):
    world.missed_call()
    world.text("7")
    assert "number from 1 to 3" in world.last()
    assert world.visits() == []


def test_more_pages_forward(world):
    world.missed_call()
    world.text("more")
    assert "1) Tue Jan 5, 10 AM-12 PM" in world.last()
    world.text("1")
    assert world.visits()[0]["starts_at"] == "2027-01-05T15:00:00Z"


@pytest.mark.parametrize("text,first", [
    ("tomorrow afternoon", "1) Tue Jan 5, 12 PM-2 PM"), ("Thursday at 3pm?", "1) Thu Jan 7, 2 PM-4 PM"),
    ("1/8", "1) Fri Jan 8, 8 AM-10 AM"), ("Jan 8 in the morning", "1) Fri Jan 8, 8 AM-10 AM"),
    ("mornings are best", "1) Tue Jan 5, 8 AM-10 AM"), ("saturday", "nothing is open then")])
def test_asking_for_a_time_in_words(world, text, first):
    world.missed_call()
    world.text(text)
    assert first in world.last()
    assert world.visits() == []  # words never book by themselves


def test_free_text_reaches_the_owner_and_replies_once(world):
    world.missed_call()
    world.text("my basement is flooding")
    assert "my basement is flooding" in world.last(OWNER)
    assert "passed your message" in world.last()
    before = len(world.sent())
    world.text("please hurry")
    assert "please hurry" in world.last(OWNER) and len(world.sent()) == before
    world.text("1")
    assert len(world.visits()) == 1


def test_long_message_with_a_day_is_both_offered_and_forwarded(world):
    world.missed_call()
    world.text("Water heater died and I need somebody here tomorrow please")
    assert "Tue Jan 5" in world.last() and "Water heater died" in world.last(OWNER)


def test_first_contact_by_text_is_offered_times(world):
    world.text("Do you fix AC units?")
    assert "Want to book a visit?" in world.last() and "AC units" in world.last(OWNER)


def test_change_moves_the_visit(world):
    world.missed_call()
    world.text("1")
    world.text("Maria, 12 Oak St, leak")
    world.text("CHANGE")
    world.text("3")
    visits = world.visits()
    assert len(visits) == 1 and visits[0]["starts_at"] == "2027-01-05T13:00:00Z"
    assert visits[0]["details"] and "Moved:" in world.last(OWNER)


def test_x_cancels_and_frees_the_time(world):
    world.missed_call()
    world.text("1")
    world.text("x")
    assert world.visits() == [] and "open again" in world.last(OWNER)
    world.missed_call(DAVE)
    assert "1) Mon Jan 4, 12 PM-2 PM" in world.last(DAVE)


def test_sentence_with_cancel_asks_first(world):
    world.missed_call()
    world.text("1")
    world.text("Maria, 12 Oak St, leak")
    world.text("I need to cancel my appointment")
    assert len(world.visits()) == 1 and "Reply X to call it off" in world.last()


def test_bare_cancel_opts_out_because_twilio_blocks_it_and_cancels(world):
    world.missed_call()
    world.text("1")
    sent = len(world.sent())
    world.text("Cancel")
    assert world.visits() == [] and len(world.sent()) == sent
    assert "can't get our texts" in world.last(OWNER)


def test_stop_keeps_the_visit_and_start_opts_back_in(world):
    world.missed_call()
    world.text("1")
    world.text("STOP")
    assert len(world.visits()) == 1 and "still booked" in world.last(OWNER)
    sent = len(world.sent())
    world.text("are you coming?")
    assert len(world.sent()) == sent and "are you coming?" in world.last(OWNER)
    world.text("START")
    world.text("CHANGE")
    assert len(world.sent()) == sent + 1


def test_old_list_is_refreshed_not_booked(world, at):
    world.missed_call()
    at(MONDAY_10AM + timedelta(days=3))
    world.text("1")
    assert world.visits() == [] and "no longer open" in world.last()


def test_time_that_passed_since_the_offer_is_refused(world, at):
    world.missed_call()
    at(MONDAY_10AM + timedelta(hours=1))  # 11 AM: the noon visit is now inside the 2-hour notice
    world.text("1")
    assert world.visits() == [] and "no longer open" in world.last()


def test_thanks_gets_no_reply(world):
    world.missed_call()
    world.text("1")
    sent = len(world.sent())
    world.text("Thanks!")
    assert len(world.sent()) == sent and world.visits()[0]["details"] == ""


def test_owner_can_block_time(world):
    world.text("BLOCK TUE", OWNER)
    assert "Blocked all of Tue Jan 5" in world.last(OWNER)
    world.text("block wed 9am", OWNER)
    world.missed_call()
    world.text("tuesday")
    assert "nothing is open then" in world.last()
    world.text("wednesday")
    assert "1) Wed Jan 6, 12 PM-2 PM" in world.last()  # 9-11 overlaps the first two windows


def test_clock_change_keeps_local_hours(world, at):
    at(datetime(2027, 3, 12, 20, 0, tzinfo=timezone.utc))  # Friday before US clocks go forward on Mar 14
    with world.db.tx() as c:
        found = slots.open_slots(c, world.biz(c), clock.now())
    first_monday = [s for s, _ in found if s.date() == date(2027, 3, 15)][0]
    assert first_monday.hour == 12  # 8 AM EDT, was 13:00 UTC under EST


@pytest.mark.parametrize("text,want", [
    ("monday", date(2027, 1, 4)), ("next monday", date(2027, 1, 11)), ("fri", date(2027, 1, 8)),
    ("Jan 2", date(2028, 1, 2)), ("2/30", None), ("hello", None)])
def test_parse_day(text, want):
    assert timeparse.parse_day(text, date(2027, 1, 4)) == want
