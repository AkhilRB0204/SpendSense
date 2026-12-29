"""
Negative tests: what SpendSense does with requests it must refuse or survive.

Auth (no / expired / tampered tokens, deleted users), cross-user access by id, malformed and
out-of-range input, injection strings, size and rate limits, concurrent writes, and failures
of the AI provider and the database. Runs on the throwaway SQLite database from conftest.py;
Claude is never called (the Anthropic client is replaced in every AI test).
"""
import itertools
import threading
import time
from datetime import date, datetime, timedelta
from decimal import Decimal

import anthropic
import httpx
import pytest
from fastapi.testclient import TestClient
from jose import jwt
from sqlalchemy.exc import OperationalError

import auth
import bills
import mainmenu
from ai import llm
from database import crud, models
from database.database import SessionLocal

_n = itertools.count()
PW_HASH = auth.hash_password("Neg4tive!Pass")   # one bcrypt hash for every test user


def make_user(name="Neg"):
    db = SessionLocal()
    try:
        u = models.User(name=f"{name}{next(_n)}", email=f"neg-{next(_n)}@example.com", password=PW_HASH)
        db.add(u)
        db.commit()
        crud.ensure_default_categories(db, u.user_id)
        return u.user_id, u.email
    finally:
        db.close()


def token_for(email, minutes=30):
    return auth.create_access_token({"sub": email}, expires_delta=timedelta(minutes=minutes))


def H(email):
    return {"Authorization": f"Bearer {token_for(email)}"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(mainmenu, "llm_enabled", lambda: False)
    mainmenu.limiter.enabled = False
    with TestClient(mainmenu.app, raise_server_exceptions=False) as c:
        yield c
    mainmenu.app.dependency_overrides.clear()
    mainmenu.limiter.enabled = True


def cat(c, h, name="Food"):
    return next(x["category_id"] for x in c.get("/categories", headers=h).json() if x["name"] == name)


def expense(c, h, desc="Coffee", amount="4.50"):
    r = c.post("/expenses", json={"category_id": cat(c, h), "amount": amount, "description": desc}, headers=h)
    assert r.status_code == 200, r.text
    return r.json()


# ================================================================ auth

PROTECTED = [("get", "/expenses"), ("get", "/budgets"), ("get", "/bills"), ("get", "/goals"),
             ("get", "/categories"), ("get", "/households"), ("post", "/ai/query")]


@pytest.mark.parametrize("method,path", PROTECTED)
def test_no_token_is_401(client, method, path):
    r = getattr(client, method)(path, **({"json": {"query": "hi"}} if method == "post" else {}))
    assert r.status_code == 401


def _bad_tokens(email):
    good = token_for(email)
    head, payload, sig = good.split(".")
    flipped = sig[:-2] + ("A" if sig[-2] != "A" else "B") + sig[-1]
    return {
        "expired": token_for(email, minutes=-1),
        "tampered signature": f"{head}.{payload}.{flipped}",
        "other secret": jwt.encode({"sub": email, "exp": datetime.utcnow() + timedelta(minutes=5)},
                                   "not-the-server-secret", algorithm="HS256"),
        "alg none": jwt.encode({"sub": email}, "", algorithm="HS256").rsplit(".", 1)[0].replace(
            head, "eyJhbGciOiJub25lIiwidHlwIjoiSldUIn0") + ".",
        "no subject": auth.create_access_token({"user": email}),
        "garbage": "not.a.jwt",
        "empty": "",
    }


@pytest.mark.parametrize("kind", ["expired", "tampered signature", "other secret", "alg none",
                                  "no subject", "garbage", "empty"])
def test_bad_tokens_are_401(client, kind):
    _, email = make_user()
    tok = _bad_tokens(email)[kind]
    for method, path in PROTECTED:
        r = getattr(client, method)(path, headers={"Authorization": f"Bearer {tok}"},
                                    **({"json": {"query": "hi"}} if method == "post" else {}))
        assert r.status_code == 401, (kind, path, r.status_code)


def test_token_for_a_tampered_subject_is_401(client):
    """Changing the payload (e.g. to another user's email) breaks the signature."""
    _, mine = make_user()
    _, theirs = make_user()
    head, _, sig = token_for(mine).split(".")
    forged_payload = jwt.encode({"sub": theirs}, "x", algorithm="HS256").split(".")[1]
    assert client.get("/expenses", headers={"Authorization": f"Bearer {head}.{forged_payload}.{sig}"}).status_code == 401


def test_deleted_user_token_is_401(client):
    uid, email = make_user()
    h = H(email)
    assert client.get("/expenses", headers=h).status_code == 200
    assert client.delete(f"/users/{uid}", headers=h).status_code == 200
    for method, path in PROTECTED:
        r = getattr(client, method)(path, headers=h, **({"json": {"query": "hi"}} if method == "post" else {}))
        assert r.status_code == 401, (path, r.status_code)


def test_login_failures_do_not_say_which_part_was_wrong(client):
    _, email = make_user()
    wrong_pw = client.post("/users/login", data={"username": email, "password": "Wrong1!pass"})
    no_user = client.post("/users/login", data={"username": "nobody@example.com", "password": "Wrong1!pass"})
    assert wrong_pw.status_code == no_user.status_code == 401
    assert wrong_pw.json() == no_user.json() == {"detail": "Invalid credentials"}


# ================================================================ authorization: A vs B by id

@pytest.fixture
def b_owned(client):
    """User B's expense, budget, bill, category, goal and contribution; and user A's headers."""
    _, a_email = make_user("A")
    _, b_email = make_user("B")
    a, b = H(a_email), H(b_email)
    food = cat(client, b)
    ids = {
        "expense": expense(client, b, "B's dinner")["expense_id"],
        "budget": client.post("/budgets", json={"category_id": food, "amount": "300.00"}, headers=b).json()["budget_id"],
        "bill": client.post("/bills", json={"name": "B rent", "amount": "900.00", "category_id": food,
                                            "frequency": "monthly", "next_due_date": date.today().isoformat()},
                            headers=b).json()["bill_id"],
        "category": client.post("/categories", json={"name": "B private"}, headers=b).json()["category_id"],
        "goal": client.post("/goals", json={"name": "B car", "target_amount": "5000.00",
                                            "target_date": (date.today() + timedelta(days=300)).isoformat()},
                            headers=b).json()["goal_id"],
    }
    ids["contribution"] = client.post(f"/goals/{ids['goal']}/contributions", json={"amount": "50.00"},
                                      headers=b).json()["contribution_id"]
    return a, b, ids, food


def test_other_users_items_are_404_for_read_update_and_delete(client, b_owned):
    a, b, ids, food = b_owned
    my_food = cat(client, a)
    e, bud, bill, c, g, k = (ids[k] for k in ("expense", "budget", "bill", "category", "goal", "contribution"))
    attempts = {
        # read (single-item GET exists for budgets and goals; expenses, bills and categories are
        # only readable through lists, checked below)
        "read budget": client.get(f"/budgets/{bud}", headers=a),
        "read goal": client.get(f"/goals/{g}", headers=a),
        # update
        "update expense": client.put(f"/expenses/{e}", json={"category_id": my_food, "amount": "1.00",
                                                             "description": "mine now"}, headers=a),
        "update budget": client.put(f"/budgets/{bud}", json={"amount": "1.00"}, headers=a),
        "update bill": client.put(f"/bills/{bill}", json={"amount": "1.00"}, headers=a),
        "pay bill": client.post(f"/bills/{bill}/pay", headers=a),
        "update category": client.put(f"/categories/{c}", json={"name": "stolen"}, headers=a),
        "update goal": client.put(f"/goals/{g}", json={"name": "stolen"}, headers=a),
        "add contribution": client.post(f"/goals/{g}/contributions", json={"amount": "1.00"}, headers=a),
        "update contribution": client.put(f"/goals/{g}/contributions/{k}", json={"amount": "1.00"}, headers=a),
        "use B's category": client.post("/expenses", json={"category_id": food, "amount": "1.00",
                                                           "description": "x"}, headers=a),
        "budget on B's category": client.post("/budgets", json={"category_id": food, "amount": "1.00"}, headers=a),
        # delete
        "delete expense": client.delete(f"/expenses/{e}", headers=a),
        "delete budget": client.delete(f"/budgets/{bud}", headers=a),
        "delete bill": client.delete(f"/bills/{bill}", headers=a),
        "delete category": client.delete(f"/categories/{c}", headers=a),
        "delete contribution": client.delete(f"/goals/{g}/contributions/{k}", headers=a),
        "delete goal": client.delete(f"/goals/{g}", headers=a),
    }
    for name, r in attempts.items():
        assert r.status_code == 404, (name, r.status_code, r.text)
    # ...and the responses look exactly like a missing id, so nothing can be probed
    assert client.get(f"/budgets/{bud}", headers=a).json() == client.get("/budgets/999999", headers=a).json()
    # Lists never include B's items
    assert e not in [x["expense_id"] for x in client.get("/expenses", headers=a).json()]
    assert bill not in [x["bill_id"] for x in client.get("/bills", headers=a).json()]
    assert c not in [x["category_id"] for x in client.get("/categories", headers=a).json()]
    assert g not in [x["goal_id"] for x in client.get("/goals", headers=a).json()]
    # B's data is untouched
    assert client.get(f"/goals/{g}", headers=b).json()["saved"] == 50.0
    assert any(x["expense_id"] == e and x["description"] == "B's dinner" for x in client.get("/expenses", headers=b).json())
    assert any(x["bill_id"] == bill and x["amount"] == 900.0 for x in client.get("/bills", headers=b).json())


# ================================================================ input

def test_malformed_json_is_422(client):
    _, email = make_user()
    h = {**H(email), "Content-Type": "application/json"}
    for body in ('{"amount": 5,', "not json", '{"amount": 5}}', "", "[1, 2"):
        r = client.post("/expenses", content=body, headers=h)
        assert r.status_code == 422, (body, r.status_code)


def test_missing_and_wrong_typed_fields_are_422(client):
    _, email = make_user()
    h = H(email)
    food = cat(client, h)
    bad = [
        {},                                                                   # everything missing
        {"amount": "5.00", "description": "x"},                              # no category
        {"category_id": food, "description": "x"},                           # no amount
        {"category_id": food, "amount": "5.00"},                             # no description
        {"category_id": "food", "amount": "5.00", "description": "x"},       # wrong types
        {"category_id": food, "amount": "five", "description": "x"},
        {"category_id": food, "amount": [5], "description": "x"},
        {"category_id": food, "amount": {"v": 5}, "description": "x"},
        {"category_id": food, "amount": True, "description": "x"},
        {"category_id": food, "amount": "5.00", "description": ["x"]},
        {"category_id": food, "amount": "NaN", "description": "x"},
        {"category_id": food, "amount": "Infinity", "description": "x"},
    ]
    for body in bad:
        assert client.post("/expenses", json=body, headers=h).status_code == 422, body
    assert client.post("/budgets", json={"amount": "abc"}, headers=h).status_code == 422
    assert client.post("/bills", json={"name": "x", "amount": "5", "category_id": food,
                                       "frequency": "fortnightly", "next_due_date": "2026-01-01"}, headers=h).status_code == 422
    assert client.post("/goals", json={"name": "x", "target_amount": "5"}, headers=h).status_code == 422


BAD_AMOUNTS = ["0", "0.00", "-1", "-0.01", "1000000.01", "10000000000", "1.001", "12.345"]


@pytest.mark.parametrize("amount", BAD_AMOUNTS)
def test_bad_amounts_are_rejected_everywhere(client, amount):
    _, email = make_user()
    h = H(email)
    food = cat(client, h)
    goal = client.post("/goals", json={"name": "G", "target_amount": "100.00",
                                       "target_date": (date.today() + timedelta(days=90)).isoformat()}, headers=h).json()
    attempts = {
        "expense": client.post("/expenses", json={"category_id": food, "amount": amount, "description": "x"}, headers=h),
        "bill": client.post("/bills", json={"name": "B", "amount": amount, "category_id": food, "frequency": "monthly",
                                            "next_due_date": date.today().isoformat()}, headers=h),
        "goal target": client.post("/goals", json={"name": "G2", "target_amount": amount,
                                                   "target_date": (date.today() + timedelta(days=90)).isoformat()}, headers=h),
        "contribution": client.post(f"/goals/{goal['goal_id']}/contributions", json={"amount": amount}, headers=h),
        "monthly savings": client.put("/users/me/savings-settings", json={"monthly_savings": amount}, headers=h),
    }
    # Budgets allow more than 1,000,000 (an overall yearly budget can be large) but never 0,
    # negatives, fractions of a cent or more than the column holds
    if amount not in ("1000000.01",):
        attempts["budget"] = client.post("/budgets", json={"category_id": food, "amount": amount}, headers=h)
    for name, r in attempts.items():
        assert r.status_code == 422, (name, amount, r.status_code, r.text)
    assert client.get("/expenses", headers=h).json() == []


@pytest.mark.parametrize("amount,expected", [("0.01", 0.01), ("1000000.00", 1000000.0), ("12.5", 12.5), (7, 7.0)])
def test_boundary_amounts_are_accepted(client, amount, expected):
    _, email = make_user()
    h = H(email)
    r = client.post("/expenses", json={"category_id": cat(client, h), "amount": amount, "description": "edge"}, headers=h)
    assert r.status_code == 200 and r.json()["amount"] == expected


@pytest.mark.parametrize("value", ["2026-02-30", "13/45/2026", "2026-13-01", "yesterday", "12-15-2025",
                                   "2026/01/01", "", "   ", "99999-01-01", "0000-00-00"])
def test_invalid_dates_are_422(client, value):
    _, email = make_user()
    h = H(email)
    food = cat(client, h)
    assert client.post("/expenses", json={"category_id": food, "amount": "1.00", "description": "x",
                                          "created_at": value}, headers=h).status_code == 422
    assert client.post("/bills", json={"name": "B", "amount": "1.00", "category_id": food, "frequency": "monthly",
                                       "next_due_date": value}, headers=h).status_code == 422
    assert client.post("/goals", json={"name": "G", "target_amount": "1.00", "target_date": value},
                       headers=h).status_code == 422


def test_very_long_text_is_rejected_not_stored(client):
    _, email = make_user()
    h = H(email)
    food = cat(client, h)
    long = "x" * 100_000
    assert client.post("/expenses", json={"category_id": food, "amount": "1.00", "description": long}, headers=h).status_code == 422
    assert client.post("/categories", json={"name": long}, headers=h).status_code == 422
    assert client.post("/goals", json={"name": long, "target_amount": "1.00",
                                       "target_date": (date.today() + timedelta(days=9)).isoformat()}, headers=h).status_code == 422
    assert client.post("/bills", json={"name": long, "amount": "1.00", "category_id": food, "frequency": "monthly",
                                       "next_due_date": date.today().isoformat()}, headers=h).status_code == 422
    assert client.post("/categories", json={"name": "c" * 51}, headers=h).status_code == 422
    # The longest allowed values still work
    ok = client.post("/expenses", json={"category_id": food, "amount": "1.00", "description": "y" * 255}, headers=h)
    assert ok.status_code == 200 and len(ok.json()["description"]) == 255
    assert client.post("/categories", json={"name": "c" * 50}, headers=h).status_code == 200
    # The assistant answers a very long question without error (it isn't stored)
    assert client.post("/ai/query", json={"query": "how much did I spend " * 2000}, headers=h).status_code == 200


UNICODE = ["Café ☕ crème brûlée", "寿司とラーメン", "Ünïcödé — “quotes” ‘and’ …", "🍕🍣🥗 lunch 👍🏽",
           "עברית ودولار", "Zero​width", "é combining", "𝔘𝔫𝔦𝔠𝔬𝔡𝔢 𝟙𝟚𝟛"]


@pytest.mark.parametrize("text", UNICODE)
def test_unicode_and_emoji_round_trip(client, text):
    _, email = make_user()
    h = H(email)
    e = expense(client, h, desc=text)
    assert e["description"] == text
    assert next(x for x in client.get("/expenses", headers=h).json() if x["expense_id"] == e["expense_id"])["description"] == text
    r = client.post("/categories", json={"name": text[:40]}, headers=h)
    assert r.status_code == 200 and r.json()["name"] == text[:40].strip()
    g = client.post("/goals", json={"name": text[:90], "target_amount": "10.00",
                                    "target_date": (date.today() + timedelta(days=30)).isoformat()}, headers=h)
    assert g.status_code == 201 and g.json()["name"] == " ".join(text[:90].split())


# ================================================================ attack strings

ATTACKS = [
    "'; DROP TABLE expenses; --",
    "Robert'); DELETE FROM users; --",
    "1' OR '1'='1",
    "\" OR 1=1 --",
    "UNION SELECT password FROM users --",
    "<script>alert('xss')</script>",
    "<img src=x onerror=alert(1)>",
    "javascript:alert(document.cookie)",
    "{{7*7}} ${7*7} <%= 7*7 %>",
    "%27%3B%20DROP%20TABLE%20users",
]


def _counts():
    db = SessionLocal()
    try:
        return (db.query(models.User).count(), db.query(models.Category).count())
    finally:
        db.close()


@pytest.mark.parametrize("payload", ATTACKS)
def test_injection_strings_are_stored_and_returned_as_plain_text(client, payload):
    _, email = make_user()
    h = H(email)
    users_before, cats_before = _counts()
    e = expense(client, h, desc=payload)
    assert e["description"] == payload
    listed = client.get("/expenses", headers=h)
    assert listed.headers["content-type"].startswith("application/json")
    assert any(x["description"] == payload for x in listed.json())
    # Updating with it and asking the assistant about it change nothing else
    r = client.put(f"/expenses/{e['expense_id']}", json={"category_id": cat(client, h), "amount": "4.50",
                                                         "description": payload + " (edited)"}, headers=h)
    assert r.status_code == 200 and r.json()["description"] == payload + " (edited)"
    assert client.post("/ai/query", json={"query": payload}, headers=h).status_code == 200
    assert client.get(f"/expenses?category={payload}", headers=h).status_code == 200
    assert _counts() == (users_before, cats_before)
    # A different user is unaffected and the tables are all still there
    _, other = make_user()
    assert client.get("/expenses", headers=H(other)).json() == []
    db = SessionLocal()
    try:
        assert db.query(models.Expense).filter(models.Expense.description == payload + " (edited)").count() == 1
    finally:
        db.close()


# ================================================================ limits

CSV_HEADERS = {"Content-Type": "text/csv"}


def test_csv_over_2mb_is_413(client):
    _, email = make_user()
    big = b"Date,Description,Amount\n" + b"01/02/2026,Coffee shop purchase,-4.50\n" * 60_000   # ~2.3 MB
    assert len(big) > 2 * 1024 * 1024
    r = client.post("/expenses/import/preview", content=big, headers={**H(email), **CSV_HEADERS})
    assert r.status_code == 413 and r.json()["detail"] == "File is larger than 2 MB"
    r = client.post("/expenses/import/parse?date_col=0&description_col=1&amount_col=2", content=big,
                    headers={**H(email), **CSV_HEADERS})
    assert r.status_code == 413


@pytest.mark.parametrize("raw", [
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x10" + bytes(range(256)) * 4,   # an image
    b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n1 0 obj\n<<>>\nendobj\n" + b"\x00\xff" * 500,       # a PDF
    b"PK\x03\x04\x14\x00\x06\x00" + b"\x00" * 400,                                    # an .xlsx / zip
    b"",                                                                                # empty
])
def test_non_csv_files_are_400(client, raw):
    _, email = make_user()
    r = client.post("/expenses/import/preview", content=raw, headers={**H(email), **CSV_HEADERS})
    assert r.status_code == 400, r.text


def test_100k_row_csv_is_refused_with_a_reason(client):
    _, email = make_user()
    raw = b"Date,Description,Amount\n" + b"1/2/26,a,-1\n" * 100_000                  # ~1.1 MB: under the size cap
    assert len(raw) < 2 * 1024 * 1024
    t0 = time.time()
    r = client.post("/expenses/import/preview", content=raw, headers={**H(email), **CSV_HEADERS})
    assert r.status_code == 400 and "more than 5000 rows" in r.json()["detail"]
    assert time.time() - t0 < 10   # refused quickly, not after parsing everything


@pytest.fixture
def limited(client):
    """Rate limits on, with a fresh counter."""
    mainmenu.limiter.enabled = True
    mainmenu.limiter.reset()
    yield client
    mainmenu.limiter.reset()
    mainmenu.limiter.enabled = False


def test_login_rate_limit_is_429(limited):
    statuses = [limited.post("/users/login", data={"username": "x@example.com", "password": "Wrong1!pass"}).status_code
                for _ in range(6)]
    assert statuses[:5] == [401] * 5 and statuses[5] == 429


def test_guest_creation_rate_limit_is_429(limited):
    statuses = [limited.post("/users/guest").status_code for _ in range(4)]
    assert statuses[:3] == [200] * 3 and statuses[3] == 429


def test_assistant_rate_limit_is_429(limited):
    _, email = make_user()
    h = H(email)
    statuses = [limited.post("/ai/query", json={"query": "How much did I spend this month?"}, headers=h).status_code
                for _ in range(21)]
    assert statuses[:20] == [200] * 20 and statuses[20] == 429


# ================================================================ concurrency

def _simultaneously(*calls):
    """Run the calls at the same moment from separate threads; return their results in order."""
    barrier = threading.Barrier(len(calls))
    out = [None] * len(calls)

    def run(i, fn):
        barrier.wait()
        out[i] = fn()
    threads = [threading.Thread(target=run, args=(i, fn)) for i, fn in enumerate(calls)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    return out


def test_two_simultaneous_edits_leave_one_whole_version(client, monkeypatch):
    _, email = make_user()
    h = H(email)
    food, rent = cat(client, h, "Food"), cat(client, h, "Rent")
    e = expense(client, h, "Original", "10.00")
    real = crud.update_expense

    def slow_update(*args, **kwargs):          # widen the window so the two edits overlap
        time.sleep(0.2)
        return real(*args, **kwargs)
    monkeypatch.setattr(crud, "update_expense", slow_update)
    one = {"category_id": food, "amount": "11.11", "description": "Edit one"}
    two = {"category_id": rent, "amount": "22.22", "description": "Edit two"}
    r1, r2 = _simultaneously(lambda: client.put(f"/expenses/{e['expense_id']}", json=one, headers=h),
                             lambda: client.put(f"/expenses/{e['expense_id']}", json=two, headers=h))
    assert {r1.status_code, r2.status_code} == {200}
    final = [x for x in client.get("/expenses", headers=h).json() if x["expense_id"] == e["expense_id"]]
    assert len(final) == 1
    got = (final[0]["category_id"], final[0]["amount"], final[0]["description"])
    # Last write wins, but never a mix of the two edits
    assert got in {(food, 11.11, "Edit one"), (rent, 22.22, "Edit two")}
    assert len(client.get("/expenses", headers=h).json()) == 1


@pytest.mark.parametrize("send_due_date", [True, False])
def test_two_simultaneous_mark_paid_create_exactly_one_expense(client, monkeypatch, send_due_date):
    _, email = make_user()
    h = H(email)
    due = date.today()
    bill = client.post("/bills", json={"name": "Gym", "amount": "30.00", "category_id": cat(client, h),
                                       "frequency": "monthly", "next_due_date": due.isoformat()}, headers=h).json()
    real = bills.advance

    def slow_advance(*args, **kwargs):          # both requests pass their checks before either commits
        time.sleep(0.3)
        return real(*args, **kwargs)
    monkeypatch.setattr(bills, "advance", slow_advance)
    body = {"due_date": due.isoformat()} if send_due_date else None
    pay = lambda: client.post(f"/bills/{bill['bill_id']}/pay", json=body, headers=h)
    r1, r2 = _simultaneously(pay, pay)
    assert sorted([r1.status_code, r2.status_code]) == [200, 409], (r1.text, r2.text)
    refused = r1 if r1.status_code == 409 else r2
    assert "already" in refused.json()["detail"]
    paid = [x for x in client.get("/expenses", headers=h).json() if x["description"] == "Gym"]
    assert len(paid) == 1
    nxt = next(b for b in client.get("/bills", headers=h).json() if b["bill_id"] == bill["bill_id"])["next_due_date"]
    assert nxt == real(due, "monthly", due.day).isoformat()   # advanced exactly once


# ================================================================ failures

def _ai_client_raising(exc):
    class Messages:
        def create(self, **kwargs):
            raise exc

    class Client:
        messages = Messages()
    return Client()


_REQ = httpx.Request("POST", "https://api.anthropic.com/v1/messages")


@pytest.mark.parametrize("exc", [
    anthropic.APITimeoutError(request=_REQ),
    anthropic.APIConnectionError(request=_REQ),
    anthropic.InternalServerError("overloaded", response=httpx.Response(529, request=_REQ), body=None),
    anthropic.RateLimitError("slow down", response=httpx.Response(429, request=_REQ), body=None),
    anthropic.AuthenticationError("bad key", response=httpx.Response(401, request=_REQ), body=None),
    RuntimeError("something unexpected"),
], ids=["timeout", "connection", "529 overloaded", "429", "401", "unexpected"])
def test_ai_provider_failure_falls_back_to_the_built_in_answer(client, monkeypatch, exc):
    _, email = make_user()
    h = H(email)
    expense(client, h, "Groceries", "40.00")
    monkeypatch.setattr(mainmenu, "llm_enabled", lambda: True)
    monkeypatch.setattr(llm, "_get_client", lambda: _ai_client_raising(exc))
    t0 = time.time()
    r = client.post("/ai/query", json={"query": "How much did I spend this month?"}, headers=h)
    assert r.status_code == 200 and r.json()["execution_status"] == "success"
    assert "$40.00" in r.json()["response"]            # the rule-based answer, computed from the data
    assert "Error" not in r.json()["response"] and "anthropic" not in r.json()["response"].lower()
    assert time.time() - t0 < 5


def test_ai_client_has_a_bounded_timeout_and_retries(monkeypatch):
    """A hung provider can't hold a request (and a server thread) for minutes."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-used")
    monkeypatch.setattr(llm, "_client", None)
    c = llm._get_client()
    timeout = c.timeout.read if hasattr(c.timeout, "read") else c.timeout
    assert timeout <= 20 and c.max_retries <= 1
    monkeypatch.setattr(llm, "_client", None)


def test_internal_errors_in_the_assistant_are_not_shown_to_users(client, monkeypatch):
    _, email = make_user()
    import ai.processor as processor

    def boom(*a, **k):
        raise RuntimeError("psycopg2.OperationalError: secret-host:5432 password authentication failed")
    monkeypatch.setattr(processor, "monthly_total", boom)
    r = client.post("/ai/query", json={"query": "How much did I spend this month?"}, headers=H(email))
    assert r.status_code == 200 and r.json()["execution_status"] == "failed"
    assert "secret-host" not in r.text and "psycopg2" not in r.text and "password" not in r.text
    assert "Traceback" not in r.text and "SELECT" not in r.text
    ref = r.json()["data"]["request_id"]
    assert len(ref) == 8 and f"(reference {ref})" in r.json()["response"]


def _db_down(*args, **kwargs):
    raise OperationalError("SELECT 1", {}, Exception("could not connect to server: Connection refused"))


def test_database_outage_returns_a_clear_503_quickly(client, monkeypatch):
    _, email = make_user()
    h = H(email)
    assert client.get("/expenses", headers=h).status_code == 200

    def down_session():
        raise OperationalError("SELECT 1", {}, Exception("could not connect to server: Connection refused"))
        yield  # pragma: no cover

    mainmenu.app.dependency_overrides[mainmenu.get_db] = down_session
    import database.database as dbmod
    monkeypatch.setattr(dbmod, "SessionLocal", _db_down)   # the token check opens its own session
    for method, path in [("get", "/expenses"), ("get", "/budgets/status"), ("post", "/ai/query")]:
        t0 = time.time()
        r = getattr(client, method)(path, headers=h, **({"json": {"query": "hi"}} if method == "post" else {}))
        assert r.status_code == 503, (path, r.status_code, r.text)
        assert r.json()["detail"] == "Service temporarily unavailable, please try again."
        assert len(r.json()["request_id"]) == 8 and r.headers.get("retry-after") == "5"
        assert "Connection refused" not in r.text and "SELECT" not in r.text
        assert time.time() - t0 < 2
    mainmenu.app.dependency_overrides.pop(mainmenu.get_db)
    monkeypatch.undo()
    assert client.get("/expenses", headers=h).status_code == 200   # back as soon as it's back


def test_database_engine_fails_fast_instead_of_hanging():
    """Postgres connections give up after a few seconds, and a request waits at most a few
    seconds for a pooled connection, instead of hanging (see database/database.py)."""
    from database.database import engine_options
    opts = engine_options("postgresql://u:p@127.0.0.1:5432/db")
    assert opts["connect_args"]["connect_timeout"] <= 5
    assert opts["connect_args"]["options"] == "-c statement_timeout=10000"
    assert opts["pool_timeout"] <= 5 and opts["pool_pre_ping"] is True
    assert opts["pool_size"] + opts["max_overflow"] <= 15     # within Supabase's pooler limit
    assert "keepalives" in opts["connect_args"]
    assert engine_options("sqlite:///x.db")["connect_args"] == {"check_same_thread": False}


def test_limits_apply_to_new_input_only(client):
    """A description or category name stored before the limits (over 255 / 50 characters) is
    never truncated, and re-saving it unchanged works; changing it to another long value doesn't."""
    uid, email = make_user()
    h = H(email)
    food = cat(client, h)
    long_desc, long_name = "d" * 300, "n" * 80
    db = SessionLocal()
    try:
        e = models.Expense(user_id=uid, category_id=food, amount=Decimal("5.00"), description=long_desc,
                           expense_date=datetime(2026, 1, 5))
        c = models.Category(name=long_name, user_id=uid)
        db.add_all([e, c])
        db.commit()
        eid, cid = e.expense_id, c.category_id
    finally:
        db.close()
    stored = next(x for x in client.get("/expenses", headers=h).json() if x["expense_id"] == eid)
    assert stored["description"] == long_desc                            # never truncated
    r = client.put(f"/expenses/{eid}", json={"category_id": food, "amount": "6.00", "description": long_desc}, headers=h)
    assert r.status_code == 200 and r.json()["description"] == long_desc and r.json()["amount"] == 6.0
    r = client.put(f"/expenses/{eid}", json={"category_id": food, "amount": "6.00", "description": "e" * 256}, headers=h)
    assert r.status_code == 422 and "at most 255" in r.json()["detail"]
    assert client.put(f"/categories/{cid}", json={"name": long_name}, headers=h).status_code == 200
    r = client.put(f"/categories/{cid}", json={"name": "m" * 51}, headers=h)
    assert r.status_code == 422 and "at most 50" in r.json()["detail"]
    assert client.put(f"/categories/{cid}", json={"name": "Short"}, headers=h).json()["name"] == "Short"


def test_other_database_errors_are_a_generic_500_not_a_503(client, monkeypatch):
    """Only connection and timeout errors are 503. A bug-type database error (here: a missing
    table) is a plain 500 with a reference id, and no SQL reaches the user."""
    from sqlalchemy.exc import ProgrammingError
    _, email = make_user()
    h = H(email)

    def broken(*a, **k):
        raise ProgrammingError("SELECT secret_column FROM missing_table", {},
                               Exception('relation "missing_table" does not exist'))
    monkeypatch.setattr(crud, "get_user_categories", broken)
    r = client.get("/categories", headers=h)
    assert r.status_code == 500 and r.json()["detail"] == "Something went wrong on our side, please try again."
    assert len(r.json()["request_id"]) == 8
    assert "missing_table" not in r.text and "SELECT" not in r.text

    def sqlite_no_table(*a, **k):   # an OperationalError that is NOT an outage
        raise OperationalError("SELECT 1", {}, Exception("no such table: categories"))
    monkeypatch.setattr(crud, "get_user_categories", sqlite_no_table)
    assert client.get("/categories", headers=h).status_code == 500


@pytest.mark.parametrize("message", [
    'connection to server at "127.0.0.1", port 55432 failed: FATAL:  database "x" is not currently accepting connections',
    'connection to server at "db.example", port 5432 failed: Connection refused',
    "canceling statement due to statement timeout",
                                     "server closed the connection unexpectedly",
                                     "timeout expired", "database is locked"])
def test_timeouts_and_dropped_connections_are_503(client, monkeypatch, message):
    _, email = make_user()
    h = H(email)

    def fail(*a, **k):
        raise OperationalError("SELECT 1", {}, Exception(message))
    monkeypatch.setattr(crud, "get_user_categories", fail)
    r = client.get("/categories", headers=h)
    assert r.status_code == 503 and r.json()["detail"] == "Service temporarily unavailable, please try again."
    assert message not in r.text


def test_exhausted_pool_fails_fast_with_busy(client, monkeypatch):
    from sqlalchemy.exc import TimeoutError as PoolTimeout
    _, email = make_user()
    h = H(email)

    def no_connection(*a, **k):
        raise PoolTimeout("QueuePool limit of size 5 overflow 5 reached, connection timed out, timeout 5.00")
    monkeypatch.setattr(crud, "get_user_categories", no_connection)
    t0 = time.time()
    r = client.get("/categories", headers=h)
    assert r.status_code == 503 and r.json()["detail"] == "The server is busy right now, please try again in a moment."
    assert r.headers.get("retry-after") == "5" and "QueuePool" not in r.text
    assert time.time() - t0 < 2


def test_load_shedding_answers_busy_instead_of_queueing():
    """Beyond the in-flight cap, requests get an immediate 503 "busy" (with Retry-After) instead of
    joining an unbounded queue; the health check is never shed; capacity returns as requests finish."""
    import asyncio
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse as SJSON
    from starlette.routing import Route
    import load_shedding

    async def slow(request):
        await asyncio.sleep(0.3)
        return SJSON({"ok": True})

    async def health(request):
        return SJSON({"up": True})

    inner = Starlette(routes=[Route("/work", slow), Route("/", health)])
    app = load_shedding.InFlightLimit(inner, limit=2)

    async def scenario():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            t0 = time.time()
            rs = await asyncio.gather(*[c.get("/work") for _ in range(5)], c.get("/"))
            took = time.time() - t0
            after = await c.get("/work")
        return rs, took, after
    rs, took, after = asyncio.run(scenario())
    work, health_r = rs[:5], rs[5]
    assert sorted(r.status_code for r in work) == [200, 200, 503, 503, 503]
    busy = next(r for r in work if r.status_code == 503)
    assert busy.json()["detail"] == load_shedding.SERVER_BUSY and busy.headers["retry-after"] == "5"
    assert health_r.status_code == 200          # never shed
    assert after.status_code == 200 and app.active == 0 and app.shed == 3
    assert took < 1.0                            # refused at once, not after waiting
