import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time
from threading import Barrier
from zoneinfo import ZoneInfo

import pytest

import booking
import config
import db

KARACHI = ZoneInfo("Asia/Karachi")
NOW = datetime(2026, 12, 21, 8, 0, tzinfo=UTC)  # Monday 13:00 in Karachi
MONDAY = date(2026, 12, 21)
TUESDAY = date(2026, 12, 22)
ALI = "03001234567"
SARA = "03119876543"


def at(hour, minute=0, day=TUESDAY):
    return datetime.combine(day, time(hour, minute), tzinfo=KARACHI)


def book(conn, start, phone=ALI, name="Ali Khan"):
    return booking.create_booking(conn, name, phone, start, now=NOW)


def test_slots_cover_opening_hours():
    slots = booking.slots_for_day(TUESDAY)
    assert len(slots) == 16
    assert slots[0] == at(9)
    assert slots[-1] == at(16, 30)


def test_available_slots_skip_past_and_booked_times(conn):
    book(conn, at(10))
    tuesday = booking.available_slots(conn, TUESDAY, now=NOW)
    assert at(10) not in tuesday
    assert len(tuesday) == 15
    assert booking.available_slots(conn, MONDAY, now=NOW)[0] == at(13, 30, MONDAY)


@pytest.mark.parametrize(
    "day, message",
    [
        (date(2026, 12, 20), "already passed"),
        (date(2026, 12, 27), "closed on Sundays"),
        (date(2027, 1, 21), "30 days ahead"),
    ],
)
def test_available_slots_rejects_days_that_cannot_be_booked(conn, day, message):
    with pytest.raises(booking.InvalidRequest, match=message):
        booking.available_slots(conn, day, now=NOW)


def test_booking_is_stored_in_utc_and_returned_in_business_time(conn):
    created = book(conn, datetime(2026, 12, 22, 16, 0))  # no timezone: read as business time
    assert created.start == at(16)
    assert created.end == at(16, 30)
    assert created.status == "confirmed"
    row = conn.execute("SELECT start_utc FROM bookings WHERE id = ?", (created.id,)).fetchone()
    assert row["start_utc"] == "2026-12-22T11:00:00Z"


def test_start_with_timezone_is_converted_to_business_time(conn):
    assert book(conn, datetime(2026, 12, 22, 5, 0, tzinfo=UTC)).start == at(10)


@pytest.mark.parametrize(
    "start, message",
    [
        (at(10, 15), "every 30 minutes"),
        (at(8, 30), "every 30 minutes"),
        (at(17), "every 30 minutes"),
        (at(12, day=MONDAY), "already passed"),
        (at(10, day=date(2026, 12, 27)), "closed on Sundays"),
        (at(10, day=date(2027, 1, 21)), "30 days ahead"),
    ],
)
def test_rejects_start_times_outside_the_rules(conn, start, message):
    with pytest.raises(booking.InvalidRequest, match=message):
        book(conn, start)


@pytest.mark.parametrize("name, phone", [("  ", ALI), ("Ali", "12345"), ("Ali", "0300-abc-4567")])
def test_rejects_missing_name_or_bad_phone(conn, name, phone):
    with pytest.raises(booking.InvalidRequest):
        booking.create_booking(conn, name, phone, at(10), now=NOW)


def test_second_booking_for_same_slot_is_rejected(conn):
    book(conn, at(10))
    with pytest.raises(booking.SlotUnavailable):
        book(conn, at(10), phone=SARA, name="Sara")


def test_database_itself_blocks_two_confirmed_bookings_in_one_slot(conn):
    book(conn, at(10))
    insert = (
        "INSERT INTO bookings (customer_id, start_utc, end_utc, status, created_at, updated_at) "
        "VALUES (1, '2026-12-22T05:00:00Z', '2026-12-22T05:30:00Z', ?, '', '')"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(insert, ("confirmed",))
    conn.execute(insert, ("cancelled",))


def test_concurrent_requests_for_one_slot_book_it_once(conn):
    workers = 8
    barrier = Barrier(workers)

    def attempt(i):
        own_conn = db.connect(config.DATABASE_PATH)
        try:
            barrier.wait()
            return booking.create_booking(own_conn, f"Customer {i}", f"030000000{i:02d}", at(10), now=NOW)
        finally:
            own_conn.close()

    with ThreadPoolExecutor(workers) as pool:
        futures = [pool.submit(attempt, i) for i in range(workers)]
    errors = [future.exception() for future in futures]

    assert sum(error is None for error in errors) == 1
    assert all(isinstance(error, booking.SlotUnavailable) for error in errors if error is not None)
    assert conn.execute("SELECT COUNT(*) FROM bookings").fetchone()[0] == 1


def test_cancel_frees_the_slot(conn):
    created = book(conn, at(10))
    assert booking.cancel_booking(conn, created.id, ALI, now=NOW).status == "cancelled"
    assert at(10) in booking.available_slots(conn, TUESDAY, now=NOW)
    book(conn, at(10), phone=SARA, name="Sara")


def test_cancelled_or_started_booking_cannot_be_changed(conn):
    created = book(conn, at(10))
    with pytest.raises(booking.BookingNotChangeable, match="started"):
        booking.cancel_booking(conn, created.id, ALI, now=at(10))
    booking.cancel_booking(conn, created.id, ALI, now=NOW)
    with pytest.raises(booking.BookingNotChangeable, match="cancelled"):
        booking.cancel_booking(conn, created.id, ALI, now=NOW)
    with pytest.raises(booking.BookingNotChangeable, match="cancelled"):
        booking.reschedule_booking(conn, created.id, ALI, at(11), now=NOW)


def test_reschedule_moves_the_same_booking(conn):
    created = book(conn, at(10))
    moved = booking.reschedule_booking(conn, created.id, ALI, at(15), now=NOW)
    assert moved.id == created.id
    assert moved.start == at(15)
    slots = booking.available_slots(conn, TUESDAY, now=NOW)
    assert at(10) in slots
    assert at(15) not in slots


def test_reschedule_to_a_taken_slot_leaves_booking_unchanged(conn):
    created = book(conn, at(10))
    book(conn, at(11), phone=SARA, name="Sara")
    with pytest.raises(booking.SlotUnavailable):
        booking.reschedule_booking(conn, created.id, ALI, at(11), now=NOW)
    assert booking.upcoming_bookings(conn, ALI, now=NOW)[0].start == at(10)


def test_another_phone_cannot_change_the_booking(conn):
    created = book(conn, at(10))
    with pytest.raises(booking.BookingNotFound):
        booking.cancel_booking(conn, created.id, SARA, now=NOW)
    with pytest.raises(booking.BookingNotFound):
        booking.reschedule_booking(conn, created.id, SARA, at(15), now=NOW)
    assert booking.upcoming_bookings(conn, ALI, now=NOW)[0].start == at(10)


def test_missing_booking_raises_not_found(conn):
    with pytest.raises(booking.BookingNotFound):
        booking.cancel_booking(conn, 999, ALI, now=NOW)
    with pytest.raises(booking.BookingNotFound):
        booking.reschedule_booking(conn, 999, ALI, at(15), now=NOW)


def test_upcoming_bookings_are_confirmed_future_ones_for_that_phone(conn):
    later = book(conn, at(15))
    sooner = book(conn, at(10))
    booking.cancel_booking(conn, book(conn, at(12)).id, ALI, now=NOW)
    book(conn, at(11), phone=SARA, name="Sara")
    found = booking.upcoming_bookings(conn, "0300 123-4567", now=NOW)
    assert [b.id for b in found] == [sooner.id, later.id]


def test_a_booking_is_found_however_the_phone_is_written(conn):
    created = book(conn, at(10), phone="+92 300 1234567")
    assert created.phone == ALI
    assert booking.cancel_booking(conn, created.id, "0092 300 1234567", now=NOW).status == "cancelled"


def test_same_phone_reuses_one_customer(conn):
    book(conn, at(10), name="Ali")
    book(conn, at(11), name="Ali Khan")
    assert conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0] == 1


def test_day_bookings_show_the_whole_day_for_the_owner(conn):
    morning = book(conn, at(9))
    cancelled = book(conn, at(12), phone=SARA, name="Sara")
    booking.cancel_booking(conn, cancelled.id, SARA, now=NOW)
    book(conn, at(10, day=date(2026, 12, 23)))
    assert [(b.id, b.status) for b in booking.day_bookings(conn, TUESDAY)] == [
        (morning.id, "confirmed"),
        (cancelled.id, "cancelled"),
    ]
