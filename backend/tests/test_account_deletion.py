"""Deleting an account: never orphans a household. An owner with other active members is refused
(409) until they transfer ownership; a sole owner's household is soft-deleted with the account;
every membership ends; shared expenses stay with the household, attributed to the user."""
import itertools

import pytest
from fastapi.testclient import TestClient

import auth
import mainmenu
from database import models
from database.database import SessionLocal

_n = itertools.count()


def make_user(name="U"):
    db = SessionLocal()
    try:
        u = models.User(name=f"{name}{next(_n)}", email=f"del-{next(_n)}@example.com", password="x")
        db.add(u)
        db.commit()
        return u.user_id, u.name
    finally:
        db.close()


@pytest.fixture
def api():
    mainmenu.limiter.enabled = False
    who = {}
    mainmenu.app.dependency_overrides[auth.get_current_user] = lambda: dict(who)
    with TestClient(mainmenu.app) as client:
        class As:   # every request through this handle is made as `uid`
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


def household(api, owner, name, members=()):
    """A household owned by `owner`; `members` = [(user_id, role)] join through invites."""
    hid = ok(api(owner).post("/households", json={"name": name}), 201)["household_id"]
    for uid, role in members:
        code = ok(api(owner).post(f"/households/{hid}/invites", json={"role": role}), 201)["code"]
        ok(api(uid).post("/households/join", json={"code": code}))
    return hid


def shared_expense(api, uid, hid, desc, amount="25.00"):
    cats = ok(api(uid).get(f"/categories?household_id={hid}"))
    food = next(c["category_id"] for c in cats if c["name"] == "Food")
    return ok(api(uid).post(f"/expenses?household_id={hid}",
                            json={"category_id": food, "amount": amount, "description": desc}))["expense_id"]


def db_state(user_id, hid):
    db = SessionLocal()
    try:
        user = db.get(models.User, user_id)
        h = db.get(models.Household, hid)
        active = (db.query(models.HouseholdMember)
                  .filter_by(household_id=hid, user_id=user_id, removed_at=None).first())
        return {"user_deleted": user.deleted_at is not None, "household_deleted": h.deleted_at is not None,
                "member_active": active is not None, "role": active.role if active else None}
    finally:
        db.close()


def test_account_without_households_is_deleted(api):
    (me, _), (other, _) = make_user(), make_user()
    assert api(other).delete(f"/users/{me}").status_code == 403   # only yourself
    body = ok(api(me).delete(f"/users/{me}"))
    assert body["user_id"] == me
    db = SessionLocal()
    try:
        assert db.get(models.User, me).deleted_at is not None
    finally:
        db.close()


def test_owner_with_other_members_is_refused_and_nothing_changes(api):
    (owner, _), (mate, _) = make_user("Owner"), make_user("Mate")
    hid = household(api, owner, "Flat 4B", [(mate, "editor")])
    r = api(owner).delete(f"/users/{owner}")
    assert r.status_code == 409
    assert r.json()["detail"] == "Transfer ownership of Flat 4B before deleting your account."
    assert db_state(owner, hid) == {"user_deleted": False, "household_deleted": False,
                                    "member_active": True, "role": "owner"}
    assert api(mate).get(f"/households/{hid}").status_code == 200


def test_refusal_is_all_or_nothing_across_households(api):
    (owner, _), (mate, _) = make_user("Owner"), make_user("Mate")
    solo = household(api, owner, "Alone")
    shared = household(api, owner, "Shared flat", [(mate, "viewer")])
    member_of = household(api, mate, "Mate's place", [(owner, "editor")])
    r = api(owner).delete(f"/users/{owner}")
    assert r.status_code == 409 and "Shared flat" in r.json()["detail"]
    # The solo household isn't deleted and no membership ended, because the request was refused
    assert db_state(owner, solo)["household_deleted"] is False and db_state(owner, solo)["member_active"]
    assert db_state(owner, shared)["member_active"] and db_state(owner, member_of)["member_active"]


def test_sole_owner_deletion_soft_deletes_the_household(api):
    (owner, _), (later, _) = make_user("Owner"), make_user("Later")
    hid = household(api, owner, "Just me")
    shared_expense(api, owner, hid, "Solo shared")
    code = ok(api(owner).post(f"/households/{hid}/invites", json={"role": "editor"}), 201)["code"]
    ok(api(owner).delete(f"/users/{owner}"))
    assert db_state(owner, hid) == {"user_deleted": True, "household_deleted": True,
                                    "member_active": False, "role": None}
    # An outstanding invite to it no longer works
    assert api(later).post("/households/join", json={"code": code}).status_code == 404


def test_owner_whose_members_all_left_counts_as_sole_owner(api):
    (owner, _), (mate, _), (gone, _) = make_user("Owner"), make_user("Mate"), make_user("Gone")
    hid = household(api, owner, "Was busy", [(mate, "editor"), (gone, "viewer")])
    assert api(owner).delete(f"/users/{owner}").status_code == 409
    ok(api(mate).post(f"/households/{hid}/leave"), 204)
    ok(api(owner).delete(f"/households/{hid}/members/{gone}"), 204)
    ok(api(owner).delete(f"/users/{owner}"))
    assert db_state(owner, hid)["household_deleted"] is True


def test_member_deletion_ends_memberships_and_keeps_their_shared_expenses(api):
    (owner, _), (mate, mate_name), (third, _) = make_user("Owner"), make_user("Mate"), make_user("Third")
    h1 = household(api, owner, "Home", [(mate, "editor"), (third, "viewer")])
    h2 = household(api, third, "Cabin", [(mate, "viewer")])
    exp = shared_expense(api, mate, h1, "Mate's groceries", "61.40")

    ok(api(mate).delete(f"/users/{mate}"))
    assert db_state(mate, h1)["member_active"] is False and db_state(mate, h2)["member_active"] is False
    assert db_state(mate, h1)["household_deleted"] is False and db_state(mate, h2)["household_deleted"] is False

    members = [m["user_id"] for m in ok(api(owner).get(f"/households/{h1}/members"))]
    assert mate not in members and set(members) == {owner, third}
    kept = next(e for e in ok(api(third).get(f"/expenses?household_id={h1}")) if e["expense_id"] == exp)
    assert kept["added_by"] == mate_name and kept["amount"] == 61.40
    # Their former access is gone (same id, as if the token were still around)
    assert api(mate).get(f"/expenses?household_id={h1}").status_code == 404


def test_transfer_then_delete(api):
    (owner, _), (mate, _) = make_user("Owner"), make_user("Mate")
    hid = household(api, owner, "Flat 9", [(mate, "editor")])
    ok(api(owner).post(f"/households/{hid}/transfer", json={"user_id": mate}))
    ok(api(owner).delete(f"/users/{owner}"))
    assert db_state(owner, hid)["member_active"] is False and db_state(owner, hid)["household_deleted"] is False
    detail = ok(api(mate).get(f"/households/{hid}"))
    assert detail["role"] == "owner" and [m["user_id"] for m in detail["members"]] == [mate]
