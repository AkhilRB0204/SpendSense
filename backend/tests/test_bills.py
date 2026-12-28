"""Recurring bills: frequency math (month-end dates), mark-as-paid, detection rule,
budget/forecast totals with bills, edits/deletes, and per-user isolation."""
import itertools
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace as NS

import pytest
from fastapi.testclient import TestClient

import auth
import bills
import mainmenu
from ai import processor
from ai.schemas import IntentType, ParsedIntent
from database import models
from database.database import SessionLocal


# ------------------------------------------------------------ frequency math

def _chain(start, freq, n, anchor=None):
    out, d = [start], start
    for _ in range(n):
        d = bills.advance(d, freq, anchor or start.day)
        out.append(d)
    return out


def test_monthly_31st_clamps_and_comes_back():
    assert _chain(date(2026, 1, 31), "monthly", 6) == [
        date(2026, 1, 31), date(2026, 2, 28), date(2026, 3, 31), date(2026, 4, 30),
        date(2026, 5, 31), date(2026, 6, 30), date(2026, 7, 31)]


def test_monthly_leap_february():
    assert _chain(date(2028, 1, 31), "monthly", 2) == [date(2028, 1, 31), date(2028, 2, 29), date(2028, 3, 31)]
    assert _chain(date(2026, 1, 29), "monthly", 2) == [date(2026, 1, 29), date(2026, 2, 28), date(2026, 3, 29)]
    assert _chain(date(2026, 1, 30), "monthly", 2) == [date(2026, 1, 30), date(2026, 2, 28), date(2026, 3, 30)]


def test_monthly_december_rolls_year_and_normal_days_unchanged():
    assert _chain(date(2026, 11, 15), "monthly", 3) == [
        date(2026, 11, 15), date(2026, 12, 15), date(2027, 1, 15), date(2027, 2, 15)]


def test_yearly_feb_29():
    assert _chain(date(2028, 2, 29), "yearly", 4) == [
        date(2028, 2, 29), date(2029, 2, 28), date(2030, 2, 28), date(2031, 2, 28), date(2032, 2, 29)]


def test_weekly_crosses_month_and_year():
    assert _chain(date(2026, 12, 24), "weekly", 2) == [date(2026, 12, 24), date(2026, 12, 31), date(2027, 1, 7)]


def test_occurrences_window():
    b = NS(next_due_date=date(2026, 1, 31), frequency="monthly", anchor_day=31)
    assert bills.occurrences(b, date(2026, 2, 1), date(2026, 5, 1)) == [
        date(2026, 2, 28), date(2026, 3, 31), date(2026, 4, 30)]
    w = NS(next_due_date=date(2026, 3, 2), frequency="weekly", anchor_day=2)
    assert len(bills.occurrences(w, date(2026, 3, 1), date(2026, 4, 1))) == 5


def test_unknown_frequency():
    with pytest.raises(ValueError):
        bills.advance(date(2026, 1, 1), "daily", 1)


# ------------------------------------------------------------ detection rule

TODAY = date(2026, 6, 20)


def _exp(desc, amount, d, cat=1):
    return NS(description=desc, amount=Decimal(str(amount)), expense_date=datetime.combine(d, datetime.min.time()),
              category_id=cat)


def _monthly(desc, amounts, last=date(2026, 6, 5)):
    ds = [last]
    for _ in amounts[1:]:
        ds.insert(0, bills._clamp(ds[0].year - (ds[0].month == 1), 12 if ds[0].month == 1 else ds[0].month - 1, last.day))
    return [_exp(f"{desc} {i}", a, d) for i, (a, d) in enumerate(zip(amounts, ds))]


def test_detects_monthly_with_varying_reference_numbers():
    s = bills.detect_recurring(_monthly("NETFLIX.COM #88", [15.49, 15.49, 15.99]), today=TODAY)
    assert len(s) == 1
    assert (s[0]["frequency"], s[0]["amount"], s[0]["next_due_date"], s[0]["occurrences"]) == \
        ("monthly", Decimal("15.99"), date(2026, 7, 5), 3)


def test_detects_weekly_and_yearly():
    weekly = [_exp("Gym class", 20, TODAY - timedelta(days=7 * i)) for i in range(4)]
    yearly = [_exp("Domain renewal", 12, date(y, 3, 1)) for y in (2024, 2025, 2026)]
    found = {s["name"]: s for s in bills.detect_recurring(weekly + yearly, today=TODAY)}
    assert found["Gym class"]["frequency"] == "weekly" and found["Gym class"]["next_due_date"] == TODAY + timedelta(days=7)
    assert found["Domain renewal"]["frequency"] == "yearly" and found["Domain renewal"]["next_due_date"] == date(2027, 3, 1)


def test_detects_month_end_series_and_keeps_31st():
    rows = [_exp("RENT", 1500, d) for d in (date(2026, 3, 31), date(2026, 4, 30), date(2026, 5, 31))]
    s = bills.detect_recurring(rows, today=date(2026, 6, 10))
    assert s[0]["frequency"] == "monthly" and s[0]["next_due_date"] == date(2026, 6, 30)
    s = bills.detect_recurring(rows[:2] + [_exp("RENT", 1500, date(2026, 5, 31))], today=date(2026, 7, 2))
    assert s[0]["next_due_date"] == date(2026, 7, 31)   # back on the 31st after June 30


@pytest.mark.parametrize("rows,why", [
    (_monthly("Spotify", [9.99, 9.99]), "only 2 charges"),
    ([_exp("Coffee", 4, TODAY - timedelta(days=d)) for d in (0, 3, 17, 40)], "irregular gaps"),
    (_monthly("Electric", [60, 95, 140]), "amount varies more than 10%"),
    (_monthly("Hulu", [7.99] * 3, last=TODAY - timedelta(days=90)), "stopped (stale)"),
    ([_exp("Mixed", 10, TODAY - timedelta(days=d)) for d in (0, 7, 37, 67)], "mixed weekly/monthly gaps"),
])
def test_rejects_non_recurring(rows, why):
    assert bills.detect_recurring(rows, today=TODAY) == [], why


def test_skips_series_that_already_has_a_bill():
    rows = _monthly("NETFLIX.COM", [15.49] * 3)
    assert bills.detect_recurring(rows, existing_bill_names=["netflix.com"], today=TODAY) == []


def test_amount_within_10_percent_is_similar():
    assert bills.detect_recurring(_monthly("Water", [50, 54, 46]), today=TODAY)


# ------------------------------------------------------------ API fixtures

_n = itertools.count()


def _user(db, cats=("Rent", "Food", "Entertainment")):
    u = models.User(name="u", email=f"bills-{next(_n)}@example.com", password="x")
    db.add(u)
    db.commit()
    ids = {}
    for name in cats:
        c = models.Category(name=name, user_id=u.user_id)
        db.add(c)
        db.commit()
        ids[name] = c.category_id
    return u.user_id, ids


@pytest.fixture
def env():
    db = SessionLocal()
    alice = _user(db)
    bob = _user(db)
    who = {"user_id": alice[0]}
    mainmenu.app.dependency_overrides[auth.get_current_user] = lambda: dict(who)
    with TestClient(mainmenu.app) as client:
        def as_(user):
            who["user_id"] = user[0]
            return client
        yield NS(client=client, as_=as_, alice=alice, bob=bob, db=db)
    mainmenu.app.dependency_overrides.clear()
    db.close()


def _bill(client, cats, **kw):
    body = {"name": "Rent", "amount": 1500, "category_id": cats["Rent"], "frequency": "monthly",
            "next_due_date": bills.utc_today().isoformat()} | kw
    r = client.post("/bills", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def _expenses(user_id):
    db = SessionLocal()
    try:
        return db.query(models.Expense).filter(models.Expense.user_id == user_id).order_by(models.Expense.expense_id).all()
    finally:
        db.close()


# ------------------------------------------------------------ validation

@pytest.mark.parametrize("bad", [
    {"amount": 0}, {"amount": -5}, {"amount": 1000000.01}, {"amount": 12.345},
    {"frequency": "daily"}, {"name": "   "}, {"name": "x" * 101},
    {"next_due_date": "not a date"}, {"next_due_date": "1999-12-31"}, {"user_id": 999},
])
def test_create_validation(env, bad):
    c = env.as_(env.alice)
    body = {"name": "Rent", "amount": 1500, "category_id": env.alice[1]["Rent"], "frequency": "monthly",
            "next_due_date": "2026-01-31"} | bad
    assert c.post("/bills", json=body).status_code == 422


def test_create_accepts_mm_dd_yyyy_and_stores_exact_cents(env):
    c = env.as_(env.alice)
    b = _bill(c, env.alice[1], next_due_date="01/31/2026", amount="1499.99")
    assert b["next_due_date"] == "2026-01-31" and b["amount"] == 1499.99
    row = env.db.get(models.RecurringBill, b["bill_id"])
    assert row.amount == Decimal("1499.99") and row.anchor_day == 31


# ------------------------------------------------------------ upcoming

def test_upcoming_next_30_days_with_total(env):
    c = env.as_(env.alice)
    today = bills.utc_today()
    cats = env.alice[1]
    _bill(c, cats, name="Rent", amount=1500, next_due_date=(today + timedelta(days=3)).isoformat())
    _bill(c, cats, name="Gym", amount=10, frequency="weekly", category_id=cats["Food"],
          next_due_date=today.isoformat())                                         # 5 occurrences: +0,7,14,21,28
    _bill(c, cats, name="Overdue", amount=5, next_due_date=(today - timedelta(days=2)).isoformat())
    _bill(c, cats, name="Later", amount=99, next_due_date=(today + timedelta(days=31)).isoformat())
    _bill(c, cats, name="Paused", amount=77, next_due_date=today.isoformat(), is_active=False)

    up = c.get("/bills/upcoming").json()
    names = [b["name"] for b in up["bills"]]
    assert names.count("Gym") == 5 and "Later" not in names and "Paused" not in names
    # Overdue monthly bill: the unpaid overdue one plus next month's (26-29 days out) are both due
    od = [b for b in up["bills"] if b["name"] == "Overdue"]
    assert [(b["overdue"], b["is_next"]) for b in od] == [(True, True), (False, False)]
    assert up["total"] == 1500 + 5 * 10 + 2 * 5


# ------------------------------------------------------------ mark as paid

def test_pay_creates_expense_and_advances_month_end(env):
    c = env.as_(env.alice)
    b = _bill(c, env.alice[1], name="Rent", amount=1500, next_due_date="2026-01-31")

    r = c.post(f"/bills/{b['bill_id']}/pay", json={"due_date": "2026-01-31", "paid_on": "2026-01-30"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["bill"]["next_due_date"] == "2026-02-28"
    e = body["expense"]
    assert (e["amount"], e["description"], e["category_id"], e["expense_date"][:10]) == \
        (1500.0, "Rent", env.alice[1]["Rent"], "2026-01-30")

    r = c.post(f"/bills/{b['bill_id']}/pay", json={"due_date": "2026-02-28"})
    assert r.json()["bill"]["next_due_date"] == "2026-03-31"   # back to the 31st
    assert r.json()["expense"]["expense_date"][:10] == bills.utc_today().isoformat()  # default: today
    assert len(_expenses(env.alice[0])) == 2


def test_pay_twice_for_same_due_date_is_refused(env):
    c = env.as_(env.alice)
    b = _bill(c, env.alice[1], next_due_date="2026-05-10")
    assert c.post(f"/bills/{b['bill_id']}/pay", json={"due_date": "2026-05-10"}).status_code == 200
    r = c.post(f"/bills/{b['bill_id']}/pay", json={"due_date": "2026-05-10"})
    assert r.status_code == 409 and "2026-06-10" in r.text
    assert len(_expenses(env.alice[0])) == 1


def test_paused_bill_cannot_be_paid_and_resumes(env):
    c = env.as_(env.alice)
    b = _bill(c, env.alice[1], is_active=False, next_due_date="2026-05-10")
    assert c.post(f"/bills/{b['bill_id']}/pay").status_code == 409
    assert _expenses(env.alice[0]) == []
    c.put(f"/bills/{b['bill_id']}", json={"is_active": True})
    assert c.post(f"/bills/{b['bill_id']}/pay").status_code == 200


def test_edit_amount_affects_future_payments_only(env):
    c = env.as_(env.alice)
    b = _bill(c, env.alice[1], amount=1500, next_due_date="2026-01-31")
    c.post(f"/bills/{b['bill_id']}/pay")
    r = c.put(f"/bills/{b['bill_id']}", json={"amount": 1600})
    assert r.json()["amount"] == 1600 and r.json()["next_due_date"] == "2026-02-28"
    c.post(f"/bills/{b['bill_id']}/pay")
    assert [e.amount for e in _expenses(env.alice[0])] == [Decimal("1500.00"), Decimal("1600.00")]


def test_edit_due_date_resets_anchor_day(env):
    c = env.as_(env.alice)
    b = _bill(c, env.alice[1], next_due_date="2026-01-31")
    c.put(f"/bills/{b['bill_id']}", json={"next_due_date": "2026-02-15"})
    assert c.post(f"/bills/{b['bill_id']}/pay").json()["bill"]["next_due_date"] == "2026-03-15"


@pytest.mark.parametrize("bad", [{"amount": 0}, {"amount": None}, {"frequency": "hourly"}, {"user_id": 1}])
def test_update_validation(env, bad):
    c = env.as_(env.alice)
    b = _bill(c, env.alice[1])
    assert c.put(f"/bills/{b['bill_id']}", json=bad).status_code == 422


def test_delete_bill_keeps_past_expenses(env):
    c = env.as_(env.alice)
    b = _bill(c, env.alice[1], next_due_date="2026-01-31")
    c.post(f"/bills/{b['bill_id']}/pay")
    assert c.delete(f"/bills/{b['bill_id']}").status_code == 200
    assert c.get("/bills").json() == []
    assert [e.description for e in _expenses(env.alice[0])] == ["Rent"]


def test_category_with_bill_cannot_be_deleted(env):
    c = env.as_(env.alice)
    _bill(c, env.alice[1], category_id=env.alice[1]["Entertainment"])
    r = c.delete(f"/categories/{env.alice[1]['Entertainment']}")
    assert r.status_code == 400 and "bills" in r.text


# ------------------------------------------------------------ suggestions

def test_suggestions_endpoint_never_creates_bills(env):
    c = env.as_(env.alice)
    today = bills.utc_today()
    for months_ago in (2, 1, 0):
        d = processor._month_start(today, -months_ago)
        env.db.add(models.Expense(user_id=env.alice[0], category_id=env.alice[1]["Entertainment"],
                                  amount=Decimal("15.49"), description="NETFLIX.COM",
                                  expense_date=datetime.combine(d, datetime.min.time())))
    env.db.commit()
    s = c.get("/bills/suggestions").json()
    assert [(x["name"], x["frequency"], x["category_id"]) for x in s] == \
        [("NETFLIX.COM", "monthly", env.alice[1]["Entertainment"])]
    assert c.get("/bills").json() == []
    # Confirming = creating it; then it's no longer suggested
    _bill(c, env.alice[1], name=s[0]["name"], amount=s[0]["amount"], category_id=s[0]["category_id"],
          next_due_date=s[0]["next_due_date"])
    assert c.get("/bills/suggestions").json() == []
    # Bob doesn't get suggestions from Alice's history
    assert env.as_(env.bob).get("/bills/suggestions").json() == []


# ------------------------------------------------------------ budgets & forecast

def _budget(client, amount, category_id=None):
    r = client.post("/budgets", json={"category_id": category_id, "amount": amount, "period": "monthly"})
    assert r.status_code == 200, r.text
    return r.json()


def test_budget_status_includes_upcoming_bills(env):
    c = env.as_(env.alice)
    cats = env.alice[1]
    today = bills.utc_today()
    c.post("/expenses", json={"category_id": cats["Food"], "amount": 300, "description": "groceries",
                              "created_at": today.isoformat()})
    _budget(c, 400, cats["Food"])
    _budget(c, 2000)  # overall
    _bill(c, cats, name="Meal kit", amount=150, category_id=cats["Food"], next_due_date=today.isoformat())
    _bill(c, cats, name="Rent", amount=1500, next_due_date=today.isoformat())
    _bill(c, cats, name="Paused kit", amount=999, category_id=cats["Food"], next_due_date=today.isoformat(),
          is_active=False)
    _bill(c, cats, name="Next month", amount=999, category_id=cats["Food"],
          next_due_date=processor._month_start(today, 1).isoformat())

    st = {s["category_name"]: s for s in c.get("/budgets/status").json()}
    food, overall = st["Food"], st["Overall Budget"]
    assert (food["spent_amount"], food["upcoming_bills"], food["projected_amount"]) == (300, 150, 450)
    assert food["is_over_budget"] is False and food["projected_over_budget"] is True
    assert (overall["upcoming_bills"], overall["projected_amount"], overall["projected_over_budget"]) == (1650, 1950, False)

    # The AI budget check reports it from these numbers (the LLM only rephrases this)
    db = SessionLocal()
    try:
        res = processor.check_budget_alerts(db, env.alice[0])
    finally:
        db.close()
    going = res.data["going_over_with_bills"]
    assert [(g["category"], float(g["projected"]), float(g["over_by"])) for g in going] == [("Food", 450.0, 50.0)]
    assert "Food: $300.00 spent + $150.00 in upcoming bills = $450.00" in res.response


def test_paying_a_bill_moves_it_from_upcoming_to_spent(env):
    c = env.as_(env.alice)
    cats = env.alice[1]
    today = bills.utc_today()
    _budget(c, 1000, cats["Rent"])
    b = _bill(c, cats, amount=900, next_due_date=today.isoformat())
    before = c.get("/budgets/status").json()[0]
    c.post(f"/bills/{b['bill_id']}/pay")
    after = c.get("/budgets/status").json()[0]
    assert (before["spent_amount"], before["upcoming_bills"]) == (0, 900)
    assert (after["spent_amount"], after["upcoming_bills"], after["projected_amount"]) == (900, 0, 900)


def test_forecast_scheduled_bills_and_floor(env):
    c = env.as_(env.alice)
    cats = env.alice[1]
    today = bills.utc_today()
    # 4 months of small history so the trend forecast is ~10/month
    for m in range(4, 0, -1):
        env.db.add(models.Expense(user_id=env.alice[0], category_id=cats["Food"], amount=Decimal("10"),
                                  description=f"snack {m}",
                                  expense_date=datetime.combine(processor._month_start(today, -m), datetime.min.time())))
    env.db.commit()
    _bill(c, cats, amount=1500, next_due_date=today.isoformat())                          # monthly rent
    _bill(c, cats, name="Insurance", amount=600, frequency="yearly",
          next_due_date=processor._month_start(today, 2).isoformat())

    db = SessionLocal()
    try:
        known = processor.scheduled_bills(db, env.alice[0], 3)
        res = processor.forecast_spending(ParsedIntent(intent=IntentType.forecast), db, env.alice[0])
    finally:
        db.close()
    assert known["this_month_bills"] == 1500 and known["this_month_minimum"] == 1500
    assert known["bills_by_month"] == [1500.0, 2100.0, 1500.0]
    assert res.data["forecasts"] == [1500.0, 2100.0, 1500.0]   # never below known bills
    assert "$1500.00 in bills still due" in res.response
    # Bob's figures don't include Alice's bills
    db = SessionLocal()
    try:
        assert processor.scheduled_bills(db, env.bob[0], 3)["bills_by_month"] == [0.0, 0.0, 0.0]
    finally:
        db.close()


# ------------------------------------------------------------ isolation

def test_one_user_cannot_see_edit_pay_or_delete_anothers_bill(env):
    alice_bill = _bill(env.as_(env.alice), env.alice[1], next_due_date=bills.utc_today().isoformat())
    bid = alice_bill["bill_id"]
    c = env.as_(env.bob)
    assert c.get("/bills").json() == []
    assert c.get("/bills/upcoming").json()["bills"] == []
    assert c.put(f"/bills/{bid}", json={"amount": 1}).status_code == 404
    assert c.post(f"/bills/{bid}/pay").status_code == 404
    assert c.delete(f"/bills/{bid}").status_code == 404
    # Bob can't attach his bill to Alice's category, nor move his bill into it
    assert c.post("/bills", json={"name": "x", "amount": 1, "category_id": env.alice[1]["Rent"],
                                  "frequency": "monthly", "next_due_date": "2026-01-01"}).status_code == 404
    mine = _bill(c, env.bob[1])
    assert c.put(f"/bills/{mine['bill_id']}", json={"category_id": env.alice[1]["Rent"]}).status_code == 404
    # Alice's bill and expenses are untouched
    a = env.as_(env.alice).get("/bills").json()
    assert a == [alice_bill] and _expenses(env.alice[0]) == []
