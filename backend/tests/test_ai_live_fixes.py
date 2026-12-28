"""Fixes from the live test: category-aware month comparisons with "where to cut back" advice
computed from the data, the Overall line in budget status, and "1 category" / "2 categories"."""
import itertools
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

import auth
import mainmenu
from database import models
from database.database import SessionLocal

_n = itertools.count()
THIS = datetime.utcnow().replace(day=1, hour=12, minute=0, second=0, microsecond=0)
LAST = (THIS - timedelta(days=1)).replace(day=1)


def make_user(expenses, budgets):
    """expenses: [(month_start, category, amount)]; budgets: [(category or None, amount)]."""
    db = SessionLocal()
    try:
        u = models.User(name="T", email=f"live-fix-{next(_n)}@example.com", password="x")
        db.add(u)
        db.commit()
        cats = {}
        for name in ("Food", "Shopping", "Entertainment", "Rent"):
            c = models.Category(name=name, user_id=u.user_id)
            db.add(c)
            db.commit()
            cats[name] = c.category_id
        for when, cat, amt in expenses:
            db.add(models.Expense(user_id=u.user_id, category_id=cats[cat], amount=Decimal(amt),
                                  description=cat, expense_date=when))
        for cat, amt in budgets:
            db.add(models.Budget(user_id=u.user_id, category_id=cats[cat] if cat else None, amount=Decimal(amt),
                                 period="monthly", start_date=LAST, is_active=1, alert_threshold=0.8))
        db.commit()
        return u.user_id
    finally:
        db.close()


@pytest.fixture
def ask(monkeypatch):
    monkeypatch.setattr(mainmenu, "llm_enabled", lambda: False)   # rule-based text = the figures Haiku phrases
    mainmenu.limiter.enabled = False
    who = {}
    mainmenu.app.dependency_overrides[auth.get_current_user] = lambda: dict(who)
    with TestClient(mainmenu.app) as client:
        def _ask(user_id, query):
            who["user_id"] = user_id
            r = client.post("/ai/query", json={"query": query})
            assert r.status_code == 200, r.text
            return r.json()
        yield _ask
    mainmenu.app.dependency_overrides.clear()
    mainmenu.limiter.enabled = True


@pytest.fixture
def spender():
    return make_user(
        expenses=[(LAST, "Food", "200.00"), (LAST, "Shopping", "100.00"), (LAST, "Rent", "1000.00"),
                  (THIS, "Food", "350.00"), (THIS, "Shopping", "80.00"), (THIS, "Entertainment", "120.00"),
                  (THIS, "Rent", "1000.00")],
        budgets=[("Food", "300.00"), ("Entertainment", "150.00"), (None, "1900.00")])


L1, L2 = LAST.strftime("%B %Y"), THIS.strftime("%B %Y")


def test_food_compared_to_last_month_uses_food_only(ask, spender):
    r = ask(spender, "How much did I spend on food compared to last month?")
    assert r["response"] == f"You spent $200.00 on food in {L1} and $350.00 on food in {L2}, up $150.00 (75%)."
    assert r["data"]["category"] == "food" and "cut_back" not in r["data"]


def test_food_compared_and_where_to_cut_back(ask, spender):
    r = ask(spender, "How much did I spend on food compared to last month, and where should I cut back?")
    text = r["response"]
    assert text.startswith(f"You spent $200.00 on food in {L1} and $350.00 on food in {L2}, up $150.00")
    assert "Where to cut back: Biggest increases: Food up $150.00 ($200.00 to $350.00); " \
           "Entertainment up $120.00 ($0.00 to $120.00)." in text
    assert "Shopping" not in text.split("Where to cut back")[1].split("Food is over")[0]   # it went down
    assert "Food is over budget: $350.00 of $300.00." in text
    assert "Entertainment is at 80% of its $150.00 budget ($30.00 left)." in text
    cut = r["data"]["cut_back"]
    assert [c["category"] for c in cut["largest_increases"]] == ["Food", "Entertainment"]
    assert {b["category"] for b in cut["budgets_over_or_near_limit"]} == {"Food", "Entertainment"}


def test_comparison_without_category_still_totals_everything(ask, spender):
    r = ask(spender, "Compare last month vs this month")
    assert r["response"] == f"You spent $1300.00 in {L1} and $1550.00 in {L2}, up $250.00 (19%)."


def test_budget_status_includes_overall_and_singular_category(ask, spender):
    text = ask(spender, "Am I over budget?")["response"]
    assert "over budget in 1 category!" in text and "1 categories" not in text
    assert "Overall: 82% used, $350.00 left" in text
    assert "Overall Budget" not in text   # the overall budget is reported once, on its own line


def test_plural_categories(ask):
    uid = make_user([(THIS, "Food", "500.00"), (THIS, "Shopping", "90.00")],
                    [("Food", "100.00"), ("Shopping", "50.00")])
    assert "over budget in 2 categories!" in ask(uid, "Am I over budget?")["response"]


def test_overall_over_budget_and_on_track_cases(ask):
    over = make_user([(THIS, "Food", "250.00")], [("Food", "1000.00"), (None, "200.00")])
    text = ask(over, "Am I over budget?")["response"]
    assert "Overall: 125% used, $50.00 over" in text and "Great job" not in text

    fine = make_user([(THIS, "Food", "50.00")], [(None, "500.00")])
    text = ask(fine, "Am I over budget?")["response"]
    assert "Great job" in text and "Overall: 10% used, $450.00 left" in text
