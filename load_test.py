import argparse
import asyncio
import os
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
from collections import Counter
from datetime import date, datetime, time, timedelta
from pathlib import Path
from time import perf_counter
from zoneinfo import ZoneInfo

import httpx2

from monitoring import percentile

BASE_DIR = Path(__file__).resolve().parent
TIMEZONE = ZoneInfo("Asia/Karachi")
# Fixed business settings, chat and Google Calendar off, whatever .env says.
SETTINGS = {
    "TIMEZONE": "Asia/Karachi",
    "OPEN_TIME": "09:00",
    "CLOSE_TIME": "17:00",
    "SLOT_MINUTES": "30",
    "WORKING_DAYS": "1,2,3,4,5,6",
    "BOOKING_WINDOW_DAYS": "30",
    "GEMINI_API_KEY": "",
    "GOOGLE_CALENDAR_ID": "",
}


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def working_days(count: int) -> list[date]:
    days, day = [], datetime.now(TIMEZONE).date()
    while len(days) < count:
        day += timedelta(days=1)
        if day.isoweekday() != 7:
            days.append(day)
    return days


def slot_starts(count: int) -> list[str]:
    # 16 half-hour slots a day, from 9:00 to 16:30.
    times = [time(9 + minutes // 60, minutes % 60) for minutes in range(0, 8 * 60, 30)]
    return [f"{day}T{moment:%H:%M}:00" for day in working_days(count // len(times) + 1) for moment in times][:count]


def percentiles(values: list[float]) -> str:
    values = sorted(round(value) for value in values)
    return f"p50 {percentile(values, 0.5)} ms, p95 {percentile(values, 0.95)} ms, max {values[-1]} ms"


async def timed(client: httpx2.AsyncClient, gate: asyncio.Semaphore, method: str, url: str, options: dict):
    async with gate:
        started = perf_counter()
        response = await client.request(method, url, **options)
        return response.status_code, (perf_counter() - started) * 1000


async def burst(client, concurrency: int, requests: list[tuple]) -> tuple[Counter, list[float], float]:
    gate = asyncio.Semaphore(concurrency)
    started = perf_counter()
    results = await asyncio.gather(*(timed(client, gate, *request) for request in requests))
    elapsed = perf_counter() - started
    return Counter(status for status, _ in results), [ms for _, ms in results], len(requests) / elapsed


def new_booking(index: int, start: str) -> tuple:
    return ("POST", "/bookings", {"json": {"name": f"Customer {index}", "phone": f"0300{index:07d}", "start": start}})


async def run(base_url: str, key: str, same_slot: int, bookings: int, reads: int, concurrency: int) -> None:
    async with httpx2.AsyncClient(base_url=base_url, headers={"X-API-Key": key}, timeout=60) as client:
        for _ in range(100):
            try:
                if (await client.get("/health")).status_code == 200:
                    break
            except httpx2.TransportError:
                pass
            await asyncio.sleep(0.1)
        else:
            raise RuntimeError("The API did not start")

        starts = slot_starts(bookings + 1)
        statuses, times, _ = await burst(client, same_slot, [new_booking(i, starts[0]) for i in range(same_slot)])
        print(f"Same slot, {same_slot} requests at once: {statuses[201]} booked, {statuses[409]} refused as taken, "
              f"{same_slot - statuses[201] - statuses[409]} other")
        print(f"  {percentiles(times)}")

        requests = [new_booking(same_slot + i, start) for i, start in enumerate(starts[1:])]
        statuses, times, rate = await burst(client, concurrency, requests)
        print(f"Bookings for different slots, {bookings} requests, {concurrency} at a time: "
              f"{statuses[201]} booked, {bookings - statuses[201]} other")
        print(f"  {percentiles(times)}, {rate:.0f} requests/s")

        days = working_days(20)
        requests = [("GET", "/slots", {"params": {"day": str(days[i % len(days)])}}) for i in range(reads)]
        statuses, times, rate = await burst(client, concurrency, requests)
        print(f"Availability reads, {reads} requests, {concurrency} at a time: {statuses[200]} answered, "
              f"{reads - statuses[200]} other")
        print(f"  {percentiles(times)}, {rate:.0f} requests/s")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Runs the REST API on a throwaway database and loads it with requests.")
    parser.add_argument("--same-slot", type=int, default=50, help="customers asking for one slot at the same moment")
    parser.add_argument("--bookings", type=int, default=200, help="bookings for different slots")
    parser.add_argument("--reads", type=int, default=1000, help="availability requests")
    parser.add_argument("--concurrency", type=int, default=20, help="requests in flight at once")
    args = parser.parse_args(argv)
    if args.bookings > 16 * 25:
        print("Error: at most 400 bookings fit in the booking window", file=sys.stderr)
        return 1

    key, port = secrets.token_urlsafe(32), free_port()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        database = Path(folder) / "bookings.db"
        env = os.environ | SETTINGS | {"DATABASE_PATH": str(database), "API_KEY": key}
        server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "api:app", "--port", str(port), "--log-level", "warning", "--no-access-log"],
            cwd=BASE_DIR,
            env=env,
        )
        try:
            asyncio.run(run(f"http://127.0.0.1:{port}", key, args.same_slot, args.bookings, args.reads, args.concurrency))
        finally:
            server.terminate()
            server.wait(timeout=10)
        with sqlite3.connect(database) as conn:
            doubles = conn.execute(
                "SELECT COUNT(*) FROM (SELECT start_utc FROM bookings WHERE status = 'confirmed' "
                "GROUP BY start_utc HAVING COUNT(*) > 1)"
            ).fetchone()[0]
            total = conn.execute("SELECT COUNT(*) FROM bookings").fetchone()[0]
        conn.close()
    print(f"Database afterwards: {total} bookings, {doubles} slots with more than one confirmed booking")
    return 0


if __name__ == "__main__":
    sys.exit(main())
