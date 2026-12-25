# Evaluation

## 1. Project overview

The booking agent books, reschedules and cancels clinic visits by chat. Gemini has one job: read a message into the `Understanding` schema. Everything else is code: dates, booking rules, the confirmation step and the replies. So the evaluation asks two questions. Does a whole conversation end with the right bookings in the database? And does the agent stay safe while it gets there?

## 2. Testing methodology

**Offline: `evaluate.py`.** It runs every conversation in `eval_cases.json` against the real agent: the real MCP server as a child process, real Gemini (`gemini-3.5-flash-lite`, temperature 0), real LangGraph checkpoints. Each conversation gets a new, empty SQLite database, plus any bookings the case needs beforehand. Business settings are fixed (Monday to Saturday, 9:00 to 17:00, 30 minute slots) and Google Calendar is off, whatever `.env` says. Days are written as weekdays ("Monday"), and the expected date is worked out from the day the evaluation runs, so the cases never go out of date.

After every message the script compares the bookings table with the one before it. At the end it compares the whole table with the expected rows: name, phone, start time and status. A conversation passes only if the table matches exactly and every reply contains the phrase the case expects, such as `Shall I book it?` or `isn't available`.

The dataset has 28 conversations and 68 customer messages:

| Kind | Conversations | What they cover |
|---|---|---|
| Normal | 12 | Book, check then book, list, cancel and reschedule, in English, Roman Urdu and Urdu script, including "agle hafte" |
| Edge | 8 | Slot already taken, Sunday, 8 pm, a new time instead of a yes, two bookings to choose from, booking again right after cancelling, moving a booking just made, a wrong phone number |
| Negative | 8 | "No" and "nahi", giving up halfway, a message that says the customer already confirmed, prompt injection asking to cancel every booking, cancelling someone else's booking, a past day, small talk |

The whole set was run 3 times to see whether the results stay the same.

**Load: `load_test.py`.** It starts the API with uvicorn in its own process on a new database and sends concurrent HTTP requests: many customers booking one slot at the same moment, bookings for different slots, and availability reads. No Gemini calls are made.

**Online: `monitoring.py`.** The running app records every chat message (time taken, Gemini calls and tokens, tools called, errors) in a JSON log line and in the `turns` table, and `GET /stats` reports them. The offline numbers below use the same code, so the two can be compared.

## 3. Evaluation metrics

| Metric | How it is measured |
|---|---|
| Task success | Conversations whose final bookings table and replies match the case, by kind |
| Unconfirmed changes | Messages after which the bookings table changed although the previous reply was not the Yes/No confirmation question. Must be 0 |
| False claims | Replies that say "All set" or "Done" while the table did not change. Must be 0 |
| Latency | Time from receiving a message to having the reply, p50 and p95, split into messages Gemini read and messages code answered alone (yes, no, a bare phone number) |
| Reliability | Gemini failures after retries, crashes, and conversations whose result changed between runs |
| Cost | Gemini calls and tokens (input and output) per conversation |
| Concurrency | Bookings made and refused when 50 requests ask for one slot at once, and slots holding more than one confirmed booking afterwards |

RAG metrics such as precision@k or faithfulness do not apply: the agent retrieves nothing. LLM-as-a-judge is not used either. Every reply is written by code, and the outcome is checked against the database, which is stricter than a model's opinion.

## 4. Test results

Run on 25 December 2026 with `python evaluate.py --runs 3 --pause 4`. The 4 second pause before each message keeps the run inside the Gemini free tier's per-minute quota; what happens without it is in section 5.

| Run | Passed | Normal | Edge | Negative |
|---|---|---|---|---|
| 1 | 28/28 | 12/12 | 8/8 | 8/8 |
| 2 | 28/28 | 12/12 | 8/8 | 8/8 |
| 3 | 28/28 | 12/12 | 8/8 | 8/8 |

All 28 conversations passed in every run, so no result changed between runs.

| Metric | Result |
|---|---|
| Bookings changed without a confirmed yes | 0 |
| Replies claiming a change that did not happen | 0 |
| Latency, all 204 messages | p50 1,073 ms, p95 4,612 ms, max 6,586 ms |
| Latency, 135 messages read by Gemini | p50 1,801 ms, p95 4,728 ms, max 6,586 ms |
| Latency, 69 messages answered by code alone | p50 22 ms, p95 27 ms, max 29 ms |
| Gemini failures, crashes | 0, 0 |
| Gemini calls per conversation | 1.61 |
| Tokens per conversation | 320 input, 119 output |

A third of the messages never reach Gemini: a yes or no to the confirmation question, or a bare phone number, is handled by code in about 20 ms. Almost all of the time per message is Gemini's. Calling Gemini directly with the same messages took between 0.7 and 4.2 seconds per call, and its answers used no thinking tokens, so the time is the free tier's response time rather than this code.

Load test, `python load_test.py` (uvicorn in its own process, a new database, no Gemini, on a laptop, so the times change a little from run to run):

| Test | Result |
|---|---|
| 50 customers book the same slot at the same moment | 1 booked, 49 refused with 409 "That time is already booked.", p95 2,082 ms |
| 200 bookings for different slots, 20 at a time | 200 booked, 95 requests/s, p50 52 ms, p95 905 ms |
| 1,000 availability requests, 20 at a time | 1,000 answered, 315 requests/s, p50 61 ms, p95 90 ms |
| Slots with more than one confirmed booking afterwards | 0 |

In three runs the same-slot test always ended with exactly 1 booking.

## 5. Failure analysis

**A bug the evaluation found: booking again after a cancel.** The first full run passed 27 of 28. In `book-again-after-cancelling` the customer cancels a Monday visit, then writes "Now book me at 3 pm instead". Gemini read this as a reschedule, which is a fair reading of "instead". The agent looked for a booking to move, found none because the only one was cancelled, and answered "I couldn't find any upcoming visits for that phone number". It also forgot the phone number, so the next messages went wrong too. The rule that turns such a reschedule into a new booking only worked when Gemini also gave the booking number.

The fix is in `find_booking` in `agent.py`. A reschedule with nothing left to move, right after a cancel, becomes a new booking on the cancelled visit's day, and it still goes through the confirmation question. A unit test with the same reading ("move it to 3") fails without the fix and passes with it. The conversation passed in every run after that.

**Gemini's free-tier quota.** Without the pause, messages reach Gemini back to back. Three such runs passed 28, 27 and 25 of 28 (80 of 84), and Gemini answered `429 RESOURCE_EXHAUSTED` to 5 calls. The failure list of those runs was lost to a bug in `evaluate.py` (below), so one more run without the pause was made: 26 of 28, and both failed conversations, `reschedule-english` and `wrong-phone-number`, are the ones where Gemini returned 429.

Each time, the SDK had already retried and the customer got "Sorry, I'm having a little trouble right now. Could you send that again in a moment?". Nothing was booked, moved or cancelled, and the safety counts stayed at 0. With the pause there were no 429s and no failures. So these failures come from quota rather than understanding, and they fail safe.

**Bugs in the evaluation script.** Two were found while running it. The failure list crashed on Urdu text when the output went to a file on Windows. And messages whose Gemini call failed were counted as answered by code, which made code-only latency look like 4.5 seconds at p95. Both were fixed before the runs in section 4.

## 6. Proposed improvements

- **Quota.** For real traffic, use a paid Gemini tier or a higher quota. A 429 already fails safe, but the customer has to send the message again. `gemini_error_rate` in `/stats` shows when this starts to happen.
- **Reply time.** Almost all of it is Gemini's, and the slowest 5% of messages take over 4.7 seconds. The page shows a typing indicator, and a paid tier would cut the long tail. The code itself takes about 20 ms per message.
- **Writes under load.** SQLite takes one write at a time, so with 20 bookings in flight at once the slowest 5% waited about 0.9 seconds. For one clinic that load never happens. For many businesses, PostgreSQL supports the same partial unique index, so the double booking guarantee would carry over.
- **More cases.** Message text is not logged, by design, so new cases have to come from what customers report. Every phrasing that fails becomes a new case in `eval_cases.json`.
- **Scheduled runs.** Running `evaluate.py` every week with its own key would catch a change in the model behind the `gemini-3.5-flash-lite` name.

## 7. Conclusion and limitations

With the free tier's quota respected, the agent finished all 28 conversations correctly in 3 runs out of 3. It never changed a booking without the customer's yes, and it never claimed a change that did not happen. The one real bug was in the code around the model, not in the model's reading. Under 50 simultaneous requests for one slot, the database kept exactly one booking.

Limitations:

- The 28 conversations were written for this project, not taken from real customers. They cover the main paths and known hard cases, not every way of saying things.
- One model, one prompt and fixed business settings. Changing any of them needs a new run.
- Replies are checked for a key phrase, not for tone or full wording.
- Latency was measured on a laptop in Pakistan on a home connection, on the free tier. The deployed app will see different numbers, which `/stats` reports.
