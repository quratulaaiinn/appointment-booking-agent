import json
import sqlite3
import time as clock
from datetime import datetime, time, timedelta
from urllib.parse import parse_qs, urlsplit

import httplib2
import pytest
from fastapi.testclient import TestClient
from googleapiclient.discovery import build

import booking
import calendar_sync
import config
import db
from api import app

ALI = "03001234567"


class FakeGoogle:
    """Answers the Calendar API requests of the real client library from memory."""

    def __init__(self):
        self.events = {}
        self.down = False

    def request(self, uri, method="GET", body=None, headers=None, **kwargs):
        if self.down:
            raise OSError("no network")
        event_id = urlsplit(uri).path.partition("/events")[2].strip("/")
        event = json.loads(body) if body else None
        if method == "POST":
            if event["id"] in self.events:
                return self.answer(409)
            self.events[event["id"]] = event
        elif method == "PUT":
            self.events[event_id] = {**event, "id": event_id}
        elif method == "DELETE":
            if event_id not in self.events:
                return self.answer(404)
            if self.events[event_id]["status"] == "cancelled":
                return self.answer(410)
            self.events[event_id]["status"] = "cancelled"
        else:
            # One event per page, to cover paging.
            page = int(parse_qs(urlsplit(uri).query).get("pageToken", ["0"])[0])
            items = self.live()
            more = {"nextPageToken": str(page + 1)} if page + 1 < len(items) else {}
            return self.answer(200, {"items": items[page : page + 1], **more})
        return self.answer(200, event or {})

    def answer(self, status, body=None):
        headers = httplib2.Response({"status": status, "content-type": "application/json"})
        return headers, json.dumps(body or {}).encode()

    def live(self):
        return [event for event in self.events.values() if event["status"] == "confirmed"]

    def add(self, start, end, **extra):
        self.events[f"own{len(self.events)}"] = {
            "id": f"own{len(self.events)}", "status": "confirmed", "start": start, "end": end, **extra
        }


@pytest.fixture
def google(monkeypatch):
    monkeypatch.setattr(config, "GOOGLE_CALENDAR_ID", "test-calendar")
    return FakeGoogle()


@pytest.fixture
def events(google):
    return build("calendar", "v3", http=google).events()


def at(day, hour, minute=0):
    return datetime.combine(day, time(hour, minute))


def edge(day, hour, minute=0):
    return {"dateTime": at(day, hour, minute).replace(tzinfo=config.TIMEZONE).isoformat()}


def free_hours(conn, day):
    return {f"{slot:%H:%M}" for slot in booking.available_slots(conn, day)}


def test_a_booking_follows_its_changes_into_the_calendar(conn, google, events, working_day):
    created = booking.create_booking(conn, "Ali Khan", ALI, at(working_day, 10))
    calendar_sync.sync_once(events)
    (event,) = google.live()
    assert event["summary"] == "Ali Khan (booking #1)"
    assert event["description"] == f"Phone: {ALI}"
    assert (event["start"], event["end"]) == (edge(working_day, 10), edge(working_day, 10, 30))

    booking.reschedule_booking(conn, created.id, ALI, at(working_day, 15))
    calendar_sync.sync_once(events)
    assert [event["start"] for event in google.live()] == [edge(working_day, 15)]

    booking.cancel_booking(conn, created.id, ALI)
    calendar_sync.sync_once(events)
    assert google.live() == []


def test_a_booking_cancelled_before_it_was_sent(conn, google, events, working_day):
    created = booking.create_booking(conn, "Ali", ALI, at(working_day, 10))
    booking.cancel_booking(conn, created.id, ALI)
    calendar_sync.sync_once(events)
    assert google.events == {}
    assert conn.execute("SELECT count(*) FROM bookings WHERE version != synced_version").fetchone()[0] == 0


def test_bookings_wait_while_google_is_down(conn, google, events, working_day):
    google.down = True
    booking.create_booking(conn, "Ali", ALI, at(working_day, 10))
    with pytest.raises(OSError):
        calendar_sync.sync_once(events)
    google.down = False
    calendar_sync.sync_once(events)
    assert len(google.live()) == 1


def test_sending_twice_makes_one_event(conn, google, events, working_day):
    booking.create_booking(conn, "Ali", ALI, at(working_day, 10))
    calendar_sync.sync_once(events)
    # As if the answer to the first attempt had been lost.
    conn.execute("UPDATE bookings SET synced_version = 0")
    calendar_sync.sync_once(events)
    assert len(google.events) == 1


def test_a_change_during_the_sync_is_sent_next_time(conn, google, events, working_day, monkeypatch):
    created = booking.create_booking(conn, "Ali", ALI, at(working_day, 10))
    save = calendar_sync._save_event

    def save_then_move(events, row):
        save(events, row)
        booking.reschedule_booking(conn, created.id, ALI, at(working_day, 15))

    with monkeypatch.context() as patch:
        patch.setattr(calendar_sync, "_save_event", save_then_move)
        calendar_sync.sync_once(events)
    calendar_sync.sync_once(events)
    assert [event["start"] for event in google.live()] == [edge(working_day, 15)]


def test_busy_times_are_not_offered_or_booked(conn, google, events, working_day):
    google.add(edge(working_day, 13), edge(working_day, 14, 15), summary="Lunch meeting")
    google.add(edge(working_day, 9), edge(working_day, 10), summary="Reminder", transparency="transparent")
    calendar_sync.sync_once(events)

    free = free_hours(conn, working_day)
    assert free.isdisjoint({"13:00", "13:30", "14:00"})
    assert {"09:00", "12:30", "14:30"} <= free
    with pytest.raises(booking.SlotUnavailable):
        booking.create_booking(conn, "Ali", ALI, at(working_day, 14))
    created = booking.create_booking(conn, "Ali", ALI, at(working_day, 12))
    with pytest.raises(booking.SlotUnavailable):
        booking.reschedule_booking(conn, created.id, ALI, at(working_day, 13))


def test_an_all_day_event_closes_the_day(conn, google, events, working_day):
    google.add({"date": str(working_day)}, {"date": str(working_day + timedelta(days=1))})
    calendar_sync.sync_once(events)
    assert free_hours(conn, working_day) == set()

    google.events.clear()
    calendar_sync.sync_once(events)
    assert len(free_hours(conn, working_day)) == 16


def test_a_cancelled_booking_frees_its_time_at_once(conn, google, events, working_day):
    created = booking.create_booking(conn, "Ali", ALI, at(working_day, 10))
    calendar_sync.sync_once(events)
    booking.cancel_booking(conn, created.id, ALI)
    assert "10:00" in free_hours(conn, working_day)


def test_the_server_syncs_in_the_background_and_recovers(google, events, working_day, monkeypatch):
    monkeypatch.setattr(calendar_sync, "SYNC_SECONDS", 0.05)
    monkeypatch.setattr(calendar_sync, "open_events", lambda: events)
    google.down = True
    with TestClient(app, headers={"X-API-Key": "test-key"}) as client:
        body = {"name": "Ali", "phone": ALI, "start": at(working_day, 10).isoformat()}
        assert client.post("/bookings", json=body).status_code == 201
        google.down = False
        deadline = clock.monotonic() + 5
        while not google.live() and clock.monotonic() < deadline:
            clock.sleep(0.05)
    assert len(google.live()) == 1


def test_an_older_database_is_upgraded_with_its_bookings(working_day):
    old = sqlite3.connect(config.DATABASE_PATH)
    for statement in db.MIGRATIONS[0]:
        old.execute(statement)
    old.execute("INSERT INTO customers VALUES (1, 'Ali', ?)", (ALI,))
    start = booking.to_utc_text(at(working_day, 10).replace(tzinfo=config.TIMEZONE))
    end = booking.to_utc_text(at(working_day, 10, 30).replace(tzinfo=config.TIMEZONE))
    old.execute("INSERT INTO bookings VALUES (1, 1, ?, ?, 'confirmed', ?, ?)", (start, end, start, start))
    old.commit()
    old.close()

    conn = db.connect(config.DATABASE_PATH)
    db.init_db(conn)
    db.init_db(conn)  # a second start changes nothing
    assert [b.id for b in booking.upcoming_bookings(conn, ALI)] == [1]
    assert len(conn.execute("SELECT event_id FROM bookings").fetchone()[0]) == 32
    conn.close()
