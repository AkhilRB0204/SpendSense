"""
SpendSense stress test: AI parsing/answers, every API endpoint, auth, bad input,
fuzzing, rate limiting, concurrent load and month/year boundaries.

Run from backend/:
  venv/bin/python tests/stress_test.py

Uses a throwaway SQLite file; never touches spendsense.db. Exits non-zero on failure.
"""
import os, sys, random, string, tempfile, traceback, time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from unittest import mock

TMP_DB = os.path.join(tempfile.mkdtemp(), "stress.db")
os.environ["DATABASE_URL"] = f"sqlite:///{TMP_DB}"
os.environ.setdefault("SECRET_KEY", "stress-test-secret")
os.environ.pop("ANTHROPIC_API_KEY", None)  # rule-based path unless a test opts in
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient
import mainmenu
from mainmenu import app
from database import models, crud
from database.database import SessionLocal
from ai.parser import parse_intent
from ai.processor import process_ai_query
from ai.schemas import IntentType
from ai import llm

FAILS, PASSES = [], 0

def check(name, cond, detail=""):
    global PASSES
    if cond:
        PASSES += 1
    else:
        FAILS.append(f"{name}: {detail}")

def case(name):
    def deco(fn):
        try:
            fn()
        except Exception as e:
            FAILS.append(f"{name}: EXCEPTION {type(e).__name__}: {e}\n{traceback.format_exc(limit=3)}")
        return fn
    return deco

client = TestClient(app, raise_server_exceptions=False)
app.state.limiter.enabled = False

NOW = datetime.now()
def months_ago(n, day=10):
    d = NOW.replace(day=1)
    for _ in range(n):
        d = (d - timedelta(days=1)).replace(day=1)
    return d.replace(day=min(day, 28), hour=12)

# ---------------------------------------------------------------- seed
PW = "Str0ng!Pass"
def signup(email, name="Tester"):
    r = client.post("/users", json={"name": name, "email": email, "password": PW})
    assert r.status_code == 200, r.text
    return r.json()["user_id"]

def login(email):
    r = client.post("/users/login", data={"username": email, "password": PW})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}

UA, UB, UC = signup("a@test.com"), signup("b@test.com"), signup("c@test.com")
HA, HB, HC = login("a@test.com"), login("b@test.com"), login("c@test.com")

# Categories are per user; every new user starts with the defaults
def cats_for(headers):
    r = client.get("/categories", headers=headers)
    assert r.status_code == 200, r.text
    return {c["name"]: c["category_id"] for c in r.json()}

CATS, CATS_B, CATS_C = cats_for(HA), cats_for(HB), cats_for(HC)
CATS_BY_USER = {UA: CATS, UB: CATS_B, UC: CATS_C}

db = SessionLocal()
def add(uid, cat, amt, when, desc="item"):
    crud.create_expense(db, uid, CATS_BY_USER[uid][cat], amt, desc, expense_date=when)

# User A: 8 months of history, current month = Food 500 + Shopping 2500
this_month = NOW.replace(day=1, hour=9)
add(UA, "Food", 300, this_month, "groceries")
add(UA, "Food", 200, this_month + timedelta(days=1), "dinner")
add(UA, "Shopping", 2500, this_month + timedelta(days=2), "laptop")
for m in range(1, 8):
    for cat, amt in [("Food", 400 + m * 10), ("Utilities", 150), ("Transportation", 120), ("Entertainment", 80)]:
        for d in (3, 8, 13, 18, 23):
            add(UA, cat, amt / 5, months_ago(m, d), f"{cat.lower()} {d}")
add(UA, "Food", 900, months_ago(1, 27), "catering outlier")      # anomaly
gone = crud.create_expense(db, UA, CATS["Food"], 99999, "deleted", expense_date=this_month)
crud.soft_delete_expense(db, gone.expense_id)                     # must never be counted
# User C: one other user's expense in same month, must not leak into A's numbers
add(UC, "Food", 7777, this_month, "someone else")
db.close()

client.post("/budgets", json={"category_id": CATS["Food"], "amount": 400, "period": "monthly"}, headers=HA)
client.post("/budgets", json={"amount": 5000, "period": "monthly"}, headers=HA)

MONTH_NAME = NOW.strftime("%B").lower()
LAST = months_ago(1)
LAST_NAME = LAST.strftime("%B").lower()

def ask(q, uid=UA):
    s = SessionLocal()
    try:
        return parse_intent(q), process_ai_query(parse_intent(q), s, uid)
    finally:
        s.close()

# ---------------------------------------------------------------- 1. intent + value matrix
QUERIES = [
    # (query, expected intent, substrings expected in response)
    (f"How much did I spend on food in {MONTH_NAME} {NOW.year}", IntentType.monthly_total, ["$500.00", "food"]),
    (f"How much did I spend in {MONTH_NAME} {NOW.year}", IntentType.monthly_total, ["$3000.00"]),
    ("how much did I spend this month", IntentType.monthly_total, ["$3000.00"]),
    ("how much on shopping this month", IntentType.monthly_total, ["$2500.00"]),
    ("How much have I spent on food this month?", IntentType.monthly_total, ["$500.00"]),
    ("What did I spend on food this month", IntentType.monthly_total, ["$500.00"]),
    ("How much did I spend on Food this month", IntentType.monthly_total, ["$500.00"]),
    ("how much did i spend on groceries this month", IntentType.monthly_total, []),
    (f"how much did I spend on entertainment in {LAST_NAME}", IntentType.monthly_total, ["$80.00"]),
    ("total spending last month", IntentType.monthly_total, []),
    ("how much did I spend in 2019", IntentType.monthly_total, ["$0.00"]),
    ("show me a category breakdown for this month", IntentType.category_breakdown, ["Shopping"]),
    ("where does my money go", IntentType.category_breakdown, []),
    ("which category do I spend the most on this month", IntentType.highest_spend_category, ["Shopping"]),
    ("which category do I spend the most on", IntentType.highest_spend_category, ["Food"]),
    ("what's my biggest expense this month", IntentType.highest_expense, ["$2500.00", "laptop"]),
    ("show my spending trend over 6 months", IntentType.spending_trend, []),
    ("spending trend for the last 12 months", IntentType.spending_trend, []),
    ("compare this month vs last month", IntentType.compare_months, []),
    (f"compare {LAST_NAME} and {MONTH_NAME}", IntentType.compare_months, []),
    ("forecast my spending", IntentType.forecast, []),
    ("what will i spend next month", IntentType.forecast, []),
    ("any unusual transactions?", IntentType.detect_anomalies, ["catering outlier"]),
    ("am I over budget", IntentType.budget_check, []),
    ("check my budget", IntentType.budget_check, []),
    ("how much should i budget for food", IntentType.suggest_budget, []),
    ("how can I save money", IntentType.budget_suggestions, []),
    ("give me some tips", IntentType.advice, []),
    ("I spent $45 on groceries", IntentType.create_expense, ["$45.00", "food"]),
    ("I spent 45 on lunch today", IntentType.create_expense, ["$45.00"]),
    ("I paid $12.50 for uber", IntentType.create_expense, ["$12.50", "transportation"]),
    ("log an expense of $20 for netflix", IntentType.create_expense, ["$20.00"]),
]

for q, intent, subs in QUERIES:
    @case(f"query {q!r}")
    def _():
        p, r = ask(q)
        check(f"intent {q!r}", p.intent == intent, f"got {p.intent.value}, want {intent.value}")
        check(f"no error {q!r}", "error occurred" not in r.response, r.response)
        for s in subs:
            check(f"value {q!r}", s.lower() in r.response.lower(), f"missing {s!r} in {r.response!r}")
        check(f"no leak {q!r}", "7777" not in r.response and "99999" not in r.response, r.response)

@case("trend data shape")
def _():
    _, r = ask("spending trend over 6 months")
    t = r.data["trend"]
    check("trend 6 points", len(t) == 6, len(t))
    check("trend current month total", t[-1]["total_amount"] == 3000.0, t[-1])

@case("compare values")
def _():
    _, r = ask("compare this month vs last month")
    check("compare this month", r.data["month2_total"] == 3000.0, r.data)
    check("compare readable", "/" not in r.response.split("is")[0], r.response)

@case("compare explicit years")
def _():
    p, r = ask(f"compare {MONTH_NAME} {NOW.year - 1} and {MONTH_NAME} {NOW.year}")
    f = p.filters or {}
    check("compare honors years", (f.get("year1"), f.get("year2")) == (NOW.year - 1, NOW.year), f)

@case("budget check over")
def _():
    _, r = ask("am i over budget")
    check("food over budget flagged", "Food" in r.response and "over" in r.response.lower(), r.response)

@case("highest expense date is expense_date")
def _():
    _, r = ask("biggest expense this month")
    check("date field", r.data["date"].startswith((this_month + timedelta(days=2)).strftime("%Y-%m-%d")), r.data)

@case("forecast numbers")
def _():
    _, r = ask("forecast my spending")
    check("forecast ok", r.execution_status == "success", r.response)

# ---------------------------------------------------------------- 2. empty user: every intent must degrade cleanly
for q, intent, _ in QUERIES:
    @case(f"empty user {q!r}")
    def _():
        _, r = ask(q, UB)
        check(f"empty no crash {q!r}", "error occurred" not in r.response, r.response)

# ---------------------------------------------------------------- 3. fuzz the parser/processor
random.seed(7)
WORDS = ["spend", "food", "budget", "trend", "compare", "may", "march", "2026", "$", "vs", "last", "this", "month",
         "i spent", "forecast", "category", "biggest", "0", "99", "13 months", "999 months", "december", "%", "'", ";--",
         "😀", "\x00", "  ", "\n", "café", "year", "over budget", "per month"]
fuzz_errors = []
for i in range(1500):
    q = " ".join(random.choice(WORDS) for _ in range(random.randint(1, 12)))
    if random.random() < 0.2:
        q = "".join(random.choice(string.printable) for _ in range(random.randint(1, 200)))
    try:
        _, r = ask(q, random.choice([UA, UB]))
        if "error occurred" in r.response:
            fuzz_errors.append((q, r.response))
    except Exception as e:
        fuzz_errors.append((q, f"{type(e).__name__}: {e}"))
check("fuzz 1500 queries", not fuzz_errors, f"{len(fuzz_errors)} errors, e.g. {fuzz_errors[:3]}")

@case("huge query")
def _():
    _, r = ask("how much did i spend " * 20000)
    check("huge query ok", "error occurred" not in r.response, r.response[:200])

# ---------------------------------------------------------------- 4. LLM layer (mocked client)
@case("llm context builds")
def _():
    s = SessionLocal()
    try:
        ctx_a = llm.build_financial_context(s, UA)
        ctx_b = llm.build_financial_context(s, UB)
    finally:
        s.close()
    check("ctx has food", "Food" in ctx_a, ctx_a[:300])
    check("ctx no other user", "7777" not in ctx_a and "99999" not in ctx_a, "leak")
    check("ctx empty user", "none" in ctx_b, ctx_b[:300])

@case("history conversion")
def _():
    m = llm._history_to_messages(["AI: hi", "User: q1", "AI: a1", "User: q2", "garbage", "User: q3"])
    check("history starts with user", m[0]["role"] == "user", m)
    check("history alternates", all(m[i]["role"] != m[i + 1]["role"] for i in range(len(m) - 1)), m)

class FakeResp:
    def __init__(self, text, stop="end_turn"):
        self.content = [mock.Mock(type="text", text=text)]
        self.stop_reason = stop
        self._request_id = "req_x"

@case("llm endpoint wiring")
def _():
    fake = mock.Mock()
    fake.messages.create.return_value = FakeResp("You spent $500 on food.")
    with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "x"}), mock.patch.object(llm, "_get_client", return_value=fake):
        r = client.post("/ai/query", json={"query": "food this month", "context": ["User: hi", "AI: hello"]}, headers=HA)
        check("llm reply used", r.status_code == 200 and r.json()["response"] == "You spent $500 on food.", r.text)
        kwargs = fake.messages.create.call_args.kwargs
        roles = [m["role"] for m in kwargs["messages"]]
        check("llm msgs alternate", all(roles[i] != roles[i + 1] for i in range(len(roles) - 1)), roles)
        check("llm last is user", roles[-1] == "user", roles)
        # create_expense must bypass LLM
        fake.messages.create.reset_mock()
        r = client.post("/ai/query", json={"query": "I spent $5 on coffee"}, headers=HA)
        check("create_expense bypasses llm", not fake.messages.create.called and r.json()["data"]["action"] == "create_expense", r.text)

@case("llm failure falls back")
def _():
    import anthropic, httpx
    fake = mock.Mock()
    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    for err in [anthropic.APIConnectionError(request=req),
                anthropic.APITimeoutError(request=req),
                anthropic.RateLimitError("rate", response=httpx.Response(429, request=req), body=None),
                anthropic.InternalServerError("boom", response=httpx.Response(500, request=req), body=None),
                ValueError("unexpected")]:
        fake.messages.create.side_effect = err
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "x"}), mock.patch.object(llm, "_get_client", return_value=fake):
            r = client.post("/ai/query", json={"query": "how much did I spend this month"}, headers=HA)
        check(f"fallback on {type(err).__name__}", r.status_code == 200 and "$3000.00" in r.json().get("response", ""), f"{r.status_code} {r.text[:200]}")
    fake.messages.create.side_effect = None
    fake.messages.create.return_value = FakeResp("", stop="refusal")
    with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "x"}), mock.patch.object(llm, "_get_client", return_value=fake):
        r = client.post("/ai/query", json={"query": "how much did I spend this month"}, headers=HA)
    check("fallback on refusal", "$3000.00" in r.json()["response"], r.text)

# ---------------------------------------------------------------- 5. API: auth & permissions
@case("auth required")
def _():
    for method, path, body in [("get", "/expenses", None), ("post", "/ai/query", {"query": "x"}), ("get", "/budgets", None),
                               ("get", "/categories", None),
                               ("get", "/budgets/status", None), ("get", "/expenses/trend", None), ("get", "/users/me", None),
                               ("put", f"/expenses/1", {"category_id": CATS["Food"], "amount": 1, "description": "x"}),
                               ("post", f"/users/{UA}/chat", {"user_id": UA, "sender": "User", "message": "x"}),
                               ("get", f"/users/{UA}/expenses/summary?month=1&year=2026", None),
                               ("put", f"/users/{UA}", {"name": "x", "email": "hijack@test.com", "password": PW}),
                               ("delete", f"/users/{UA}", None)]:
        r = getattr(client, method)(path, **({"json": body} if body else {}))
        check(f"401 {method.upper()} {path}", r.status_code == 401, f"{r.status_code} {r.text[:120]}")
    r = client.get("/expenses", headers={"Authorization": "Bearer garbage"})
    check("bad token 401", r.status_code == 401, r.status_code)

@case("cross-user access")
def _():
    a_exp = client.get("/expenses", headers=HA).json()[0]
    r = client.put(f"/expenses/{a_exp['expense_id']}", json={"category_id": CATS["Food"], "amount": 1, "description": "pwned"}, headers=HB)
    check("B cannot edit A's expense (looks missing)", r.status_code == 404 and r.json() == {"detail": "Expense not found"}, f"{r.status_code} {r.text[:120]}")
    r = client.delete(f"/expenses/{a_exp['expense_id']}", headers=HB)
    check("B cannot delete A's expense (looks missing)", r.status_code == 404 and r.json() == {"detail": "Expense not found"}, r.status_code)
    r = client.post(f"/users/{UA}/chat", json={"user_id": UA, "sender": "User", "message": "spoof"}, headers=HB)
    check("B cannot write A's chat", r.status_code == 403, f"{r.status_code}")
    r = client.get(f"/users/{UA}/chat", headers=HB)
    check("B cannot read A's chat", r.status_code == 403, r.status_code)
    r = client.get(f"/users/{UA}/expenses/summary?month={NOW.month}&year={NOW.year}", headers=HB)
    check("B cannot read A's summary", r.status_code == 403, f"{r.status_code}")
    r = client.put(f"/users/{UA}", json={"name": "x", "email": "a2@test.com", "password": PW}, headers=HB)
    check("B cannot edit A's account", r.status_code == 403, f"{r.status_code}")
    r = client.delete(f"/users/{UA}", headers=HB)
    check("B cannot delete A's account", r.status_code == 403, f"{r.status_code}")
    budgets = client.get("/budgets", headers=HA).json()
    r = client.delete(f"/budgets/{budgets[0]['budget_id']}", headers=HB)
    check("B cannot delete A's budget (looks missing)", r.status_code == 404 and r.json() == {"detail": "Budget not found"}, r.status_code)

# ---------------------------------------------------------------- 6. API: validation / bad input
@case("input validation")
def _():
    bad = [
        ("post", "/expenses", {"category_id": CATS["Food"], "amount": -50, "description": "neg"}, "negative amount"),
        ("post", "/expenses", {"category_id": CATS["Food"], "amount": 0, "description": "zero"}, "zero amount"),
        ("post", "/expenses", {"category_id": 999999, "amount": 5, "description": "x"}, "missing category"),
        ("post", "/expenses", {"category_id": CATS["Food"], "amount": 5, "description": "x", "created_at": "2026-13-45"}, "bad date"),
        ("post", "/expenses", {"category_id": CATS["Food"], "amount": "abc", "description": "x"}, "string amount"),
        ("post", "/budgets", {"amount": -1}, "negative budget"),
        ("post", "/budgets", {"amount": 10, "period": "hourly"}, "bad period"),
        ("post", "/budgets", {"amount": 10, "alert_threshold": 5}, "bad threshold"),
        ("post", "/ai/query", {"query": "   "}, "blank query"),
        ("post", "/categories", {"name": "  "}, "blank category"),
        ("get", "/expenses/summary?month=13&year=2026", None, "month 13"),
        ("get", "/expenses/trend?months=0", None, "trend 0"),
        ("get", "/expenses/trend?months=1000", None, "trend 1000"),
    ]
    for method, path, body, label in bad:
        r = getattr(client, method)(path, headers=HA, **({"json": body} if body is not None else {}))
        check(f"reject {label}", 400 <= r.status_code < 500, f"{r.status_code} {r.text[:150]}")
    for label, email, pw in [("weak pw", "w@test.com", "short"), ("bad email", "nope", PW), ("dup", "a@test.com", PW)]:
        r = client.post("/users", json={"name": "x", "email": email, "password": pw})
        check(f"signup reject {label}", 400 <= r.status_code < 500, r.status_code)
    r = client.post("/users/login", data={"username": "a@test.com", "password": "Wrong!Pass1"})
    check("bad login 401", r.status_code == 401, r.status_code)

@case("valid edge inputs")
def _():
    r = client.post("/expenses", json={"category_id": CATS["Food"], "amount": 0.01, "description": "penny", "created_at": "01/31/2026"}, headers=HA)
    check("penny expense", r.status_code == 200, r.text)
    eid = r.json()["expense_id"]
    r = client.put(f"/expenses/{eid}", json={"category_id": CATS["Food"], "amount": 0.02, "description": "penny2"}, headers=HA)
    check("owner can update", r.status_code == 200, r.text)
    r = client.delete(f"/expenses/{eid}", headers=HA)
    check("owner can delete", r.status_code == 200, r.text)
    r = client.delete(f"/expenses/{eid}", headers=HA)
    check("double delete 404", r.status_code == 404, f"{r.status_code}")
    r = client.put(f"/expenses/{eid}", json={"category_id": CATS["Food"], "amount": 5, "description": "zombie"}, headers=HA)
    check("update deleted 404", r.status_code == 404, f"{r.status_code}")
    r = client.post("/expenses", json={"category_id": CATS["Food"], "amount": 5, "description": "émoji 🍕 ' \"; DROP TABLE"}, headers=HA)
    check("unicode/sql description", r.status_code == 200 and "🍕" in r.json()["description"], r.text)
    client.delete(f"/expenses/{r.json()['expense_id']}", headers=HA)
    r = client.get(f"/expenses/summary?month={NOW.month}&year={NOW.year}", headers=HA)
    check("summary total", r.status_code == 200 and r.json()["total_expense"] == 3000.0, r.text)
    r = client.get("/expenses/trend?months=24", headers=HA)
    check("trend 24", r.status_code == 200 and len(r.json()["trend"]) == 24, r.status_code)
    r = client.get(f"/users/{UA}/chat", headers=HA)
    check("own chat", r.status_code == 200, r.status_code)
    r = client.post(f"/users/{UA}/chat", json={"user_id": UA, "sender": "User", "message": "hi"}, headers=HA)
    check("own chat write", r.status_code == 200, f"{r.status_code} {r.text[:120]}")
    r = client.get("/budgets/status", headers=HA)
    check("budget status", r.status_code == 200 and len(r.json()) == 2, r.text[:200])
    r = client.get("/budgets/999999", headers=HA)
    check("missing budget 404", r.status_code == 404, r.status_code)

@case("category in use")
def _():
    cid = client.post("/categories", json={"name": "TempCat"}, headers=HA).json()["category_id"]
    client.post("/expenses", json={"category_id": cid, "amount": 3, "description": "x"}, headers=HA)
    r = client.delete(f"/categories/{cid}", headers=HA)
    check("delete used category is 4xx not 500", r.status_code != 500, f"{r.status_code}")
    r = client.get("/expenses", headers=HA)
    check("expenses still listable", r.status_code == 200, f"{r.status_code} {r.text[:150]}")
    _, ai = ask("category breakdown")
    check("breakdown after cat delete", "error occurred" not in ai.response, ai.response)

# ---------------------------------------------------------------- 7. rate limiting
@case("rate limit")
def _():
    app.state.limiter.enabled = True
    try:
        codes = [client.post("/ai/query", json={"query": "this month"}, headers=HC).status_code for _ in range(25)]
        check("ai rate limited at 20/min", codes.count(429) == 5 and codes[:20].count(200) == 20, codes)
    finally:
        app.state.limiter.enabled = False
        app.state.limiter.reset()

# ---------------------------------------------------------------- 8. concurrency / load
@case("concurrent load")
def _():
    qs = [q for q, _, _ in QUERIES if not q.lower().startswith(("i spent", "i paid", "log"))]
    def hit(i):
        kind = i % 5
        if kind == 0:
            return client.post("/ai/query", json={"query": random.choice(qs)}, headers=HA).status_code
        if kind == 1:
            r = client.post("/expenses", json={"category_id": CATS_B["Health"], "amount": 1, "description": f"load {i}"}, headers=HB)
            return r.status_code
        if kind == 2:
            return client.get("/expenses", headers=HA).status_code
        if kind == 3:
            return client.get("/budgets/status", headers=HA).status_code
        return client.get("/expenses/trend?months=12", headers=HB).status_code
    t = time.time()
    with ThreadPoolExecutor(max_workers=16) as ex:
        codes = list(ex.map(hit, range(800)))
    elapsed = time.time() - t
    bad = [c for c in codes if c != 200]
    check("800 concurrent requests all 200", not bad, f"{len(bad)} failures: {sorted(set(bad))}")
    n = len(client.get("/expenses", headers=HB).json())
    check("no lost writes", n == 160, f"B has {n} expenses, expected 160")
    print(f"  load: 800 requests in {elapsed:.1f}s ({800 / elapsed:.0f} req/s)")

@case("account deletion")
def _():
    e = "del@test.com"
    uid = signup(e)
    h = login(e)
    check("anon category write 401", client.post("/categories", json={"name": "Anon"}).status_code == 401, "")
    r = client.delete(f"/users/{uid}", headers=h)
    check("self delete", r.status_code == 200, r.status_code)
    check("deleted token rejected", client.get("/users/me", headers=h).status_code == 401, "")
    r = client.post("/users", json={"name": "x", "email": e, "password": PW})
    check("re-signup deleted email not 500", r.status_code != 500, f"{r.status_code} {r.text[:100]}")
    r = client.put(f"/users/{UA}", json={"name": "A", "email": "b@test.com", "password": PW}, headers=HA)
    check("email collision on update is 400", r.status_code == 400, f"{r.status_code} {r.text[:100]}")

# ---------------------------------------------------------------- 9. budgets, edge dates, misc endpoints
@case("budget lifecycle")
def _():
    for period in ["daily", "weekly", "monthly", "yearly"]:
        r = client.post("/budgets", json={"category_id": CATS_C["Health"], "amount": 50, "period": period}, headers=HC)
        check(f"budget {period}", r.status_code == 200, r.text[:150])
    st = client.get("/budgets/status", headers=HC)
    check("status 4 periods", st.status_code == 200 and len(st.json()) == 4, st.text[:200])
    bid = client.get("/budgets", headers=HC).json()[0]["budget_id"]
    for body, label in [({"period": "hourly"}, "bad period"), ({"alert_threshold": 5}, "bad threshold"),
                        ({"amount": -3}, "negative amount")]:
        r = client.put(f"/budgets/{bid}", json=body, headers=HC)
        check(f"budget update rejects {label}", 400 <= r.status_code < 500, f"{r.status_code} {r.text[:120]}")
    r = client.put(f"/budgets/{bid}", json={"amount": 75, "is_active": False}, headers=HC)
    check("budget update ok", r.status_code == 200 and r.json()["amount"] == 75 and r.json()["is_active"] is False, r.text[:200])
    r = client.put(f"/budgets/{bid}", json={"amount": 1}, headers=HB)
    check("B cannot update C's budget (looks missing)", r.status_code == 404 and r.json() == {"detail": "Budget not found"}, r.status_code)
    r = client.get(f"/budgets/{bid}", headers=HB)
    check("B cannot read C's budget (looks missing)", r.status_code == 404 and r.json() == {"detail": "Budget not found"}, r.status_code)
    r = client.post("/budgets", json={"category_id": 999999, "amount": 5}, headers=HC)
    check("budget missing category 404", r.status_code == 404, r.status_code)
    r = client.post("/budgets", json={"category_id": 0, "amount": 5}, headers=HC)
    check("budget category 0 rejected", r.status_code in (400, 404, 422), f"{r.status_code} {r.text[:120]}")
    r = client.delete(f"/budgets/{bid}", headers=HC)
    check("budget delete", r.status_code == 200, r.status_code)
    check("deleted budget 404", client.get(f"/budgets/{bid}", headers=HC).status_code == 404, "")

@case("modal 'may' is not the month")
def _():
    for q in ["how much may I spend on food this month", "where may i cut back"]:
        p, _ = ask(q)
        check(f"may modal {q!r}", not (p.time and p.time.month == 5), p.time)
    p, _ = ask("how much did i spend in may")
    check("may as month", p.time and p.time.month == 5, p.time)
    p, _ = ask("compare may and june")
    check("compare may/june", (p.filters or {}).get("month1") == 5, p.filters)

@case("future-dated expense this month")
def _():
    if NOW.day >= 27:
        return
    s = SessionLocal()
    crud.create_expense(s, UC, CATS_C["Utilities"], 120, "rent due", expense_date=NOW.replace(day=28, hour=0))
    s.close()
    _, total = ask("how much did i spend this month", UC)
    _, trend = ask("spending trend over 3 months", UC)
    check("trend matches monthly total", f"${trend.data['trend'][-1]['total_amount']:.2f}" in total.response,
          f"{total.response} vs {trend.data['trend'][-1]}")

@case("forecast thin history")
def _():
    _, r = ask("forecast my spending", UC)
    check("forecast thin ok", "error occurred" not in r.response, r.response)

@case("misc endpoints")
def _():
    r = client.post("/categories", json={"name": "Dupe1"}, headers=HA)
    r2 = client.post("/categories", json={"name": "Dupe2"}, headers=HA)
    r = client.put(f"/categories/{r2.json()['category_id']}", json={"name": "Dupe1"}, headers=HA)
    check("rename to existing category 400", r.status_code == 400, f"{r.status_code}")
    r = client.post("/categories", json={"name": "food"}, headers=HA)
    check("case-dup category rejected", r.status_code == 400, f"{r.status_code} {r.text[:100]}")
    r = client.post(f"/users/{UA}/chat", json={"user_id": UA, "sender": "User", "message": ""}, headers=HA)
    check("empty chat message rejected", 400 <= r.status_code < 500, f"{r.status_code}")
    r = client.post(f"/users/{UA}/chat", json={"user_id": UA, "sender": "Hacker", "message": "x"}, headers=HA)
    check("bad chat sender rejected", 400 <= r.status_code < 500, f"{r.status_code}")
    r = client.get("/expenses/summary?month=12&year=2025", headers=HA)
    check("december summary", r.status_code == 200 and r.json()["total_days"] == 31, r.text[:120])
    r = client.get("/expenses/summary?month=2&year=2028", headers=HA)
    check("leap feb", r.status_code == 200 and r.json()["total_days"] == 29, r.text[:120])
    r = client.post("/users/login", data={"username": "del@test.com", "password": PW})
    check("deleted user cannot log in", r.status_code == 401, r.status_code)

# ---------------------------------------------------------------- 10. time travel: January and December
class _FrozenDT(datetime):
    FROZEN = None
    @classmethod
    def now(cls, tz=None):
        return cls.FROZEN
    @classmethod
    def utcnow(cls):
        return cls.FROZEN
import ai.parser as _parser, ai.processor as _proc

def frozen(when):
    """Pretend it's `when` inside the app (parser, processor, LLM snapshot, endpoints)."""
    _FrozenDT.FROZEN = when
    from contextlib import ExitStack
    st = ExitStack()
    for m in (_parser, _proc, llm, mainmenu, crud):
        st.enter_context(mock.patch.object(m, "datetime", _FrozenDT))
    return st

TT = signup("tt@test.com"); HT = login("tt@test.com"); CATS_TT = cats_for(HT)
s = SessionLocal()
for y, m, amt in [(2026, 11, 100), (2026, 12, 200), (2027, 1, 300)]:
    crud.create_expense(s, TT, CATS_TT["Food"], amt, f"{y}-{m}", expense_date=datetime(y, m, 5, 12))
s.close()

@case("time travel january")
def _():
    with frozen(datetime(2027, 1, 15, 12)):
        _, r = ask("how much did i spend last month", TT)
        check("jan: last month = dec 2026", "$200.00" in r.response and "December 2026" in r.response, r.response)
        p, r = ask("compare this month vs last month", TT)
        check("jan: compare", r.data and r.data["month1_total"] == 200 and r.data["month2_total"] == 300, r.response)
        p, r = ask("how much did i spend in december", TT)
        check("jan: 'december' = dec 2026", "$200.00" in r.response, r.response)
        _, r = ask("spending trend over 3 months", TT)
        labels = [t["label"] for t in r.data["trend"]] if r.data else []
        check("jan: trend crosses year", labels == ["Nov 2026", "Dec 2026", "Jan 2027"], labels)
        r = client.get("/expenses/trend?months=3", headers=HT)
        check("jan: api trend", [t["total"] for t in r.json()["trend"]] == [100, 200, 300], r.text[:200])
        _, r = ask("compare december and january", TT)
        check("jan: compare dec/jan", r.data and r.data["month1_total"] == 200 and r.data["month2_total"] == 300, r.response)

@case("time travel december 31")
def _():
    with frozen(datetime(2026, 12, 31, 23, 30)):
        _, r = ask("how much did i spend this month", TT)
        check("dec31: this month", "$200.00" in r.response, r.response)
        _, r = ask("spending trend over 2 months", TT)
        check("dec31: trend", r.data and [t["total_amount"] for t in r.data["trend"]] == [100, 200], r.data)
        s2 = SessionLocal()
        try:
            ctx = llm.build_financial_context(s2, TT)
        finally:
            s2.close()
        check("dec31: llm ctx", "Dec 2026: $200.00" in ctx, ctx[:400])

# ---------------------------------------------------------------- 11. date range boundaries
BD = signup("bd@test.com"); HBD = login("bd@test.com"); CATS_BD = cats_for(HBD)
s = SessionLocal()
for when, amt in [(datetime(2026, 10, 31, 23, 59, 59), 1), (datetime(2026, 11, 1, 0, 0, 0), 10),
                  (datetime(2026, 11, 30, 23, 59, 59), 100), (datetime(2026, 12, 1, 0, 0, 0), 1000),
                  (datetime(2026, 12, 31, 23, 59, 59), 10000), (datetime(2027, 1, 1, 0, 0, 0), 100000),
                  (datetime(2025, 11, 15, 12), 1000000)]:
    crud.create_expense(s, BD, CATS_BD["Food"], amt, f"edge {amt}", expense_date=when)
s.close()

@case("month boundaries")
def _():
    with frozen(datetime(2027, 1, 15, 12)):
        for q, want in [("how much did i spend in november 2026", "$110.00"), ("how much did i spend in december 2026", "$11000.00"),
                        ("how much did i spend in 2026", "$11111.00"), ("how much did i spend in january 2027", "$100000.00")]:
            _, r = ask(q, BD)
            check(f"boundary {q}", want in r.response, r.response)
        _, r = ask("compare november 2026 and december 2026", BD)
        check("boundary compare", r.data["month1_total"] == 110 and r.data["month2_total"] == 11000, r.data)
        _, r = ask("category breakdown for november 2026", BD)
        check("boundary breakdown", r.data["by_category"].get("Food") == 110, r.data)
        _, r = ask("biggest expense in november 2026", BD)
        check("boundary highest", r.data["amount"] == 100, r.data)
        _, r = ask("spending trend over 3 months", BD)
        check("trend keeps start of first month", [t["total_amount"] for t in r.data["trend"]] == [110, 11000, 100000], r.data)
        r = client.get("/expenses/trend?months=3", headers=HBD)
        check("api trend boundaries", [t["total"] for t in r.json()["trend"]] == [110, 11000, 100000], r.text[:200])

@case("forecast window starts at midnight")
def _():
    with frozen(datetime(2027, 1, 15, 12)):
        _, r = ask("forecast over 2 months", BD)
        check("forecast keeps start of first month", r.data and r.data["historical_spending"] == [110, 11000, 100000], r.response)

# ---------------------------------------------------------------- 12. misspelled, run-together and off-topic questions
_M = NOW.month
_LM = months_ago(1).month
UNK = IntentType.unknown
MESSY = [  # (query, intent, category, month or None)
    ("how much did i spend on fod this month", IntentType.monthly_total, "food", _M),
    ("how much did i spend on foood this month", IntentType.monthly_total, "food", _M),
    ("how much on shoping this month", IntentType.monthly_total, "shopping", _M),
    ("entertainmnt spending this month", IntentType.monthly_total, "entertainment", _M),
    ("how much on utilites this month", IntentType.monthly_total, "utilities", _M),
    ("transportaion costs this month", IntentType.monthly_total, "transportation", _M),
    ("how much did i spend in octobr", IntentType.monthly_total, None, 10),
    ("how much did i spend in febuary", IntentType.monthly_total, None, 2),
    ("show my spending trnd", IntentType.spending_trend, None, None),
    ("categroy breakdown", IntentType.category_breakdown, None, None),
    ("compair this month and last month", IntentType.compare_months, None, None),
    ("forcast my spending", IntentType.forecast, None, None),
    ("am i over budjet", IntentType.budget_check, None, None),
    ("any unusal transactions", IntentType.detect_anomalies, None, None),
    ("whats my bigest expense", IntentType.highest_expense, None, None),
    ("give me some advise", IntentType.advice, None, None),
    ("i spnt $20 on lunch", IntentType.create_expense, None, None),
    ("howmuch did i spend on food this month", IntentType.monthly_total, "food", _M),
    ("how much did i spend on food thismonth", IntentType.monthly_total, "food", _M),
    ("how much did i spend lastmonth", IntentType.monthly_total, None, _LM),
    ("spendingtrend", IntentType.spending_trend, None, None),
    ("categorybreakdown", IntentType.category_breakdown, None, None),
    ("am i overbudget", IntentType.budget_check, None, None),
    ("whatsmybiggestexpense", IntentType.highest_expense, None, None),
    ("compare thismonth vs lastmonth", IntentType.compare_months, None, None),
    ("ispent $20 on lunch", IntentType.create_expense, None, None),
    ("foodspending this month", IntentType.monthly_total, "food", _M),
    ("howmuchdidispendonfood", IntentType.monthly_total, "food", None),
    ("how much in october2026", IntentType.monthly_total, None, 10),
    ("how much did i spend on seafood this month", IntentType.monthly_total, None, _M),
    ("how much on healthy snacks this month", IntentType.monthly_total, None, _M),
    ("how mutch did i spend on fodd", IntentType.monthly_total, "food", None),
    ("shoppping this month", IntentType.monthly_total, "shopping", _M),
    ("entertianment costs last month", IntentType.monthly_total, "entertainment", _LM),
    ("how much did i spend in novembr", IntentType.monthly_total, None, 11),
    ("how much did i spend in septmber", IntentType.monthly_total, None, 9),
    ("spending trned over 6 months", IntentType.spending_trend, None, None),
    ("compar september and october", IntentType.compare_months, None, None),
    ("predcit my spending", IntentType.forecast, None, None),
    ("chek my budget", IntentType.budget_check, None, None),
    ("anomolies in my spending", IntentType.detect_anomalies, None, None),
    ("largst expense this month", IntentType.highest_expense, None, None),
    ("healthspending last month", IntentType.monthly_total, "health", _LM),
    ("utilitiesthis month", IntentType.monthly_total, "utilities", _M),
    ("lastmonth food", IntentType.monthly_total, "food", _LM),
    ("biggestexpense", IntentType.highest_expense, None, None),
    ("budgetcheck", IntentType.budget_check, None, None),
    ("tipsto save money", IntentType.budget_suggestions, None, None),
    ("how much did i spend in decmeber 2025", IntentType.monthly_total, None, 12),
    ("catagory breakdwon", IntentType.category_breakdown, None, None),
    # ordinary words that must not be "corrected" into keywords
    ("how much did i spend on doctor visits", IntentType.monthly_total, None, None),
    ("how much did i spend at target", IntentType.monthly_total, None, None),
    # off-topic: admit it instead of answering with a total
    ("asdfghjkl", UNK, None, None),
    ("whats the weather like", UNK, None, None),
    ("hello", UNK, None, None),
    ("tell me a joke", UNK, None, None),
    ("qwerty uiop", UNK, None, None),
    ("who won the game last night", UNK, None, None),
]

MESSY += [  # second round: unseen typos, everyday-word typos and budget wording
    ("how much did i spned on food", IntentType.monthly_total, "food", None),
    ("hwo much on entertainment this month", IntentType.monthly_total, "entertainment", _M),
    ("utiliteis last month", IntentType.monthly_total, "utilities", _LM),
    ("transporation spending in june", IntentType.monthly_total, "transportation", 6),
    ("how much did i spend in agust", IntentType.monthly_total, None, 8),
    ("how much did i spend in januray", IntentType.monthly_total, None, 1),
    ("show me my spendng trend", IntentType.spending_trend, None, None),
    ("comapre this month and last month", IntentType.compare_months, None, None),
    ("forecst next month", IntentType.forecast, None, None),
    ("am i ovr budget", IntentType.budget_check, None, None),
    ("any suspicous charges", IntentType.detect_anomalies, None, None),
    ("whats my higest expense", IntentType.highest_expense, None, None),
    ("i spent $12 on cofee", IntentType.create_expense, None, None),
    ("howmuch on shopping lastmonth", IntentType.monthly_total, "shopping", _LM),
    ("foodthis month", IntentType.monthly_total, "food", _M),
    ("spendingtrendover6months", IntentType.spending_trend, None, None),
    ("checkmybudget", IntentType.budget_check, None, None),
    ("compareseptemberandoctober", IntentType.compare_months, None, None),
    ("biggestexpensethismonth", IntentType.highest_expense, None, None),
    ("howmuchdidispendinnovember", IntentType.monthly_total, None, 11),
    ("how much on pharmacy this month", IntentType.monthly_total, None, _M),
    ("spent at walmart this month", IntentType.monthly_total, None, _M),
    ("whats up", UNK, None, None),
    ("good morning", UNK, None, None),
    ("am i ovr my budget", IntentType.budget_check, None, None),
    ("did i go ovr budget this month", IntentType.budget_check, None, None),
    ("how much did i spend lst month", IntentType.monthly_total, None, _LM),
    ("how much on food thsi month", IntentType.monthly_total, "food", _M),
    ("how much did i spend ths month", IntentType.monthly_total, None, _M),
    ("i payed $30 for gas", IntentType.create_expense, None, None),
    ("i spnet $8 on lunch", IntentType.create_expense, None, None),
    ("how much did i spend on helth", IntentType.monthly_total, "health", None),
    ("shoping last month", IntentType.monthly_total, "shopping", _LM),
    ("compare octobr and novembr", IntentType.compare_months, None, None),
    ("whats my bigggest expense", IntentType.highest_expense, None, None),
    ("categroy breakdwon this month", IntentType.category_breakdown, None, _M),
    ("spending trend ovr 3 months", IntentType.spending_trend, None, None),
    ("am i on trak with my budget", IntentType.budget_check, None, None),
    ("how much monney did i spend", IntentType.monthly_total, None, None),
    ("budgetstatus", IntentType.budget_check, None, None),
    ("ovrbudget", IntentType.budget_check, None, None),
    ("how mch did i spend this month", IntentType.monthly_total, None, _M),
    ("what did i spend on entertanment last mnth", IntentType.monthly_total, "entertainment", _LM),
    ("nxt month forecast", IntentType.forecast, None, None),
    ("am i over my budget", IntentType.budget_check, None, None),
    ("what should my budget be", IntentType.suggest_budget, None, None),
    ("how can i stay under budget", IntentType.budget_suggestions, None, None),
]

@case("messy questions")
def _():
    for q, intent, cat, month in MESSY:
        p = parse_intent(q)
        got_m = p.time.month if p.time else None
        check(f"messy {q!r}", p.intent == intent and p.category == cat and (month is None or got_m == month),
              f"got intent={p.intent.value} category={p.category} month={got_m}")
    p = parse_intent("how much did i spend on doctor visits")
    check("doctor isn't october", p.time is None, p.time)
    _, r = ask("tell me a joke")
    check("unknown reply", "didn't catch that" in r.response and r.execution_status == "failed", r.response)
    _, r = ask("i spnt $20 on lunch")
    check("typo expense amount", r.data and r.data.get("amount") == 20.0, r.response)
    p = parse_intent("how mch did i spend this month")
    check("mch isn't march", p.time and p.time.month == NOW.month, p.time)
    _, r = ask("i payed $30 for gas")
    check("payed expense amount", r.data and r.data.get("amount") == 30.0, r.response)

# ---------------------------------------------------------------- 13. categories are per user
@case("per-user categories")
def _():
    ea, eb = "cat-a@test.com", "cat-b@test.com"
    signup(ea); signup(eb)
    ha, hb = login(ea), login(eb)

    # every new user gets their own defaults; two users can each have "Food"
    ca, cb = cats_for(ha), cats_for(hb)
    check("defaults for new users", set(ca) == set(crud.DEFAULT_CATEGORIES) == set(cb), (ca, cb))
    check("same name, different categories", ca["Food"] != cb["Food"], (ca["Food"], cb["Food"]))
    r = client.post("/categories", json={"name": "Coffee"}, headers=ha)
    r2 = client.post("/categories", json={"name": "Coffee"}, headers=hb)
    check("both users can create Coffee", r.status_code == 200 and r2.status_code == 200, f"{r.status_code} {r2.status_code}")
    a_coffee = r.json()["category_id"]
    r = client.post("/categories", json={"name": "coffee"}, headers=ha)
    check("duplicate within one user still 400", r.status_code == 400, r.status_code)

    # B can't see A's categories
    b_ids = set(cats_for(hb).values())
    check("B's list excludes A's categories", a_coffee not in b_ids and ca["Food"] not in b_ids, b_ids)

    # B can't rename or delete A's categories
    r = client.put(f"/categories/{ca['Food']}", json={"name": "Bob was here"}, headers=hb)
    check("B rename A's category 404", r.status_code == 404 and r.json() == {"detail": "Category not found"}, f"{r.status_code} {r.text[:100]}")
    r = client.delete(f"/categories/{a_coffee}", headers=hb)
    check("B delete A's category 404", r.status_code == 404 and r.json() == {"detail": "Category not found"}, f"{r.status_code} {r.text[:100]}")
    check("A's Food unchanged", cats_for(ha).get("Food") == ca["Food"], cats_for(ha))
    check("A's Coffee still there", cats_for(ha).get("Coffee") == a_coffee, cats_for(ha))

    # B can't put expenses or budgets in A's categories
    r = client.post("/expenses", json={"category_id": ca["Food"], "amount": 5, "description": "x"}, headers=hb)
    check("B expense in A's category 404", r.status_code == 404, r.status_code)
    own = client.post("/expenses", json={"category_id": cb["Food"], "amount": 5, "description": "own"}, headers=hb)
    check("B expense in own category", own.status_code == 200, own.text[:100])
    r = client.put(f"/expenses/{own.json()['expense_id']}", json={"category_id": ca["Food"], "amount": 5, "description": "x"}, headers=hb)
    check("B move expense into A's category 404", r.status_code == 404, r.status_code)
    r = client.post("/budgets", json={"category_id": ca["Food"], "amount": 50}, headers=hb)
    check("B budget on A's category 404", r.status_code == 404, r.status_code)

    # the owner can still rename and delete
    r = client.put(f"/categories/{a_coffee}", json={"name": "Cafe"}, headers=ha)
    check("A renames own category", r.status_code == 200 and r.json()["name"] == "Cafe", r.text[:100])
    check("B's Coffee unaffected", "Coffee" in cats_for(hb), cats_for(hb))
    r = client.delete(f"/categories/{a_coffee}", headers=ha)
    check("A deletes own category", r.status_code == 200, r.status_code)

@case("legacy global categories migrate to owners")
def _():
    import sqlite3, tempfile as _tf
    from sqlalchemy import create_engine
    from database.migrations import run_migrations
    path = os.path.join(_tf.mkdtemp(), "legacy.db")
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE users (user_id INTEGER PRIMARY KEY, name VARCHAR NOT NULL, email VARCHAR NOT NULL,
                            password VARCHAR NOT NULL, deleted_at DATETIME);
        CREATE TABLE categories (category_id INTEGER NOT NULL PRIMARY KEY, name VARCHAR NOT NULL);
        CREATE UNIQUE INDEX ix_categories_name ON categories (name);
        CREATE TABLE expenses (expense_id INTEGER PRIMARY KEY, user_id INTEGER, category_id INTEGER, amount FLOAT,
                               description VARCHAR, expense_date DATETIME, created_at DATETIME, updated_at DATETIME,
                               deleted_at DATETIME);
        CREATE TABLE budgets (budget_id INTEGER PRIMARY KEY, user_id INTEGER, category_id INTEGER, amount FLOAT,
                              period VARCHAR, start_date DATETIME, end_date DATETIME, is_active INTEGER,
                              alert_threshold FLOAT, created_at DATETIME, updated_at DATETIME, deleted_at DATETIME);
        INSERT INTO users VALUES (1,'a','a@x','p',NULL), (2,'b','b@x','p',NULL), (3,'c','c@x','p',NULL);
        INSERT INTO categories VALUES (10,'Food'), (11,'Gym'), (12,'Unused');
        INSERT INTO expenses (expense_id,user_id,category_id,amount) VALUES (1,1,10,5), (2,2,10,7), (3,1,11,900);
        INSERT INTO budgets (budget_id,user_id,category_id,amount) VALUES (1,3,10,100);
    """)
    con.commit(); con.close()
    eng = create_engine(f"sqlite:///{path}")
    run_migrations(eng)
    run_migrations(eng)  # second run must be a no-op
    con = sqlite3.connect(path)
    q = lambda sql: con.execute(sql).fetchall()
    food_owners = sorted(u for (u,) in q("SELECT user_id FROM categories WHERE name='Food'"))
    check("shared Food split per user", food_owners == [1, 2, 3], food_owners)
    check("expenses repointed to own Food", q("""SELECT e.user_id = c.user_id FROM expenses e
        JOIN categories c ON c.category_id = e.category_id""") == [(1,), (1,), (1,)], q("SELECT * FROM expenses"))
    check("budget repointed to own Food", q("""SELECT c.user_id FROM budgets b
        JOIN categories c ON c.category_id = b.category_id""") == [(3,)], q("SELECT * FROM budgets"))
    check("Gym goes to its only user", q("SELECT user_id FROM categories WHERE name='Gym'") == [(1,)], "")
    check("unused category hidden, not deleted", q("SELECT user_id FROM categories WHERE name='Unused'") == [(None,)], "")
    check("defaults added once per user", q("""SELECT COUNT(*) FROM categories WHERE name='Shopping'""") == [(3,)], "")
    check("old unique index dropped", not q("SELECT 1 FROM sqlite_master WHERE name='ix_categories_name'"), "")
    con.close()

# ---------------------------------------------------------------- 14. budgets cover their whole current period
@case("budget created mid-period counts earlier spending")
def _():
    e = "budget-period@test.com"
    signup(e); h = login(e); c = cats_for(h)
    def spent(budget_id):
        st = {b["budget_id"]: b for b in client.get("/budgets/status", headers=h).json()}
        return st[budget_id]["spent_amount"]
    def expense(cat, amount, date):
        r = client.post("/expenses", json={"category_id": c[cat], "amount": amount, "description": "x", "created_at": date}, headers=h)
        assert r.status_code == 200, r.text
    def budget(**body):
        r = client.post("/budgets", json={"amount": 1000, **body}, headers=h)
        assert r.status_code == 200, r.text
        return r.json()

    with frozen(datetime(2026, 12, 2, 10, 0)):   # a Wednesday
        expense("Food", 40, "12/01/2026")            # the 1st
        expense("Shopping", 25, "11/30/2026")        # Monday of this week, but last month
        expense("Health", 7, "11/29/2026")           # Sunday: last week
        expense("Health", 3, "01/05/2026")           # earlier this year

        food = budget(category_id=c["Food"], period="monthly")
        check("monthly budget starts on the 1st", food["start_date"].startswith("2026-12-01T00:00"), food["start_date"])
        check("expense on the 1st counts for budget made on the 2nd", spent(food["budget_id"]) == 40, spent(food["budget_id"]))

        overall = budget(period="monthly")
        check("overall monthly = this month's total", spent(overall["budget_id"]) == 40, spent(overall["budget_id"]))

        week = budget(period="weekly")
        check("weekly budget starts Monday", week["start_date"].startswith("2026-11-30T00:00"), week["start_date"])
        check("weekly counts Monday, not Sunday before", spent(week["budget_id"]) == 65, spent(week["budget_id"]))

        year = budget(period="yearly")
        check("yearly budget starts Jan 1", year["start_date"].startswith("2026-01-01T00:00"), year["start_date"])
        check("yearly counts the whole year", spent(year["budget_id"]) == 75, spent(year["budget_id"]))

        day = budget(period="daily")
        check("daily budget starts at midnight", day["start_date"].startswith("2026-12-02T00:00"), day["start_date"])

        # explicit start date: unchanged behavior, earlier spending is excluded
        explicit = budget(category_id=c["Food"], period="monthly", start_date="12/02/2026")
        check("explicit start_date kept", explicit["start_date"].startswith("2026-12-02T00:00"), explicit["start_date"])
        check("explicit start_date excludes the 1st", spent(explicit["budget_id"]) == 0, spent(explicit["budget_id"]))

@case("budget spent matches this month's spending")
def _():
    now = datetime.utcnow()
    summary = client.get(f"/expenses/summary?month={now.month}&year={now.year}", headers=HA).json()
    statuses = client.get("/budgets/status", headers=HA).json()
    food = next(b for b in statuses if b["category_id"] == CATS["Food"])
    overall = next(b for b in statuses if b["category_id"] is None)
    check("Food budget = this month's Food spending", food["spent_amount"] == summary["by_category"].get("Food", 0),
          f"budget {food['spent_amount']} vs summary {summary['by_category'].get('Food')}")
    check("overall budget = this month's total", overall["spent_amount"] == summary["total_expense"],
          f"budget {overall['spent_amount']} vs summary {summary['total_expense']}")

@case("existing budgets move back to their period start")
def _():
    import tempfile as _tf
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from database.migrations import migrate_budget_start_dates
    eng = create_engine(f"sqlite:///{os.path.join(_tf.mkdtemp(), 'budgets.db')}")
    models.Base.metadata.create_all(eng)
    s = sessionmaker(bind=eng)()
    s.add(models.User(user_id=1, name="x", email="x@x", password="p"))
    rows = [  # (period, stored start_date, expected after migration)
        ("monthly", datetime(2026, 12, 2, 15, 37, 12), datetime(2026, 12, 1)),     # old default: creation time
        ("weekly",  datetime(2026, 12, 2, 9, 0, 1),    datetime(2026, 11, 30)),
        ("yearly",  datetime(2026, 6, 15, 8, 0),       datetime(2026, 1, 1)),
        ("monthly", datetime(2026, 12, 15),            datetime(2026, 12, 15)),    # explicit MM/DD/YYYY: untouched
    ]
    for i, (period, start, _) in enumerate(rows, 1):
        s.add(models.Budget(budget_id=i, user_id=1, amount=10, period=period, start_date=start))
    s.commit(); s.close()
    migrate_budget_start_dates(eng)
    migrate_budget_start_dates(eng)  # second run is a no-op
    s = sessionmaker(bind=eng)()
    got = {b.budget_id: b.start_date for b in s.query(models.Budget).all()}
    for i, (period, start, want) in enumerate(rows, 1):
        check(f"migrated {period} {start}", got[i] == want, got[i])
    s.close()

# ---------------------------------------------------------------- 15. money is exact
@case("0.10 + 0.20 is exactly 0.30")
def _():
    from decimal import Decimal
    from sqlalchemy import func
    e = "money@test.com"
    uid = signup(e); h = login(e); c = cats_for(h)
    for amt in (0.10, 0.20):
        r = client.post("/expenses", json={"category_id": c["Food"], "amount": amt, "description": "cents"}, headers=h)
        check(f"add {amt}", r.status_code == 200, r.text[:120])

    s = SessionLocal()
    try:
        total = s.query(func.sum(models.Expense.amount)).filter(models.Expense.user_id == uid).scalar()
    finally:
        s.close()
    check("database sum is exactly Decimal 0.30", isinstance(total, Decimal) and total == Decimal("0.30"), repr(total))

    now = datetime.utcnow()
    r = client.get(f"/expenses/summary?month={now.month}&year={now.year}", headers=h)
    check("summary total is the number 0.3", r.json()["total_expense"] == 0.3 and '"total_expense":0.3,' in r.text, r.text[:200])
    check("summary by category is 0.3", r.json()["by_category"].get("Food") == 0.3, r.json()["by_category"])

    amounts = [x["amount"] for x in client.get("/expenses", headers=h).json()]
    check("expense amounts are JSON numbers", sorted(amounts) == [0.1, 0.2] and all(isinstance(a, float) for a in amounts), amounts)

    b = client.post("/budgets", json={"category_id": c["Food"], "amount": 10.50}, headers=h)
    check("budget amount is a JSON number", b.status_code == 200 and b.json()["amount"] == 10.5, b.text[:150])
    st = next(x for x in client.get("/budgets/status", headers=h).json() if x["budget_id"] == b.json()["budget_id"])
    check("budget spent is exactly 0.3", st["spent_amount"] == 0.3 and st["remaining_amount"] == 10.2, st)

    r = client.post("/ai/query", json={"query": "how much did i spend on food this month"}, headers=h)
    check("AI total says $0.30", "$0.30" in r.json()["response"], r.json()["response"])
    check("AI data is a JSON number", r.json()["data"]["total_spending"] == 0.3, r.json()["data"])

    # ten dimes in all (0.10 + 0.20 above is three): float addition gives 0.9999999999999999
    for _ in range(7):
        client.post("/expenses", json={"category_id": c["Shopping"], "amount": 0.1, "description": "dime"}, headers=h)
    r = client.get(f"/expenses/summary?month={now.month}&year={now.year}", headers=h)
    check("10 x 0.10 sums to exactly 1.00", r.json()["total_expense"] == 1.0 and '"total_expense":1.0,' in r.text, r.text[:200])

@case("more than 2 decimal places is rejected")
def _():
    h = login("money@test.com"); c = cats_for(h)
    bad = [
        ("post", "/expenses", {"category_id": c["Food"], "amount": 12.345, "description": "x"}, "expense 12.345"),
        ("post", "/expenses", {"category_id": c["Food"], "amount": "0.001", "description": "x"}, "expense 0.001 as text"),
        ("post", "/expenses", {"category_id": c["Food"], "amount": 1e11, "description": "x"}, "expense too large"),
        ("post", "/budgets", {"amount": 10.005}, "budget 10.005"),
    ]
    for method, path, body, label in bad:
        r = getattr(client, method)(path, json=body, headers=h)
        msgs = " ".join(d.get("msg", "") for d in r.json().get("detail", [])) if r.status_code == 422 else ""
        check(f"reject {label}", r.status_code == 422, f"{r.status_code} {r.text[:150]}")
        if "too large" not in label:
            check(f"reject {label} explains why", "at most 2 decimal places" in msgs, msgs)
    eid = client.get("/expenses", headers=h).json()[0]["expense_id"]
    r = client.put(f"/expenses/{eid}", json={"category_id": c["Food"], "amount": 1.999, "description": "x"}, headers=h)
    check("reject update to 1.999", r.status_code == 422, r.status_code)
    bid = client.get("/budgets", headers=h).json()[0]["budget_id"]
    r = client.put(f"/budgets/{bid}", json={"amount": 5.555}, headers=h)
    check("reject budget update to 5.555", r.status_code == 422, r.status_code)
    for ok in (12.3, "12.30", 7, 0.01):
        r = client.post("/expenses", json={"category_id": c["Food"], "amount": ok, "description": "ok"}, headers=h)
        check(f"accept {ok!r}", r.status_code == 200 and r.json()["amount"] == float(ok), r.text[:120])

@case("float amounts migrate to whole cents")
def _():
    import sqlite3, tempfile as _tf
    from sqlalchemy import create_engine
    from database.migrations import migrate_amounts_to_numeric
    path = os.path.join(_tf.mkdtemp(), "floats.db")
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE expenses (expense_id INTEGER PRIMARY KEY, amount FLOAT NOT NULL);
        CREATE TABLE budgets (budget_id INTEGER PRIMARY KEY, amount FLOAT NOT NULL);
        INSERT INTO expenses VALUES (1, 12.346), (2, 0.1), (3, 5.0), (4, 2.004);
        INSERT INTO budgets VALUES (1, 99.999);
    """)
    con.commit(); con.close()
    eng = create_engine(f"sqlite:///{path}")
    migrate_amounts_to_numeric(eng)
    migrate_amounts_to_numeric(eng)  # second run is a no-op
    con = sqlite3.connect(path)
    got = dict(con.execute("SELECT expense_id, amount FROM expenses").fetchall())
    check("expense amounts rounded to cents", got == {1: 12.35, 2: 0.1, 3: 5.0, 4: 2.0}, got)
    check("budget amount rounded to cents", con.execute("SELECT amount FROM budgets").fetchone()[0] == 100.0, "")
    con.close()

# ---------------------------------------------------------------- 16. daily average uses days so far in the current month
@case("monthly summary: past month vs current month")
def _():
    e = "summary-days@test.com"
    signup(e); h = login(e); c = cats_for(h)
    for amount, date in [(300, "11/10/2026"), (40, "12/01/2026"), (20, "12/02/2026"), (58, "02/14/2028")]:
        r = client.post("/expenses", json={"category_id": c["Food"], "amount": amount, "description": "x", "created_at": date}, headers=h)
        assert r.status_code == 200, r.text
    def summary(month, year):
        r = client.get(f"/expenses/summary?month={month}&year={year}", headers=h)
        assert r.status_code == 200, r.text
        return r.json()

    with frozen(datetime(2026, 12, 2, 10, 0)):
        cur = summary(12, 2026)
        check("current month: 2 days so far", cur["is_current_month"] is True and cur["days_elapsed"] == 2, cur)
        check("current month: still 31 days in the month", cur["total_days"] == 31, cur["total_days"])
        check("current month: $60 / 2 days = $30.00", cur["total_expense"] == 60 and cur["average_per_day"] == 30.0, cur)

        past = summary(11, 2026)
        check("past month: whole month", past["is_current_month"] is False and past["days_elapsed"] == 30 == past["total_days"], past)
        check("past month: $300 / 30 days = $10.00", past["average_per_day"] == 10.0, past["average_per_day"])

        future = summary(1, 2027)
        check("future month: no days yet, average 0", future["days_elapsed"] == 0 and future["average_per_day"] == 0, future)

    with frozen(datetime(2026, 12, 1, 0, 0)):
        first = summary(12, 2026)
        # the month total includes the expense dated the 2nd, as every monthly total does
        check("first day of month counts as 1 day", first["days_elapsed"] == 1 and first["average_per_day"] == 60.0, first)

    with frozen(datetime(2026, 12, 31, 23, 59)):
        last = summary(12, 2026)
        check("last day of month: 31 days so far", last["is_current_month"] and last["days_elapsed"] == 31, last)
        check("last day: $60 / 31 = $1.94", last["average_per_day"] == 1.94, last["average_per_day"])

    with frozen(datetime(2028, 3, 5, 12, 0)):
        leap = summary(2, 2028)
        check("past leap February: 29 days", leap["days_elapsed"] == 29 and leap["average_per_day"] == 2.0, leap)

# ---------------------------------------------------------------- 17. first-time experience
@case("new users get the default categories")
def _():
    signup("defaults@test.com"); h = login("defaults@test.com")
    names = set(cats_for(h))
    want = {"Food", "Rent", "Transportation", "Utilities", "Entertainment", "Shopping", "Health"}
    check("seven defaults including Rent", names == want, names)

@case("ISO dates accepted alongside MM/DD/YYYY")
def _():
    signup("iso@test.com"); h = login("iso@test.com"); c = cats_for(h)
    def add(date):
        return client.post("/expenses", json={"category_id": c["Food"], "amount": 5, "description": "d", "created_at": date}, headers=h)
    for date, want in [("2026-11-05", "2026-11-05T00:00:00"), ("11/05/2026", "2026-11-05T00:00:00"), (" 2026-01-31 ", "2026-01-31T00:00:00")]:
        r = add(date)
        check(f"accept {date!r}", r.status_code == 200 and r.json()["expense_date"] == want, r.text[:150])
    for date in ["2026-13-01", "2026/11/05", "11-05-2026", "2026-11-05T10:00", "", 20261105]:
        r = add(date)
        msg = " ".join(d.get("msg", "") for d in r.json().get("detail", [])) if r.status_code == 422 else ""
        check(f"reject {date!r}", r.status_code == 422 and "YYYY-MM-DD" in msg, f"{r.status_code} {msg or r.text[:120]}")
    r = client.post("/budgets", json={"amount": 100, "start_date": "2026-11-01", "end_date": "2026-12-31"}, headers=h)
    check("budget accepts ISO start/end", r.status_code == 200 and r.json()["start_date"] == "2026-11-01T00:00:00"
          and r.json()["end_date"] == "2026-12-31T00:00:00", r.text[:200])

@case("editing an expense keeps or changes its date")
def _():
    h = login("iso@test.com"); c = cats_for(h)
    e = client.post("/expenses", json={"category_id": c["Food"], "amount": 9.99, "description": "lunch", "created_at": "10/15/2026"}, headers=h).json()
    r = client.put(f"/expenses/{e['expense_id']}", json={"category_id": c["Shopping"], "amount": 12.5, "description": "lunch + tip"}, headers=h)
    check("edit without a date keeps the date", r.status_code == 200 and r.json()["expense_date"] == "2026-10-15T00:00:00"
          and r.json()["amount"] == 12.5 and r.json()["category_id"] == c["Shopping"], r.text[:200])
    r = client.put(f"/expenses/{e['expense_id']}", json={"category_id": c["Food"], "amount": 12.5, "description": "lunch", "created_at": "10/16/2026"}, headers=h)
    check("edit with a date moves it", r.status_code == 200 and r.json()["expense_date"] == "2026-10-16T00:00:00", r.text[:200])
    r = client.put(f"/expenses/{e['expense_id']}", json={"category_id": c["Food"], "amount": 12.5, "description": "lunch", "created_at": "2026-10-17"}, headers=h)
    check("edit with an ISO date", r.status_code == 200 and r.json()["expense_date"] == "2026-10-17T00:00:00", r.text[:200])

@case("Rent is understood by the AI")
def _():
    for q, want in [("I spent $1200 on rent", "rent"), ("I paid $900 to my landlord", "rent"),
                    ("I paid $60 for the electric bill", "utilities"), ("I spent $5 on currency exchange", None),
                    ("I spent $12 on lunches", "food")]:
        _, r = ask(q)
        check(f"suggested category {q!r}", r.data and r.data.get("suggested_category") == want, r.data)
    for q, want in [("how much did i spend on rent this month", "rent"), ("how much on rnet last month", "rent"),
                    ("spending for the rest of the month", None)]:
        p = parse_intent(q)
        check(f"category {q!r}", p.category == want, p.category)

# ---------------------------------------------------------------- report
print(f"\n{PASSES} checks passed, {len(FAILS)} failed\n")
for f in FAILS:
    print(" FAIL", f)
sys.exit(1 if FAILS else 0)
