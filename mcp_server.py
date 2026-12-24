from contextlib import contextmanager
from datetime import date, datetime
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

import booking
import config
import db
from schemas import Booking

# This server talks MCP over stdin/stdout, so nothing in it may print. The SDK logs to stderr.
server = MCPServer("booking")

Phone = Annotated[str, Field(description="Customer phone number")]
BookingId = Annotated[int, Field(description="Booking number")]
Start = Annotated[datetime, Field(description="Start time in business time, YYYY-MM-DDTHH:MM")]


@contextmanager
def booking_db():
    conn = db.connect(config.DATABASE_PATH)
    try:
        yield conn
    except booking.BookingError as error:
        # Expected failures go back as a readable tool error. Anything else is a crash,
        # which the SDK reports without its details.
        raise ToolError(str(error)) from None
    finally:
        conn.close()


@server.tool()
def check_availability(day: Annotated[date, Field(description="Day to check, YYYY-MM-DD")]) -> list[str]:
    """List the free appointment start times (HH:MM, business time) on a day."""
    with booking_db() as conn:
        return [slot.strftime("%H:%M") for slot in booking.available_slots(conn, day)]


@server.tool()
def list_my_bookings(phone: Phone) -> list[Booking]:
    """List the customer's upcoming confirmed bookings."""
    with booking_db() as conn:
        return booking.upcoming_bookings(conn, phone)


@server.tool()
def create_booking(name: Annotated[str, Field(description="Customer name")], phone: Phone, start: Start) -> Booking:
    """Book an appointment. Call it only after the customer has confirmed the exact time."""
    with booking_db() as conn:
        return booking.create_booking(conn, name, phone, start)


@server.tool()
def cancel_booking(booking_id: BookingId, phone: Phone) -> Booking:
    """Cancel one of the customer's upcoming bookings."""
    with booking_db() as conn:
        return booking.cancel_booking(conn, booking_id, phone)


@server.tool()
def reschedule_booking(booking_id: BookingId, phone: Phone, new_start: Start) -> Booking:
    """Move one of the customer's upcoming bookings to a new time."""
    with booking_db() as conn:
        return booking.reschedule_booking(conn, booking_id, phone, new_start)


if __name__ == "__main__":
    conn = db.connect(config.DATABASE_PATH)
    db.init_db(conn)
    conn.close()
    server.run()
