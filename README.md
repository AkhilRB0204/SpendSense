# SpendSense

SpendSense is a personal expense tracker with an AI assistant. You log expenses (or import a
bank/card CSV), sort them into your own categories, set budgets, and ask questions in plain
English like "How much did I spend on food compared to last month, and where should I cut
back?". Every number in an answer is computed by the backend from your data with SQL. Claude
Haiku only turns those figures into readable sentences, and if it's unavailable the app answers
with the same figures in a rule-based reply.

**Live:** [spendsense-iota.vercel.app](https://spendsense-iota.vercel.app)

## Architecture

```mermaid
flowchart LR
    U[Browser] --> FE["React + Vite frontend<br/>(Vercel)"]
    FE -- "HTTPS + JWT bearer token" --> API["FastAPI backend<br/>(Render)"]
    API -- "SQLAlchemy" --> DB[("PostgreSQL<br/>(Supabase)")]

    subgraph API_internals [FastAPI backend]
        AUTH["Auth: bcrypt password hashes,<br/>HS256 JWT (30 min)"]
        PARSE["Rule-based question parser<br/>(typo correction, word splitting)"]
        ANALYTICS["Analytics layer:<br/>SQL aggregates every figure"]
        LLM["Claude Haiku:<br/>phrases the computed figures"]
        FALLBACK["Rule-based reply<br/>(same figures)"]
        PARSE --> ANALYTICS
        ANALYTICS --> LLM
        ANALYTICS --> FALLBACK
    end

    LLM -. "if unavailable or no API key" .-> FALLBACK
```

- **Frontend** (`frontend/`): React 19, Vite, Tailwind CSS, Recharts. It talks to the API at `VITE_API_URL`.
- **Backend** (`backend/`): FastAPI (`mainmenu.py`), SQLAlchemy models (`database/`), the assistant (`ai/`).
- **Database:** PostgreSQL in production. Locally it falls back to a SQLite file (`backend/spendsense.db`) when `DATABASE_URL` isn't set.

## Design decisions

- **SQL computes, the LLM only phrases.** The parser picks the intent (total, comparison, trend,
  anomalies, budgets, forecast…). The processor computes the figures: sums and group-bys in SQL,
  and simple arithmetic such as averages and IQR thresholds in Python on those results. Claude
  Haiku gets the computed result plus a summary of the user's own data, with the instruction to
  use only those numbers. It never calculates anything itself. With no `ANTHROPIC_API_KEY`, or if
  the call fails, the rule-based reply is returned unchanged.
- **Per-user isolation on every query.** Each query is filtered by the authenticated `user_id`
  from the JWT. A category, expense, budget or bill that belongs to someone else returns the same
  `404` as one that doesn't exist, so record ids can't be probed.
- **Money is `Numeric(12,2)`, not floats.** Amounts are `Decimal` end to end and stored as exact
  cents. Input with more than 2 decimal places is rejected, never silently rounded. An expense
  must be greater than 0 and at most 1,000,000.00.
- **No bank syncing.** Expenses are entered by hand or imported from a CSV file you download from
  your bank. Nothing connects to bank accounts, which keeps credentials out of the app and the
  scope small.

## Features

- **Expenses:** create, edit, soft-delete and search. The date accepts MM/DD/YYYY or YYYY-MM-DD.
- **Categories:** per user. New accounts get 7 defaults (Food, Rent, Transportation, Utilities, Entertainment, Shopping, Health) and can add, rename or delete their own. A category that's in use can't be deleted.
- **Budgets:** per category or overall, with daily, weekly, monthly or yearly periods. A new budget starts at the beginning of the current period unless you give a start date, so spending earlier in the period counts. Budget status shows spent, remaining, % used, and an alert at a set threshold (default 80%).
- **Entry warnings:** the expense form asks for confirmation before saving an amount over $10,000 or a date in the future.
- **AI assistant:** totals by category and period, category breakdowns, month-to-month comparisons (per category if one is named) with "where to cut back" from the largest increases and budgets over or near their limit, spending trends, biggest expenses, budget checks, and logging an expense from a sentence ("I spent $45 on groceries"). Before parsing, it corrects misspelled keywords ("budjet" → "budget") and splits run-together words ("thismonth" → "this month").
- **Anomaly detection:** an IQR method flags expenses above Q3 + 1.5 × IQR, and marks them high severity above Q3 + 3 × IQR.
- **Forecast:** the average of the most recent 3 months of spending, plus a damped trend term. A month's forecast is never lower than the recurring bills already scheduled for it.
- **CSV import:** upload a bank or card export (up to 2 MB). Then map the date, description and amount columns (one amount column, or separate debit and credit columns), check the amount format (`1,234.56` or `1.234,56`, guessed from the file), review the suggested category for each row, and save. Unreadable rows and credits (refunds) are listed with the reason. Likely duplicates (same date, amount and description, ignoring case and punctuation), whether of existing expenses or of earlier rows in the same file, are greyed out and skipped unless you choose to keep them. Card and account numbers are masked to their last 4 digits, and the file is never stored.
- **Recurring bills:** weekly, monthly or yearly bills, with the upcoming 30 days and their total. "Mark paid" creates the expense and moves the due date forward. A bill due on the 31st falls on the last day of shorter months. The app suggests bills from repeating expenses, and nothing is created until you confirm. Upcoming bills count toward budget status.
- **Demo mode:** "Try the demo" creates a temporary account filled with sample data (about 60 days of expenses, 2 budgets, 3 bills) without signing up. It's deleted after 24 hours unless you turn it into a real account by adding an email and password.

## Security

**What was tested.** `backend/tests/stress_test.py` registers separate accounts and has each try
to read and change the other's data. It checks that one user can't edit or delete another's
expenses, delete or update their budgets, rename or delete their categories, read or write their
chat history, read their monthly summary, or edit or delete their account. Each attempt must fail
with `404` (or `403` for `/users/{id}` routes), and the victim's data must be unchanged
afterwards. The pytest suite repeats this for recurring bills (`test_bills.py`), CSV import
(`test_csv_import.py`), and demo accounts against each other and against registered users
(`test_guest.py`).

**What's enforced**
- Passwords are stored as bcrypt hashes. Sign-up requires at least 8 characters with upper-case, lower-case, a digit and a special character.
- JWTs are HS256-signed with `SECRET_KEY` and expire after 30 minutes; demo-account tokens last until the demo expires. A deleted account's token is rejected.
- Every data query is scoped to the token's user. Other users' records return `404`.
- Rate limits per client IP: sign-up 3/minute, login 5/minute, AI assistant 20/minute, CSV import 20/minute per endpoint, demo accounts 3/hour and 10/day.
- Demo accounts get 10 Claude-written replies a day; after that the free rule-based reply is used.
- CSV imports mask card numbers, IBANs and long account numbers before anything is stored. The UI shows file content as plain text, never as HTML.
- Not enforced: CORS currently allows any origin.

## Limitations

- **No bank syncing.** Expenses come from manual entry or CSV import only.
- **Simple forecasts.** A 3-month average with a damped trend, not a statistical model. Seasonality and one-off months aren't modelled.
- **Small test user base.** The app has been exercised by its author and a handful of test accounts, not real-world traffic.
- **CSV import gaps:** the amount format applies to the whole file, and values that read the same either way (`1,234` or `1.500`) don't count towards the guess. Check it when your file has few decimals: the wrong format can turn `1.500` (€1,500) into €1.50 without an error. Apostrophe thousands separators (`1'234.56`) aren't supported. In debit/credit mode, a `0` or `0.00` counts as empty. Duplicate detection needs the same date and amount, so the same purchase posted on different days, or with a fee added, isn't caught. Any run of 9+ digits in a description is masked, including harmless reference numbers.
- **The assistant understands a fixed set of question types.** A rule-based parser picks the intent, so wording it doesn't recognise (for example category synonyms like "groceries") can be misread. `backend/evaluation/chatbot.md` measures this on a labeled question set and lists the known gaps.
- **Rate limits are per IP address.** Behind a proxy that hides client addresses, visitors would share one limit.

## Setup

**Backend** (Python 3.13.7):

```bash
cd backend
python -m venv venv
source venv/bin/activate
pip install -r requirements.txt
# create backend/.env with the variables below
uvicorn mainmenu:app --reload
```

`backend/.env` (placeholders, use your own values):

```bash
SECRET_KEY=replace-with-a-long-random-string          # signs JWTs
DATABASE_URL=postgresql://user:password@host:5432/dbname   # optional; SQLite is used if unset
ANTHROPIC_API_KEY=your-anthropic-api-key               # optional; without it replies are rule-based
```

Tables are created and migrated automatically on startup.

**Frontend:**

```bash
cd frontend
npm install
echo "VITE_API_URL=http://127.0.0.1:8000" > .env.local
npm run dev
```

**Tests** (from `backend/`):

```bash
pip install -r requirements-dev.txt
python -m pytest -q            # unit and API tests
python tests/stress_test.py    # end-to-end scenario script
python -m loadtest.run         # load, stress and outage tests: local Postgres in Docker only, AI mocked
```

How the app behaves under load, past its limits and when the database or AI provider fails, with
before-and-after numbers: [`backend/evaluation/performance.md`](backend/evaluation/performance.md).

## Test results

From a run on 2026-12-29:

- `python -m pytest -q`: **534 passed, 1 skipped**, including 93 negative tests in `tests/test_negative.py`. The skipped test checks a NaN amount, which only Postgres can store.
- `python tests/stress_test.py`: **489 checks passed, 0 failed**.
- Load test (1 worker, local Postgres, AI mocked): 0% errors at 10, 50 and 100 concurrent users; under overload the app answers a quick 503 "busy" while still serving ~380 successful requests/s, and it's responsive again as soon as load drops. Details and limits in [`performance.md`](backend/evaluation/performance.md).
