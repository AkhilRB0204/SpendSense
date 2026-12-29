"""Savings goals: progress (SUM of contributions, never stored), the forecast (reached, ahead,
on track, behind, target date passed, no monthly figure), per-user isolation, validation,
redaction, guest sample goal, and the assistant answer (rule-based and Haiku-phrased)."""
import itertools
from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

import auth
import bills
import goals
import guest
import mainmenu
from ai.parser import parse_intent
from ai.schemas import IntentType
from database import models
from database.database import SessionLocal

_n = itertools.count()
TODAY = bills.utc_today()


def months(n):
    return goals.add_months(TODAY, n)


def make_user(monthly=None):
    db = SessionLocal()
    try:
        u = models.User(name="G", email=f"goals-{next(_n)}@example.com", password="x",
                        monthly_savings=Decimal(monthly) if monthly else None)
        db.add(u)
        db.commit()
        return u.user_id
    finally:
        db.close()


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(mainmenu, "llm_enabled", lambda: False)
    mainmenu.limiter.enabled = False
    who = {}
    mainmenu.app.dependency_overrides[auth.get_current_user] = lambda: dict(who)
    with TestClient(mainmenu.app) as client:
        def as_(user_id):
            who["user_id"] = user_id
            return client
        yield as_
    mainmenu.app.dependency_overrides.clear()
    mainmenu.limiter.enabled = True


def new_goal(c, name="Trip", target="1000.00", target_date=None, **extra):
    r = c.post("/goals", json={"name": name, "target_amount": target,
                               "target_date": (target_date or months(12)).isoformat(), **extra})
    assert r.status_code == 201, r.text
    return r.json()


def contribute(c, goal_id, amount, on=None, note=None):
    body = {"amount": amount, **({"contributed_on": on.isoformat()} if on else {}), **({"note": note} if note else {})}
    r = c.post(f"/goals/{goal_id}/contributions", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def goal(c, goal_id):
    r = c.get(f"/goals/{goal_id}")
    assert r.status_code == 200, r.text
    return r.json()


# ------------------------------------------------------------ progress

def test_progress_is_the_sum_of_contributions_through_add_edit_delete(api):
    c = api(make_user())
    g = new_goal(c, target="1000.00")
    assert (g["saved"], g["remaining"], g["percent"]) == (0, 1000, 0)
    a = contribute(c, g["goal_id"], "250.10")
    b = contribute(c, g["goal_id"], "99.90", on=TODAY, note="birthday money")
    assert (goal(c, g["goal_id"])["saved"], goal(c, g["goal_id"])["percent"]) == (350.0, 35.0)

    r = c.put(f"/goals/{g['goal_id']}/contributions/{a['contribution_id']}", json={"amount": "400.10"})
    assert r.status_code == 200 and r.json()["amount"] == 400.10
    assert goal(c, g["goal_id"])["saved"] == 500.0

    assert c.delete(f"/goals/{g['goal_id']}/contributions/{b['contribution_id']}").status_code == 204
    detail = goal(c, g["goal_id"])
    assert detail["saved"] == 400.10 and detail["remaining"] == 599.90
    assert [x["contribution_id"] for x in detail["contributions"]] == [a["contribution_id"]]


def test_no_saved_amount_column_exists():
    assert "amount_saved" not in models.SavingsGoal.__table__.columns
    assert "saved" not in models.SavingsGoal.__table__.columns


def test_saving_past_the_target_is_reached(api):
    c = api(make_user(monthly="100.00"))
    g = new_goal(c, target="500.00")
    contribute(c, g["goal_id"], "600.00")
    got = goal(c, g["goal_id"])
    assert got["remaining"] == 0 and got["percent"] == 120.0
    assert got["forecast"]["status"] == "reached"
    assert got["forecast"]["sentence"] == "You've reached your $500.00 target for Trip ($600.00 saved)."


# ------------------------------------------------------------ forecast

class G:  # stand-in goal row for the pure forecast function
    def __init__(self, gid, target, target_date, name="Goal"):
        self.goal_id, self.name, self.target_amount, self.target_date = gid, name, Decimal(target), target_date
        self.created_at = self.updated_at = None


D = date(2026, 1, 15)


def fc(rows, monthly, today=D):
    return goals.forecast_goals([(G(i, t, d), Decimal(s)) for i, (t, d, s) in enumerate(rows)],
                                Decimal(monthly) if monthly else None, today)


def test_forecast_ahead():
    f = fc([("1000", date(2026, 12, 31), "400")], "200")[0]["forecast"]   # 600 left / 200 = 3 months
    assert f["status"] == "ahead" and f["projected_date"] == date(2026, 4, 15)
    assert f["sentence"] == ("At $200.00 a month, you'd reach $1,000.00 for Goal by about April 2026, "
                             "ahead of your December 2026 target.")


def test_forecast_on_track():
    f = fc([("1000", date(2026, 4, 30), "400")], "200")[0]["forecast"]    # projected Apr 15, target Apr 30
    assert f["status"] == "on_track" and f["projected_date"] == date(2026, 4, 15)
    assert "on track for your April 2026 target." in f["sentence"]


def test_forecast_behind_with_required_monthly():
    f = fc([("1000", date(2026, 3, 20), "400")], "200")[0]["forecast"]    # needs Apr 15, target Mar 20
    assert f["status"] == "behind" and f["projected_date"] == date(2026, 4, 15)
    assert f["required_monthly"] == Decimal("300.00")                     # 600 over 2 whole months
    assert f["sentence"].endswith("behind your March 2026 target; it would take about $300.00 a month "
                                  "for this goal alone to make it.")


def test_forecast_target_date_passed():
    with_monthly = fc([("1000", date(2025, 12, 31), "250")], "250")[0]["forecast"]
    assert with_monthly["status"] == "target_date_passed" and with_monthly["projected_date"] == date(2026, 4, 15)
    assert with_monthly["sentence"] == ("The December 31, 2025 target date for Goal has passed with $750.00 of "
                                        "$1,000.00 still to go; at $250.00 a month you'd reach it by about April 2026.")
    without = fc([("1000", date(2025, 12, 31), "250")], None)[0]["forecast"]
    assert without["status"] == "target_date_passed" and without["projected_date"] is None
    assert without["sentence"].endswith("still to go.")


def test_forecast_without_monthly_figure():
    f = fc([("1000", date(2026, 12, 31), "100")], None)[0]["forecast"]
    assert f["status"] == "no_forecast" and f["projected_date"] is None
    assert "set how much you can save per month" in f["sentence"]


def test_monthly_figure_goes_to_the_soonest_goal_first():
    out = fc([("600", date(2026, 4, 30), "0"),       # 3 months on its own
              ("600", date(2026, 6, 30), "0"),       # waits for the first: 6 months in total
              ("100", date(2026, 3, 1), "100")],     # reached: takes nothing
             "200")
    assert [o["forecast"]["projected_date"] for o in out[:2]] == [date(2026, 4, 15), date(2026, 7, 15)]
    assert [o["forecast"]["status"] for o in out] == ["on_track", "behind", "reached"]
    assert "after funding earlier goals" in out[1]["forecast"]["sentence"]
    assert "after funding earlier goals" not in out[0]["forecast"]["sentence"]


def test_forecasts_are_labelled_estimates_and_ordered_by_target_date(api):
    uid = make_user(monthly="100.00")
    c = api(uid)
    late = new_goal(c, name="Car", target_date=months(24))
    soon = new_goal(c, name="Laptop", target="300.00", target_date=months(6))
    listed = c.get("/goals").json()
    assert [g["goal_id"] for g in listed] == [soon["goal_id"], late["goal_id"]]
    assert all(g["forecast"]["is_estimate"] for g in listed)
    s = c.get("/goals/summary").json()
    assert s["count"] == 2 and s["total_target"] == 1300 and s["next_goal"]["name"] == "Laptop"
    assert s["disclaimer"] == "These are estimates, not financial advice."


def test_monthly_savings_setting(api):
    c = api(make_user())
    assert c.get("/users/me/savings-settings").json() == {"monthly_savings": None}
    g = new_goal(c)
    assert goal(c, g["goal_id"])["forecast"]["status"] == "no_forecast"
    assert c.put("/users/me/savings-settings", json={"monthly_savings": "250.00"}).json() == {"monthly_savings": 250.0}
    assert goal(c, g["goal_id"])["forecast"]["status"] in {"ahead", "on_track"}
    assert c.put("/users/me/savings-settings", json={"monthly_savings": None}).json() == {"monthly_savings": None}
    for bad in ("0", "-5", "1000000.01", "1.234"):
        assert c.put("/users/me/savings-settings", json={"monthly_savings": bad}).status_code == 422


# ------------------------------------------------------------ isolation

def test_other_users_goals_and_contributions_are_404(api):
    alice, bob = make_user(), make_user()
    a = api(alice)
    g = new_goal(a, name="Alice's goal")
    k = contribute(a, g["goal_id"], "10.00")
    gid, cid = g["goal_id"], k["contribution_id"]

    b = api(bob)
    assert b.get("/goals").json() == []
    assert b.get("/goals/summary").json()["count"] == 0
    assert b.get(f"/goals/{gid}").status_code == 404
    assert b.put(f"/goals/{gid}", json={"name": "mine"}).status_code == 404
    assert b.delete(f"/goals/{gid}").status_code == 404
    assert b.post(f"/goals/{gid}/contributions", json={"amount": "5.00"}).status_code == 404
    assert b.put(f"/goals/{gid}/contributions/{cid}", json={"amount": "1.00"}).status_code == 404
    assert b.delete(f"/goals/{gid}/contributions/{cid}").status_code == 404
    # Bob's own goal can't reach Alice's contribution either
    bg = new_goal(b)
    assert b.put(f"/goals/{bg['goal_id']}/contributions/{cid}", json={"amount": "1.00"}).status_code == 404
    assert b.delete(f"/goals/{bg['goal_id']}/contributions/{cid}").status_code == 404

    a = api(alice)
    got = goal(a, gid)
    assert got["name"] == "Alice's goal" and got["saved"] == 10.0


def test_client_cannot_set_user_id_or_saved(api):
    c = api(make_user())
    for extra in ({"user_id": 1}, {"saved": 500}, {"amount_saved": 500}):
        r = c.post("/goals", json={"name": "x", "target_amount": "10.00",
                                   "target_date": months(3).isoformat(), **extra})
        assert r.status_code == 422


def test_deleted_goal_is_gone_with_its_contributions(api):
    c = api(make_user())
    g = new_goal(c)
    k = contribute(c, g["goal_id"], "10.00")
    assert c.delete(f"/goals/{g['goal_id']}").status_code == 204
    assert c.get(f"/goals/{g['goal_id']}").status_code == 404
    assert c.get("/goals").json() == []
    assert c.delete(f"/goals/{g['goal_id']}/contributions/{k['contribution_id']}").status_code == 404


# ------------------------------------------------------------ validation and redaction

@pytest.mark.parametrize("body,msg", [
    ({"target_amount": "0"}, "greater than 0"),
    ({"target_amount": "-10"}, "greater than 0"),
    ({"target_amount": "1000000.01"}, "at most 1,000,000.00"),
    ({"target_amount": "10.001"}, "2 decimal"),
    ({"name": "   "}, "Name is required"),
    ({"name": "x" * 101}, "at most 100"),
    ({"target_date": "not a date"}, ""),
    ({"target_date": TODAY.isoformat()}, "in the future"),
    ({"target_date": "2200-01-01"}, "between 1900 and 2100"),
])
def test_goal_validation(api, body, msg):
    c = api(make_user())
    payload = {"name": "Trip", "target_amount": "100.00", "target_date": months(3).isoformat(), **body}
    r = c.post("/goals", json=payload)
    assert r.status_code == 422 and msg in r.text


@pytest.mark.parametrize("body,msg", [
    ({"amount": "0"}, "greater than 0"),
    ({"amount": "-1"}, "greater than 0"),
    ({"amount": "1000000.01"}, "at most 1,000,000.00"),
    ({"amount": "1.005"}, "2 decimal"),
    ({"amount": "5", "contributed_on": goals.add_months(TODAY, 1).isoformat()}, "can't be in the future"),
    ({"amount": "5", "contributed_on": "1800-01-01"}, "between 1900 and 2100"),
    ({"amount": "5", "note": "n" * 256}, "at most 255"),
])
def test_contribution_validation(api, body, msg):
    c = api(make_user())
    g = new_goal(c)
    r = c.post(f"/goals/{g['goal_id']}/contributions", json=body)
    assert r.status_code == 422 and msg in r.text


def test_edit_can_keep_a_past_target_date_but_not_null_fields(api):
    c = api(make_user())
    g = new_goal(c)
    r = c.put(f"/goals/{g['goal_id']}", json={"target_date": "2020-01-01"})
    assert r.status_code == 200 and r.json()["forecast"]["status"] == "target_date_passed"
    assert c.put(f"/goals/{g['goal_id']}", json={"target_amount": None}).status_code == 422


def test_goal_names_and_notes_are_redacted(api):
    c = api(make_user())
    g = new_goal(c, name="Pay off card 4111 1111 1111 1111")
    assert "4111 1111 1111 1111" not in g["name"] and g["name"].endswith("1111")
    k = contribute(c, g["goal_id"], "10.00", note="from acct 123456789012\x07 transfer")
    assert "123456789012" not in k["note"] and "\x07" not in k["note"]
    r = c.put(f"/goals/{g['goal_id']}/contributions/{k['contribution_id']}", json={"note": "IBAN GB29NWBK60161331926819"})
    assert "GB29NWBK60161331926819" not in r.json()["note"]
    db = SessionLocal()
    try:   # only the masked text is stored
        stored = db.get(models.GoalContribution, k["contribution_id"])
        assert "GB29NWBK60161331926819" not in stored.note
        assert "4111 1111 1111 1111" not in db.get(models.SavingsGoal, g["goal_id"]).name
    finally:
        db.close()


# ------------------------------------------------------------ guests

def test_guest_gets_one_sample_goal_and_cleanup_removes_it():
    db = SessionLocal()
    try:
        u = guest.create_guest(db)
        uid, expires = u.user_id, u.guest_expires_at
        s = goals.summary(db, uid)
        assert s["count"] == 1 and s["goals"][0]["name"] == "Emergency fund"
        assert s["monthly_savings"] == Decimal("300.00") and s["total_saved"] == Decimal("700.00")
        assert s["goals"][0]["forecast"]["status"] == "on_track"
        guest.cleanup_expired_guests(db, now=expires)
        assert db.query(models.SavingsGoal).filter(models.SavingsGoal.user_id == uid).count() == 0
        assert db.query(models.GoalContribution).filter(models.GoalContribution.user_id == uid).count() == 0
    finally:
        db.close()


# ------------------------------------------------------------ assistant

@pytest.mark.parametrize("q", ["Am I on track for my goals?", "How are my savings goals doing?",
                               "When will I reach my goal?", "am i behind on my savings goal",
                               "what's the progress on my goals"])
def test_goal_progress_questions_route_to_goal_status(q):
    assert parse_intent(q).intent == IntentType.goal_status


def test_mentioning_a_goal_is_still_a_spending_question():
    p = parse_intent("My goal is to spend less on food, how did I do this month?")
    assert p.intent == IntentType.monthly_total and p.category == "food"
    assert p.time is not None and p.time.month is not None
    assert parse_intent("am i on track with my budget").intent == IntentType.budget_check


def ask(c, q):
    r = c.post("/ai/query", json={"query": q})
    assert r.status_code == 200, r.text
    return r.json()


def test_assistant_rule_based_answer_with_label(api):
    c = api(make_user(monthly="200.00"))
    g = new_goal(c, name="Laptop", target="1000.00", target_date=months(12))
    contribute(c, g["goal_id"], "400.00")
    r = ask(c, "Am I on track for my goals?")
    text = r["response"]
    assert text.startswith("You have 1 savings goal: $400.00 saved of $1,000.00.")
    assert f"- At $200.00 a month, you'd reach $1,000.00 for Laptop by about {months(3):%B %Y}, ahead of your" in text
    assert text.endswith("\n\nThese are estimates, not financial advice.")
    assert r["data"]["goals"][0]["status"] == "ahead"


def test_assistant_without_goals(api):
    r = ask(api(make_user()), "Am I on track for my goals?")
    assert r["response"] == "You haven't set any savings goals yet. Add one on the Goals page."


def test_assistant_uses_haiku_with_only_goal_figures_and_still_labels(api, monkeypatch):
    c = api(make_user(monthly="100.00"))
    g = new_goal(c, name="Bike", target="500.00", target_date=months(2))
    contribute(c, g["goal_id"], "100.00")
    seen = {}

    def fake_reply(**kw):
        seen.update(kw)
        return "Your Bike goal is behind."

    monkeypatch.setattr(mainmenu, "llm_enabled", lambda: True)
    monkeypatch.setattr(mainmenu, "generate_llm_reply", fake_reply)
    r = ask(c, "How are my savings goals doing?")
    assert r["response"] == "Your Bike goal is behind.\n\nThese are estimates, not financial advice."
    assert seen["facts_only"] is True and seen["financial_context"] is None
    assert seen["facts_prompt"] == mainmenu.GOALS_FACTS_PROMPT
    computed = seen["computed"]["data"]["goals"][0]
    need = (Decimal("400.00") / goals.months_until(TODAY, months(2))).quantize(Decimal("0.01"))
    assert computed["status"] == "behind" and computed["required_monthly"] == need


def test_assistant_falls_back_when_model_fails(api, monkeypatch):
    c = api(make_user(monthly="100.00"))
    new_goal(c, name="Bike", target="500.00", target_date=months(12))
    monkeypatch.setattr(mainmenu, "llm_enabled", lambda: True)
    monkeypatch.setattr(mainmenu, "generate_llm_reply", lambda **kw: None)
    text = ask(c, "Am I on track for my goals?")["response"]
    assert text.startswith("You have 1 savings goal:") and text.endswith("These are estimates, not financial advice.")


def test_migration_adds_monthly_savings_to_existing_users_table(tmp_path):
    from sqlalchemy import create_engine, inspect, text
    from database.migrations import migrate_user_monthly_savings
    eng = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with eng.begin() as c:
        c.execute(text("CREATE TABLE users (user_id INTEGER PRIMARY KEY, name VARCHAR NOT NULL, "
                       "email VARCHAR NOT NULL, password VARCHAR NOT NULL, deleted_at DATETIME)"))
        c.execute(text("INSERT INTO users VALUES (1, 'Old', 'old@example.com', 'x', NULL)"))
    migrate_user_monthly_savings(eng)
    migrate_user_monthly_savings(eng)   # idempotent
    assert "monthly_savings" in {c["name"] for c in inspect(eng).get_columns("users")}
    with eng.connect() as c:
        assert c.execute(text("SELECT monthly_savings FROM users")).scalar() is None
