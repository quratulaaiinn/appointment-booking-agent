from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

import config
import db


@pytest.fixture(autouse=True)
def business_settings(monkeypatch, tmp_path):
    # Fixed settings, so a local .env cannot change test results.
    monkeypatch.setattr(config, "DATABASE_PATH", tmp_path / "bookings.db")
    monkeypatch.setattr(config, "TIMEZONE", ZoneInfo("Asia/Karachi"))
    monkeypatch.setattr(config, "OPEN_TIME", time(9, 0))
    monkeypatch.setattr(config, "CLOSE_TIME", time(17, 0))
    monkeypatch.setattr(config, "SLOT_MINUTES", 30)
    monkeypatch.setattr(config, "WORKING_DAYS", {1, 2, 3, 4, 5, 6})
    monkeypatch.setattr(config, "BOOKING_WINDOW_DAYS", 30)
    monkeypatch.setattr(config, "API_KEY", "test-key")
    monkeypatch.setattr(config, "GEMINI_API_KEY", "")
    monkeypatch.setattr(config, "GOOGLE_CALENDAR_ID", "")


@pytest.fixture
def conn():
    connection = db.connect(config.DATABASE_PATH)
    db.init_db(connection)
    yield connection
    connection.close()


@pytest.fixture
def working_day():
    # For tests that go through the API or MCP, where the real clock is used.
    day = datetime.now(config.TIMEZONE).date()
    while True:
        day += timedelta(days=1)
        if day.isoweekday() in config.WORKING_DAYS:
            return day
