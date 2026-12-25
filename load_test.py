import asyncio
import os
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from time import perf_counter
from zoneinfo import ZoneInfo

import httpx2

from monitoring import percentile

BASE_DIR = Path(__file__).resolve().parent
SAME_SLOT = 50  # customers asking for one slot at the same moment
BOOKINGS = 200  # bookings for different slots
READS = 1000  # availability requests
CONCURRENCY = 20  # requests in flight at once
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


def working_days(count: int) -> list[str]:
    days, day = [], datetime.now(ZoneInfo("Asia/Karachi")).date()
    while len(days) < count:
        day += timedelta(days=1)
        if day.isoweekday() != 7:
            days.append(day.isoformat())
    return days


def slot_starts(count: int) -> list[str]:
    # 16 half-hour slots a day, from 9:00 to 16:30.
    times = [f"{9 + minutes // 60:02}:{minutes % 60:02}" for minutes in range(0, 8 * 60, 30)]
    return [f"{day}T{moment}" for day in working_days(count // len(times) + 1) for moment in times][:count]


def booking_request(index: int, start: str) -> tuple:
    return "POST", "/bookings", {"json": {"name": f"Customer {index}", "phone": f"0300{index:07d}", "start": start}}


async def send_all(client: httpx2.AsyncClient, requests: list[tuple], concurrency: int) -> None:
    gate = asyncio.Semaphore(concurrency)

    async def send(method: str, url: str, options: dict) -> tuple[int, int]:
        async with gate:
            started = perf_counter()
            response = await client.request(method, url, **options)
            return response.status_code, round((perf_counter() - started) * 1000)

    started = perf_counter()
    results = await asyncio.gather(*(send(*request) for request in requests))
    seconds = perf_counter() - started
    times = sorted(milliseconds for _, milliseconds in results)
    print(f"  status codes: {dict(Counter(status for status, _ in results))}")
    print(f"  p50 {percentile(times, 0.5)} ms, p95 {percentile(times, 0.95)} ms, max {times[-1]} ms, "
          f"{len(requests) / seconds:.0f} requests/s")


async def wait_until_up(client: httpx2.AsyncClient) -> None:
    for _ in range(100):
        try:
            if (await client.get("/health")).status_code == 200:
                return
        except httpx2.TransportError:
            pass
        await asyncio.sleep(0.1)
    raise RuntimeError("The API did not start")


async def load(base_url: str, key: str) -> None:
    async with httpx2.AsyncClient(base_url=base_url, headers={"X-API-Key": key}, timeout=60) as client:
        await wait_until_up(client)
        starts = slot_starts(BOOKINGS + 1)

        print(f"{SAME_SLOT} customers book the same slot at the same moment")
        await send_all(client, [booking_request(i, starts[0]) for i in range(SAME_SLOT)], SAME_SLOT)

        print(f"{BOOKINGS} bookings for different slots, {CONCURRENCY} at a time")
        requests = [booking_request(SAME_SLOT + i, start) for i, start in enumerate(starts[1:])]
        await send_all(client, requests, CONCURRENCY)

        print(f"{READS} availability requests, {CONCURRENCY} at a time")
        days = working_days(20)
        await send_all(client, [("GET", "/slots", {"params": {"day": days[i % 20]}}) for i in range(READS)], CONCURRENCY)


def main() -> None:
    key = secrets.token_urlsafe(32)
    with socket.socket() as probe:
        # Port 0 lets the system pick a free port.
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        database = Path(folder) / "bookings.db"
        env = os.environ | SETTINGS | {"DATABASE_PATH": str(database), "API_KEY": key}
        command = [sys.executable, "-m", "uvicorn", "api:app", "--port", str(port), "--log-level", "warning"]
        server = subprocess.Popen(command, cwd=BASE_DIR, env=env)
        try:
            asyncio.run(load(f"http://127.0.0.1:{port}", key))
        finally:
            server.terminate()
            server.wait(timeout=10)

        conn = sqlite3.connect(database)
        doubles = conn.execute(
            "SELECT COUNT(*) FROM (SELECT start_utc FROM bookings WHERE status = 'confirmed' "
            "GROUP BY start_utc HAVING COUNT(*) > 1)"
        ).fetchone()[0]
        conn.close()
    print(f"Slots with more than one confirmed booking afterwards: {doubles}")


if __name__ == "__main__":
    main()
