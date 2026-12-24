import asyncio
import logging
import sqlite3
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, time, timedelta

from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

import config
import db
from booking import to_local, to_utc_text

logger = logging.getLogger(__name__)

SYNC_SECONDS = 10
LONGEST_WAIT = 300


def open_events():
    credentials = Credentials.from_service_account_file(
        config.GOOGLE_CREDENTIALS_FILE, scopes=["https://www.googleapis.com/auth/calendar.events"]
    )
    return build("calendar", "v3", credentials=credentials, cache_discovery=False).events()


def push_bookings(conn: sqlite3.Connection, events) -> None:
    rows = conn.execute(
        "SELECT bookings.*, name, phone FROM bookings JOIN customers ON customers.id = customer_id "
        "WHERE version != synced_version ORDER BY bookings.id"
    ).fetchall()
    for row in rows:
        try:
            if row["status"] == "confirmed":
                _save_event(events, row)
            else:
                _delete_event(events, row["event_id"])
        except HttpError as error:
            logger.warning("Booking #%d is not in the calendar yet: %s %s", row["id"], error.status_code, error.reason)
            continue
        # Records the version that was sent, so a change made in the meantime is still pending.
        conn.execute("UPDATE bookings SET synced_version = ? WHERE id = ?", (row["version"], row["id"]))
        logger.info("Booking #%d is up to date in the calendar", row["id"])


def pull_busy_times(conn: sqlite3.Connection, events) -> None:
    """Copy the times of the business's own events, so availability never has to wait for Google."""
    ours = {row["event_id"] for row in conn.execute("SELECT event_id FROM bookings")}
    now = datetime.now(UTC)
    request = events.list(
        calendarId=config.GOOGLE_CALENDAR_ID,
        timeMin=to_utc_text(now),
        timeMax=to_utc_text(now + timedelta(days=config.BOOKING_WINDOW_DAYS + 1)),
        singleEvents=True,  # repeating events come back one by one
        maxResults=2500,
    )
    busy = []
    while request is not None:
        page = request.execute()
        for event in page.get("items", []):
            # "transparent" is what the calendar shows as Free.
            if event["id"] not in ours and event.get("transparency") != "transparent":
                busy.append((to_utc_text(_moment(event["start"])), to_utc_text(_moment(event["end"]))))
        request = events.list_next(request, page)
    with db.transaction(conn):
        conn.execute("DELETE FROM busy_times")
        conn.executemany("INSERT INTO busy_times (start_utc, end_utc) VALUES (?, ?)", busy)


def sync_once(events) -> None:
    conn = db.connect(config.DATABASE_PATH)
    try:
        push_bookings(conn, events)
        pull_busy_times(conn, events)
    finally:
        conn.close()


@asynccontextmanager
async def background_sync():
    if not config.GOOGLE_CALENDAR_ID:
        logger.info("GOOGLE_CALENDAR_ID is not set, so Google Calendar is off")
        yield
        return
    task = asyncio.create_task(_sync_forever(open_events()))
    try:
        yield
    finally:
        task.cancel()


async def _sync_forever(events) -> None:
    wait = SYNC_SECONDS
    while True:
        try:
            await asyncio.to_thread(sync_once, events)
            wait = SYNC_SECONDS
        except Exception as error:
            # Bookings keep working without Google. They wait in the database until a sync succeeds.
            logger.warning("Calendar sync failed, will retry: %s: %s", type(error).__name__, error)
            wait = min(wait * 2, LONGEST_WAIT)
        await asyncio.sleep(wait)


def _save_event(events, row: sqlite3.Row) -> None:
    body = {
        "summary": f"{row['name']} (booking #{row['id']})",
        "description": f"Phone: {row['phone']}",
        "start": {"dateTime": to_local(datetime.fromisoformat(row["start_utc"])).isoformat()},
        "end": {"dateTime": to_local(datetime.fromisoformat(row["end_utc"])).isoformat()},
        "status": "confirmed",
    }
    try:
        # We choose the event id, so sending the same booking twice can't make two events.
        events.insert(calendarId=config.GOOGLE_CALENDAR_ID, body={**body, "id": row["event_id"]}).execute()
    except HttpError as error:
        if error.status_code != 409:
            raise
        events.update(calendarId=config.GOOGLE_CALENDAR_ID, eventId=row["event_id"], body=body).execute()


def _delete_event(events, event_id: str) -> None:
    try:
        events.delete(calendarId=config.GOOGLE_CALENDAR_ID, eventId=event_id).execute()
    except HttpError as error:
        if error.status_code not in (404, 410):  # never sent, or already deleted
            raise


def _moment(edge: dict) -> datetime:
    if "dateTime" in edge:
        return datetime.fromisoformat(edge["dateTime"])
    # An all-day event has only a date.
    return datetime.combine(date.fromisoformat(edge["date"]), time.min, tzinfo=config.TIMEZONE)
