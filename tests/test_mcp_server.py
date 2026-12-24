import pytest
from mcp import Client

import booking
import mcp_server

pytestmark = pytest.mark.anyio

ALI = "03001234567"
SARA = "03119876543"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def client(conn):
    async with Client(mcp_server.server) as mcp_client:
        yield mcp_client


async def book(client, day, time="10:00", phone=ALI):
    return await client.call_tool("create_booking", {"name": "Ali Khan", "phone": phone, "start": f"{day}T{time}"})


async def test_exposes_only_the_five_booking_tools(client):
    tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    assert set(tools) == {
        "check_availability",
        "list_my_bookings",
        "create_booking",
        "cancel_booking",
        "reschedule_booking",
    }
    assert tools["create_booking"].input_schema["required"] == ["name", "phone", "start"]
    assert tools["cancel_booking"].input_schema["required"] == ["booking_id", "phone"]


async def test_book_reschedule_and_cancel(client, working_day):
    created = await book(client, working_day)
    assert not created.is_error
    booking_id = created.structured_content["id"]
    assert created.structured_content["start"] == f"{working_day}T10:00:00+05:00"

    free = await client.call_tool("check_availability", {"day": str(working_day)})
    assert "10:00" not in free.structured_content["result"]

    moved = await client.call_tool(
        "reschedule_booking", {"booking_id": booking_id, "phone": ALI, "new_start": f"{working_day}T15:00"}
    )
    assert moved.structured_content["start"] == f"{working_day}T15:00:00+05:00"

    mine = await client.call_tool("list_my_bookings", {"phone": ALI})
    assert [b["id"] for b in mine.structured_content["result"]] == [booking_id]

    cancelled = await client.call_tool("cancel_booking", {"booking_id": booking_id, "phone": ALI})
    assert cancelled.structured_content["status"] == "cancelled"


async def test_booking_errors_come_back_as_tool_errors(client, working_day):
    await book(client, working_day)
    taken = await book(client, working_day, phone=SARA)
    assert taken.is_error
    assert "That time is already booked." in taken.content[0].text


async def test_another_phone_cannot_cancel(client, working_day):
    booking_id = (await book(client, working_day)).structured_content["id"]
    result = await client.call_tool("cancel_booking", {"booking_id": booking_id, "phone": SARA})
    assert result.is_error
    assert "No booking with that number for this phone." in result.content[0].text


async def test_bad_arguments_are_rejected(client):
    result = await client.call_tool("check_availability", {"day": "tomorrow"})
    assert result.is_error


async def test_crash_details_stay_on_the_server(client, working_day, monkeypatch):
    def crash(*args, **kwargs):
        raise RuntimeError(r"C:\secret\path")

    monkeypatch.setattr(booking, "available_slots", crash)
    result = await client.call_tool("check_availability", {"day": str(working_day)})
    assert result.is_error
    assert "secret" not in result.content[0].text
