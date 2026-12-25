import sqlite3

import pytest
from fastapi.testclient import TestClient

import api
import config
import monitoring
from api import RateLimit, app
from schemas import AgentReply

ALI = "03001234567"
SARA = "03119876543"


@pytest.fixture
def client():
    with TestClient(app, headers={"X-API-Key": "test-key"}) as test_client:
        yield test_client


def new_booking(client, start, phone=ALI):
    return client.post("/bookings", json={"name": "Ali Khan", "phone": phone, "start": start})


def test_check_book_and_cancel(client, working_day):
    day = working_day
    assert f"{day}T10:00:00+05:00" in client.get("/slots", params={"day": str(day)}).json()

    response = new_booking(client, f"{day}T10:00:00")
    assert response.status_code == 201
    created = response.json()
    assert created["start"] == f"{day}T10:00:00+05:00"
    assert created["status"] == "confirmed"

    taken = new_booking(client, f"{day}T10:00:00", phone=SARA)
    assert taken.status_code == 409
    assert taken.json() == {"detail": "That time is already booked."}

    assert [b["id"] for b in client.get("/bookings", params={"day": str(day)}).json()] == [created["id"]]

    cancel = f"/bookings/{created['id']}/cancel"
    assert client.post(cancel, json={"phone": SARA}).status_code == 404
    assert client.post(cancel, json={"phone": ALI}).json()["status"] == "cancelled"
    assert client.post(cancel, json={"phone": ALI}).status_code == 409


def test_reschedule(client, working_day):
    day = working_day
    created = new_booking(client, f"{day}T10:00:00").json()
    moved = client.post(f"/bookings/{created['id']}/reschedule", json={"phone": ALI, "start": f"{day}T15:30:00"})
    assert moved.status_code == 200
    assert moved.json()["start"] == f"{day}T15:30:00+05:00"


def test_errors_map_to_status_codes(client, working_day):
    off_grid = new_booking(client, f"{working_day}T10:15:00")
    assert off_grid.status_code == 422
    assert "every 30 minutes" in off_grid.json()["detail"]
    assert client.post("/bookings", json={"name": "Ali"}).status_code == 422
    assert client.post("/bookings/999/cancel", json={"phone": ALI}).status_code == 404


@pytest.mark.parametrize("headers", [{}, {"X-API-Key": "wrong-key"}])
def test_requests_without_the_right_key_are_rejected(headers, working_day):
    with TestClient(app, headers=headers) as anonymous:
        assert anonymous.get("/slots", params={"day": str(working_day)}).status_code == 401
        assert anonymous.post("/bookings/1/cancel", json={"phone": ALI}).status_code == 401


def test_empty_api_key_keeps_the_api_closed(monkeypatch, working_day):
    monkeypatch.setattr(config, "API_KEY", "")
    with TestClient(app, headers={"X-API-Key": ""}) as anonymous:
        assert anonymous.get("/slots", params={"day": str(working_day)}).status_code == 401


class EchoAgent:
    async def respond(self, session_id, message):
        return AgentReply(reply=f"{session_id}: {message}")


def test_chat_needs_no_key_and_keeps_the_session():
    with TestClient(app) as customer:
        app.state.agent = EchoAgent()
        first = customer.post("/chat", json={"message": "  hello  "}).json()
        assert first["reply"] == f"{first['session_id']}: hello"
        second = customer.post("/chat", json={"message": "again", "session_id": first["session_id"]}).json()
        assert second["session_id"] == first["session_id"]


@pytest.mark.parametrize("body", [{"message": " "}, {"message": "x" * 501}, {"message": "hi", "session_id": "1"}])
def test_chat_rejects_bad_requests(body):
    with TestClient(app) as customer:
        app.state.agent = EchoAgent()
        assert customer.post("/chat", json=body).status_code == 422


def test_chat_is_off_without_a_gemini_key():
    with TestClient(app) as customer:
        assert customer.post("/chat", json={"message": "hello"}).status_code == 503


def test_the_page_is_served_without_hiding_the_api():
    with TestClient(app) as customer:
        page = customer.get("/")
        assert page.status_code == 200 and "text/html" in page.headers["content-type"]
        assert customer.get("/app.js").status_code == 200
        assert customer.get("/.env").status_code == 404
        assert customer.get("/slots", params={"day": "2026-12-22"}).status_code == 401


def test_each_chat_turn_shows_in_stats(client):
    app.state.agent = EchoAgent()
    client.post("/chat", json={"message": "hello"})
    client.post("/chat", json={"message": "again"})
    stats = client.get("/stats").json()
    assert stats["chat"]["turns"] == 2 and stats["chat"]["crash_rate"] == 0
    assert client.get("/stats", params={"hours": 0}).status_code == 422


def test_stats_need_the_key_and_health_does_not():
    with TestClient(app) as anonymous:
        assert anonymous.get("/stats").status_code == 401
        health = anonymous.get("/health")
        assert health.status_code == 200
        assert health.json() == {"status": "ok", "chat": False, "calendar": False}


def test_chat_is_limited_per_client(monkeypatch):
    monkeypatch.setattr(api, "chat_limit", RateLimit(2, 60))
    with TestClient(app) as customer:
        app.state.agent = EchoAgent()
        codes = [customer.post("/chat", json={"message": "hello"}).status_code for _ in range(3)]
    assert codes == [200, 200, 429]


def test_rate_limit_window():
    limit = RateLimit(2, 60)
    assert [limit.allow("a", now) for now in (0, 1, 2)] == [True, True, False]
    assert limit.allow("b", 2)
    assert limit.allow("a", 60.5) and not limit.allow("a", 60.6)


def test_chat_answers_even_if_its_numbers_cannot_be_saved(monkeypatch):
    def locked(*args):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(monitoring, "save_turn", locked)
    with TestClient(app) as customer:
        app.state.agent = EchoAgent()
        assert customer.post("/chat", json={"message": "hello"}).status_code == 200
