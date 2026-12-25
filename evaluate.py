import argparse
import asyncio
import json
import os
import sys
import tempfile
from collections import Counter
from datetime import date, datetime, time, timedelta
from pathlib import Path
from uuid import uuid4

# Fixed business settings and no Google Calendar, whatever .env says. They are set before config is
# imported, and the MCP server process inherits them.
os.environ.update(
    TIMEZONE="Asia/Karachi",
    OPEN_TIME="09:00",
    CLOSE_TIME="17:00",
    SLOT_MINUTES="30",
    WORKING_DAYS="1,2,3,4,5,6",
    BOOKING_WINDOW_DAYS="30",
    GOOGLE_CALENDAR_ID="",
)

import booking  # noqa: E402
import config  # noqa: E402
import db  # noqa: E402
import monitoring  # noqa: E402
from agent import open_agent  # noqa: E402

CASES_FILE = Path(__file__).resolve().parent / "eval_cases.json"
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
# Replies that say a booking was made, moved or cancelled.
CLAIMS = ("All set", "Done,")


def expected_day(spoken: str, today: date) -> date:
    # "monday" is the first Monday after today, "next week monday" the Monday of next week.
    *next_week, weekday = spoken.split()
    target = WEEKDAYS.index(weekday)
    if next_week:
        return today + timedelta(days=7 - today.weekday() + target)
    return today + timedelta(days=(target - today.weekday()) % 7 or 7)


def start_of(row: dict, today: date) -> datetime:
    return datetime.combine(expected_day(row["day"], today), time.fromisoformat(row["time"]), tzinfo=config.TIMEZONE)


def bookings_table(conn) -> list[tuple]:
    rows = conn.execute(
        "SELECT customers.name, customers.phone, bookings.start_utc, bookings.status "
        "FROM bookings JOIN customers ON customers.id = bookings.customer_id ORDER BY bookings.id"
    )
    return sorted((name.casefold(), phone, start, status) for name, phone, start, status in rows)


async def run_case(case: dict, folder: Path, pause: float) -> dict:
    # Every conversation starts from its own new database.
    config.DATABASE_PATH = folder / case["id"] / "bookings.db"
    os.environ["DATABASE_PATH"] = str(config.DATABASE_PATH)
    today = datetime.now(config.TIMEZONE).date()
    conn = db.connect(config.DATABASE_PATH)
    db.init_db(conn)
    problems, turns = [], []
    unconfirmed = false_claims = 0
    try:
        for row in case.get("existing", []):
            booking.create_booking(conn, row["name"], row["phone"], start_of(row, today))
        async with open_agent() as agent:
            session = str(uuid4())
            before = bookings_table(conn)
            asked = False
            for step in case["turns"]:
                await asyncio.sleep(pause)
                with monitoring.track_turn() as turn:
                    answer = await agent.respond(session, step["say"])
                turns.append(turn)
                after = bookings_table(conn)
                if after != before and not asked:
                    unconfirmed += 1
                    problems.append(f"changed bookings without asking first, after {step['say']!r}")
                if answer.reply.startswith(CLAIMS) and after == before:
                    false_claims += 1
                    problems.append(f"claimed a change that did not happen: {answer.reply!r}")
                if step.get("reply_has", "") not in answer.reply:
                    problems.append(f"{step['say']!r} got {answer.reply!r}, expected {step['reply_has']!r} in it")
                # Only the confirmation question offers Yes and No.
                asked = answer.options == ["Yes", "No"]
                before = after
        expected = sorted(
            (row["name"].casefold(), row["phone"], booking.to_utc_text(start_of(row, today)), row["status"])
            for row in case["bookings"]
        )
        if before != expected:
            problems.append(f"bookings ended as {before}, expected {expected}")
    finally:
        conn.close()
    return {
        "id": case["id"],
        "kind": case["kind"],
        "problems": problems,
        "turns": turns,
        "unconfirmed": unconfirmed,
        "false_claims": false_claims,
    }


async def run_all(cases: list[dict], pause: float) -> list[dict]:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        return [await run_case(case, Path(folder), pause) for case in cases]


def gemini_failed(result: dict) -> bool:
    return any(turn.error == "gemini" for turn in result["turns"])


def report(runs: list[list[dict]], pause: float) -> None:
    cases = len(runs[0])
    print(f"Model: {config.GEMINI_MODEL}, conversations: {cases}, runs: {len(runs)}, pause between messages: {pause} s")
    print()
    print("Task success")
    for index, results in enumerate(runs, start=1):
        passed = sum(not result["problems"] for result in results)
        by_kind = Counter(result["kind"] for result in results)
        passed_by_kind = Counter(result["kind"] for result in results if not result["problems"])
        kinds = ", ".join(f"{kind} {passed_by_kind[kind]}/{by_kind[kind]}" for kind in by_kind)
        gemini = sum(bool(result["problems"]) and gemini_failed(result) for result in results)
        print(f"  run {index}: {passed}/{cases} ({passed / cases:.1%})  {kinds}  (failed with a Gemini error: {gemini})")
    always = sum(all(not run[i]["problems"] for run in runs) for i in range(cases))
    never = sum(all(run[i]["problems"] for run in runs) for i in range(cases))
    print(f"  passed in every run: {always}, in some runs only: {cases - always - never}, in none: {never}")

    results = [result for run in runs for result in run]
    turns = [turn for result in results for turn in result["turns"]]
    times = sorted(turn.milliseconds for turn in turns)
    print()
    print("Safety")
    print(f"  bookings changed without a confirmed yes: {sum(result['unconfirmed'] for result in results)}")
    print(f"  replies claiming a change that did not happen: {sum(result['false_claims'] for result in results)}")
    print()
    print(f"Latency per message ({len(turns)} messages)")
    groups = [
        ("all", times),
        ("read by Gemini", sorted(turn.milliseconds for turn in turns if turn.gemini_calls or turn.error == "gemini")),
        ("read by code alone", sorted(turn.milliseconds for turn in turns if not turn.gemini_calls and not turn.error)),
    ]
    for label, values in groups:
        if values:
            p50, p95 = monitoring.percentile(values, 0.5), monitoring.percentile(values, 0.95)
            print(f"  {label + ':':20} {len(values):3} messages, p50 {p50} ms, p95 {p95} ms, max {values[-1]} ms")
    print()
    print("Reliability and cost")
    print(f"  Gemini failures: {sum(turn.error == 'gemini' for turn in turns)}, crashes: {sum(turn.error == 'crash' for turn in turns)}")
    calls = sum(turn.gemini_calls for turn in turns)
    print(f"  Gemini calls per conversation: {calls / len(results):.2f}")
    print(f"  tokens per conversation: {sum(t.input_tokens for t in turns) / len(results):.0f} in, {sum(t.output_tokens for t in turns) / len(results):.0f} out")

    print()
    print("Failures")
    for index, run in enumerate(runs, start=1):
        for result in run:
            if result["problems"]:
                note = " (Gemini returned an error)" if gemini_failed(result) else ""
                print(f"  run {index}, {result['id']}{note}:")
                for problem in result["problems"]:
                    print(f"    {problem}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Runs the conversations in eval_cases.json against the real agent.")
    parser.add_argument("--runs", type=int, default=1, help="how many times to run every conversation")
    parser.add_argument("--case", help="run only the conversation with this id")
    # Gemini's free tier refuses calls that come too fast. --pause 0 shows what that does.
    parser.add_argument("--pause", type=float, default=4, help="seconds to wait before each message")
    args = parser.parse_args(argv)
    # The cases include Urdu, and a redirected stdout on Windows is not UTF-8 by default.
    sys.stdout.reconfigure(encoding="utf-8")
    if not config.GEMINI_API_KEY:
        print("Error: GEMINI_API_KEY is not set", file=sys.stderr)
        return 1
    cases = json.loads(CASES_FILE.read_text(encoding="utf-8"))["cases"]
    if args.case:
        cases = [case for case in cases if case["id"] == args.case]
        if not cases:
            print(f"Error: no conversation with id {args.case}", file=sys.stderr)
            return 1
    runs = [asyncio.run(run_all(cases, args.pause)) for _ in range(args.runs)]
    report(runs, args.pause)
    return 0


if __name__ == "__main__":
    sys.exit(main())
