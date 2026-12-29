"""Shared budgets: every role against every action, removed members locked out immediately,
personal data never in household views (and the reverse), invites (expiry, single use,
revocation), ownership transfer and the one-owner rule, guests, and invite codes kept out of logs."""
import itertools
import logging
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from freezegun import freeze_time
from sqlalchemy.exc import IntegrityError

import auth
import guest
import households as hh
import log_safety
import mainmenu
from database import models
from database.database import SessionLocal

_n = itertools.count()


def make_user(name="U", is_guest=False):
    db = SessionLocal()
    try:
        u = models.User(name=f"{name}{next(_n)}", email=f"hh-{next(_n)}@example.com", password="x", is_guest=is_guest)
        db.add(u)
        db.commit()
        for c in ("Food", "Rent"):
            db.add(models.Category(name=c, user_id=u.user_id))
        db.commit()
        return u.user_id, u.name
    finally:
        db.close()


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(mainmenu, "llm_enabled", lambda: False)
    mainmenu.limiter.enabled = False
    who = {}
    mainmenu.app.dependency_overrides[auth.get_current_user] = lambda: dict(who)
    with TestClient(mainmenu.app) as client:
        class As:   # every request through this handle is made as `uid`, whatever else ran since
            def __init__(self, uid):
                self.uid = uid

            def __getattr__(self, method):
                def call(*args, **kwargs):
                    who["user_id"] = self.uid
                    return getattr(client, method)(*args, **kwargs)
                return call
        yield As
    mainmenu.app.dependency_overrides.clear()
    mainmenu.limiter.enabled = True


def ok(r, code=200):
    assert r.status_code == code, r.text
    return r.json() if r.content else None


def cat_id(c, hid, name="Food"):
    return next(x["category_id"] for x in ok(c.get(f"/categories?household_id={hid}")) if x["name"] == name)


def add_expense(c, hid, amount="10.00", desc="Shared", cat="Food"):
    return ok(c.post(f"/expenses?household_id={hid}",
                     json={"category_id": cat_id(c, hid, cat), "amount": amount, "description": desc}))


def invite_and_join(api, owner, hid, uid, role):
    code = ok(api(owner).post(f"/households/{hid}/invites", json={"role": role}), 201)["code"]
    ok(api(uid).post("/households/join", json={"code": code}))


class House:
    """A household with an owner, an editor, a viewer, a spare viewer (removal target) and an outsider."""
    def __init__(self, api):
        self.api = api
        (self.owner, self.owner_name), (self.editor, self.editor_name) = make_user("Owner"), make_user("Editor")
        (self.viewer, _), (self.spare, _), (self.outsider, _) = make_user("Viewer"), make_user("Spare"), make_user("Out")
        c = api(self.owner)
        self.hid = ok(c.post("/households", json={"name": "Flat 4"}), 201)["household_id"]
        invite_and_join(api, self.owner, self.hid, self.editor, "editor")
        invite_and_join(api, self.owner, self.hid, self.viewer, "viewer")
        invite_and_join(api, self.owner, self.hid, self.spare, "viewer")
        c = api(self.owner)
        self.food, self.rent, self.health = (cat_id(c, self.hid, n) for n in ("Food", "Rent", "Health"))
        self.owner_expense = add_expense(c, self.hid, "40.00", "Owner groceries")["expense_id"]
        self.budget = ok(c.post(f"/budgets?household_id={self.hid}",
                                json={"category_id": cat_id(c, self.hid), "amount": "300.00"}))["budget_id"]
        self.invite = ok(c.post(f"/households/{self.hid}/invites", json={"role": "viewer"}), 201)["invite_id"]
        self.editor_expense = add_expense(api(self.editor), self.hid, "12.00", "Editor snacks")["expense_id"]

    def uid(self, role):
        return {"owner": self.owner, "editor": self.editor, "viewer": self.viewer, "outsider": self.outsider}[role]


ROLES = ["owner", "editor", "viewer", "outsider"]
R, W, M = (200, 200, 200, 404), (200, 200, 403, 404), (200, 403, 403, 404)   # read / write / manage

ACTIONS = {
    # reading: every member, never an outsider
    "get household":     (R, lambda c, h: c.get(f"/households/{h.hid}")),
    "list members":      (R, lambda c, h: c.get(f"/households/{h.hid}/members")),
    "list expenses":     (R, lambda c, h: c.get(f"/expenses?household_id={h.hid}")),
    "dashboard summary": (R, lambda c, h: c.get(f"/expenses/summary?month=1&year=2026&household_id={h.hid}")),
    "trend":             (R, lambda c, h: c.get(f"/expenses/trend?household_id={h.hid}")),
    "categories":        (R, lambda c, h: c.get(f"/categories?household_id={h.hid}")),
    "budgets":           (R, lambda c, h: c.get(f"/budgets?household_id={h.hid}")),
    "budget by id":      (R, lambda c, h: c.get(f"/budgets/{h.budget}")),
    "budget status":     (R, lambda c, h: c.get(f"/budgets/status?household_id={h.hid}")),
    "alerts":            (R, lambda c, h: c.get(f"/budgets/alerts?household_id={h.hid}")),
    "assistant":         (R, lambda c, h: c.post("/ai/query", json={"query": "How much did I spend this month?",
                                                                     "household_id": h.hid})),
    # shared expenses: owner and editors
    "add expense":       (W, lambda c, h: c.post(f"/expenses?household_id={h.hid}", json={
                              "category_id": h.food, "amount": "5.00", "description": "x"})),
    "edit any expense":  (W, lambda c, h: c.put(f"/expenses/{h.owner_expense}", json={
                              "category_id": h.food, "amount": "41.00", "description": "Edited"})),
    "add category":      (W, lambda c, h: c.post(f"/categories?household_id={h.hid}", json={"name": f"New{next(_n)}"})),
    # deleting: owner any, editor only their own
    "delete owner's expense": ((200, 403, 403, 404), lambda c, h: c.delete(f"/expenses/{h.owner_expense}")),
    "delete editor's expense": ((200, 200, 403, 404), lambda c, h: c.delete(f"/expenses/{h.editor_expense}")),
    # owner only
    "rename category":   (M, lambda c, h: c.put(f"/categories/{h.rent}", json={"name": "Housing"})),
    "delete category":   (M, lambda c, h: c.delete(f"/categories/{h.health}")),
    "create budget":     (M, lambda c, h: c.post(f"/budgets?household_id={h.hid}", json={"amount": "900.00"})),
    "update budget":     (M, lambda c, h: c.put(f"/budgets/{h.budget}", json={"amount": "350.00"})),
    "delete budget":     (M, lambda c, h: c.delete(f"/budgets/{h.budget}")),
    "rename household":  (M, lambda c, h: c.put(f"/households/{h.hid}", json={"name": "Flat 5"})),
    "change role":       (M, lambda c, h: c.put(f"/households/{h.hid}/members/{h.spare}", json={"role": "editor"})),
    "remove member":     ((204, 403, 403, 404), lambda c, h: c.delete(f"/households/{h.hid}/members/{h.spare}")),
    "create invite":     ((201, 403, 403, 404), lambda c, h: c.post(f"/households/{h.hid}/invites", json={"role": "editor"})),
    "list invites":      (M, lambda c, h: c.get(f"/households/{h.hid}/invites")),
    "revoke invite":     ((204, 403, 403, 404), lambda c, h: c.delete(f"/households/{h.hid}/invites/{h.invite}")),
    "transfer":          ((200, 403, 403, 404), lambda c, h: c.post(f"/households/{h.hid}/transfer", json={"user_id": h.editor})),
    "delete household":  ((409, 403, 403, 404), lambda c, h: c.delete(f"/households/{h.hid}")),  # owner: members left
}


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("action", list(ACTIONS))
def test_every_role_against_every_action(api, action, role):
    h = House(api)
    expected, call = ACTIONS[action]
    r = call(api(h.uid(role)), h)
    assert r.status_code == expected[ROLES.index(role)], (action, role, r.text)


def test_role_failures_say_why(api):
    h = House(api)
    r = api(h.viewer).post(f"/expenses?household_id={h.hid}",
                           json={"category_id": h.food, "amount": "5", "description": "x"})
    assert r.json()["detail"] == "Viewers can't change shared expenses"
    assert api(h.editor).delete(f"/households/{h.hid}/members/{h.spare}").json()["detail"] == \
        "Only the household owner can do that"
    assert api(h.editor).delete(f"/expenses/{h.owner_expense}").json()["detail"] == \
        "Editors can only delete expenses they added"
    # Outsiders can't even tell the household exists
    assert api(h.outsider).get(f"/households/{h.hid}").json()["detail"] == "Household not found"
    assert api(h.outsider).get(f"/households/{h.hid + 10_000}").json()["detail"] == "Household not found"


def test_viewer_cannot_log_expenses_through_the_assistant(api):
    h = House(api)
    r = ok(api(h.viewer).post("/ai/query", json={"query": "I spent $12 on lunch", "household_id": h.hid}))
    assert r["execution_status"] == "failed" and "Viewers can't add shared expenses" in r["response"]


def test_added_by_and_edited_by_on_shared_expenses(api):
    h = House(api)
    ok(api(h.editor).put(f"/expenses/{h.owner_expense}", json={
        "category_id": h.food, "amount": "45.00", "description": "Groceries (fixed)"}))
    e = next(x for x in ok(api(h.viewer).get(f"/expenses?household_id={h.hid}")) if x["expense_id"] == h.owner_expense)
    assert (e["added_by"], e["edited_by"], e["amount"]) == (h.owner_name, h.editor_name, 45.0)


# ------------------------------------------------------------ removal and leaving

def test_removed_member_loses_access_immediately_and_their_expenses_stay(api):
    h = House(api)
    (gone, gone_name) = make_user("Gone")
    invite_and_join(api, h.owner, h.hid, gone, "editor")
    exp = add_expense(api(gone), h.hid, "33.00", "Gone's pizza")["expense_id"]
    assert api(gone).get(f"/expenses?household_id={h.hid}").status_code == 200

    assert api(h.owner).delete(f"/households/{h.hid}/members/{gone}").status_code == 204
    c = api(gone)   # the very next requests, same token
    for r in (c.get(f"/households/{h.hid}"), c.get(f"/expenses?household_id={h.hid}"),
              c.get(f"/budgets/status?household_id={h.hid}"), c.get(f"/budgets/{h.budget}"),
              c.put(f"/expenses/{exp}", json={"category_id": 1, "amount": "1.00", "description": "x"}),
              c.delete(f"/expenses/{exp}"),
              c.post("/ai/query", json={"query": "How much did I spend this month?", "household_id": h.hid})):
        assert r.status_code == 404, r.text
    assert all(x["household_id"] != h.hid for x in ok(c.get("/households")))

    kept = next(x for x in ok(api(h.owner).get(f"/expenses?household_id={h.hid}")) if x["expense_id"] == exp)
    assert kept["added_by"] == gone_name and kept["amount"] == 33.0
    assert gone not in [m["user_id"] for m in ok(api(h.owner).get(f"/households/{h.hid}/members"))]
    # ...and it is not in their personal view either
    assert exp not in [x["expense_id"] for x in ok(c.get("/expenses"))]


def test_leaving(api):
    h = House(api)
    assert api(h.viewer).post(f"/households/{h.hid}/leave").status_code == 204
    assert api(h.viewer).get(f"/households/{h.hid}").status_code == 404
    r = api(h.owner).post(f"/households/{h.hid}/leave")
    assert r.status_code == 409 and "Transfer ownership" in r.json()["detail"]


def test_owner_cannot_be_removed_or_demoted(api):
    h = House(api)
    assert api(h.owner).delete(f"/households/{h.hid}/members/{h.owner}").status_code == 409
    assert api(h.owner).put(f"/households/{h.hid}/members/{h.owner}", json={"role": "viewer"}).status_code == 409
    assert api(h.owner).put(f"/households/{h.hid}/members/{h.spare}", json={"role": "owner"}).status_code == 422


# ------------------------------------------------------------ personal data never leaks

def test_personal_and_household_data_never_mix(api):
    (alice, _), (bob, _) = make_user("Alice"), make_user("Bob")
    a = api(alice)
    food = next(x["category_id"] for x in ok(a.get("/categories")) if x["name"] == "Food")
    personal = ok(a.post("/expenses", json={"category_id": food, "amount": "777.77", "description": "Alice secret"}))
    ok(a.post("/budgets", json={"category_id": food, "amount": "999.00"}))
    hid = ok(a.post("/households", json={"name": "Home"}), 201)["household_id"]
    invite_and_join(api, alice, hid, bob, "editor")
    shared = add_expense(api(bob), hid, "50.00", "Shared dinner")
    shared_by_alice = add_expense(api(alice), hid, "20.00", "Shared milk")

    for uid in (alice, bob):
        c = api(uid)
        hx = ok(c.get(f"/expenses?household_id={hid}"))
        assert {x["expense_id"] for x in hx} == {shared["expense_id"], shared_by_alice["expense_id"]}
        assert all(x["household_id"] == hid for x in hx)
        assert {x["category_id"] for x in ok(c.get(f"/categories?household_id={hid}"))}.isdisjoint({food})
        assert ok(c.get(f"/budgets?household_id={hid}")) == []
        assert ok(c.get(f"/budgets/status?household_id={hid}")) == []
        month = datetime.utcnow()
        s = ok(c.get(f"/expenses/summary?month={month.month}&year={month.year}&household_id={hid}"))
        assert s["total_expense"] == 70.0
        trend = ok(c.get(f"/expenses/trend?months=1&household_id={hid}"))["trend"]
        assert trend[-1]["total"] == 70.0
        ai = ok(c.post("/ai/query", json={"query": "How much did I spend this month?", "household_id": hid}))
        assert "$70.00" in ai["response"] and "777.77" not in ai["response"]

    # Alice's personal view: her personal expense only, never the shared ones she or Bob added
    mine = ok(a.get("/expenses"))
    assert [x["expense_id"] for x in mine] == [personal["expense_id"]]
    assert "household_id" not in mine[0] and "added_by" not in mine[0]   # personal shape unchanged
    month = datetime.utcnow()
    assert ok(a.get(f"/expenses/summary?month={month.month}&year={month.year}"))["total_expense"] == 777.77
    ai = ok(a.post("/ai/query", json={"query": "How much did I spend this month?"}))
    assert "$777.77" in ai["response"]
    # Bob never sees Alice's personal data, by id or otherwise
    b = api(bob)
    assert b.put(f"/expenses/{personal['expense_id']}", json={"category_id": food, "amount": "1",
                                                               "description": "x"}).status_code == 404
    assert b.post(f"/expenses?household_id={hid}", json={"category_id": food, "amount": "1",
                                                         "description": "personal category"}).status_code == 404
    assert "777.77" not in str(ok(b.get("/expenses"))) + str(ok(b.get(f"/expenses?household_id={hid}")))


def test_a_shared_expense_cannot_use_a_personal_category_or_the_reverse(api):
    (alice, _) = make_user("Alice")
    a = api(alice)
    hid = ok(a.post("/households", json={"name": "Home"}), 201)["household_id"]
    personal_food = next(x["category_id"] for x in ok(a.get("/categories")) if x["name"] == "Food")
    shared_food = cat_id(a, hid)
    assert a.post(f"/expenses?household_id={hid}", json={"category_id": personal_food, "amount": "1",
                                                         "description": "x"}).status_code == 404
    assert a.post("/expenses", json={"category_id": shared_food, "amount": "1", "description": "x"}).status_code == 404


# ------------------------------------------------------------ invites

def test_invite_works_once_and_stores_only_a_hash(api):
    h = House(api)
    created = ok(api(h.owner).post(f"/households/{h.hid}/invites", json={"role": "editor"}), 201)
    assert created["link"].endswith(f"?join={created['code']}")
    db = SessionLocal()
    try:
        inv = db.get(models.HouseholdInvite, created["invite_id"])
        assert inv.code_hash == hh.hash_code(created["code"]) and created["code"] not in inv.code_hash
        assert inv.expires_at - inv.created_at == timedelta(days=7)
    finally:
        db.close()
    (first, _), (second, _) = make_user(), make_user()
    assert ok(api(first).post("/households/join", json={"code": created["code"]}))["role"] == "editor"
    r = api(second).post("/households/join", json={"code": created["code"]})
    assert r.status_code == 404 and r.json()["detail"] == hh.INVALID_INVITE
    assert api(first).post("/households/join", json={"code": created["code"]}).status_code == 404


def test_invite_expires_after_seven_days(api):
    h = House(api)
    with freeze_time(datetime.utcnow()) as frozen:
        code = ok(api(h.owner).post(f"/households/{h.hid}/invites", json={"role": "viewer"}), 201)["code"]
        frozen.tick(timedelta(days=7) + timedelta(seconds=1))
        (late, _) = make_user()
        r = api(late).post("/households/join", json={"code": code})
        assert r.status_code == 404 and r.json()["detail"] == hh.INVALID_INVITE
    # an invite used just inside the window works
    with freeze_time(datetime.utcnow()) as frozen:
        code = ok(api(h.owner).post(f"/households/{h.hid}/invites", json={"role": "viewer"}), 201)["code"]
        frozen.tick(timedelta(days=7) - timedelta(seconds=1))
        (ontime, _) = make_user()
        assert api(ontime).post("/households/join", json={"code": code}).status_code == 200


def test_revoked_invite_and_wrong_codes_are_404(api):
    h = House(api)
    created = ok(api(h.owner).post(f"/households/{h.hid}/invites", json={"role": "viewer"}), 201)
    assert created["invite_id"] in [i["invite_id"] for i in ok(api(h.owner).get(f"/households/{h.hid}/invites"))]
    assert api(h.owner).delete(f"/households/{h.hid}/invites/{created['invite_id']}").status_code == 204
    assert created["invite_id"] not in [i["invite_id"] for i in ok(api(h.owner).get(f"/households/{h.hid}/invites"))]
    (u, _) = make_user()
    for code in (created["code"], "not-a-real-code", created["code"][:-1]):
        r = api(u).post("/households/join", json={"code": code})
        assert r.status_code == 404 and r.json()["detail"] == hh.INVALID_INVITE
    assert api(h.owner).delete(f"/households/{h.hid}/invites/{created['invite_id']}").status_code == 404
    # invite lists never include codes
    assert "code" not in str(ok(api(h.owner).get(f"/households/{h.hid}/invites")))


def test_already_a_member_and_owner_invites_cannot_be_made(api):
    h = House(api)
    code = ok(api(h.owner).post(f"/households/{h.hid}/invites", json={"role": "viewer"}), 201)["code"]
    assert api(h.editor).post("/households/join", json={"code": code}).status_code == 409
    assert api(h.owner).post(f"/households/{h.hid}/invites", json={"role": "owner"}).status_code == 422


def test_invite_to_deleted_household_is_404(api):
    (o, _) = make_user()
    hid = ok(api(o).post("/households", json={"name": "Solo"}), 201)["household_id"]
    code = ok(api(o).post(f"/households/{hid}/invites", json={"role": "viewer"}), 201)["code"]
    assert api(o).delete(f"/households/{hid}").status_code == 204
    assert api(o).get(f"/households/{hid}").status_code == 404
    (u, _) = make_user()
    assert api(u).post("/households/join", json={"code": code}).status_code == 404


# ------------------------------------------------------------ ownership

def test_transfer_ownership(api):
    h = House(api)
    body = ok(api(h.owner).post(f"/households/{h.hid}/transfer", json={"user_id": h.editor}))
    roles = {m["user_id"]: m["role"] for m in body["members"]}
    assert roles[h.editor] == "owner" and roles[h.owner] == "editor"
    assert list(roles.values()).count("owner") == 1
    # The old owner is now an editor: no more member management, but can leave
    assert api(h.owner).post(f"/households/{h.hid}/invites", json={"role": "viewer"}).status_code == 403
    assert api(h.editor).post(f"/households/{h.hid}/invites", json={"role": "viewer"}).status_code == 201
    assert api(h.owner).post(f"/households/{h.hid}/leave").status_code == 204
    # Transfer only to an active member
    assert api(h.editor).post(f"/households/{h.hid}/transfer", json={"user_id": h.outsider}).status_code == 404
    assert api(h.editor).post(f"/households/{h.hid}/transfer", json={"user_id": h.owner}).status_code == 404
    assert api(h.editor).post(f"/households/{h.hid}/transfer", json={"user_id": h.editor}).status_code == 409


def test_database_refuses_a_second_owner(api):
    h = House(api)
    db = SessionLocal()
    try:
        m = db.query(models.HouseholdMember).filter_by(household_id=h.hid, user_id=h.editor, removed_at=None).one()
        m.role = "owner"
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()
        db.add(models.HouseholdMember(household_id=h.hid, user_id=h.editor, role="viewer"))
        with pytest.raises(IntegrityError):   # and a second active membership
            db.commit()
    finally:
        db.rollback()
        db.close()


# ------------------------------------------------------------ guests

def test_guests_cannot_create_or_join_households(api):
    db = SessionLocal()
    try:
        g = guest.create_guest(db).user_id
    finally:
        db.close()
    r = api(g).post("/households", json={"name": "Demo house"})
    assert r.status_code == 403 and r.json()["detail"] == hh.GUEST_MESSAGE
    h = House(api)
    code = ok(api(h.owner).post(f"/households/{h.hid}/invites", json={"role": "viewer"}), 201)["code"]
    r = api(g).post("/households/join", json={"code": code})
    assert r.status_code == 403 and r.json()["detail"] == hh.GUEST_MESSAGE
    assert ok(api(g).get("/households")) == []
    (u, _) = make_user()   # the guest's attempt didn't use up the invite
    assert api(u).post("/households/join", json={"code": code}).status_code == 200


# ------------------------------------------------------------ invite codes never logged

def test_join_code_never_appears_in_logs(api, caplog):
    h = House(api)
    code = ok(api(h.owner).post(f"/households/{h.hid}/invites", json={"role": "viewer"}), 201)["code"]
    (u, _) = make_user()
    caplog.set_level(logging.DEBUG)
    c = api(u)
    r = c.post(f"/households/join?code={code}", json={"code": code})     # code in the URL: refused
    assert r.status_code == 400 and code not in r.text
    assert c.post("/households/join", json={"code": "wrong-" + code}).status_code == 404
    assert c.post("/households/join", json={"code": code}).status_code == 200
    # Every server-side log record. "httpx" is excluded: it's the test client itself (the
    # browser's side of the request), which logs the URL it was asked to fetch.
    server = [rec for rec in caplog.records if not rec.name.startswith("httpx")]
    assert server == [] or all(code not in rec.getMessage() for rec in server)
    assert code not in "\n".join(rec.getMessage() for rec in server)


def test_access_log_filter_strips_the_query_string_for_join():
    f = log_safety.StripSensitiveQuery()
    rec = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                            ("127.0.0.1:5000", "POST", "/households/join?code=SECRET123", "1.1", 400), None)
    assert f.filter(rec) and "SECRET123" not in rec.getMessage() and "/households/join" in rec.getMessage()
    other = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                              ("127.0.0.1:5000", "GET", "/expenses?household_id=3", "1.1", 200), None)
    assert f.filter(other) and "/expenses?household_id=3" in other.getMessage()
    log_safety.install()
    assert any(isinstance(x, log_safety.StripSensitiveQuery) for x in logging.getLogger("uvicorn.access").filters)


def test_migration_adds_household_columns_and_keeps_rows_personal(tmp_path):
    from sqlalchemy import create_engine, inspect, text
    from database.migrations import migrate_household_columns
    eng = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with eng.begin() as c:
        c.execute(text("CREATE TABLE users (user_id INTEGER PRIMARY KEY, name VARCHAR)"))
        c.execute(text("CREATE TABLE categories (category_id INTEGER PRIMARY KEY, name VARCHAR, user_id INTEGER)"))
        c.execute(text("CREATE TABLE expenses (expense_id INTEGER PRIMARY KEY, user_id INTEGER, amount NUMERIC)"))
        c.execute(text("CREATE TABLE budgets (budget_id INTEGER PRIMARY KEY, user_id INTEGER, amount NUMERIC)"))
        c.execute(text("INSERT INTO expenses VALUES (1, 1, 9.99)"))
    migrate_household_columns(eng)
    migrate_household_columns(eng)   # idempotent
    insp = inspect(eng)
    assert {"household_id", "edited_by_user_id"} <= {c["name"] for c in insp.get_columns("expenses")}
    assert "household_id" in {c["name"] for c in insp.get_columns("budgets")}
    assert "household_id" in {c["name"] for c in insp.get_columns("categories")}
    with eng.connect() as c:
        assert c.execute(text("SELECT household_id, edited_by_user_id FROM expenses")).one() == (None, None)
