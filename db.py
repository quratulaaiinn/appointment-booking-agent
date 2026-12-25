import sqlite3
from contextlib import contextmanager
from pathlib import Path

# Each entry upgrades the schema by one version. PRAGMA user_version records how many have run.
MIGRATIONS = [
    [
        """
        CREATE TABLE IF NOT EXISTS customers (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            phone TEXT NOT NULL UNIQUE
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS bookings (
            id INTEGER PRIMARY KEY,
            customer_id INTEGER NOT NULL REFERENCES customers (id),
            start_utc TEXT NOT NULL,
            end_utc TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('confirmed', 'cancelled')),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """,
        # At most one confirmed booking per slot, enforced by SQLite itself.
        """
        CREATE UNIQUE INDEX IF NOT EXISTS one_confirmed_booking_per_slot
            ON bookings (start_utc) WHERE status = 'confirmed'
        """,
    ],
    [
        # version goes up with every change. While it differs from synced_version, Google Calendar is behind.
        "ALTER TABLE bookings ADD COLUMN event_id TEXT",
        "ALTER TABLE bookings ADD COLUMN version INTEGER NOT NULL DEFAULT 1",
        "ALTER TABLE bookings ADD COLUMN synced_version INTEGER NOT NULL DEFAULT 0",
        "UPDATE bookings SET event_id = lower(hex(randomblob(16)))",
        "CREATE TABLE busy_times (start_utc TEXT NOT NULL, end_utc TEXT NOT NULL)",
    ],
    [
        # What each chat turn took, for /stats. It holds no message text and no phone numbers.
        """
        CREATE TABLE turns (
            at TEXT NOT NULL,
            milliseconds INTEGER NOT NULL,
            gemini_calls INTEGER NOT NULL,
            input_tokens INTEGER NOT NULL,
            output_tokens INTEGER NOT NULL,
            tools TEXT NOT NULL,
            error TEXT
        )
        """,
        "CREATE INDEX turns_by_time ON turns (at)",
    ],
]


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    # isolation_level=None turns off Python's implicit transactions; transaction() opens them explicitly.
    # check_same_thread=False because FastAPI may run a request's dependency and endpoint on different
    # threads. Each connection still serves only one request.
    conn = sqlite3.connect(path, timeout=10, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode = WAL")
    with transaction(conn):
        done = conn.execute("PRAGMA user_version").fetchone()[0]
        for statements in MIGRATIONS[done:]:
            for statement in statements:
                conn.execute(statement)
        if done < len(MIGRATIONS):
            conn.execute(f"PRAGMA user_version = {len(MIGRATIONS)}")


@contextmanager
def transaction(conn: sqlite3.Connection):
    # IMMEDIATE takes the write lock at the start, so concurrent writers wait their turn
    # instead of reading the same state and both writing.
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
