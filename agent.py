import asyncio
import logging
import os
import re
import sys
from contextlib import asynccontextmanager
from datetime import date, datetime, time
from typing import Literal, TypedDict
from weakref import WeakValueDictionary

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from mcp import Client, StdioServerParameters

import config
import monitoring
from dates import closest, last_start, resolve_day, resolve_time, say_day, say_time, say_times
from llm import LLMError, MessageReader
from phones import clean_phone
from schemas import AgentReply, Booking, Understanding

logger = logging.getLogger(__name__)

HELP = "Happy to help. Would you like to book a visit, or move or cancel one?"
STOPPED = "No problem, I haven't changed anything."
BAD_PHONE = "That phone number doesn't look right. Could you send it in full, like 0300 1234567?"
OTHER_DAY = "Is there another day that works for you?"
TRY_AGAIN = "Sorry, I'm having a little trouble right now. Could you send that again in a moment?"
FAILED = (
    "Sorry, something went wrong on our side. If you were booking or changing a visit, "
    "ask me to show your bookings to check whether it went through."
)

# 10 to 15 digits, written together or with separators, but not a date such as 25-12-2026.
PHONE = re.compile(
    r"(?<![\d-])(?!\d{1,4}-\d{1,2}-\d{1,4}\b)(?:\+?\d{10,15}|\+?\d(?:[\s()-]{0,2}\d){9,14})(?!\d)"
)

YES = {"yes", "y", "yeah", "yep", "sure", "ok", "okay", "confirm", "haan", "han", "ji", "jee", "theek", "ہاں", "جی"}
NO = {"no", "n", "nope", "nahi", "nahin", "mat", "نہیں"}
FILLER = {"please", "thanks", "hai", "kar", "karo", "do", "it", "ji", "jee"}


class State(TypedDict, total=False):
    message: str
    reply: str
    options: list[str]
    booking: dict | None  # what this turn made or changed
    last_booking: dict | None  # the same, but remembered for "move it to 5"
    intent: str | None
    name: str | None
    phone: str | None
    day: str | None  # YYYY-MM-DD
    time: str | None  # HH:MM, 24 hour
    booking_id: int | None
    booking_start: str | None


# The name and phone are kept, so a second request in the same chat doesn't ask for them again.
REQUEST_DONE: State = {"intent": None, "day": None, "time": None, "booking_id": None, "booking_start": None}


class ToolFailed(Exception):
    """A tool refused the request, with a message that is safe to show the customer."""


def take_phone(message: str) -> tuple[str | None, str]:
    found = PHONE.search(message)
    return found and found.group(), PHONE.sub("[PHONE]", message)


def yes_or_no(message: str, action: str) -> Literal["yes", "no"] | None:
    # Every word has to agree. "Yes but at 5" is a change to the request, not a yes, and
    # "ok cancel" is a yes only when the question was about cancelling.
    words = set(re.findall(r"\w+", message.lower()))
    if words & NO and words <= NO | FILLER:
        return "no"
    if words & YES and words <= YES | FILLER | {action}:
        return "yes"
    return None


def merge(state: State, said: Understanding, today: date) -> State:
    """Add what the customer just said to what is already known."""
    update: State = {}
    current = state.get("intent")
    last = state.get("last_booking")
    if last and last["status"] == "cancelled" and said.intent == "reschedule" and said.booking_id == last["id"]:
        # A cancelled booking can't be moved, so wanting it at another time is a new booking.
        said = said.model_copy(update={"intent": "book", "booking_id": None})

    choosing_time = current in ("book", "reschedule")
    if current == "book" and said.intent == "cancel" and not (said.booking_id or said.day or said.time):
        # Nothing is booked yet, so "cancel it" drops the request.
        update["intent"] = "stop"
    elif choosing_time and said.intent in ("check", "book", "reschedule") and not said.booking_id:
        # "What else is free?" or "book 3 pm then" still belongs to the request in progress.
        if said.intent == "check":
            update["time"] = None
    elif said.intent and said.intent != current:
        # Only a question about free times leads on to a booking with the same day and time.
        if current != "check" or said.intent not in ("book", "reschedule"):
            update = REQUEST_DONE.copy()
        update["intent"] = said.intent
    if said.name:
        update["name"] = said.name
    if said.booking_id:
        update["booking_id"] = said.booking_id
    if said.day and (day := resolve_day(said.day, today)):
        update["day"] = day.isoformat()
        if current == "cancel" and not said.booking_id:
            # "No, the Friday one" picks another booking.
            update["booking_id"] = None
    if said.time:
        update["time"] = resolve_time(said.time).isoformat("minutes")

    if current is None and not said.intent and (said.day or said.time):
        # "I want it at 5" with nothing in progress is about the booking just made, or a new one.
        if last and last["status"] == "confirmed":
            update |= {"intent": "reschedule", "booking_id": last["id"]}
        else:
            update["intent"] = "book"
    if update.get("intent") == "book" and said.time and last and last["status"] == "cancelled":
        # Booking again right after cancelling means the same day, unless they name another.
        update["day"] = {**state, **update}.get("day") or last["start"][:10]
    return update


def say_start(start: datetime) -> str:
    return f"{say_day(start)} at {say_time(start.time())}"


def say_booking(booking: Booking) -> str:
    return f"{say_start(booking.start)} (booking #{booking.id})"


class BookingAgent:
    """Each node does one job, then names the next node or ends the turn with a reply."""

    def __init__(self, tools: Client, reader: MessageReader, checkpointer: BaseCheckpointSaver):
        self.tools = tools
        self.reader = reader
        self.locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

        graph = StateGraph(State)
        graph.add_node(self.understand)
        graph.add_node(self.show_times)
        graph.add_node(self.show_bookings)
        graph.add_node(self.find_booking)
        graph.add_node(self.find_time)
        graph.add_node(self.get_contact)
        graph.add_node(self.confirm)
        graph.add_node(self.act)
        graph.add_edge(START, "understand")
        graph.add_edge("show_times", END)
        graph.add_edge("show_bookings", END)
        graph.add_edge("act", END)
        self.graph = graph.compile(checkpointer=checkpointer)

    async def respond(self, session_id: str, message: str) -> AgentReply:
        thread = {"configurable": {"thread_id": session_id}}
        # One turn at a time per session, so a double-clicked "yes" cannot run twice.
        async with self.locks.setdefault(session_id, asyncio.Lock()):
            try:
                waiting = (await self.graph.aget_state(thread)).interrupts
                turn = Command(resume=message) if waiting else {"message": message}
                result = await self.graph.ainvoke(turn, thread, version="v2")
            except Exception:
                logger.exception("Turn failed, session %.8s", session_id)
                monitoring.record_error("crash")
                return AgentReply(reply=FAILED)
        return AgentReply.model_validate(result.interrupts[0].value if result.interrupts else result.value)

    async def understand(
        self, state: State
    ) -> Command[Literal["show_times", "show_bookings", "find_booking", "find_time", "__end__"]]:
        phone, text = take_phone(state["message"])
        update: State = {"options": [], "booking": None}
        bad_phone = phone is not None and clean_phone(phone) is None
        if phone and not bad_phone:
            update["phone"] = phone
        try:
            # A message that is only a phone number has nothing left for the LLM to read.
            only_phone = text.strip() == "[PHONE]"
            last_reply = PHONE.sub("[PHONE]", state.get("reply", ""))
            said = Understanding() if only_phone else await self.reader.read(text, last_reply)
        except LLMError as error:
            logger.warning("Message not read: %s", error)
            monitoring.record_error("gemini")
            return Command(goto=END, update={**update, "reply": TRY_AGAIN})

        update |= merge(state, said, datetime.now(config.TIMEZONE).date())
        intent = update.get("intent", state.get("intent"))
        if intent == "stop":
            return Command(goto=END, update={**update, **REQUEST_DONE, "reply": STOPPED})
        if bad_phone:
            return Command(goto=END, update={**update, "reply": BAD_PHONE})
        if intent is None:
            return Command(goto=END, update={**update, "reply": HELP})
        next_node = {
            "check": "show_times",
            "list": "show_bookings",
            "book": "find_time",
            "reschedule": "find_booking",
            "cancel": "find_booking",
        }[intent]
        return Command(goto=next_node, update=update)

    async def show_times(self, state: State) -> State:
        if not state.get("day"):
            return {"reply": "Which day would you like me to check?"}
        day = date.fromisoformat(state["day"])
        try:
            free = await self.free_times(day)
        except ToolFailed as error:
            return {"reply": f"{error} {OTHER_DAY}", "day": None}
        if not free:
            return {"reply": f"Sorry, {say_day(day)} is fully booked. {OTHER_DAY}", "day": None}
        if not state.get("time"):
            return {"reply": f"Here's what's open on {say_day(day)}: {say_times(free)}. Would you like me to book one?"}
        wanted = time.fromisoformat(state["time"])
        if wanted in free:
            return {"reply": f"Yes, {say_time(wanted)} is free on {say_day(day)}. Shall I book it for you?"}
        return {**self.not_free(day, wanted, free), "time": None}

    async def show_bookings(self, state: State) -> State:
        if not state.get("phone"):
            return {"reply": "What phone number did you book with?"}
        bookings = await self.bookings_of(state["phone"])
        if not bookings:
            reply = "I couldn't find any upcoming visits for that phone number."
        else:
            reply = "Your upcoming visits: " + "; ".join(map(say_booking, bookings)) + "."
        return {**REQUEST_DONE, "reply": reply}

    async def find_booking(self, state: State) -> Command[Literal["find_time", "confirm", "__end__"]]:
        if not state.get("phone"):
            return Command(goto=END, update={"reply": "What phone number did you book with?"})
        bookings = await self.bookings_of(state["phone"])
        last = state.get("last_booking")
        if not bookings and state["intent"] == "reschedule" and last and last["status"] == "cancelled":
            # "Book me at 3 instead" right after cancelling has nothing left to move. It is a new booking.
            update: State = {"intent": "book", "booking_id": None, "day": state.get("day") or last["start"][:10]}
            return Command(goto="find_time", update=update)
        if not bookings:
            reply = "I couldn't find any upcoming visits for that phone number. Is that the number you booked with?"
            return Command(goto=END, update={"reply": reply, "phone": None})

        matches = bookings
        if state.get("booking_id"):
            matches = [booking for booking in bookings if booking.id == state["booking_id"]]
        if state["intent"] == "cancel":
            # A day or time here says which booking. One that fits none is asked about, never ignored.
            day, clock = state.get("day"), state.get("time")
            matches = [
                booking
                for booking in matches
                if day in (None, f"{booking.start:%Y-%m-%d}") and clock in (None, f"{booking.start:%H:%M}")
            ]
        if len(matches) != 1:
            reply = "Which visit do you mean? You have " + "; ".join(map(say_booking, bookings)) + "."
            options = [f"Booking #{booking.id}" for booking in bookings]
            update: State = {"reply": reply, "options": options, "booking_id": None}
            if state["intent"] == "cancel":
                update |= {"day": None, "time": None}
            return Command(goto=END, update=update)

        found = matches[0]
        update = {"booking_id": found.id, "booking_start": found.start.isoformat()}
        if state["intent"] == "cancel":
            return Command(goto="confirm", update=update)
        if state.get("time") and not state.get("day"):
            # "Move it to 5 pm" keeps the day.
            update["day"] = found.start.date().isoformat()
        return Command(goto="find_time", update=update)

    async def find_time(self, state: State) -> Command[Literal["get_contact", "confirm", "__end__"]]:
        if not state.get("day"):
            return Command(goto=END, update={"reply": "Which day would suit you?"})
        day = date.fromisoformat(state["day"])
        try:
            free = await self.free_times(day)
        except ToolFailed as error:
            return Command(goto=END, update={"reply": f"{error} {OTHER_DAY}", "day": None})
        if not free:
            reply = f"Sorry, {say_day(day)} is fully booked. {OTHER_DAY}"
            return Command(goto=END, update={"reply": reply, "day": None})
        if not state.get("time"):
            reply = f"Here's what's open on {say_day(day)}: {say_times(free)}. What time would suit you?"
            return Command(goto=END, update={"reply": reply})
        wanted = time.fromisoformat(state["time"])
        if wanted not in free:
            return Command(goto=END, update={**self.not_free(day, wanted, free), "time": None})
        return Command(goto="get_contact" if state["intent"] == "book" else "confirm")

    async def get_contact(self, state: State) -> Command[Literal["confirm", "__end__"]]:
        missing = [
            label for field, label in (("name", "name"), ("phone", "phone number")) if not state.get(field)
        ]
        if missing:
            return Command(goto=END, update={"reply": f"Could I have your {' and '.join(missing)}, please?"})
        return Command(goto="confirm")

    async def confirm(self, state: State) -> Command[Literal["act", "understand", "__end__"]]:
        if state["intent"] == "cancel":
            when = say_start(datetime.fromisoformat(state["booking_start"]))
            question = f"Shall I cancel your visit on {when} (booking #{state['booking_id']})?"
        else:
            when = say_start(datetime.fromisoformat(f"{state['day']}T{state['time']}"))
            if state["intent"] == "book":
                question = f"Just to confirm: {state['name']}, {when}, phone {state['phone']}. Shall I book it?"
            else:
                question = f"Shall I move your visit (booking #{state['booking_id']}) to {when}?"

        # The graph stops here and is saved. The next message resumes it, and this node runs again from the top.
        message = interrupt({"reply": question, "options": ["Yes", "No"]})
        answer = yes_or_no(message, state["intent"])
        if answer == "yes":
            return Command(goto="act")
        if answer == "no":
            return Command(goto=END, update={**REQUEST_DONE, "reply": STOPPED})
        return Command(goto="understand", update={"message": message, "reply": question})

    async def act(self, state: State) -> State:
        try:
            if state["intent"] == "cancel":
                result = await self.call("cancel_booking", booking_id=state["booking_id"], phone=state["phone"])
            elif state["intent"] == "reschedule":
                start = f"{state['day']}T{state['time']}"
                result = await self.call(
                    "reschedule_booking", booking_id=state["booking_id"], phone=state["phone"], new_start=start
                )
            else:
                start = f"{state['day']}T{state['time']}"
                result = await self.call("create_booking", name=state["name"], phone=state["phone"], start=start)
        except ToolFailed as error:
            if state["intent"] == "cancel":
                return {**REQUEST_DONE, "reply": str(error)}
            return {"reply": f"{error} What other time would suit you?", "time": None}
        # The reply describes what the tool returned, not what was asked for.
        booking = Booking.model_validate(result)
        when = say_start(booking.start)
        reply = {
            "book": f"All set, you're booked for {when}. Your booking number is {booking.id}.",
            "reschedule": f"Done, your visit is now on {when}. Your booking number is still {booking.id}.",
            "cancel": f"Done, your visit on {when} is cancelled.",
        }[state["intent"]]
        return {**REQUEST_DONE, "reply": reply, "booking": result, "last_booking": result}

    async def free_times(self, day: date) -> list[time]:
        result = await self.call("check_availability", day=day.isoformat())
        return [time.fromisoformat(text) for text in result["result"]]

    async def bookings_of(self, phone: str) -> list[Booking]:
        result = await self.call("list_my_bookings", phone=phone)
        return [Booking.model_validate(item) for item in result["result"]]

    async def call(self, tool: str, **arguments) -> dict:
        monitoring.record_tool(tool)
        result = await self.tools.call_tool(tool, arguments)
        if not result.is_error:
            return result.structured_content
        # The SDK writes "Error executing tool <name>: <our message>", and leaves the message out after a crash.
        _, separator, message = result.content[0].text.partition(f"Error executing tool {tool}: ")
        if not separator:
            raise RuntimeError(f"{tool} crashed")
        raise ToolFailed(message)

    def not_free(self, day: date, wanted: time, free: list[time]) -> State:
        options = [say_time(moment) for moment in closest(free, wanted)]
        reply = f"Sorry, {say_time(wanted)} isn't available on {say_day(day)}."
        if not config.OPEN_TIME <= wanted <= last_start():
            first, last = say_time(config.OPEN_TIME), say_time(last_start())
            reply += f" The first appointment is at {first} and the last at {last}."
        return {"reply": f"{reply} The nearest free times are {', '.join(options)}.", "options": options}


@asynccontextmanager
async def open_agent():
    server = StdioServerParameters(
        command=sys.executable,
        args=[str(config.BASE_DIR / "mcp_server.py")],
        # The server has to use the same database and business settings as this process.
        env=dict(os.environ),
    )
    checkpoints = config.DATABASE_PATH.with_name("checkpoints.db")
    checkpoints.parent.mkdir(parents=True, exist_ok=True)
    reader = MessageReader(config.GEMINI_API_KEY, config.GEMINI_MODEL)
    async with (
        Client(server, read_timeout_seconds=15) as tools,
        AsyncSqliteSaver.from_conn_string(str(checkpoints)) as checkpointer,
    ):
        yield BookingAgent(tools, reader, checkpointer)
