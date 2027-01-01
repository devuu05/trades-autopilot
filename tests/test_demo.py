import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.web import create_app, tick
from tests.conftest import MARIA
from tests.test_http import live, sign_in  # noqa: F401


@pytest.fixture
def demo(tmp_path):
    app = create_app(Settings(database_path=str(tmp_path / "demo.db")), run_worker=False)
    with TestClient(app) as client:
        client.post("/simulator/reset")
        yield client
        client.post("/simulator/reset")  # puts the shared clock back


def state(client):
    tick(client.app.state.db, client.app.state.sender)
    return client.get("/simulator/state", params={"customer": MARIA}).json()


def text(client, body, sender="customer"):
    client.post("/simulator/text", data={"from": sender, "customer": MARIA, "body": body})


def test_the_story_moves_one_step_at_a_time(demo):
    assert state(demo)["step"] == 0
    demo.post("/simulator/call", data={"customer": MARIA})
    assert state(demo)["step"] == 1
    text(demo, "1")
    assert state(demo)["step"] == 2
    text(demo, "Maria Lopez, 12 Oak St, leak")
    assert state(demo)["step"] == 3
    demo.post("/simulator/skip")
    now = state(demo)
    assert now["step"] == 4
    text(demo, f"DONE {now['job']}", "owner")
    assert state(demo)["step"] == 5
    demo.post("/simulator/skip")
    assert state(demo)["step"] == 6
    demo.post("/simulator/reset")
    assert state(demo)["step"] == 0


def test_typing_freely_does_not_break_the_story(demo):
    demo.post("/simulator/call", data={"customer": MARIA})
    for body in ("tomorrow morning", "do you take cards?"):
        text(demo, body)
        assert state(demo)["step"] == 1
    text(demo, "1")
    text(demo, "X")
    assert state(demo)["step"] == 1
    for _ in range(2):  # the button sends 1: first it brings up times again, then it books
        text(demo, "1")
    assert state(demo)["step"] == 2
    text(demo, "STOP")
    assert state(demo)["opted_out"] is True


def test_prospect_name_is_used_in_texts_and_survives_a_reset(demo):
    assert demo.post("/simulator/business", data={"name": "  Cool  Air <HVAC> "}).json() == {"business": "Cool Air <HVAC>"}
    demo.post("/simulator/reset")
    demo.post("/simulator/call", data={"customer": MARIA})
    now = state(demo)
    assert now["business"] == "Cool Air <HVAC>" and "this is Cool Air <HVAC>." in now["messages"][0]["body"]
    page = demo.get("/simulator").text
    assert "Cool Air &lt;HVAC&gt;" in page and "<HVAC>" not in page
    assert demo.post("/simulator/business", data={"name": " "}).json() == {"business": "Joe's Plumbing"}


def test_renaming_is_not_possible_in_live_mode(live):  # noqa: F811
    sign_in(live)
    assert live.post("/simulator/business", data={"name": "X"}).status_code == 404
