# Performance: load, stress and failure testing

How SpendSense behaves under load, past its limits, and when the database or the AI provider
fails, measured on a local stack, before and after the fixes in this change.

**Everything here ran locally.** Nothing touched the live Render or Supabase setup, and Claude was
never called. `loadtest/localonly.py` refuses any database that isn't on localhost.

## Setup

| | |
|---|---|
| Machine | Apple M4 (10 cores), 16 GB, macOS 15.7 |
| Database | PostgreSQL 16 (`postgres:16-alpine`) in Docker on 127.0.0.1:55432, data on tmpfs, `max_connections=100` |
| App | `loadtest/serve.py`: the real FastAPI app on **1 uvicorn worker**, Python 3.13 |
| AI | **Mocked.** The Haiku call is replaced by a fake that blocks for 0.4–1.2 s (like the real SDK call) and returns canned text. Parsing, SQL and the financial snapshot run for real. `ANTHROPIC_API_KEY` is removed and the Anthropic client raises if anything touches it. |
| Rate limits | Off for load runs (every Locust user is 127.0.0.1, so per-IP limits would only measure 429s). They're tested in `tests/test_negative.py`. |
| Data | 300 seeded users, ~19,000 expenses over 6 months, 3 budgets, 2 bills and a goal each. Every phase starts from a freshly reset and seeded database. |
| Load generator | Locust 2.48 (`FastHttpUser`), on the same machine |

The traffic mix (`loadtest/locustfile.py`):
- **Users:** 4 in 5 log in as a seeded user; 1 in 5 starts a guest demo, which seeds sample data.
- **Think time:** 1–4 s between actions.
- **Actions, weighted:** dashboard 5, list expenses 3, add expense 2, budget status 2, upcoming bills 1, ask the assistant 1. The dashboard is summary, trend, budget alerts and goals card.
- **Failed sign-in:** the user tries signing in again rather than carrying on without a token.

Run it yourself (from `backend/`, with the container below running):

```sh
docker run -d --name spendsense-loadtest-pg -e POSTGRES_USER=spendsense -e POSTGRES_PASSWORD=localonly \
  -e POSTGRES_DB=spendsense_load -p 127.0.0.1:55432:5432 --tmpfs /var/lib/postgresql/data:rw \
  postgres:16-alpine -c max_connections=100
venv/bin/pip install -r requirements-dev.txt
venv/bin/python -m loadtest.run --label after          # ~11 minutes; writes loadtest/results/after.json
```

The phases:
- **Load:** 60 s each at 10, 50 and 100 users.
- **Stress:** +50 users every 20 s up to 1,000, each step arriving over about 5 s. Then a recovery probe every 2 s for 60 s, and database integrity checks.
- **Outage:**
  - 8 s of the database refusing connections, with existing connections killed;
  - then 8 s of the database container frozen (`docker pause`).
- **Race:** 50 rounds of two truly simultaneous "Mark paid" requests on one bill.

## Results

### Load: 10, 50 and 100 concurrent users

| Users | | Requests/s | p50 | p95 | p99 | Errors |
|---|---|---|---|---|---|---|
| 10 | before | 8.5 | 15 ms | 30 ms | 780 ms | 0% |
| | after | 8.4 | 13 ms | 200 ms | 970 ms | 0% |
| 50 | before | 41.4 | 14 ms | 50 ms | 990 ms | 0% |
| | after | 40.7 | 12 ms | 260 ms | 1,100 ms | 0% |
| 100 | before | 82.2 | 12 ms | 340 ms | 1,000 ms | 0% |
| | after | 81.0 | 10 ms | 440 ms | 990 ms | 0% |

At these levels the app has plenty of headroom; requests/s simply follows the number of users.
- **p99** is the assistant (0.4–1.2 s of mocked AI time) and logins (bcrypt, ~0.5 s by design).
- **Typical page requests** take 10–60 ms.
- **p95 at 10 and 50 users** moves around between runs. With 500–2,500 requests, a handful of assistant and login calls decide p95. So read p95 at those levels as noisy, not as a regression.

### Stress: ramping to 1,000 users

| | Before | After |
|---|---|---|
| First errors (>1% for 3 s in a row) | 450 users | 290 users |
| What the errors were | requests timing out after 30 s | an immediate 503 "busy, try again" (p95 ≈ 1–200 ms) |
| Peak successful requests/s | 277 | **412** |
| Successful requests/s at 500–1,000 users | **0** (collapsed) | **381** |
| Server process | stayed up | stayed up |
| Responsive within a minute after load dropped | **no**: every probe timed out for the full 60 s | **yes, immediately** (first probe at 0 s) |
| Data integrity | OK: no lost writes, no cross-user rows, no bad amounts | OK |

**What failed first (before):**
1. The database connection pool: `QueuePool limit of size 5 overflow 10 reached, connection timed out, timeout 30.00`.
2. That led to requests waiting 30 s.
3. Then a backlog the single worker couldn't clear.

**What users got (before):** time-outs, mostly on login (2,171), the dashboard (about 2,800 across its four calls) and guest demos (544).

**What users get (after):** a quick 503 with `{"detail": "The server is busy right now, please try again in a moment."}` and `Retry-After: 5`. Successful work carries on alongside it.

"First errors" comes earlier after the fixes because the app now refuses work it can't do in time, rather than accepting it and timing out later. At 250–400 users those 503s were 0.5–3.5% of requests. Before, the same overload meant every request failed (0 successful requests/s).

### Database outage

| 8-second drill | Before | After |
|---|---|---|
| Database refuses connections | `500 Internal Server Error` (plain text) | `503 {"detail": "Service temporarily unavailable, please try again.", "request_id": "…"}` with `Retry-After: 5`, answered in ≤ 40 ms |
| Database frozen (no responses at all) | requests wait until it's back (max 7.9 s), then succeed | the same: max 7.9 s, then succeed |
| Back to normal when the database is | yes, on the next request | yes, on the next request |

A frozen server can't cancel its own statements, so `statement_timeout` doesn't help in this case. The kernel still acknowledges TCP packets, so keepalives see a healthy connection. Requests wait for as long as the freeze lasts. For freezes longer than about 25 s, the keepalive settings eventually fail the connection. See the limits below.

### "Mark paid" race

| 50 rounds, 2 simultaneous requests each | Before | After |
|---|---|---|
| Exactly one expense created | 1 of 50 | **50 of 50** |
| Responses | 200 + 200 in 49 rounds (bill paid twice) | 200 + 409 "already paid" every round |

On PostgreSQL the race wasn't rare: it happened almost every time.

## The bottleneck and the fixes

**Bottleneck: database connections, made worse by an unbounded queue.**
- **Two connections per request:** every authenticated request held two pooled connections, one for the request and one opened separately by the token check. A request holding one and waiting 30 s for another blocked everyone else.
- **Connections held while waiting:**
  - **AI:** assistant requests kept theirs for the whole AI call.
  - **Login:** logins kept theirs during the deliberately slow bcrypt check.
- **No limit on queued work:** the server accepted every request and queued it for its 40 worker threads, including requests whose clients had already given up. So after the load stopped, minutes of queued work stood between a new request and an answer.

Fixes, all in the app:

| Fix | Where |
|---|---|
| One connection per request: the token check uses the request's own session | `auth.py`, `database/database.py` (`get_db`) |
| Connection released before the AI call and before bcrypt | `mainmenu.py` (`ai_query`), `database/crud.py` (`verify_user_credentials`) |
| Connect timeout 5 s, statement timeout 10 s, pool timeout 5 s, TCP keepalives, `pool_pre_ping` | `database/database.py` |
| Pool sized at 5 + 5 = 10 per instance, within Supabase's pooler limit of 15 (all `DB_*` env-configurable) | `database/database.py` |
| Load shedding: at most `MAX_IN_FLIGHT` = 32 requests in progress; the rest get an immediate 503 "busy" (health check `GET /` exempt) | `load_shedding.py` |
| Connection failures and timeouts (only those) → 503 "Service temporarily unavailable"; pool exhausted → 503 "busy"; other database errors → generic 500. All carry a short `request_id`, with details only in the server log. | `mainmenu.py`, `database/db_errors.py` |
| Anthropic client: 15 s timeout, 1 retry (was 60 s, 2 retries), so a hung provider can't hold a request for minutes | `ai/llm.py` |
| Assistant errors: generic message plus reference id; no hosts, SQL or traces reach the user | `ai/processor.py` |
| "Mark paid" is a conditional update (`… WHERE bill_id = :id AND next_due_date = :current`), and the expense is created in the same transaction only if exactly one row changed | `mainmenu.py` (`pay_bill`) |
| Edits write every field they send, so two simultaneous edits never leave a mix of both | `database/crud.py` (`update_expense`) |
| Length limits on new input: description 255, category name 50 (422 from the API, `maxLength` in the form); stored data is never truncated | `database/schemas.py`, `mainmenu.py`, `frontend/src/App.jsx` |

**Choosing `MAX_IN_FLIGHT`** (stress runs, same code otherwise):

| Cap | Errors at 100 users | Peak successful req/s | Successful req/s at 500+ users |
|---|---|---|---|
| none (before) | 0% | 277 | 0 |
| 64 | 0% | 289 | 11: admitted requests queued for the 10 connections |
| **32** | 0% | 412–450 | 381–405 |
| 16 | shed at 100 users | 355 | 305 |

## Limits of these numbers

- **One machine.** Locust, the app and PostgreSQL shared one laptop, so the load generator took CPU from the server, and network latency was close to zero. Render and Supabase add tens of milliseconds per database round trip, which makes every request hold its connection longer. Expect lower throughput and an earlier breaking point in production.
- **One worker.** This measures one uvicorn process. More workers or instances multiply capacity, but each needs its own share of Supabase's connection limit: keep (`DB_POOL_SIZE` + `DB_MAX_OVERFLOW`) × instances under it.
- **The AI is mocked** at 0.4–1.2 s. Real Haiku latency varies more, and the real provider has its own rate limits. Neither is measured here.
- **Rate limits were off.** In production, per-IP limits on login (5/min), guest demos (3/hour) and the assistant (20/min) cap a single client long before these numbers.
- **The traffic mix is a model.** Think time, task weights and the share of guests are guesses at real use. A real ramp is also more gradual than +50 users every 20 s. Locust users don't back off on a 503, which is harsher than the app's own frontend, which doesn't retry automatically.
- **Short runs.** 60 s per load level and an ~8-minute ramp won't show slow leaks or problems that take hours to build up.
- **Small database.** 300 users and 19,000 expenses. Queries that scan a user's history will slow as data grows.
- **The statement timeout** is sent as a connection startup option. That works for direct and session-mode connections. If Supabase's transaction-mode pooler rejects it, set `DB_STATEMENT_TIMEOUT_MS=0` and use `ALTER ROLE … SET statement_timeout = '10s'` instead.
- **A frozen database** (as opposed to one that's down or refusing connections) still makes requests wait for as long as the freeze lasts, up to the keepalive limit (~25 s).
- **The final run was cut short.** Its outage and race phases didn't run because Docker stopped mid-run. Those two rows come from the previous run, which used identical code except for the load-shedding cap; neither drill depends on the cap. Its integrity row counts were also lost with the tmpfs database, and only "ok" was recorded. `loadtest/results/after.json` records where each section came from.

## Negative tests

`tests/test_negative.py` (93 tests) covers:
- **Auth:** no token, expired, tampered signature, `alg: none`, the wrong secret, a deleted user.
- **Cross-user access:** another user's expenses, budgets, bills, categories, goals and contributions by id. All 404, and indistinguishable from a missing id.
- **Input:** malformed JSON; missing and wrong-typed fields; amounts of 0, negative, over 1,000,000 and more than 2 decimals; invalid dates; very long text; Unicode and emoji.
- **Attack strings:** SQL injection and script tags are stored and returned as plain text. `frontend/src/utils/security.test.js` checks the UI never renders HTML from data.
- **Limits:** CSV over 2 MB, non-CSV files, a 100,000-row CSV; 429 rate limits on login, guest demos and the assistant.
- **Concurrent writes:** simultaneous edits; simultaneous "Mark paid" (also run 50 times in a row).
- **Failures:**
  - the AI provider failing or timing out (built-in answer within 5 s);
  - database outages, timeouts and pool exhaustion (quick 503);
  - other database errors (generic 500);
  - load shedding.

17 of them fail on the code before the fixes. The load-shedding test checks its new module directly, so it would pass either way.

The older `tests/stress_test.py` (489 functional checks on SQLite) is unchanged and still passes.
