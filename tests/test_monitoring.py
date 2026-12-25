import json
import logging
from datetime import UTC, datetime, time, timedelta

import pytest

import booking
import monitoring
from monitoring import Turn

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


def test_a_turn_counts_what_happened_inside_it():
    monitoring.record_tool("check_availability")
    with monitoring.track_turn() as turn:
        monitoring.record_gemini(120, 30)
        monitoring.record_gemini(100, 20)
        monitoring.record_tool("check_availability")
        monitoring.record_error("gemini")
    assert (turn.gemini_calls, turn.input_tokens, turn.output_tokens) == (2, 220, 50)
    assert turn.tools == ["check_availability"] and turn.error == "gemini"
    assert turn.milliseconds >= 0


def test_stats_of_saved_turns(conn):
    for milliseconds in range(100, 1100, 100):
        monitoring.save_turn(conn, Turn(milliseconds, 1, 200, 20, ["book_appointment"]), NOW)
    monitoring.save_turn(conn, Turn(5000, error="crash"), NOW)
    monitoring.save_turn(conn, Turn(900, error="gemini"), NOW - timedelta(hours=2))
    monitoring.save_turn(conn, Turn(7000), NOW - timedelta(hours=30))

    chat = monitoring.stats(conn, 24, NOW)["chat"]
    assert chat["turns"] == 12
    assert chat["crash_rate"] == round(1 / 12, 4) and chat["gemini_error_rate"] == round(1 / 12, 4)
    assert chat["latency_ms"] == {"p50": 600, "p95": 5000, "max": 5000}
    assert (chat["gemini_calls"], chat["input_tokens"], chat["output_tokens"]) == (10, 2000, 200)
    assert monitoring.stats(conn, 1, NOW)["chat"]["turns"] == 11


def test_stats_with_no_traffic(conn):
    stats = monitoring.stats(conn, 24, NOW)
    assert stats["chat"]["turns"] == 0 and stats["chat"]["crash_rate"] is None
    assert stats["chat"]["latency_ms"] == {"p50": None, "p95": None, "max": None}
    assert stats["bookings"] == {"created": 0, "cancelled": 0}


def test_turns_older_than_the_window_are_removed(conn):
    monitoring.save_turn(conn, Turn(100), NOW - timedelta(days=monitoring.KEEP_DAYS + 1))
    monitoring.save_turn(conn, Turn(100), NOW)
    assert conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0] == 1


def test_stats_count_bookings_made_and_cancelled(conn, working_day):
    now = datetime.now(UTC)
    first = booking.create_booking(conn, "Ali Khan", "03001234567", datetime.combine(working_day, time(10)))
    booking.create_booking(conn, "Sara Ahmed", "03119876543", datetime.combine(working_day, time(11)))
    booking.cancel_booking(conn, first.id, "03001234567")
    assert monitoring.stats(conn, 1, now + timedelta(minutes=1))["bookings"] == {"created": 2, "cancelled": 1}


@pytest.mark.parametrize(
    ("values", "p50", "p95"), [([7], 7, 7), ([1, 2], 1, 2), (list(range(1, 101)), 50, 95), (list(range(1, 21)), 10, 19)]
)
def test_percentile_is_nearest_rank(values, p50, p95):
    assert (monitoring.percentile(values, 0.5), monitoring.percentile(values, 0.95)) == (p50, p95)


def test_logs_are_one_json_object_per_line():
    record = logging.LogRecord("api", logging.INFO, __file__, 1, "Chat turn", None, None)
    record.turn = {"milliseconds": 812, "tools": ["book_appointment"]}
    line = monitoring.JsonFormatter().format(record)
    assert "\n" not in line
    entry = json.loads(line)
    assert entry["message"] == "Chat turn" and entry["turn"]["milliseconds"] == 812 and entry["level"] == "INFO"
