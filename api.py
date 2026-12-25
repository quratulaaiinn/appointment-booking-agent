import asyncio
import logging
import secrets
import sqlite3
from collections import deque
from collections.abc import Iterator
from contextlib import asynccontextmanager
from datetime import date, datetime
from time import monotonic
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader
from fastapi.staticfiles import StaticFiles

import booking
import config
import db
import monitoring
from agent import open_agent
from calendar_sync import background_sync
from schemas import Booking, BookingRequest, CancelRequest, ChatReply, ChatRequest, RescheduleRequest

log_handler = logging.StreamHandler()
log_handler.setFormatter(monitoring.JsonFormatter())
logging.basicConfig(level=logging.INFO, handlers=[log_handler])


@asynccontextmanager
async def lifespan(app: FastAPI):
    conn = db.connect(config.DATABASE_PATH)
    db.init_db(conn)
    conn.close()
    app.state.agent = None
    async with background_sync():
        if not config.GEMINI_API_KEY:
            logging.warning("GEMINI_API_KEY is not set, so /chat is off")
            yield
            return
        async with open_agent() as app.state.agent:
            yield


app = FastAPI(title="booking-agent", lifespan=lifespan)

api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def require_api_key(key: Annotated[str | None, Depends(api_key_header)]) -> None:
    # An empty API_KEY keeps the API closed instead of open.
    if not config.API_KEY or not key or not secrets.compare_digest(key.encode(), config.API_KEY.encode()):
        raise HTTPException(status_code=401, detail="Missing or invalid API key.")


def get_conn() -> Iterator[sqlite3.Connection]:
    conn = db.connect(config.DATABASE_PATH)
    try:
        yield conn
    finally:
        conn.close()


Conn = Annotated[sqlite3.Connection, Depends(get_conn)]

ERROR_STATUS = {
    booking.InvalidRequest: 422,
    booking.SlotUnavailable: 409,
    booking.BookingNotChangeable: 409,
    booking.BookingNotFound: 404,
}


@app.exception_handler(booking.BookingError)
async def booking_error(request: Request, error: booking.BookingError) -> JSONResponse:
    return JSONResponse(status_code=ERROR_STATUS[type(error)], content={"detail": str(error)})


router = APIRouter(dependencies=[Depends(require_api_key)])


@router.get("/slots")
def get_slots(day: date, conn: Conn) -> list[datetime]:
    return booking.available_slots(conn, day)


@router.get("/bookings")
def day_bookings(day: date, conn: Conn) -> list[Booking]:
    return booking.day_bookings(conn, day)


@router.post("/bookings", status_code=201)
def create_booking(body: BookingRequest, conn: Conn) -> Booking:
    return booking.create_booking(conn, body.name, body.phone, body.start)


@router.post("/bookings/{booking_id}/cancel")
def cancel_booking(booking_id: int, body: CancelRequest, conn: Conn) -> Booking:
    return booking.cancel_booking(conn, booking_id, body.phone)


@router.post("/bookings/{booking_id}/reschedule")
def reschedule_booking(booking_id: int, body: RescheduleRequest, conn: Conn) -> Booking:
    return booking.reschedule_booking(conn, booking_id, body.phone, body.start)


@router.get("/stats")
def get_stats(conn: Conn, hours: Annotated[int, Query(ge=1, le=24 * monitoring.KEEP_DAYS)] = 24) -> dict:
    return monitoring.stats(conn, hours)


app.include_router(router)


@app.get("/health")
def health(request: Request, conn: Conn) -> dict:
    conn.execute("SELECT 1")
    return {"status": "ok", "chat": request.app.state.agent is not None, "calendar": bool(config.GOOGLE_CALENDAR_ID)}


class RateLimit:
    """At most `limit` requests from one client in any `seconds`, counted in memory."""

    def __init__(self, limit: int, seconds: float):
        self.limit = limit
        self.seconds = seconds
        self.recent: dict[str, deque[float]] = {}

    def allow(self, client: str, now: float | None = None) -> bool:
        now = monotonic() if now is None else now
        if len(self.recent) > 10_000:
            # Forget visitors who have gone quiet, so memory stays small.
            self.recent = {key: times for key, times in self.recent.items() if times[-1] > now - self.seconds}
        times = self.recent.setdefault(client, deque())
        while times and times[0] <= now - self.seconds:
            times.popleft()
        if len(times) >= self.limit:
            return False
        times.append(now)
        return True


# Every message costs a Gemini call, so one visitor cannot use up the quota.
chat_limit = RateLimit(20, 60)


# Open to customers, so it has no API key. The agent can only do what its five MCP tools allow.
@app.post("/chat")
async def chat(body: ChatRequest, request: Request, conn: Conn) -> ChatReply:
    agent = request.app.state.agent
    if agent is None:
        raise HTTPException(status_code=503, detail="Chat is not available right now.")
    if not chat_limit.allow(request.client.host if request.client else ""):
        raise HTTPException(status_code=429, detail="Too many messages. Please wait a minute.")
    session_id = body.session_id or uuid4()
    with monitoring.track_turn() as turn:
        answer = await agent.respond(str(session_id), body.message)
    try:
        await asyncio.to_thread(monitoring.save_turn, conn, turn)
    except sqlite3.Error:
        # The customer still gets the reply. Losing one turn's numbers is better than failing the chat.
        logging.exception("Could not save the turn")
    return ChatReply(session_id=session_id, **answer.model_dump())


app.mount("/", StaticFiles(directory=config.BASE_DIR / "web", html=True))
