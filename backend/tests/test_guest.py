"""Demo guest accounts: creation, seeding, isolation, expiry, upgrade, rate limits,
the daily chatbot allowance, and that privacy redaction applies to guests."""
import itertools
from collections import Counter
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from jose import jwt

import auth
import guest
import mainmenu
from database import models
from database.database import SessionLocal

PW = "Passw0rd!x"
_n = itertools.count()


@pytest.fixture
def client():
    mainmenu.app.dependency_overrides.clear()   # real tokens only
    mainmenu.limiter.enabled = False
    with TestClient(mainmenu.app) as c:
        yield c
    mainmenu.limiter.enabled = True


def new_guest(client):
    r = client.post("/users/guest")
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}, r.json()


def new_registered(client):
    email = f"reg-{next(_n)}@example.com"
    assert client.post("/users", json={"name": "Reg", "email": email, "password": PW}).status_code == 200
    tok = client.post("/users/login", data={"username": email, "password": PW}).json()["access_token"]
    return {"Authorization": f"Bearer {tok}"}, email


def me(client, h):
    return client.get("/users/me", headers=h).json()


def rows_owned(user_id):
    db = SessionLocal()
    try:
        return {m.__tablename__: db.query(m).filter(m.user_id == user_id).count()
                for m in (models.Expense, models.Budget, models.RecurringBill, models.Category, models.ChatMessage)} | {
            "users": db.query(models.User).filter(models.User.user_id == user_id).count()}
    finally:
        db.close()


def set_expiry(user_id, when):
    db = SessionLocal()
    try:
        db.get(models.User, user_id).guest_expires_at = when
        db.commit()
    finally:
        db.close()


# ------------------------------------------------------------ creation

def test_create_guest_signs_in_with_a_normal_jwt(client):
    h, body = new_guest(client)
    u = me(client, h)
    assert u["is_guest"] is True and u["name"] == guest.GUEST_NAME
    assert u["email"].endswith("@" + guest.GUEST_EMAIL_DOMAIN)          # reserved .invalid domain
    expires = datetime.fromisoformat(body["expires_at"])
    assert timedelta(hours=23, minutes=59) < expires - datetime.utcnow() <= timedelta(hours=24)
    claims = jwt.get_unverified_claims(body["access_token"])
    assert set(claims) == {"sub", "exp"} and claims["sub"] == u["email"]   # same token format as login


def test_guest_cannot_log_in_with_a_password_or_edit_profile(client):
    h, _ = new_guest(client)
    u = me(client, h)
    assert client.post("/users/login", data={"username": u["email"], "password": PW}).status_code == 401
    r = client.put(f"/users/{u['user_id']}", headers=h, json={"name": "x", "email": "x@example.com", "password": PW})
    assert r.status_code == 400 and "Demo accounts" in r.text


def test_registered_accounts_are_unchanged(client):
    h, email = new_registered(client)
    u = me(client, h)
    assert u["is_guest"] is False and u["guest_expires_at"] is None and u["email"] == email
    assert client.post("/users/me/upgrade", headers=h,
                       json={"name": "x", "email": "y@example.com", "password": PW}).status_code == 400


# ------------------------------------------------------------ seeding

def test_seed_is_fixed_realistic_and_generic(client):
    ha, _ = new_guest(client)
    hb, _ = new_guest(client)
    key = lambda e: (e["expense_date"][:10], e["category_id"] and e["description"], e["amount"])
    ea, eb = client.get("/expenses", headers=ha).json(), client.get("/expenses", headers=hb).json()
    assert Counter(key(e) for e in ea) == Counter(key(e) for e in eb)        # same fixed seed
    assert guest.sample_expenses(date(2026, 3, 1)) == guest.sample_expenses(date(2026, 3, 1))

    dates = sorted(date.fromisoformat(e["expense_date"][:10]) for e in ea)
    assert (dates[-1] - dates[0]).days >= 55 and dates[-1] <= datetime.utcnow().date()   # ~2 months, none in the future
    assert 60 <= len(ea) <= 160
    cats = {c["category_id"]: c["name"] for c in client.get("/categories", headers=ha).json()}
    used = Counter(cats[e["category_id"]] for e in ea)
    assert set(used) >= {"Food", "Rent", "Utilities", "Transportation", "Entertainment", "Shopping"}

    allowed = {d for _, d, _, _ in guest._RECURRING} | {d for _, ds, *_ in guest._VARIABLE for d in ds}
    assert {e["description"] for e in ea} <= allowed                         # generic sample text only
    assert not any("@" in e["description"] for e in ea)

    budgets = client.get("/budgets", headers=ha).json()
    assert sorted(b["category_name"] for b in budgets) == ["Food", "Overall Budget"]
    bills = client.get("/bills", headers=ha).json()
    assert len(bills) == 3 and all(date.fromisoformat(b["next_due_date"]) > datetime.utcnow().date() for b in bills)


# ------------------------------------------------------------ isolation

def test_guests_and_registered_users_never_see_each_other(client):
    ha, _ = new_guest(client)
    hb, _ = new_guest(client)
    hr, _ = new_registered(client)
    rid = me(client, hr)["user_id"]
    rcat = client.get("/categories", headers=hr).json()[0]["category_id"]
    client.post("/expenses", headers=hr, json={"category_id": rcat, "amount": 42.42, "description": "registered only"})

    users = {"A": (ha, me(client, ha)["user_id"]), "B": (hb, me(client, hb)["user_id"]), "R": (hr, rid)}
    owned = {}
    for name, (h, uid) in users.items():
        ex = client.get("/expenses", headers=h).json()
        assert {e["user_id"] for e in ex} <= {uid}
        owned[name] = {
            "expenses": {e["expense_id"] for e in ex},
            "budgets": {b["budget_id"] for b in client.get("/budgets", headers=h).json()},
            "bills": {b["bill_id"] for b in client.get("/bills", headers=h).json()},
            "categories": {c["category_id"] for c in client.get("/categories", headers=h).json()},
        }
    for kind in owned["A"]:
        assert not (owned["A"][kind] & owned["B"][kind]) and not (owned["A"][kind] & owned["R"][kind])
    assert "registered only" not in str(client.get("/expenses", headers=ha).json())

    # Guest A can't read, change or delete anything of B's or R's: it all looks missing
    for victim in ("B", "R"):
        e = next(iter(owned[victim]["expenses"]))
        assert client.put(f"/expenses/{e}", headers=ha, json={"category_id": next(iter(owned["A"]["categories"])),
                                                             "amount": 1, "description": "x"}).status_code == 404
        assert client.delete(f"/expenses/{e}", headers=ha).status_code == 404
        c = next(iter(owned[victim]["categories"]))
        assert client.put(f"/categories/{c}", headers=ha, json={"name": "hacked"}).status_code == 404
        assert client.delete(f"/categories/{c}", headers=ha).status_code == 404
        if owned[victim]["budgets"]:
            b = next(iter(owned[victim]["budgets"]))
            assert client.get(f"/budgets/{b}", headers=ha).status_code == 404
            assert client.delete(f"/budgets/{b}", headers=ha).status_code == 404
        if owned[victim]["bills"]:
            bl = next(iter(owned[victim]["bills"]))
            assert client.post(f"/bills/{bl}/pay", headers=ha).status_code == 404
            assert client.delete(f"/bills/{bl}", headers=ha).status_code == 404

    # A deleting all of A's own expenses changes nothing for B
    b_before = client.get("/expenses", headers=hb).json()
    for e in owned["A"]["expenses"]:
        client.delete(f"/expenses/{e}", headers=ha)
    assert client.get("/expenses", headers=hb).json() == b_before


# ------------------------------------------------------------ expiry

def test_expired_guest_is_refused_then_deleted_with_all_data(client):
    h_old, _ = new_guest(client)
    h_new, _ = new_guest(client)
    h_reg, _ = new_registered(client)
    old, new, reg = (me(client, h)["user_id"] for h in (h_old, h_new, h_reg))
    assert rows_owned(old)["expenses"] > 0

    set_expiry(old, datetime.utcnow() - timedelta(seconds=1))
    r = client.get("/expenses", headers=h_old)
    assert r.status_code == 401 and r.json() == {"detail": "Could not validate credentials"}

    keep_new, keep_reg = rows_owned(new), rows_owned(reg)
    db = SessionLocal()
    try:
        assert guest.cleanup_expired_guests(db) == 1
    finally:
        db.close()
    assert set(rows_owned(old).values()) == {0}                 # user and every row they owned
    assert rows_owned(new) == keep_new and rows_owned(reg) == keep_reg


def test_creating_a_guest_cleans_up_expired_ones(client):
    h, _ = new_guest(client)
    old = me(client, h)
    set_expiry(old["user_id"], datetime.utcnow() - timedelta(hours=1))
    new_guest(client)
    db = SessionLocal()   # checked by email: SQLite may hand the freed user_id to the new guest
    try:
        assert db.query(models.User).filter(models.User.email == old["email"]).count() == 0
    finally:
        db.close()


def test_cleanup_runs_at_startup():
    import inspect
    src = inspect.getsource(mainmenu)
    assert "guest.cleanup_expired_guests(_db)" in src.split("def get_db")[0]  # module level, at import


# ------------------------------------------------------------ upgrade

def test_upgrade_keeps_data_and_makes_account_permanent(client):
    h, _ = new_guest(client)
    uid = me(client, h)["user_id"]
    before = rows_owned(uid)
    email = f"upgraded-{next(_n)}@example.com"
    r = client.post("/users/me/upgrade", headers=h, json={"name": "Pat", "email": email, "password": PW})
    assert r.status_code == 200, r.text
    h2 = {"Authorization": f"Bearer {r.json()['access_token']}"}

    u = me(client, h2)
    assert (u["user_id"], u["email"], u["name"], u["is_guest"], u["guest_expires_at"]) == (uid, email, "Pat", False, None)
    assert rows_owned(uid) == before
    assert client.get("/users/me", headers=h).status_code == 401           # old token named the placeholder email
    assert client.post("/users/login", data={"username": email, "password": PW}).status_code == 200

    db = SessionLocal()
    try:
        guest.cleanup_expired_guests(db, datetime.utcnow() + timedelta(days=2))  # past any guest expiry
    finally:
        db.close()
    assert rows_owned(uid) == before


@pytest.mark.parametrize("body,status,msg", [
    ({"name": "x", "email": "weak@example.com", "password": "short"}, 400, "at least 8 characters"),
    ({"name": "x", "email": "not-an-email", "password": PW}, 422, "valid email"),
    ({"name": "x", "password": PW}, 422, "Field required"),
])
def test_upgrade_validation(client, body, status, msg):
    h, _ = new_guest(client)
    r = client.post("/users/me/upgrade", headers=h, json=body)
    assert r.status_code == status and msg in r.text
    assert me(client, h)["is_guest"] is True


def test_upgrade_refuses_taken_email(client):
    _, taken = new_registered(client)
    h, _ = new_guest(client)
    r = client.post("/users/me/upgrade", headers=h, json={"name": "x", "email": taken, "password": PW})
    assert r.status_code == 400 and r.json() == {"detail": "User already exists"}


# ------------------------------------------------------------ limits

def test_guest_creation_is_rate_limited_per_visitor(client):
    mainmenu.limiter.enabled = True
    mainmenu.limiter.reset()
    try:
        codes = [client.post("/users/guest").status_code for _ in range(4)]
        assert codes == [200, 200, 200, 429]
        assert "Rate limit exceeded" in client.post("/users/guest").text
    finally:
        mainmenu.limiter.reset()
        mainmenu.limiter.enabled = False


def test_guest_daily_chatbot_allowance(client, monkeypatch):
    calls = []
    monkeypatch.setattr(mainmenu, "llm_enabled", lambda: True)
    monkeypatch.setattr(mainmenu, "generate_llm_reply", lambda **kw: calls.append(1) or "Claude says hi")
    ask = lambda h: client.post("/ai/query", headers=h, json={"query": "How much did I spend this month?"}).json()

    hg, _ = new_guest(client)
    replies = [ask(hg)["response"] for _ in range(guest.GUEST_DAILY_AI_REPLIES + 2)]
    assert replies[:guest.GUEST_DAILY_AI_REPLIES] == ["Claude says hi"] * guest.GUEST_DAILY_AI_REPLIES
    assert all("built-in calculator" in r and "$" in r for r in replies[guest.GUEST_DAILY_AI_REPLIES:])
    assert len(calls) == guest.GUEST_DAILY_AI_REPLIES

    db = SessionLocal()                                                   # next day: allowance resets
    try:
        u = db.get(models.User, me(client, hg)["user_id"])
        u.ai_replies_date = u.ai_replies_date - timedelta(days=1)
        db.commit()
    finally:
        db.close()
    assert ask(hg)["response"] == "Claude says hi"

    hr, _ = new_registered(client)                                        # registered users: no allowance
    calls.clear()
    assert all(ask(hr)["response"] == "Claude says hi" for _ in range(guest.GUEST_DAILY_AI_REPLIES + 2))
    assert len(calls) == guest.GUEST_DAILY_AI_REPLIES + 2


def test_redaction_applies_to_guests(client):
    h, _ = new_guest(client)
    csv = b"Date,Description,Amount\n12/01/2026,PAYMENT 4111 1111 1111 1111,-5.00\n"
    r = client.post("/expenses/import/parse?date_col=0&description_col=1&amount_col=2", headers=h, content=csv)
    assert r.status_code == 200 and "4111 1111" not in r.text and "****1111" in r.text


def test_migration_adds_guest_columns_to_existing_users_table(tmp_path):
    from sqlalchemy import create_engine, inspect, text
    from database.migrations import migrate_user_guest_columns
    eng = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with eng.begin() as c:
        c.execute(text("CREATE TABLE users (user_id INTEGER PRIMARY KEY, name VARCHAR NOT NULL, "
                       "email VARCHAR NOT NULL, password VARCHAR NOT NULL, deleted_at DATETIME)"))
        c.execute(text("INSERT INTO users VALUES (1, 'Old', 'old@example.com', 'x', NULL)"))
    migrate_user_guest_columns(eng)
    migrate_user_guest_columns(eng)   # idempotent
    cols = {c["name"] for c in inspect(eng).get_columns("users")}
    assert {"is_guest", "guest_expires_at", "ai_replies_date", "ai_replies_used"} <= cols
    with eng.connect() as c:
        assert c.execute(text("SELECT is_guest, guest_expires_at, ai_replies_used FROM users")).one() == (0, None, 0)
