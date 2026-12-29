"""Regression: a user with no households sees exactly what they saw before shared budgets existed.

tests/fixtures/personal_view_golden.json was recorded from the code *before* households were
added (REGEN_PERSONAL_GOLDEN=1 rewrites it; only do that on purpose). Time is frozen and the
data is fixed, so every figure, label and sentence must match byte for byte: dashboard summary,
trend, categories, expenses, budgets, budget status, alerts and the assistant (rule-based).
Ids differ between runs, so they're replaced by their order of first appearance.

The same snapshot is taken again after another user creates households full of expenses and
budgets (and after our user's own household is deleted, when that API exists), so nothing
shared can leak into the personal view.
"""
import itertools
import json
import os
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from freezegun import freeze_time

import auth
import mainmenu
from database import models
from database.database import SessionLocal

GOLDEN = Path(__file__).parent / "fixtures" / "personal_view_golden.json"
NOW = "2026-06-15 12:00:00"
_n = itertools.count()

ASSISTANT_QUESTIONS = [
    "How much did I spend this month?",
    "How much did I spend on food last month?",
    "Show my spending by category",
    "What's my highest spending category?",
    "What was my biggest expense?",
    "How much did I spend on food compared to last month, and where should I cut back?",
    "Compare last month vs this month",
    "Show my spending trend",
    "Forecast my spending",
    "Any unusual spending?",
    "Am I over budget?",
    "Give me budget suggestions",
    "Suggest a budget for food",
    "Give me some advice",
    "Am I on track for my goals?",
]

# (month offset from June 2026, day, category, description, amount)
EXPENSES = [
    (-3, 3, "Food", "Groceries", "82.40"), (-3, 11, "Rent", "Rent", "1400.00"),
    (-3, 19, "Entertainment", "Cinema", "24.00"), (-2, 2, "Food", "Groceries", "95.10"),
    (-2, 9, "Rent", "Rent", "1400.00"), (-2, 21, "Transportation", "Train pass", "60.00"),
    (-1, 4, "Food", "Groceries", "120.75"), (-1, 10, "Rent", "Rent", "1400.00"),
    (-1, 15, "Shopping", "Shoes", "89.99"), (-1, 28, "Food", "Restaurant", "64.20"),
    (0, 1, "Food", "Groceries", "140.00"), (0, 3, "Rent", "Rent", "1400.00"),
    (0, 7, "Entertainment", "Concert", "180.00"), (0, 9, "Food", "Restaurant", "75.50"),
    (0, 12, "Shopping", "Laptop", "1299.00"), (0, 14, "Utilities", "Electric", "88.30"),
]
BUDGETS = [("Food", "300.00"), ("Entertainment", "150.00"), ("Shopping", "500.00"), (None, "3500.00")]
CATEGORIES = ("Food", "Rent", "Entertainment", "Transportation", "Shopping", "Utilities", "Health")


def _month(offset):
    m = 6 + offset
    return 2026 + (m - 1) // 12, (m - 1) % 12 + 1


def seed_personal_user():
    db = SessionLocal()
    try:
        u = models.User(name="Solo", email=f"solo-{next(_n)}@example.com", password="x")
        db.add(u)
        db.commit()
        cats = {}
        for name in CATEGORIES:
            c = models.Category(name=name, user_id=u.user_id)
            db.add(c)
            db.commit()
            cats[name] = c.category_id
        for off, day, cat, desc, amt in EXPENSES:
            y, m = _month(off)
            when = datetime(y, m, day, 12)
            db.add(models.Expense(user_id=u.user_id, category_id=cats[cat], amount=Decimal(amt),
                                  description=desc, expense_date=when, created_at=when, updated_at=when))
        for cat, amt in BUDGETS:
            db.add(models.Budget(user_id=u.user_id, category_id=cats[cat] if cat else None, amount=Decimal(amt),
                                 period="monthly", start_date=datetime(2026, 3, 1), is_active=1,
                                 alert_threshold=0.8, created_at=datetime(2026, 3, 1),
                                 updated_at=datetime(2026, 3, 1)))
        db.commit()
        return u.user_id
    finally:
        db.close()


def normalize(obj):
    """Replace every *_id value with its order of first appearance (per key name); drop "timestamp"."""
    seen = {}

    def walk(o, key=None):
        if isinstance(o, dict):   # "timestamp" is when the reply was generated (wall clock), not data
            return {k: walk(v, k) for k, v in o.items() if k != "timestamp"}
        if isinstance(o, list):
            return [walk(v, key) for v in o]
        if key and key.endswith("_id") and isinstance(o, int):
            ids = seen.setdefault(key, {})
            return f"<{key}#{ids.setdefault(o, len(ids) + 1)}>"
        return o
    return walk(obj)


def snapshot(client):
    def get(path):
        r = client.get(path)
        assert r.status_code == 200, (path, r.text)
        return r.json()

    def ask(q):
        r = client.post("/ai/query", json={"query": q})
        assert r.status_code == 200, (q, r.text)
        return r.json()

    return normalize({
        "summary": get("/expenses/summary?month=6&year=2026"),
        "summary_last_month": get("/expenses/summary?month=5&year=2026"),
        "trend": get("/expenses/trend?months=6"),
        "categories": get("/categories"),
        "expenses": get("/expenses"),
        "budgets": get("/budgets"),
        "budget_status": get("/budgets/status"),
        "alerts": get("/budgets/alerts"),
        "assistant": {q: ask(q) for q in ASSISTANT_QUESTIONS},
    })


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(mainmenu, "llm_enabled", lambda: False)
    mainmenu.limiter.enabled = False
    who = {}
    mainmenu.app.dependency_overrides[auth.get_current_user] = lambda: dict(who)
    with TestClient(mainmenu.app) as c:
        c.who = who
        yield c
    mainmenu.app.dependency_overrides.clear()
    mainmenu.limiter.enabled = True


def _personal_snapshot(client):
    with freeze_time(NOW):
        client.who["user_id"] = seed_personal_user()
        return snapshot(client)


def test_user_without_households_sees_exactly_what_they_did_before(client):
    snap = _personal_snapshot(client)
    if os.getenv("REGEN_PERSONAL_GOLDEN") == "1":
        GOLDEN.parent.mkdir(exist_ok=True)
        GOLDEN.write_text(json.dumps(snap, indent=1, sort_keys=True) + "\n")
    assert snap == json.loads(GOLDEN.read_text())


def _busy_household(client, member_id=None):
    """Another user's household with shared expenses and budgets (optionally with `member_id`
    joining as an editor and adding shared expenses of their own)."""
    owner = seed_personal_user()   # also has personal data, which must stay theirs
    client.who["user_id"] = owner
    hid = client.post("/households", json={"name": "Busy flat"}).json()["household_id"]
    cats = {c["name"]: c["category_id"] for c in client.get(f"/categories?household_id={hid}").json()}
    for amt, desc in (("612.00", "Shared rent part"), ("88.88", "Shared groceries")):
        assert client.post(f"/expenses?household_id={hid}", json={
            "category_id": cats["Food"], "amount": amt, "description": desc}).status_code == 200
    assert client.post(f"/budgets?household_id={hid}", json={"category_id": cats["Food"], "amount": "100.00"}).status_code == 200
    assert client.post(f"/budgets?household_id={hid}", json={"amount": "2000.00"}).status_code == 200
    if member_id:
        code = client.post(f"/households/{hid}/invites", json={"role": "editor"}).json()["code"]
        client.who["user_id"] = member_id
        assert client.post("/households/join", json={"code": code}).status_code == 200
        assert client.post(f"/expenses?household_id={hid}", json={
            "category_id": cats["Shopping"], "amount": "450.00", "description": "Shared sofa"}).status_code == 200
        assert client.post(f"/categories?household_id={hid}", json={"name": "Pets"}).status_code == 200
    return hid


def test_other_peoples_households_do_not_change_a_personal_view(client):
    with freeze_time(NOW):
        _busy_household(client)
        _busy_household(client)
        client.who["user_id"] = seed_personal_user()
        assert snapshot(client) == json.loads(GOLDEN.read_text())


def test_joining_a_household_does_not_change_your_personal_view(client):
    with freeze_time(NOW):
        me = seed_personal_user()
        _busy_household(client, member_id=me)
        client.who["user_id"] = me
        snap = snapshot(client)
    assert snap == json.loads(GOLDEN.read_text())
