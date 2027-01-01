from datetime import datetime, timedelta, timezone

import pytest

from app.reviews import valid_review_url
from tests.conftest import DAVE, MARIA, MONDAY_10AM, OWNER

LINK = "https://g.page/r/abc/review"


def book(world, phone=MARIA):
    world.missed_call(phone)
    world.text("1", phone)


def test_owner_is_asked_then_customer_gets_the_link(world, at):
    book(world)  # noon to 2 PM
    at(MONDAY_10AM + timedelta(hours=4, minutes=14))
    world.tick()
    assert "Did you finish" not in world.last(OWNER)
    at(MONDAY_10AM + timedelta(hours=4, minutes=15))
    world.tick()
    world.tick()
    job = world.visits()[0]["id"]
    assert sum("Did you finish" in m for m in world.sent(OWNER)) == 1
    assert f"Reply DONE {job}" in world.last(OWNER)
    world.text(f"done {job}", OWNER)
    assert LINK not in world.last()  # waits 30 minutes
    at(MONDAY_10AM + timedelta(hours=4, minutes=45))
    world.tick()
    assert "honest Google review" in world.last() and LINK in world.last() and "STOP" in world.last()
    world.text(f"done {job}", OWNER)
    assert "already closed" in world.last(OWNER)
    at(MONDAY_10AM + timedelta(hours=8))
    world.tick()
    assert sum(LINK in m for m in world.sent()) == 1


def test_plain_y_works_for_one_job_and_asks_which_for_two(world, at):
    book(world, MARIA)
    book(world, DAVE)
    at(MONDAY_10AM + timedelta(hours=3))  # only the first visit has started
    world.text("Y", OWNER)
    assert "(305) 555-0123 will get the Google review link" in world.last(OWNER)
    book(world, MARIA)
    at(MONDAY_10AM + timedelta(days=3))
    world.text("yes", OWNER)
    assert any(m.startswith("Which job?") for m in world.sent(OWNER))
    assert len(world.visits("done")) == 1


def test_no_closes_without_a_review(world, at):
    book(world)
    at(MONDAY_10AM + timedelta(hours=5))
    world.text("NO", OWNER)
    at(MONDAY_10AM + timedelta(hours=7))
    world.tick()
    assert not any(LINK in m for m in world.sent())
    assert len(world.visits("not_done")) == 1


def test_future_job_cannot_be_closed_by_mistake(world):
    book(world)
    world.text(f"DONE {world.visits()[0]['id']}", OWNER)
    assert "isn't until" in world.last(OWNER) and len(world.visits()) == 1


def test_walk_in_job(world, at):
    world.text("DONE 305-555-0123 Maria", OWNER)
    at(MONDAY_10AM + timedelta(minutes=30))
    world.tick()
    assert world.last().startswith("Hi Maria, thanks for choosing Joe's Plumbing.")


def test_second_job_in_a_month_does_not_ask_again(world, at):
    world.text("DONE 3055550123", OWNER)
    world.text("DONE 3055550123", OWNER)
    at(MONDAY_10AM + timedelta(hours=2))
    world.tick()
    assert len(world.sent()) == 1
    at(MONDAY_10AM + timedelta(days=40))
    world.text("DONE 3055550123", OWNER)
    at(MONDAY_10AM + timedelta(days=40, hours=2))
    world.tick()
    assert len(world.sent()) == 2


def test_review_waits_for_daytime(world, at):
    at(datetime(2027, 1, 5, 2, 0, tzinfo=timezone.utc))  # Monday 9 PM in New York
    world.text("DONE 3055550123", OWNER)
    at(datetime(2027, 1, 5, 13, 59, tzinfo=timezone.utc))
    world.tick()
    assert world.sent() == []
    at(datetime(2027, 1, 5, 14, 0, tzinfo=timezone.utc))  # Tuesday 9 AM
    world.tick()
    assert len(world.sent()) == 1


def test_opting_out_before_the_review_stops_it(world, at):
    world.text("DONE 3055550123", OWNER)
    world.text("stop")
    at(MONDAY_10AM + timedelta(hours=2))
    world.tick()
    assert world.sent() == []
    world.text("DONE 3055550123", OWNER)
    assert "opted out" in world.last(OWNER)


def test_unanswered_job_question_is_repeated_once(world, at):
    book(world)
    for hours in (5, 20, 30, 60, 90):
        at(MONDAY_10AM + timedelta(hours=hours))
        world.tick()
    assert sum("Did you finish" in m for m in world.sent(OWNER)) == 2


def test_customer_thanks_after_a_job_does_not_trigger_a_sales_pitch(world, at):
    world.text("DONE 3055550123", OWNER)
    at(MONDAY_10AM + timedelta(hours=1))
    world.tick()
    world.text("Left you five stars, great work")
    assert "book" not in world.last() and "five stars" in world.last(OWNER)


def test_bad_owner_input_gets_help(world):
    world.text("DONE 12345678901234", OWNER)
    assert "US phone number" in world.last(OWNER)
    world.text("what?", OWNER)
    assert world.last(OWNER).startswith("Commands:")
    world.text("DONE 999", OWNER)
    assert "no job 999" in world.last(OWNER)


@pytest.mark.parametrize("url,ok", [
    ("https://g.page/r/abc/review", True), ("https://search.google.com/local/writereview?placeid=x", True),
    ("http://g.page/r/abc", False), ("https://evilgoogle.com/x", False), ("https://google.com.evil.io", False), ("", False)])
def test_review_url(url, ok):
    assert valid_review_url(url) is ok
