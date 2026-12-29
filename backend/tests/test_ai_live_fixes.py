"""Fixes from the live test: category-aware month comparisons with "where to cut back" advice
computed from the data, the Overall line in budget status, and "1 category" / "2 categories"."""
import itertools
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

import auth
import budget_alerts
import mainmenu
from database import models
from database.database import SessionLocal

_n = itertools.count()
THIS = datetime.utcnow().replace(day=1, hour=12, minute=0, second=0, microsecond=0)
LAST = (THIS - timedelta(days=1)).replace(day=1)


def make_user(expenses, budgets, categories=("Food", "Shopping", "Entertainment", "Rent")):
    """expenses: [(month_start, category, amount)]; budgets: [(category or None, amount)]."""
    db = SessionLocal()
    try:
        u = models.User(name="T", email=f"live-fix-{next(_n)}@example.com", password="x")
        db.add(u)
        db.commit()
        cats = {}
        for name in categories:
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
    assert r["response"] == f"You spent $200.00 on Food in {L1} and $350.00 on Food in {L2}, up $150.00 (75%)."
    assert r["data"]["category"] == "Food" and "cut_back" not in r["data"]


def test_food_compared_and_where_to_cut_back(ask, spender):
    r = ask(spender, "How much did I spend on food compared to last month, and where should I cut back?")
    text = r["response"]
    assert text.startswith(f"You spent $200.00 on Food in {L1} and $350.00 on Food in {L2}, up $150.00")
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


# --- Category matched against the user's own categories; unknown categories; facts-only Haiku ---

def test_category_matched_against_users_own_names_case_insensitive(ask):
    uid = make_user([(LAST, "Groceries", "40.00"), (THIS, "Groceries", "60.00"), (THIS, "Rent", "900.00")],
                    [], categories=("Groceries", "Rent"))
    r = ask(uid, "how much did i spend on GROCERIES compared to last month?")
    assert r["response"] == f"You spent $40.00 on Groceries in {L1} and $60.00 on Groceries in {L2}, up $20.00 (50%)."


def test_category_that_does_not_exist(ask, spender):
    r = ask(spender, "How much did I spend on skydiving compared to last month, and where should I cut back?")
    assert r["execution_status"] == "failed"
    assert r["response"] == ("You don't have a category called \"skydiving\". "
                             "Your categories are: Entertainment, Food, Rent, Shopping.")
    assert "$" not in r["response"]   # no fallback to total spending


def test_cut_back_uses_haiku_with_only_the_computed_figures(ask, spender, monkeypatch):
    seen = {}

    def fake_reply(**kw):
        seen.update(kw)
        return "Food rose $150.00; trim Food and Entertainment."

    monkeypatch.setattr(mainmenu, "llm_enabled", lambda: True)
    monkeypatch.setattr(mainmenu, "generate_llm_reply", fake_reply)
    r = ask(spender, "How much did I spend on food compared to last month, and where should I cut back?")
    assert r["response"] == "Food rose $150.00; trim Food and Entertainment."
    assert seen["facts_only"] is True and seen["financial_context"] is None
    cut = seen["computed"]["data"]["cut_back"]
    assert [c["category"] for c in cut["largest_increases"]] == ["Food", "Entertainment"]


def test_cut_back_falls_back_to_rule_based_text_when_model_fails(ask, spender, monkeypatch):
    monkeypatch.setattr(mainmenu, "llm_enabled", lambda: True)
    monkeypatch.setattr(mainmenu, "generate_llm_reply", lambda **kw: None)
    text = ask(spender, "How much did I spend on food compared to last month, and where should I cut back?")["response"]
    assert "Where to cut back: Biggest increases: Food up $150.00" in text


# --- Budget status: one shared summary for the dashboard and the assistant ---

@pytest.fixture
def get(ask):
    who = {}
    mainmenu.app.dependency_overrides[auth.get_current_user] = lambda: dict(who)
    with TestClient(mainmenu.app) as client:
        def _get(user_id, path):
            who["user_id"] = user_id
            r = client.get(path)
            assert r.status_code == 200, r.text
            return r.json()
        yield _get


def test_dashboard_alerts_and_assistant_agree_with_overall(ask, get, spender):
    alerts = get(spender, "/budgets/alerts")
    assert alerts["overall"]["message"] == "Overall: 82% used, $350.00 left"
    assert alerts["overall"]["level"] == "warning"
    text = ask(spender, "Am I over budget?")["response"]
    for a in alerts["alerts"]:
        assert a["message"].split(" - ", 1)[1] in text   # same figures, same words
    assert [a["level"] for a in alerts["alerts"]] == ["over", "warning"]
    assert "Overall: 82% used, $350.00 left" in text


def test_budget_status_without_overall_budget(ask, get):
    uid = make_user([(THIS, "Food", "50.00")], [("Food", "200.00")])
    alerts = get(uid, "/budgets/alerts")
    assert alerts == {"alerts": [], "overall": None}
    text = ask(uid, "Am I over budget?")["response"]
    assert "Great job" in text and "Food: 25% used, $150.00 remaining" in text and "Overall" not in text


def test_pluralize():
    p = budget_alerts.pluralize
    assert (p(1, "category"), p(2, "category"), p(0, "category")) == ("1 category", "2 categories", "0 categories")
    assert (p(1, "month"), p(5, "month"), p(2, "unusual transaction")) == ("1 month", "5 months", "2 unusual transactions")
    assert (p(3, "day"), p(2, "match"), p(2, "person", "people")) == ("3 days", "2 matches", "2 people")
