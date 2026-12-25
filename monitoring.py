import json
import logging
import math
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from time import perf_counter

import config
import db
from booking import to_utc_text

logger = logging.getLogger(__name__)

KEEP_DAYS = 30


@dataclass
class Turn:
    """What one chat message took. It never holds the message or a phone number."""

    milliseconds: int = 0
    gemini_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    tools: list[str] = field(default_factory=list)
    error: str | None = None  # "gemini" when the message could not be read, "crash" when the turn raised


_current: ContextVar[Turn | None] = ContextVar("turn", default=None)


@contextmanager
def track_turn():
    turn = Turn()
    token = _current.set(turn)
    started = perf_counter()
    try:
        yield turn
    finally:
        turn.milliseconds = round((perf_counter() - started) * 1000)
        _current.reset(token)


# These count towards the turn being tracked, and do nothing outside one.
def record_gemini(input_tokens: int, output_tokens: int) -> None:
    if turn := _current.get():
        turn.gemini_calls += 1
        turn.input_tokens += input_tokens
        turn.output_tokens += output_tokens


def record_tool(name: str) -> None:
    if turn := _current.get():
        turn.tools.append(name)


def record_error(kind: str) -> None:
    if turn := _current.get():
        turn.error = kind


def save_turn(conn: sqlite3.Connection, turn: Turn, now: datetime | None = None) -> None:
    now = now or datetime.now(UTC)
    logger.info("Chat turn", extra={"turn": asdict(turn)})
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO turns (at, milliseconds, gemini_calls, input_tokens, output_tokens, tools, error) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                to_utc_text(now),
                turn.milliseconds,
                turn.gemini_calls,
                turn.input_tokens,
                turn.output_tokens,
                ",".join(turn.tools),
                turn.error,
            ),
        )
        conn.execute("DELETE FROM turns WHERE at < ?", (to_utc_text(now - timedelta(days=KEEP_DAYS)),))


def stats(conn: sqlite3.Connection, hours: int, now: datetime | None = None) -> dict:
    now = now or datetime.now(UTC)
    since = to_utc_text(now - timedelta(hours=hours))
    turns = conn.execute("SELECT * FROM turns WHERE at >= ?", (since,)).fetchall()
    times = sorted(row["milliseconds"] for row in turns)
    bookings = conn.execute(
        "SELECT COALESCE(SUM(created_at >= ?), 0) AS created, "
        "COALESCE(SUM(status = 'cancelled' AND updated_at >= ?), 0) AS cancelled FROM bookings",
        (since, since),
    ).fetchone()
    result = {
        "hours": hours,
        "chat": {
            "turns": len(turns),
            "crash_rate": error_rate(turns, "crash"),
            "gemini_error_rate": error_rate(turns, "gemini"),
            "latency_ms": {"p50": percentile(times, 0.5), "p95": percentile(times, 0.95), "max": max(times, default=None)},
            "gemini_calls": sum(row["gemini_calls"] for row in turns),
            "input_tokens": sum(row["input_tokens"] for row in turns),
            "output_tokens": sum(row["output_tokens"] for row in turns),
        },
        "bookings": {"created": bookings["created"], "cancelled": bookings["cancelled"]},
        "calendar": None,
    }
    if config.GOOGLE_CALENDAR_ID:
        pending = conn.execute(
            "SELECT COUNT(*) AS rows, MIN(updated_at) AS oldest FROM bookings WHERE version != synced_version"
        ).fetchone()
        result["calendar"] = {"pending": pending["rows"], "oldest_pending_change": pending["oldest"]}
    return result


def error_rate(turns: list[sqlite3.Row], kind: str) -> float | None:
    if not turns:
        return None
    return round(sum(row["error"] == kind for row in turns) / len(turns), 4)


def percentile(values: list[int], fraction: float) -> int | None:
    # Nearest rank: the smallest value with at least this fraction of the values at or below it.
    if not values:
        return None
    return values[math.ceil(fraction * len(values)) - 1]


class JsonFormatter(logging.Formatter):
    """One JSON object per line, so the logs can be searched and parsed."""

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if hasattr(record, "turn"):
            entry["turn"] = record.turn
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False)
