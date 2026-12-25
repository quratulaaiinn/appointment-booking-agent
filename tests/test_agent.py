import asyncio
from datetime import date, datetime, time, timedelta

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from mcp import Client

import booking
import config
import mcp_server
import monitoring
from agent import BAD_PHONE, FAILED, HELP, STOPPED, TRY_AGAIN, BookingAgent, merge, take_phone, yes_or_no
from dates import say_day
from llm import LLMError
from schemas import SpokenDay, SpokenTime, Understanding

pytestmark = pytest.mark.anyio

ALI = "03001234567"
SARA = "03119876543"


class FakeReader:
    """Stands in for Gemini. Unknown messages add nothing, like a message that only answers a question."""

    def __init__(self, day):
        in_days = SpokenDay(days_from_today=(day - datetime.now(config.TIMEZONE).date()).days)
        self.answers = {
            "book": Understanding(intent="book"),
            "book it all": Understanding(intent="book", day=in_days, time=SpokenTime(hour=4), name="Ali"),
            "that day": Understanding(day=in_days),
            "at 4": Understanding(time=SpokenTime(hour=4)),
            "at 5": Understanding(time=SpokenTime(hour=5)),
            "yes but at 3": Understanding(time=SpokenTime(hour=3)),
            "I am Ali, [PHONE]": Understanding(name="Ali"),
            "what is free?": Understanding(intent="check"),
            "what is free that day?": Understanding(intent="check", day=in_days),
            "sunday": Understanding(intent="check", day=SpokenDay(weekday="sunday")),
            "my bookings": Understanding(intent="list"),
            "cancel my booking": Understanding(intent="cancel"),
            "number 2": Understanding(booking_id=2),
            "move it to 3": Understanding(intent="reschedule", time=SpokenTime(hour=3)),
            "move it to 5": Understanding(intent="reschedule", time=SpokenTime(hour=5)),
            "forget it": Understanding(intent="stop"),
            "cancel it and do it for 3": Understanding(intent="cancel", booking_id=1, time=SpokenTime(hour=3)),
            "cancel my 11 o'clock": Understanding(intent="cancel", time=SpokenTime(hour=11)),
            "I want it at 3": Understanding(time=SpokenTime(hour=3)),
            "move number 1 to 3": Understanding(intent="reschedule", booking_id=1, time=SpokenTime(hour=3)),
            "book it at 3": Understanding(intent="book", time=SpokenTime(hour=3)),
        }
        self.seen = []
        self.replies_seen = []

    async def read(self, message, last_reply):
        self.seen.append(message)
        self.replies_seen.append(last_reply)
        if message == "gemini is down":
            raise LLMError("down")
        return self.answers.get(message, Understanding())


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def reader(working_day):
    return FakeReader(working_day)


@pytest.fixture
async def tools(conn):
    async with Client(mcp_server.server) as client:
        yield client


@pytest.fixture
def say(tools, reader):
    agent = BookingAgent(tools, reader, InMemorySaver())

    async def send(message, session="one"):
        return (await agent.respond(session, message)).reply

    send.full = lambda message: agent.respond("one", message)
    return send


def at(day, hour):
    return datetime.combine(day, time(hour))


async def test_books_only_after_a_yes(say, reader, conn, working_day):
    day = say_day(working_day)
    assert await say("book") == "Which day would suit you?"
    assert await say("that day") == f"Here's what's open on {day}: 9:00 AM to 4:30 PM. What time would suit you?"
    assert await say("at 4") == "Could I have your name and phone number, please?"
    question = await say("I am Ali, 0300 123-4567")
    assert question == f"Just to confirm: Ali, {day} at 4:00 PM, phone 0300 123-4567. Shall I book it?"
    assert booking.upcoming_bookings(conn, ALI) == []

    assert await say("haan") == f"All set, you're booked for {day} at 4:00 PM. Your booking number is 1."
    assert [b.start.hour for b in booking.upcoming_bookings(conn, ALI)] == [16]


async def test_the_llm_never_sees_the_phone_number(say, reader):
    await say("book")
    await say("I am Ali, 0300 123-4567")
    await say("+92 300 1234567")
    assert reader.seen == ["book", "I am Ali, [PHONE]"]

    await say("book it all")
    await say("yes but at 3")
    assert reader.replies_seen[-1].endswith("phone [PHONE]. Shall I book it?")


async def test_a_wrong_phone_number_is_asked_for_again(say, conn, working_day):
    await say("book it all")
    assert await say("033414843450889") == BAD_PHONE
    assert (await say("+92 300 1234567")).startswith(f"Just to confirm: Ali, {say_day(working_day)} at 4:00 PM")
    await say("yes")
    assert len(booking.upcoming_bookings(conn, ALI)) == 1


async def test_no_changes_nothing(say, conn):
    await say(f"{ALI}")
    await say("book it all")
    assert await say("nahi") == STOPPED
    assert booking.upcoming_bookings(conn, ALI) == []


async def test_a_change_instead_of_a_yes_is_confirmed_again(say, conn, working_day):
    await say(ALI)
    await say("book it all")
    question = f"Just to confirm: Ali, {say_day(working_day)} at 3:00 PM, phone {ALI}. Shall I book it?"
    assert await say("yes but at 3") == question
    assert booking.upcoming_bookings(conn, ALI) == []
    await say("yes")
    assert [b.start.hour for b in booking.upcoming_bookings(conn, ALI)] == [15]


async def test_a_taken_time_offers_the_closest_free_ones(say, conn, working_day):
    booking.create_booking(conn, "Sara", SARA, at(working_day, 16))
    reply = await say("book it all")
    assert reply.endswith("The nearest free times are 3:00 PM, 3:30 PM, 4:30 PM.")


async def test_a_time_taken_while_waiting_for_the_yes(say, conn, working_day):
    await say(ALI)
    await say("book it all")
    booking.create_booking(conn, "Sara", SARA, at(working_day, 16))
    assert await say("yes") == "That time is already booked. What other time would suit you?"
    assert booking.upcoming_bookings(conn, ALI) == []


async def test_asking_what_is_free_keeps_the_booking_going(say, working_day):
    await say("book")
    await say("that day")
    assert (await say("what is free?")).endswith("What time would suit you?")
    assert await say("at 4") == "Could I have your name and phone number, please?"


async def test_availability_and_closed_days(say, working_day):
    reply = await say("what is free that day?")
    assert reply == f"Here's what's open on {say_day(working_day)}: 9:00 AM to 4:30 PM. Would you like me to book one?"
    assert await say("sunday") == "We are closed on Sundays. Is there another day that works for you?"


async def test_reschedule_keeps_the_day(say, conn, working_day):
    created = booking.create_booking(conn, "Ali", ALI, at(working_day, 10))
    assert await say("move it to 3") == "What phone number did you book with?"
    assert await say(ALI) == f"Shall I move your visit (booking #1) to {say_day(working_day)} at 3:00 PM?"
    await say("ok")
    moved = booking.upcoming_bookings(conn, ALI)
    assert [(b.id, b.start.hour) for b in moved] == [(created.id, 15)]


async def test_cancel_asks_which_booking(say, conn, working_day):
    booking.create_booking(conn, "Ali", ALI, at(working_day, 10))
    booking.create_booking(conn, "Ali", ALI, at(working_day, 11))
    await say("cancel my booking")
    which = await say(ALI)
    assert which.startswith(f"Which visit do you mean? You have {say_day(working_day)} at 10:00 AM (booking #1)")
    assert await say("number 2") == f"Shall I cancel your visit on {say_day(working_day)} at 11:00 AM (booking #2)?"
    assert await say("yes cancel it") == f"Done, your visit on {say_day(working_day)} at 11:00 AM is cancelled."
    assert [b.id for b in booking.upcoming_bookings(conn, ALI)] == [1]


async def test_cancel_never_ignores_a_time_it_cannot_place(say, conn, working_day):
    booking.create_booking(conn, "Ali", ALI, at(working_day, 10))
    booking.create_booking(conn, "Ali", ALI, at(working_day, 11))
    await say(ALI)
    assert (await say("cancel it and do it for 3")).startswith("Which visit do you mean?")
    assert (await say("cancel my 11 o'clock")).endswith("(booking #2)?")


async def test_a_new_time_right_after_booking_moves_it(say, conn, working_day):
    await say(ALI)
    await say("book it all")
    await say("yes")
    assert await say("I want it at 3") == f"Shall I move your visit (booking #1) to {say_day(working_day)} at 3:00 PM?"


@pytest.mark.parametrize("message", ["I want it at 3", "book it at 3", "move number 1 to 3", "move it to 3"])
async def test_a_new_time_right_after_cancelling_books_the_same_day(say, conn, working_day, message):
    await say(ALI)
    await say("book it all")
    for step in ("yes", "cancel my booking", "yes", "hello"):
        await say(step)
    assert (await say(message)).startswith(f"Just to confirm: Ali, {say_day(working_day)} at 3:00 PM")


async def test_a_day_just_checked_wins_over_the_cancelled_one():
    cancelled = {"status": "cancelled", "start": "2026-12-22T16:00"}
    state = {"intent": "check", "day": "2026-12-25", "last_booking": cancelled}
    said = Understanding(intent="book", time=SpokenTime(hour=3))
    assert {**state, **merge(state, said, date(2026, 12, 21))}["day"] == "2026-12-25"


async def test_a_time_chosen_during_a_move_stays_a_move(say, conn, working_day):
    booking.create_booking(conn, "Ali", ALI, at(working_day, 10))
    await say(ALI)
    await say("move it to 5")
    assert await say("book it at 3") == f"Shall I move your visit (booking #1) to {say_day(working_day)} at 3:00 PM?"


async def test_cancel_during_a_booking_drops_it(say, conn, working_day):
    booking.create_booking(conn, "Ali", ALI, at(working_day, 10))
    await say(ALI)
    await say("book it all")
    assert await say("cancel my booking") == STOPPED
    assert (await say("cancel my booking")).endswith("at 10:00 AM (booking #1)?")


async def test_an_earlier_availability_check_does_not_filter_a_cancel(say, conn, working_day):
    booking.create_booking(conn, "Ali", ALI, at(working_day + timedelta(days=7), 10))
    await say(ALI)
    await say("what is free that day?")
    assert (await say("cancel my booking")).endswith("at 10:00 AM (booking #1)?")


async def test_closing_time_is_explained(say, working_day):
    await say("book")
    await say("that day")
    assert await say("at 5") == (
        f"Sorry, 5:00 PM isn't available on {say_day(working_day)}. "
        "The first appointment is at 9:00 AM and the last at 4:30 PM. "
        "The nearest free times are 3:30 PM, 4:00 PM, 4:30 PM."
    )


async def test_another_phone_sees_no_bookings(say, conn, working_day):
    booking.create_booking(conn, "Ali", ALI, at(working_day, 10))
    await say("my bookings")
    assert await say(SARA) == "I couldn't find any upcoming visits for that phone number."
    assert (await say("cancel my booking")).startswith("I couldn't find any upcoming visits")


async def test_stop_and_small_talk(say):
    assert await say("hello") == HELP
    await say("book")
    assert await say("forget it") == STOPPED
    assert await say("hello") == HELP


async def test_sessions_are_separate(say, conn):
    await say(ALI)
    await say("book it all")
    assert await say("yes", session="two") == HELP
    assert booking.upcoming_bookings(conn, ALI) == []


async def test_a_double_yes_books_once(say, conn):
    await say(ALI)
    await say("book it all")
    replies = await asyncio.gather(say("yes"), say("yes"))
    assert replies[0].startswith("All set") and replies[1] == HELP
    assert len(booking.upcoming_bookings(conn, ALI)) == 1


async def test_the_chat_survives_a_restart(tools, reader, tmp_path, conn):
    file = str(tmp_path / "checkpoints.db")
    async with AsyncSqliteSaver.from_conn_string(file) as saver:
        before = BookingAgent(tools, reader, saver)
        await before.respond("one", ALI)
        await before.respond("one", "book it all")
    async with AsyncSqliteSaver.from_conn_string(file) as saver:
        assert (await BookingAgent(tools, reader, saver).respond("one", "yes")).reply.startswith("All set")
    assert len(booking.upcoming_bookings(conn, ALI)) == 1


async def test_buttons_and_booking_belong_to_one_reply(say, conn, working_day):
    booking.create_booking(conn, "Sara", SARA, at(working_day, 16))
    await say(ALI)
    assert (await say.full("book it all")).options == ["3:00 PM", "3:30 PM", "4:30 PM"]
    question = await say.full("yes but at 3")
    assert (question.options, question.booking) == (["Yes", "No"], None)
    booked = await say.full("yes")
    assert (booked.options, booked.booking.id, booked.booking.status) == ([], 2, "confirmed")
    after = await say.full("hello")
    assert (after.options, after.booking) == ([], None)


async def test_gemini_failure_keeps_the_request(say):
    await say("book")
    assert await say("gemini is down") == TRY_AGAIN
    assert "What time would suit you?" in await say("that day")


async def test_each_turn_records_its_tools_and_errors(say):
    await say("book")
    with monitoring.track_turn() as turn:
        await say("that day")
    assert turn.tools == ["check_availability"] and turn.error is None
    with monitoring.track_turn() as turn:
        await say("gemini is down")
    assert turn.tools == [] and turn.error == "gemini"


@pytest.mark.parametrize("broken", ["create_booking", "upcoming_bookings"])
async def test_a_tool_crash_is_never_reported_as_a_result(say, monkeypatch, conn, broken):
    def crash(*args, **kwargs):
        raise RuntimeError("disk full")

    await say(ALI)
    await say("book it all")
    with monkeypatch.context() as patch:
        patch.setattr(booking, broken, crash)
        assert await say("yes" if broken == "create_booking" else "my bookings") == FAILED
    assert await say("my bookings") == "I couldn't find any upcoming visits for that phone number."


@pytest.mark.parametrize(
    ("message", "phone", "text"),
    [
        ("I am Ali, 0300-1234567.", "0300-1234567", "I am Ali, [PHONE]."),
        ("+92 (300) 1234567", "+92 (300) 1234567", "[PHONE]"),
        ("Ali 03001234567 0889", "03001234567", "Ali [PHONE] 0889"),
        ("0092 3001234567", "0092 3001234567", "[PHONE]"),
        ("on 25-12-2026 16:00", None, "on 25-12-2026 16:00"),
        ("booking 12 at 4 30", None, "booking 12 at 4 30"),
    ],
)
async def test_take_phone(message, phone, text):
    assert take_phone(message) == (phone, text)


@pytest.mark.parametrize(
    ("message", "action", "expected"),
    [
        ("Yes please!", "book", "yes"),
        ("haan ji kar do", "book", "yes"),
        ("theek hai", "book", "yes"),
        ("جی ہاں", "book", "yes"),
        ("yes, cancel it", "cancel", "yes"),
        ("ok cancel", "book", None),
        ("nahi", "book", "no"),
        ("no thanks", "book", "no"),
        ("yes but at 5", "book", None),
        ("yes no", "book", None),
        ("please", "book", None),
        ("", "book", None),
    ],
)
async def test_yes_or_no(message, action, expected):
    assert yes_or_no(message, action) == expected
