# Appointment Booking Agent

A chat assistant that books, reschedules and cancels appointments for one business, with a REST API for the business's own software and a two-way sync with Google Calendar. Customers can write in English, Urdu or Roman Urdu.

The language model only reads a message into a typed object. Dates are resolved in Python, booking rules run inside SQLite transactions, replies are built from what the tools returned, and nothing changes until the customer says yes.

**Built with** Python 3.12, FastAPI, LangGraph, Gemini API, Model Context Protocol, SQLite, Google Calendar API and pytest.

## Architecture

![Architecture](docs/architecture.svg)

- **Two ways in, one set of rules.** Business systems call the REST API, which calls `booking.py` directly. Customers use `POST /chat`, where the agent reaches `booking.py` only through the MCP server.
- **The agent has no database access.** The MCP server is a separate process connected over stdio. The agent can only call its five tools.
- **SQLite is the source of truth.** Google Calendar is updated by a background task, so requests never wait on Google.

## One booking

![Sequence of one booking](docs/booking-sequence.svg)

The phone number is taken out of the message by code, so Gemini sees `[PHONE]`. Gemini returns only the schema. This is its actual answer to the first message:

```json
{"intent": "book", "name": "Ali Khan", "day": {"weekday": "monday"}, "time": {"hour": 11}}
```

`dates.py` turns that into Monday 28 December, 11:00. The graph then stops at `confirm` with LangGraph's `interrupt()` and saves its state. The customer's "Yes" resumes it, the yes is read by code, and the reply is written from the booking row the tool returned.

## The agent

![Agent graph](docs/agent-graph.svg)

- A LangGraph `StateGraph` with eight nodes. A node that needs a missing detail asks for it and ends the turn, so details can come in any order.
- State is saved per session in `checkpoints.db` by `AsyncSqliteSaver`, so a chat waiting for a yes survives a restart.
- Turns of one session run one at a time, so a double-clicked Yes cannot book twice.

## Gemini

`llm.py` calls Gemini with `response_mime_type="application/json"`, `response_schema=Understanding` and temperature 0. The answer is validated with Pydantic before use.

- Gemini never sees the date, opening hours or bookings. It reports what was said ("kal", "monday", "11") and `dates.py` does the date maths.
- Up to 3 attempts within 20 seconds. After that the customer gets an apology and the request is kept for the next message.
- The model can only fill a form, so text inside a message cannot make the agent do anything the customer could not ask for.

## MCP server

`mcp_server.py` uses the official MCP Python SDK. The agent starts it as a child process and sends JSON-RPC over stdin and stdout. Input schemas come from the type hints.

| Tool | Arguments |
|---|---|
| `check_availability` | `day` |
| `list_my_bookings` | `phone` |
| `create_booking` | `name`, `phone`, `start` |
| `cancel_booking` | `booking_id`, `phone` |
| `reschedule_booking` | `booking_id`, `phone`, `new_start` |

A booking rule error such as "That time is already booked." comes back as a tool error the customer can see. Any other exception is reported without details and the agent apologises. Every tool that shows or changes a booking needs the customer's phone.

## REST API

All routes except `/chat` need an `X-API-Key` header, checked with `secrets.compare_digest`. An empty key keeps the API closed. Interactive docs are at `/docs`.

| Method | Path | Body |
|---|---|---|
| `GET` | `/slots?day=2026-12-28` | |
| `GET` | `/bookings?day=2026-12-28` | |
| `POST` | `/bookings` | `name`, `phone`, `start` |
| `POST` | `/bookings/{id}/cancel` | `phone` |
| `POST` | `/bookings/{id}/reschedule` | `phone`, `start` |
| `POST` | `/chat` | `message`, `session_id` |

```bash
curl -X POST http://127.0.0.1:8000/bookings \
  -H "X-API-Key: $API_KEY" -H "Content-Type: application/json" \
  -d '{"name": "Ali Khan", "phone": "0300 1234567", "start": "2026-12-28T11:00"}'
```

```json
{"id": 1, "name": "Ali Khan", "phone": "03001234567",
 "start": "2026-12-28T11:00:00+05:00", "end": "2026-12-28T11:30:00+05:00", "status": "confirmed"}
```

Errors: `401` wrong key, `404` no such booking for that phone, `409` slot taken or booking not changeable, `422` invalid input.

## Google Calendar

![Calendar sync](docs/calendar-sync.svg)

- Each booking has a `version`, raised in the same transaction as every change, and a `synced_version`. Rows where they differ are sent to Google. This is a transactional outbox, so nothing is lost while Google is down.
- The event id is chosen by us when the booking is created. A repeated insert gets `409` and becomes an update, so an event is never created twice.
- Busy times from the calendar are copied into `busy_times`, and those slots are not offered.

## Data model

```sql
CREATE UNIQUE INDEX one_confirmed_booking_per_slot ON bookings (start_utc) WHERE status = 'confirmed';
```

- The partial unique index makes double booking impossible in the database itself. A test with 8 threads booking one slot at once gets exactly one booking.
- Writes run in `BEGIN IMMEDIATE`, so a check and its write are one transaction.
- Rows are never deleted. Cancel changes the status, reschedule moves the same row. Times are stored in UTC.

## Running it

```
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
uvicorn api:app
```

Set `API_KEY` and `GEMINI_API_KEY` in `.env` and open http://127.0.0.1:8000. Opening hours, slot length and timezone are also in `.env`. For Google Calendar, share the calendar with a service account, save its key as `google-credentials.json` and set `GOOGLE_CALENDAR_ID`.

## Tests

`python -m pytest` runs 152 tests with no network or keys. Gemini is replaced by a fake reader, the agent tests use the real MCP server in memory, and the calendar tests run the real Google client over a fake HTTP layer.

## Limits

- One business and one server process.
- Gemini's free tier may use the text it receives, so only test data should be sent to it.
- No reminders, payments or voice.
