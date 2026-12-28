"""Expense amount must be > 0 and <= 1,000,000.00 on create (POST) and update (PUT)."""
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import auth
import mainmenu
from database import models, schemas
from database.database import SessionLocal

MSG = "Amount must be greater than 0 and at most 1,000,000.00"


@pytest.fixture(scope="module")
def ctx():
    db = SessionLocal()
    user = models.User(name="Limit Tester", email="limits@example.com", password="x")
    db.add(user)
    db.commit()
    cat = models.Category(name="Food", user_id=user.user_id)
    db.add(cat)
    db.commit()
    ids = {"user_id": user.user_id, "category_id": cat.category_id}
    db.close()

    mainmenu.app.dependency_overrides[auth.get_current_user] = lambda: {"user_id": ids["user_id"]}
    with TestClient(mainmenu.app) as client:
        yield client, ids
    mainmenu.app.dependency_overrides.clear()


def _body(ids, amount):
    return {"category_id": ids["category_id"], "amount": amount, "description": "limit test"}


@pytest.mark.parametrize("amount", ["0.01", "1000000.00", 1000000])
def test_schema_accepts_boundaries(amount):
    assert schemas.ExpenseCreate(category_id=1, amount=amount, description="d").amount <= Decimal("1000000")


@pytest.mark.parametrize("amount", [0, "-5", "1000000.01", "15000000000"])
def test_schema_rejects_out_of_range(amount):
    with pytest.raises(ValidationError):
        schemas.ExpenseCreate(category_id=1, amount=amount, description="d")


@pytest.mark.parametrize("amount", [0, -1, 1000000.01, 2000000, 10000000000, "1e20"])
def test_create_rejects_with_clear_422(ctx, amount):
    client, ids = ctx
    r = client.post("/expenses", json=_body(ids, amount))
    assert r.status_code == 422
    assert MSG in r.text


def test_create_accepts_max(ctx):
    client, ids = ctx
    r = client.post("/expenses", json=_body(ids, 1000000.00))
    assert r.status_code == 200, r.text
    assert r.json()["amount"] == 1000000.0


@pytest.mark.parametrize("amount", [0, 1000000.01, 10000000000])
def test_update_rejects_with_clear_422(ctx, amount):
    client, ids = ctx
    created = client.post("/expenses", json=_body(ids, 25)).json()
    r = client.put(f"/expenses/{created['expense_id']}", json=_body(ids, amount))
    assert r.status_code == 422
    assert MSG in r.text


def test_update_accepts_max(ctx):
    client, ids = ctx
    created = client.post("/expenses", json=_body(ids, 25)).json()
    r = client.put(f"/expenses/{created['expense_id']}", json=_body(ids, 1000000))
    assert r.status_code == 200, r.text
    assert r.json()["amount"] == 1000000.0
