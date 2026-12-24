import sqlite3
from datetime import UTC, date, datetime, time, timedelta
from uuid import uuid4

import config
from db import transaction
from phones import clean_phone
from schemas import Booking


class BookingError(Exception):
    """A booking failure with a message that is safe to show the user."""


class InvalidRequest(BookingError):
    pass


class SlotUnavailable(BookingError):
    pass


class BookingNotFound(BookingError):
    pass


class BookingNotChangeable(BookingError):
    pass


SELECT_BOOKING = """
    SELECT bookings.id, customers.name, customers.phone, bookings.start_utc, bookings.end_utc, bookings.status
    FROM bookings JOIN customers ON customers.id = bookings.customer_id
"""


def to_utc_text(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def to_local(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=config.TIMEZONE)
    return moment.astimezone(config.TIMEZONE)


def slots_for_day(day: date) -> list[datetime]:
    if day.isoweekday() not in config.WORKING_DAYS:
        return []
    step = timedelta(minutes=config.SLOT_MINUTES)
    slot = datetime.combine(day, config.OPEN_TIME, tzinfo=config.TIMEZONE)
    close = datetime.combine(day, config.CLOSE_TIME, tzinfo=config.TIMEZONE)
    slots = []
    while slot + step <= close:
        slots.append(slot)
        slot += step
    return slots


def available_slots(conn: sqlite3.Connection, day: date, now: datetime | None = None) -> list[datetime]:
    now = now or datetime.now(UTC)
    _check_day(day, now)
    slots = [slot for slot in slots_for_day(day) if slot > now]
    if not slots:
        return []
    rows = conn.execute(
        "SELECT start_utc FROM bookings WHERE status = 'confirmed' AND start_utc BETWEEN ? AND ?",
        (to_utc_text(slots[0]), to_utc_text(slots[-1])),
    )
    taken = {row["start_utc"] for row in rows}
    return [slot for slot in slots if to_utc_text(slot) not in taken and not _is_busy(conn, slot)]


def create_booking(
    conn: sqlite3.Connection, name: str, phone: str, start: datetime, now: datetime | None = None
) -> Booking:
    now = now or datetime.now(UTC)
    name = _clean_name(name)
    phone = _clean_phone(phone)
    start = _check_start(start, now)
    end = start + timedelta(minutes=config.SLOT_MINUTES)
    stamp = to_utc_text(now)
    try:
        with transaction(conn):
            _check_not_busy(conn, start)
            customer_id = conn.execute(
                "INSERT INTO customers (name, phone) VALUES (?, ?) "
                "ON CONFLICT (phone) DO UPDATE SET name = excluded.name RETURNING id",
                (name, phone),
            ).fetchone()["id"]
            booking_id = conn.execute(
                "INSERT INTO bookings (customer_id, start_utc, end_utc, status, created_at, updated_at, event_id) "
                "VALUES (?, ?, ?, 'confirmed', ?, ?, ?)",
                (customer_id, to_utc_text(start), to_utc_text(end), stamp, stamp, uuid4().hex),
            ).lastrowid
    except sqlite3.IntegrityError as error:
        if error.sqlite_errorname != "SQLITE_CONSTRAINT_UNIQUE":
            raise
        raise SlotUnavailable("That time is already booked.") from None
    return _find_booking(conn, booking_id, phone)


def upcoming_bookings(conn: sqlite3.Connection, phone: str, now: datetime | None = None) -> list[Booking]:
    now = now or datetime.now(UTC)
    rows = conn.execute(
        SELECT_BOOKING
        + " WHERE customers.phone = ? AND bookings.status = 'confirmed' AND bookings.start_utc > ?"
        " ORDER BY bookings.start_utc",
        (_clean_phone(phone), to_utc_text(now)),
    )
    return [_to_booking(row) for row in rows]


def day_bookings(conn: sqlite3.Connection, day: date) -> list[Booking]:
    start = datetime.combine(day, time.min, tzinfo=config.TIMEZONE)
    end = start + timedelta(days=1)
    rows = conn.execute(
        SELECT_BOOKING + " WHERE bookings.start_utc >= ? AND bookings.start_utc < ? ORDER BY bookings.start_utc",
        (to_utc_text(start), to_utc_text(end)),
    )
    return [_to_booking(row) for row in rows]


def cancel_booking(conn: sqlite3.Connection, booking_id: int, phone: str, now: datetime | None = None) -> Booking:
    now = now or datetime.now(UTC)
    phone = _clean_phone(phone)
    with transaction(conn):
        _check_changeable(_find_booking(conn, booking_id, phone), now)
        conn.execute(
            "UPDATE bookings SET status = 'cancelled', updated_at = ?, version = version + 1 WHERE id = ?",
            (to_utc_text(now), booking_id),
        )
    return _find_booking(conn, booking_id, phone)


def reschedule_booking(
    conn: sqlite3.Connection, booking_id: int, phone: str, new_start: datetime, now: datetime | None = None
) -> Booking:
    now = now or datetime.now(UTC)
    phone = _clean_phone(phone)
    new_start = _check_start(new_start, now)
    new_end = new_start + timedelta(minutes=config.SLOT_MINUTES)
    try:
        with transaction(conn):
            _check_changeable(_find_booking(conn, booking_id, phone), now)
            _check_not_busy(conn, new_start)
            conn.execute(
                "UPDATE bookings SET start_utc = ?, end_utc = ?, updated_at = ?, version = version + 1 WHERE id = ?",
                (to_utc_text(new_start), to_utc_text(new_end), to_utc_text(now), booking_id),
            )
    except sqlite3.IntegrityError as error:
        if error.sqlite_errorname != "SQLITE_CONSTRAINT_UNIQUE":
            raise
        raise SlotUnavailable("That time is already booked.") from None
    return _find_booking(conn, booking_id, phone)


def _find_booking(conn: sqlite3.Connection, booking_id: int, phone: str) -> Booking:
    # A booking under another phone gets the same answer as a missing one, so ids can't be probed.
    row = conn.execute(
        SELECT_BOOKING + " WHERE bookings.id = ? AND customers.phone = ?", (booking_id, phone)
    ).fetchone()
    if row is None:
        raise BookingNotFound("No booking with that number for this phone.")
    return _to_booking(row)


def _check_day(day: date, now: datetime) -> None:
    today = now.astimezone(config.TIMEZONE).date()
    if day < today:
        raise InvalidRequest("That date has already passed.")
    if day > today + timedelta(days=config.BOOKING_WINDOW_DAYS):
        raise InvalidRequest(f"Bookings can be made up to {config.BOOKING_WINDOW_DAYS} days ahead.")
    if day.isoweekday() not in config.WORKING_DAYS:
        raise InvalidRequest(f"We are closed on {day:%A}s.")


def _check_start(start: datetime, now: datetime) -> datetime:
    start = to_local(start)
    _check_day(start.date(), now)
    if start not in slots_for_day(start.date()):
        raise InvalidRequest(
            f"Appointments start every {config.SLOT_MINUTES} minutes from {config.OPEN_TIME:%H:%M} "
            f"and must end by {config.CLOSE_TIME:%H:%M}."
        )
    if start <= now:
        raise InvalidRequest("That time has already passed.")
    return start


def _is_busy(conn: sqlite3.Connection, start: datetime) -> bool:
    end = start + timedelta(minutes=config.SLOT_MINUTES)
    row = conn.execute(
        "SELECT 1 FROM busy_times WHERE start_utc < ? AND end_utc > ?", (to_utc_text(end), to_utc_text(start))
    ).fetchone()
    return row is not None


def _check_not_busy(conn: sqlite3.Connection, start: datetime) -> None:
    if _is_busy(conn, start):
        raise SlotUnavailable("That time is not available.")


def _check_changeable(booking: Booking, now: datetime) -> None:
    if booking.status != "confirmed":
        raise BookingNotChangeable("This booking is already cancelled.")
    if booking.start <= now:
        raise BookingNotChangeable("This booking has already started.")


def _clean_name(name: str) -> str:
    name = " ".join(name.split())
    if not 1 <= len(name) <= 100:
        raise InvalidRequest("Please give a name between 1 and 100 characters.")
    return name


def _clean_phone(phone: str) -> str:
    cleaned = clean_phone(phone)
    if cleaned is None:
        raise InvalidRequest("Please give a full phone number, such as 0300 1234567.")
    return cleaned


def _to_booking(row: sqlite3.Row) -> Booking:
    return Booking(
        id=row["id"],
        name=row["name"],
        phone=row["phone"],
        start=to_local(datetime.fromisoformat(row["start_utc"])),
        end=to_local(datetime.fromisoformat(row["end_utc"])),
        status=row["status"],
    )
