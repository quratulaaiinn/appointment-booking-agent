# Appointment Booking Agent

[![tests](https://github.com/quratulaaiinn/appointment-booking-agent/actions/workflows/tests.yml/badge.svg)](https://github.com/quratulaaiinn/appointment-booking-agent/actions/workflows/tests.yml)

I built an AI booking agent for a clinic front desk. Customers book, reschedule and cancel visits by chat in English, Urdu or Roman Urdu. A LangGraph agent uses Gemini only to read each message into a typed schema, reaches the bookings through an MCP server, and asks the customer to confirm before every change. Booking rules run in SQLite transactions that make double booking impossible, and every booking is mirrored to Google Calendar.

I evaluated task success, safety, latency, reliability and token cost on a prepared set of 28 conversations run against the real agent and Gemini, load-tested the REST API with concurrent requests, and deployed it on Render as a Docker container, with structured logs, a stats endpoint and uptime checks for monitoring.

**Live demo:** https://appointment-booking-agent-z9oq.onrender.com. Please use a made-up name and phone number. It runs on Render's free plan with Google Calendar off, and the demo bookings are cleared whenever the server restarts.

**Built with** Python 3.12, FastAPI, LangGraph, Gemini API, Model Context Protocol, SQLite, Google Calendar API, Docker, Render, GitHub Actions and pytest.

## Results

Each conversation starts from an empty database and is judged by the bookings it leaves behind. Details are in [EVALUATION.md](EVALUATION.md).

| Measure | Result |
|---|---|
| Conversations that ended with exactly the right bookings | 84/84 (28 conversations, 3 runs) |
| Normal, edge and negative cases | 12/12, 8/8 and 8/8 in every run |
| Bookings changed without the customer's yes | 0 |
| Replies claiming a change that did not happen | 0 |
| Reply time, message read by Gemini | p50 1.8 s, p95 4.7 s |
| Reply time, yes, no or phone number (no LLM call) | p50 22 ms, p95 27 ms |
| Gemini use per conversation | 1.6 calls, 320 input and 119 output tokens |
| 50 customers booking one slot at the same moment | 1 booked, 49 told it is taken |
| 1,000 availability requests, 20 at a time | all answered, p95 90 ms |

The runs wait 4 seconds before each message to stay inside the Gemini free tier's per-minute quota. Without the wait, Gemini refused some calls with `429`; those customers were asked to send the message again, and no booking changed.

The first run found a bug: after a cancel, "Now book me at 3 pm instead" was read as a reschedule, and there was nothing left to move. It is now a new booking on the same day, with a regression test.

## How it works

![Architecture](docs/architecture.svg)

- **Two ways in, one set of rules.** The business's own software calls the REST API, which calls `booking.py`. Customers use `POST /chat`, where the agent reaches `booking.py` only through the MCP server.
- **The agent has no database access.** The MCP server is a separate process connected over stdio, and the agent can only call its five tools.
- **SQLite is the source of truth.** Google Calendar is updated by a background task, so a customer never waits for Google.

![Sequence of one booking](docs/booking-sequence.svg)

Code takes the phone number out of the message, so Gemini sees `[PHONE]`. Gemini fills in only the schema. This is its real answer to the first message:

```json
{"intent": "book", "name": "Ali Khan", "day": {"weekday": "monday"}, "time": {"hour": 11}}
```

`dates.py` turns that into Monday 28 December, 11:00. The graph stops at `confirm` with LangGraph's `interrupt()` and saves its state. The customer's yes resumes it, the yes is read by code, and the reply is written from the booking the tool returned, so the agent cannot claim a booking that did not happen.

## The agent

![Agent graph](docs/agent-graph.svg)

- A LangGraph `StateGraph` with eight nodes. A node that needs a missing detail asks for it and ends the turn, so details can come in any order.
- Gemini is called with `response_schema=Understanding` and temperature 0, and the answer is validated with Pydantic. It never sees the date, the opening hours or any booking, so text in a message cannot make the agent do more than the customer could ask for.
- State is saved per session by `AsyncSqliteSaver`, so a chat waiting for a yes survives a restart. Turns of one session run one at a time, so a double-clicked Yes books once.

| MCP tool | Arguments |
|---|---|
| `check_availability` | `day` |
| `list_my_bookings` | `phone` |
| `create_booking` | `name`, `phone`, `start` |
| `cancel_booking` | `booking_id`, `phone` |
| `reschedule_booking` | `booking_id`, `phone`, `new_start` |

## Data and Google Calendar

```sql
CREATE UNIQUE INDEX one_confirmed_booking_per_slot ON bookings (start_utc) WHERE status = 'confirmed';
```

- The partial unique index makes double booking impossible in the database itself. Writes run in `BEGIN IMMEDIATE`, so a check and its write are one transaction. Rows are never deleted.
- Each booking has a `version`, raised with every change, and a `synced_version`. Rows where they differ are sent to Google, so nothing is lost while Google is down. The event id is chosen by us, so an event is never created twice.
- Busy times in the calendar are copied into SQLite and those slots are not offered.

![Calendar sync](docs/calendar-sync.svg)

## Monitoring

Every chat message is measured: time taken, Gemini calls and tokens, tools called and any error. It is written as one JSON log line and saved in a `turns` table, without the message text or the phone number.

```json
{"time": "2026-12-25T13:31:47.858+00:00", "level": "INFO", "logger": "monitoring", "message": "Chat turn",
 "turn": {"milliseconds": 4689, "gemini_calls": 1, "input_tokens": 193, "output_tokens": 123,
          "tools": ["check_availability"], "error": null}}
```

`GET /health` needs no key. On the live demo, UptimeRobot calls it every 5 minutes and emails me if it fails. `GET /stats?hours=24` needs the API key and sums up the turns and bookings of that window:

```json
{"hours": 24,
 "chat": {"turns": 3, "crash_rate": 0.0, "gemini_error_rate": 0.0,
          "latency_ms": {"p50": 2533, "p95": 4689, "max": 4689},
          "gemini_calls": 2, "input_tokens": 406, "output_tokens": 218},
 "bookings": {"created": 1, "cancelled": 0},
 "calendar": null}
```

With Google Calendar on, `calendar` shows how many changes are waiting to be sent and since when.

## REST API

All routes except `/chat` and `/health` need an `X-API-Key` header, checked with `secrets.compare_digest`. An empty key keeps the API closed. Interactive docs are at `/docs`.

| Method | Path | Body |
|---|---|---|
| `GET` | `/slots?day=2026-12-28` | |
| `GET` | `/bookings?day=2026-12-28` | |
| `POST` | `/bookings` | `name`, `phone`, `start` |
| `POST` | `/bookings/{id}/cancel` | `phone` |
| `POST` | `/bookings/{id}/reschedule` | `phone`, `start` |
| `GET` | `/stats?hours=24` | |
| `POST` | `/chat` | `message`, `session_id` |

Errors: `401` wrong key, `404` no such booking for that phone, `409` slot taken or booking not changeable, `422` invalid input, `429` more than 20 chat messages a minute from one visitor.

## Running it

```
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
uvicorn api:app
```

Set `API_KEY` and `GEMINI_API_KEY` in `.env` and open http://127.0.0.1:8000. For Google Calendar, share the calendar with a service account, save its key as `google-credentials.json` and set `GOOGLE_CALENDAR_ID`.

```
python -m pytest
python evaluate.py --runs 3
python load_test.py
```

The 170 tests need no network or keys: Gemini is replaced by a fake reader, the agent tests use the real MCP server in memory, and the calendar tests run the real Google client over a fake HTTP layer. GitHub Actions runs them on every push. `evaluate.py` needs `GEMINI_API_KEY`; `load_test.py` needs nothing.

## Deployment

The live demo runs on Render's free plan, built from the `Dockerfile` in this repository.

- One container serves the page, the API and the MCP server on the port Render sets in `PORT` (7860 by default), running as a non-root user.
- `GEMINI_API_KEY` and `API_KEY` are set in Render's environment settings, never in the image, and `.dockerignore` keeps `.env` and the Google key out of it.
- Render uses `/health` as its health check. UptimeRobot calls the same endpoint every 5 minutes, which also keeps the free instance from going to sleep.
- Behind Render's proxy, `/chat` still counts 20 messages a minute per visitor, so one person cannot use up the Gemini quota.

## Next steps

- **More than one server.** SQLite takes one write at a time, which is plenty for one clinic. Postgres would let several server processes take bookings at once.
- **A stronger customer check.** A one-time code by SMS or WhatsApp, so a phone number alone is not enough to change a booking.
- **Reminders and payments.** A message the day before each visit, and an optional deposit when booking.
- **Voice.** Push-to-talk on the web page, using the same agent.
- **A paid Gemini tier.** No per-minute quota, so the evaluation needs no pause, and real customer messages can be sent because the paid tier does not use them to improve Google's models.
