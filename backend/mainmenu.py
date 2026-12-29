from fastapi import FastAPI, HTTPException, Depends, Query, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.orm import Session
from sqlalchemy import func
from datetime import datetime, timedelta, time
from typing import List, Literal, Optional
import os
from dotenv import load_dotenv

# Rate limiting
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from fastapi import Request


import csv_import
import bills
import goals
import guest
import auth  # Import the module, not individual functions yet
from database import models, database, schemas, crud
from database.database import engine, SessionLocal
from database.migrations import run_migrations

from ai.processor import process_ai_query
from ai.parser import parse_intent
import budget_alerts
from ai.llm import llm_enabled, build_financial_context, generate_llm_reply, GOALS_FACTS_PROMPT
from ai.schemas import AIRequest, AIResponse, ParsedIntent, TimeRange, IntentType, QueryType
from fastapi.middleware.cors import CORSMiddleware

# Define the FastAPI app
app = FastAPI(title="SpendSense AI")

# Rate limiter
limiter = Limiter(key_func=get_remote_address)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# CORS config
origins = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "*",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Create all tables, then bring existing ones up to date
models.Base.metadata.create_all(bind=engine)
run_migrations(engine)

# Demo guests whose 24 hours are up are deleted on startup, on every new guest, and are refused
# by auth in between (there is no background scheduler in this app).
with SessionLocal() as _db:
    guest.cleanup_expired_guests(_db)

# Dependency: get DB session
def get_db():
    db = database.SessionLocal()
    try:
        yield db
    finally:
        db.close()

# root endpoint
@app.get("/")
def read_root():
    return {"message": "Welcome to SpendSense AI, your personal AI powered expense tracker!"}

#  USERS 
@app.post("/users", response_model=schemas.UserResponse)
@limiter.limit("3/minute")  # Rate limit: 3 signups per minute
def create_user(request: Request, user: schemas.UserCreate, db: Session = Depends(get_db)):
    auth.validate_email(user.email)
    auth.validate_password(user.password)

    if crud.get_user_by_email(db, user.email, include_deleted=True):
        raise HTTPException(status_code=400, detail="User already exists")

    return crud.create_user(db, user.name, user.email, user.password)


# Guest creation per visitor (client IP), on top of the global per-endpoint limits
GUEST_RATE_LIMIT = "3/hour;10/day"


@app.post("/users/guest", response_model=schemas.GuestTokenResponse)
@limiter.limit(GUEST_RATE_LIMIT)
def create_guest_session(request: Request, db: Session = Depends(get_db)):
    """'Try the demo': a temporary, seeded account, signed in with a normal JWT that lasts as
    long as the demo (24 hours). No email or password."""
    user = guest.create_guest(db)
    token = auth.create_access_token(data={"sub": user.email},
                                     expires_delta=user.guest_expires_at - guest.utcnow())
    return {"access_token": token, "token_type": "bearer", "expires_at": user.guest_expires_at}


@app.post("/users/me/upgrade", response_model=schemas.GuestTokenResponse)
@limiter.limit("5/minute")
def upgrade_guest_account(request: Request, body: schemas.GuestUpgrade, db: Session = Depends(get_db),
                          current_user: dict = Depends(auth.get_current_user)):
    """Keep the demo: add an email and password; the account and all its data become permanent.
    Returns a new token because tokens identify users by email."""
    user = crud.get_user_by_id(db, current_user["user_id"])
    if not user or not user.is_guest:
        raise HTTPException(status_code=400, detail="Only demo accounts can be upgraded")
    auth.validate_email(body.email)
    auth.validate_password(body.password)
    if crud.get_user_by_email(db, body.email, include_deleted=True):
        raise HTTPException(status_code=400, detail="User already exists")
    user = guest.upgrade_guest(db, user, body.name, body.email, body.password)
    return {"access_token": auth.create_access_token(data={"sub": user.email}), "token_type": "bearer"}


@app.post("/users/login")
@limiter.limit("5/minute")  # Rate limit: 5 login attempts per minute
def login(request: Request, form_data: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    user = crud.verify_user_credentials(db, form_data.username, form_data.password)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials"
        )
    access_token = auth.create_access_token(data={"sub": user.email})
    return {"access_token": access_token, "token_type": "bearer"}


def _require_self(user_id: int, current_user: dict):
    if user_id != current_user['user_id']:
        raise HTTPException(status_code=403, detail="Not authorized")


@app.put("/users/{user_id}", response_model=schemas.UserResponse)
def update_user_endpoint(
    user_id: int,
    user_update: schemas.UserCreate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(auth.get_current_user)
):
    _require_self(user_id, current_user)
    if (u := crud.get_user_by_id(db, user_id)) and u.is_guest:
        raise HTTPException(status_code=400, detail="Demo accounts can't be edited; create an account to keep your data")
    auth.validate_email(user_update.email)
    auth.validate_password(user_update.password)
    existing = crud.get_user_by_email(db, user_update.email, include_deleted=True)
    if existing and existing.user_id != user_id:
        raise HTTPException(status_code=400, detail="Email already in use")
    updated_user = crud.update_user(db, user_id, user_update.name, user_update.email, user_update.password)
    if not updated_user:
        raise HTTPException(status_code=404, detail="User not found or deleted")
    return updated_user


@app.delete("/users/{user_id}", response_model=schemas.UserResponse)
def delete_user_endpoint(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: dict = Depends(auth.get_current_user)
):
    _require_self(user_id, current_user)
    deleted_user = crud.soft_delete_user(db, user_id)
    if not deleted_user:
        raise HTTPException(status_code=404, detail="User not found")
    return deleted_user

#  CATEGORIES 
@app.post("/categories", response_model=schemas.CategoryResponse)
def create_category_endpoint(
    category: schemas.CategoryCreate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(auth.get_current_user)
):
    if crud.get_category_by_name(db, category.name, current_user['user_id']):
        raise HTTPException(status_code=400, detail="Category already exists")
    return crud.create_category(db, category.name, current_user['user_id'])

@app.put("/categories/{category_id}", response_model=schemas.CategoryResponse)
def update_category_endpoint(
    category_id: int,
    category_update: schemas.CategoryCreate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(auth.get_current_user)
):
    category = crud.get_user_category(db, category_id, current_user['user_id'])
    if not category:
        raise HTTPException(status_code=404, detail="Category not found")
    existing = crud.get_category_by_name(db, category_update.name, current_user['user_id'])
    if existing and existing.category_id != category_id:
        raise HTTPException(status_code=400, detail="Category already exists")
    category.name = category_update.name
    db.commit()
    db.refresh(category)
    return category

@app.delete("/categories/{category_id}", response_model=schemas.CategoryResponse)
def delete_category_endpoint(
    category_id: int,
    db: Session = Depends(get_db),
    current_user: dict = Depends(auth.get_current_user)
):
    category = crud.get_user_category(db, category_id, current_user['user_id'])
    if not category:
        raise HTTPException(status_code=404, detail="Category not found")
    in_use = db.query(models.Expense.expense_id).filter(models.Expense.category_id == category_id).first() or \
        db.query(models.Budget.budget_id).filter(models.Budget.category_id == category_id).first() or \
        db.query(models.RecurringBill.bill_id).filter(models.RecurringBill.category_id == category_id).first()
    if in_use:
        raise HTTPException(status_code=400, detail="Category is in use by expenses, budgets or bills")
    db.delete(category)
    db.commit()
    return category

#  EXPENSES
@app.post("/expenses", response_model=schemas.ExpenseResponse)
def create_expense_endpoint(
    expense: schemas.ExpenseCreate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(auth.get_current_user)
):
    if not crud.get_user_category(db, expense.category_id, current_user['user_id']):
        raise HTTPException(status_code=404, detail="Category not found")
    return crud.create_expense(db, current_user['user_id'], expense.category_id, expense.amount, expense.description, expense_date=expense.created_at)

@app.put("/expenses/{expense_id}", response_model=schemas.ExpenseResponse)
def update_expense_endpoint(
    expense_id: int,
    expense_update: schemas.ExpenseCreate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(auth.get_current_user)
):
    expense = crud.get_expense_by_id(db, expense_id)
    # Another user's expense looks exactly like a missing one, so ids can't be probed
    if not expense or expense.user_id != current_user['user_id']:
        raise HTTPException(status_code=404, detail="Expense not found")
    if not crud.get_user_category(db, expense_update.category_id, current_user['user_id']):
        raise HTTPException(status_code=404, detail="Category not found")
    updated_expense = crud.update_expense(
        db,
        expense_id,
        amount=expense_update.amount,
        description=expense_update.description,
        category_id=expense_update.category_id,
        # created_at defaults to "now" when left out; only move the date if the client sent one
        expense_date=expense_update.created_at if "created_at" in expense_update.model_fields_set else None
    )
    if not updated_expense:
        raise HTTPException(status_code=404, detail="Expense not found")
    return updated_expense

@app.delete("/expenses/{expense_id}", response_model=schemas.ExpenseResponse)
def delete_expense_endpoint(
    expense_id: int,
    db: Session = Depends(get_db),
    current_user: dict = Depends(auth.get_current_user)
):
    expense = crud.get_expense_by_id(db, expense_id)
    # Another user's expense looks exactly like a missing one, so ids can't be probed
    if not expense or expense.user_id != current_user['user_id']:
        raise HTTPException(status_code=404, detail="Expense not found")
    return crud.soft_delete_expense(db, expense_id)

# CSV IMPORT
# The file is sent as the raw request body (text/csv), read into memory with a hard size cap,
# parsed, and dropped. It is never written to disk or the database; only the rows the user
# confirms are saved, as ordinary expenses owned by the logged-in user.

# Per client, like the app's other limits; matches the 20/minute on /ai/query
IMPORT_RATE_LIMIT = "20/minute"


async def _read_csv_body(request: Request) -> bytes:
    too_big = HTTPException(status_code=413, detail="File is larger than 2 MB")
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > csv_import.MAX_BYTES:
        raise too_big
    chunks, total = [], 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > csv_import.MAX_BYTES:
            raise too_big
        chunks.append(chunk)
    return b"".join(chunks)


def _read_csv_or_400(raw: bytes):
    try:
        return csv_import.read_csv(raw)
    except csv_import.CsvImportError as e:
        raise HTTPException(status_code=400, detail=str(e))


def _user_categories(db: Session, user_id: int):
    return db.query(models.Category.category_id, models.Category.name).filter(
        models.Category.user_id == user_id).all()


def _existing_expense_keys(db: Session, user_id: int, dates) -> set:
    """Duplicate keys for the user's own (non-deleted) expenses in the date range."""
    if not dates:
        return set()
    lo, hi = min(dates), max(dates)
    q = db.query(models.Expense.expense_date, models.Expense.amount, models.Expense.description).filter(
        models.Expense.user_id == user_id,
        models.Expense.deleted_at.is_(None),
        models.Expense.expense_date >= datetime.combine(lo, time.min),
        models.Expense.expense_date < datetime.combine(hi + timedelta(days=1), time.min),
    )
    return {csv_import.duplicate_key(d.date(), a, desc or "") for d, a, desc in q}


@app.post("/expenses/import/preview")
@limiter.limit(IMPORT_RATE_LIMIT)
async def import_preview(request: Request, current_user: dict = Depends(auth.get_current_user)):
    """Headers, the first 10 rows (card/account numbers masked) and a guessed column mapping."""
    headers, records = _read_csv_or_400(await _read_csv_body(request))
    return csv_import.preview(headers, records)


@app.post("/expenses/import/parse")
@limiter.limit(IMPORT_RATE_LIMIT)
async def import_parse(
    request: Request,
    date_col: int = Query(..., ge=0),
    description_col: int = Query(..., ge=0),
    amount_col: Optional[int] = Query(None, ge=0),
    debit_col: Optional[int] = Query(None, ge=0),
    credit_col: Optional[int] = Query(None, ge=0),
    amount_mode: Literal["single", "debit_credit"] = "single",
    amount_format: Literal["dot", "comma"] = "dot",
    day_first: bool = False,
    positive_is_spending: bool = False,
    db: Session = Depends(get_db),
    current_user: dict = Depends(auth.get_current_user),
):
    """Every row parsed with the chosen mapping: good rows with a suggested category and a
    duplicate flag, plus the rows that couldn't be parsed and why. Nothing is saved."""
    headers, records = _read_csv_or_400(await _read_csv_body(request))
    uid = current_user["user_id"]
    mapping = {"date": date_col, "description": description_col}
    if amount_mode == "debit_credit":
        if debit_col is None or credit_col is None:
            raise HTTPException(status_code=400, detail="Choose a column for date, description, debit and credit")
        mapping.update(debit=debit_col, credit=credit_col)
    else:
        mapping["amount"] = amount_col
    try:
        result = csv_import.parse_rows(headers, records, mapping, _user_categories(db, uid), set(),
                                       day_first=day_first, positive_is_spending=positive_is_spending,
                                       amount_format=amount_format)
    except csv_import.CsvImportError as e:
        raise HTTPException(status_code=400, detail=str(e))
    keys = _existing_expense_keys(db, uid, [datetime.fromisoformat(r["date"]).date() for r in result["rows"]])
    result["duplicates"] = csv_import.mark_duplicates(result["rows"], keys)
    return result


@app.post("/expenses/import/commit", response_model=schemas.ImportResult)
@limiter.limit(IMPORT_RATE_LIMIT)
def import_commit(
    request: Request,
    payload: schemas.ImportCommit,
    db: Session = Depends(get_db),
    current_user: dict = Depends(auth.get_current_user),
):
    """Save the reviewed rows for the logged-in user in one transaction: all or nothing.
    Rows matching an existing expense or an earlier row in the same upload (same date, amount
    and normalized description) are skipped unless the user chose to keep them."""
    uid = current_user["user_id"]
    owned = {cid for cid, _ in _user_categories(db, uid)}
    bad = [r.row for r in payload.rows if r.category_id not in owned]
    if bad:
        raise HTTPException(status_code=422, detail="Choose one of your categories for row(s): "
                            + ", ".join(str(b) for b in bad[:20]) + ("..." if len(bad) > 20 else ""))
    cleaned = [(r, csv_import.clean_description(r.description)) for r in payload.rows]
    empty = [r.row for r, desc in cleaned if not desc]
    if empty:
        raise HTTPException(status_code=422, detail="Description is empty for row(s): "
                            + ", ".join(str(e) for e in empty[:20]))
    keys = _existing_expense_keys(db, uid, [r.date for r in payload.rows])
    new, skipped = [], []
    for r, desc in cleaned:
        key = csv_import.duplicate_key(r.date, r.amount, desc)
        if key in keys and not r.keep_duplicate:  # matches an existing expense or an earlier row in this upload
            skipped.append(r.row)
            continue
        keys.add(key)
        new.append(models.Expense(user_id=uid, category_id=r.category_id, amount=r.amount,
                                  description=desc, expense_date=datetime.combine(r.date, time.min)))
    try:
        db.add_all(new)
        db.commit()
    except Exception:
        db.rollback()
        raise HTTPException(status_code=500, detail="Import failed; nothing was saved")
    return {"imported": len(new), "skipped_duplicates": len(skipped), "skipped_rows": skipped}

# SAVINGS GOALS
# Every query goes through goals.py, which filters by the logged-in user; another user's goal or
# contribution behaves exactly like one that doesn't exist (404). Progress is SUM(contributions),
# computed when read; forecasts are estimates computed on the server.

def _own_goal_or_404(db: Session, goal_id: int, user_id: int) -> models.SavingsGoal:
    goal = goals.get_user_goal(db, goal_id, user_id)
    if not goal:
        raise HTTPException(status_code=404, detail="Goal not found")
    return goal


def _goal_response(db: Session, user_id: int, goal_id: int, detail: bool = False) -> dict:
    g = next(g for g in goals.user_forecasts(db, user_id) if g["goal_id"] == goal_id)
    if detail:
        g["contributions"] = [_contribution_response(c) for c in goals.goal_contributions(db, goal_id, user_id)]
    return g


def _contribution_response(c: models.GoalContribution) -> dict:
    return {"contribution_id": c.contribution_id, "goal_id": c.goal_id, "amount": c.amount,
            "contributed_on": c.contributed_on, "note": c.note}


def _check_contribution_date(d):
    if d > goals.latest_contribution_date():
        raise HTTPException(status_code=422, detail="Contribution date can't be in the future")


@app.get("/goals", response_model=List[schemas.GoalResponse])
def list_goals(db: Session = Depends(get_db), current_user: dict = Depends(auth.get_current_user)):
    return goals.user_forecasts(db, current_user["user_id"])


@app.get("/goals/summary", response_model=schemas.GoalsSummary)
def goals_summary(db: Session = Depends(get_db), current_user: dict = Depends(auth.get_current_user)):
    """Dashboard card: totals and the soonest unreached goal's forecast sentence."""
    return goals.summary(db, current_user["user_id"])


@app.post("/goals", response_model=schemas.GoalResponse, status_code=201)
def create_goal(goal: schemas.GoalCreate, db: Session = Depends(get_db),
                current_user: dict = Depends(auth.get_current_user)):
    uid = current_user["user_id"]
    if goal.target_date <= bills.utc_today():
        raise HTTPException(status_code=422, detail="Target date must be in the future")
    if goals.count_goals(db, uid) >= schemas.MAX_GOALS_PER_USER:
        raise HTTPException(status_code=422, detail=f"You can have at most {schemas.MAX_GOALS_PER_USER} goals")
    name = goals.clean_text(goal.name)
    if not name:
        raise HTTPException(status_code=422, detail="Name is required")
    g = models.SavingsGoal(user_id=uid, name=name, target_amount=goal.target_amount, target_date=goal.target_date)
    db.add(g)
    db.commit()
    return _goal_response(db, uid, g.goal_id)


@app.get("/goals/{goal_id}", response_model=schemas.GoalDetailResponse)
def get_goal(goal_id: int, db: Session = Depends(get_db), current_user: dict = Depends(auth.get_current_user)):
    uid = current_user["user_id"]
    _own_goal_or_404(db, goal_id, uid)
    return _goal_response(db, uid, goal_id, detail=True)


@app.put("/goals/{goal_id}", response_model=schemas.GoalResponse)
def update_goal(goal_id: int, update: schemas.GoalUpdate, db: Session = Depends(get_db),
                current_user: dict = Depends(auth.get_current_user)):
    uid = current_user["user_id"]
    g = _own_goal_or_404(db, goal_id, uid)
    fields = update.model_dump(exclude_unset=True)
    if any(v is None for v in fields.values()):
        raise HTTPException(status_code=422, detail="Fields can't be set to null")
    if "name" in fields:
        fields["name"] = goals.clean_text(fields["name"])
        if not fields["name"]:
            raise HTTPException(status_code=422, detail="Name is required")
    for k, v in fields.items():
        setattr(g, k, v)
    db.commit()
    return _goal_response(db, uid, goal_id)


@app.delete("/goals/{goal_id}", status_code=204)
def delete_goal(goal_id: int, db: Session = Depends(get_db), current_user: dict = Depends(auth.get_current_user)):
    g = _own_goal_or_404(db, goal_id, current_user["user_id"])
    g.deleted_at = datetime.utcnow()  # soft delete; its contributions stay but are no longer reachable
    db.commit()


@app.post("/goals/{goal_id}/contributions", response_model=schemas.ContributionResponse, status_code=201)
def add_contribution(goal_id: int, body: schemas.ContributionCreate, db: Session = Depends(get_db),
                     current_user: dict = Depends(auth.get_current_user)):
    uid = current_user["user_id"]
    _own_goal_or_404(db, goal_id, uid)
    on = body.contributed_on or bills.utc_today()
    _check_contribution_date(on)
    if goals.count_contributions(db, goal_id, uid) >= schemas.MAX_CONTRIBUTIONS_PER_GOAL:
        raise HTTPException(status_code=422, detail=f"A goal can have at most {schemas.MAX_CONTRIBUTIONS_PER_GOAL} contributions")
    c = models.GoalContribution(goal_id=goal_id, user_id=uid, amount=body.amount, contributed_on=on,
                                note=goals.clean_text(body.note))
    db.add(c)
    db.commit()
    db.refresh(c)
    return _contribution_response(c)


@app.put("/goals/{goal_id}/contributions/{contribution_id}", response_model=schemas.ContributionResponse)
def update_contribution(goal_id: int, contribution_id: int, body: schemas.ContributionUpdate,
                        db: Session = Depends(get_db), current_user: dict = Depends(auth.get_current_user)):
    uid = current_user["user_id"]
    c = goals.get_user_contribution(db, goal_id, contribution_id, uid)
    if not c:
        raise HTTPException(status_code=404, detail="Contribution not found")
    fields = body.model_dump(exclude_unset=True)
    if any(fields.get(k) is None for k in ("amount", "contributed_on") if k in fields):
        raise HTTPException(status_code=422, detail="Amount and date can't be set to null")
    if "contributed_on" in fields:
        _check_contribution_date(fields["contributed_on"])
    if "note" in fields:
        fields["note"] = goals.clean_text(fields["note"])
    for k, v in fields.items():
        setattr(c, k, v)
    db.commit()
    db.refresh(c)
    return _contribution_response(c)


@app.delete("/goals/{goal_id}/contributions/{contribution_id}", status_code=204)
def delete_contribution(goal_id: int, contribution_id: int, db: Session = Depends(get_db),
                        current_user: dict = Depends(auth.get_current_user)):
    c = goals.get_user_contribution(db, goal_id, contribution_id, current_user["user_id"])
    if not c:
        raise HTTPException(status_code=404, detail="Contribution not found")
    db.delete(c)
    db.commit()


@app.get("/users/me/savings-settings", response_model=schemas.SavingsSettingsResponse)
def get_savings_settings(db: Session = Depends(get_db), current_user: dict = Depends(auth.get_current_user)):
    return {"monthly_savings": goals.monthly_savings(db, current_user["user_id"])}


@app.put("/users/me/savings-settings", response_model=schemas.SavingsSettingsResponse)
def set_savings_settings(body: schemas.SavingsSettings, db: Session = Depends(get_db),
                         current_user: dict = Depends(auth.get_current_user)):
    user = crud.get_user_by_id(db, current_user["user_id"])
    if not user or user.deleted_at:
        raise HTTPException(status_code=404, detail="User not found")
    user.monthly_savings = body.monthly_savings
    db.commit()
    return {"monthly_savings": user.monthly_savings}


# RECURRING BILLS
# Every query goes through bills.user_bills / bills.get_user_bill, which filter by the logged-in
# user; another user's bill id behaves exactly like one that doesn't exist (404).

def _bill_response(b: models.RecurringBill) -> dict:
    return {"bill_id": b.bill_id, "name": b.name, "amount": b.amount, "category_id": b.category_id,
            "category_name": b.category.name if b.category else None, "frequency": b.frequency,
            "next_due_date": b.next_due_date, "is_active": b.is_active}


def _own_bill_or_404(db: Session, bill_id: int, user_id: int) -> models.RecurringBill:
    bill = bills.get_user_bill(db, bill_id, user_id)
    if not bill:
        raise HTTPException(status_code=404, detail="Bill not found")
    return bill


def _own_category_or_404(db: Session, category_id: int, user_id: int):
    if not crud.get_user_category(db, category_id, user_id):
        raise HTTPException(status_code=404, detail="Category not found")


@app.get("/bills", response_model=List[schemas.BillResponse])
def list_bills(db: Session = Depends(get_db), current_user: dict = Depends(auth.get_current_user)):
    return [_bill_response(b) for b in bills.user_bills(db, current_user["user_id"])]


@app.post("/bills", response_model=schemas.BillResponse, status_code=201)
def create_bill(bill: schemas.BillCreate, db: Session = Depends(get_db),
                current_user: dict = Depends(auth.get_current_user)):
    uid = current_user["user_id"]
    _own_category_or_404(db, bill.category_id, uid)
    b = models.RecurringBill(user_id=uid, category_id=bill.category_id, name=bill.name, amount=bill.amount,
                             frequency=bill.frequency, next_due_date=bill.next_due_date,
                             anchor_day=bill.next_due_date.day, is_active=bill.is_active)
    db.add(b)
    db.commit()
    db.refresh(b)
    return _bill_response(b)


@app.get("/bills/upcoming", response_model=schemas.UpcomingBills)
def upcoming_bills(days: int = Query(bills.UPCOMING_DAYS, ge=1, le=366), db: Session = Depends(get_db),
                   current_user: dict = Depends(auth.get_current_user)):
    """Unpaid occurrences of active bills due within `days` (overdue ones included) and their total."""
    return bills.upcoming(db, current_user["user_id"], days=days)


@app.get("/bills/suggestions", response_model=List[schemas.BillSuggestion])
def bill_suggestions(db: Session = Depends(get_db), current_user: dict = Depends(auth.get_current_user)):
    """Expenses that look recurring. Suggestions only: the user creates a bill with POST /bills."""
    return bills.suggestions_for_user(db, current_user["user_id"])


@app.put("/bills/{bill_id}", response_model=schemas.BillResponse)
def update_bill(bill_id: int, update: schemas.BillUpdate, db: Session = Depends(get_db),
                current_user: dict = Depends(auth.get_current_user)):
    uid = current_user["user_id"]
    b = _own_bill_or_404(db, bill_id, uid)
    fields = update.model_dump(exclude_unset=True)
    if any(fields.get(k) is None for k in fields):
        raise HTTPException(status_code=422, detail="Fields can't be set to null")
    if "category_id" in fields:
        _own_category_or_404(db, fields["category_id"], uid)
    for k, v in fields.items():
        setattr(b, k, v)
    if "next_due_date" in fields:
        b.anchor_day = fields["next_due_date"].day
    db.commit()
    db.refresh(b)
    return _bill_response(b)


@app.delete("/bills/{bill_id}", response_model=schemas.BillResponse)
def delete_bill(bill_id: int, db: Session = Depends(get_db), current_user: dict = Depends(auth.get_current_user)):
    """Deletes the bill only. Expenses created by paying it are ordinary expenses and stay."""
    b = _own_bill_or_404(db, bill_id, current_user["user_id"])
    resp = _bill_response(b)
    db.delete(b)
    db.commit()
    return resp


@app.post("/bills/{bill_id}/pay", response_model=schemas.BillPayResult)
def pay_bill(bill_id: int, pay: schemas.BillPay = None, db: Session = Depends(get_db),
             current_user: dict = Depends(auth.get_current_user)):
    """Record the next occurrence as paid: create the matching expense and move the due date
    forward one period, in one transaction."""
    pay = pay or schemas.BillPay()
    uid = current_user["user_id"]
    b = _own_bill_or_404(db, bill_id, uid)
    if not b.is_active:
        raise HTTPException(status_code=409, detail="This bill is paused; resume it before marking it paid")
    if pay.due_date and pay.due_date != b.next_due_date:
        raise HTTPException(status_code=409, detail=f"This bill's next due date is now {b.next_due_date.isoformat()}; "
                                                    "it may already have been paid")
    _own_category_or_404(db, b.category_id, uid)
    paid_on = pay.paid_on or bills.utc_today()
    expense = models.Expense(user_id=uid, category_id=b.category_id, amount=b.amount, description=b.name,
                             expense_date=datetime.combine(paid_on, datetime.min.time()))
    db.add(expense)
    b.next_due_date = bills.advance(b.next_due_date, b.frequency, b.anchor_day)
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise HTTPException(status_code=500, detail="Couldn't record the payment; nothing was changed")
    db.refresh(b)
    db.refresh(expense)
    return {"bill": _bill_response(b), "expense": expense}

# BUDGETS
@app.post("/budgets", response_model=schemas.BudgetResponse)
def create_budget(
    budget: schemas.BudgetCreate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(auth.get_current_user)  # Use auth.get_current_user
):
    """Create a new budget for authenticated user"""
    user = crud.get_user_by_id(db, current_user['user_id'])
    if not user or user.deleted_at:
        raise HTTPException(status_code=404, detail="User not found")
    
    if budget.category_id is not None:
        category = crud.get_user_category(db, budget.category_id, user.user_id)
        if not category:
            raise HTTPException(status_code=404, detail="Category not found")
    
    db_budget = crud.create_budget(
        db=db,
        user_id=user.user_id,
        amount=budget.amount,
        category_id=budget.category_id,
        period=budget.period,
        start_date=budget.start_date,
        end_date=budget.end_date,
        alert_threshold=budget.alert_threshold
    )

    response = schemas.BudgetResponse.model_validate(db_budget)
    if db_budget.category_id:
        category = crud.get_category_by_id(db, db_budget.category_id)
        response.category_name = category.name if category else None
    else:
        response.category_name = "Overall Budget"
    
    return response


@app.get("/budgets", response_model=List[schemas.BudgetResponse])
def get_budgets(
    active_only: bool = True,
    db: Session = Depends(get_db),
    current_user: dict = Depends(auth.get_current_user)
):
    """Get all budgets for authenticated user"""
    user = crud.get_user_by_id(db, current_user['user_id'])
    if not user or user.deleted_at:
        raise HTTPException(status_code=404, detail="User not found")
    
    budgets = crud.get_user_budgets(db, user.user_id, active_only=active_only)
    
    responses = []
    for budget in budgets:
        response = schemas.BudgetResponse.model_validate(budget)
        if budget.category_id:
            category = crud.get_category_by_id(db, budget.category_id)
            response.category_name = category.name if category else None
        else:
            response.category_name = "Overall Budget"
        responses.append(response)
    
    return responses


@app.get("/budgets/status", response_model=List[schemas.BudgetStatus])
def get_budget_statuses(
    db: Session = Depends(get_db),
    current_user: dict = Depends(auth.get_current_user)
):
    """Get spending status for all budgets"""
    user = crud.get_user_by_id(db, current_user['user_id'])
    if not user or user.deleted_at:
        raise HTTPException(status_code=404, detail="User not found")
    
    return crud.get_all_budget_statuses(db, user.user_id)


@app.get("/budgets/alerts")
def get_budget_alerts(
    db: Session = Depends(get_db),
    current_user: dict = Depends(auth.get_current_user)
):
    """Dashboard alert banners and the overall line, worded exactly as the AI budget check words them"""
    user = crud.get_user_by_id(db, current_user['user_id'])
    if not user or user.deleted_at:
        raise HTTPException(status_code=404, detail="User not found")
    return budget_alerts.dashboard_alerts(budget_alerts.summarize_budgets(crud.get_all_budget_statuses(db, user.user_id)))


@app.get("/budgets/{budget_id}", response_model=schemas.BudgetResponse)
def get_budget(
    budget_id: int,
    db: Session = Depends(get_db),
    current_user: dict = Depends(auth.get_current_user)
):
    """Get specific budget"""
    budget = crud.get_budget_by_id(db, budget_id)
    # Another user's budget looks exactly like a missing one, so ids can't be probed
    if not budget or budget.user_id != current_user['user_id']:
        raise HTTPException(status_code=404, detail="Budget not found")
    
    response = schemas.BudgetResponse.model_validate(budget)
    if budget.category_id:
        category = crud.get_category_by_id(db, budget.category_id)
        response.category_name = category.name if category else None
    else:
        response.category_name = "Overall Budget"
    
    return response


@app.put("/budgets/{budget_id}", response_model=schemas.BudgetResponse)
def update_budget(
    budget_id: int,
    budget_update: schemas.BudgetUpdate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(auth.get_current_user)
):
    """Update existing budget"""
    budget = crud.get_budget_by_id(db, budget_id)
    # Another user's budget looks exactly like a missing one, so ids can't be probed
    if not budget or budget.user_id != current_user['user_id']:
        raise HTTPException(status_code=404, detail="Budget not found")
    
    updated = crud.update_budget(
        db=db,
        budget_id=budget_id,
        amount=budget_update.amount,
        period=budget_update.period,
        end_date=budget_update.end_date,
        is_active=budget_update.is_active,
        alert_threshold=budget_update.alert_threshold
    )
    
    response = schemas.BudgetResponse.model_validate(updated)
    if updated.category_id:
        category = crud.get_category_by_id(db, updated.category_id)
        response.category_name = category.name if category else None
    else:
        response.category_name = "Overall Budget"
    
    return response


@app.delete("/budgets/{budget_id}")
def delete_budget(
    budget_id: int,
    db: Session = Depends(get_db),
    current_user: dict = Depends(auth.get_current_user)
):
    """Delete budget"""
    budget = crud.get_budget_by_id(db, budget_id)
    # Another user's budget looks exactly like a missing one, so ids can't be probed
    if not budget or budget.user_id != current_user['user_id']:
        raise HTTPException(status_code=404, detail="Budget not found")
    
    crud.soft_delete_budget(db, budget_id)
    return {"message": "Budget deleted successfully"}

# AI query endpoint
@app.post("/ai/query", response_model=AIResponse)
@limiter.limit("20/minute")
def ai_query(
    request: Request,
    ai_request: AIRequest,
    db: Session = Depends(get_db),
    current_user: dict = Depends(auth.get_current_user)
):
    user = crud.get_user_by_id(db, current_user['user_id'])
    if user is None or user.deleted_at:
        raise HTTPException(status_code=404, detail="User not found or inactive")

    parsed_intent = parse_intent(ai_request.query)
    result = process_ai_query(parsed_intent=parsed_intent, db=db, user_id=current_user['user_id'])

    # Expense logging needs the structured confirm flow; everything else gets a Claude-written reply.
    # The rule-based result is kept for chart data and as the fallback if the LLM is unavailable.
    # Demo guests get a small daily allowance of Claude-written replies; after that the
    # rule-based answer (computed the same way, at no cost) is returned with a note.
    wants_llm = llm_enabled() and parsed_intent.intent != IntentType.create_expense
    if wants_llm and not guest.take_ai_reply(db, user):
        wants_llm = False
        result.response += (f"\n\n(Demo accounts get {guest.GUEST_DAILY_AI_REPLIES} AI-written replies a day; "
                            "this answer comes from SpendSense's built-in calculator. Create an account for more.)")
    if wants_llm:
        # Comparisons are answered from the SQL figures alone, so the model can't drift to other numbers
        facts_only = parsed_intent.intent in (IntentType.compare_months, IntentType.goal_status)
        reply = generate_llm_reply(
            query=ai_request.query,
            financial_context=None if facts_only else build_financial_context(db, current_user['user_id']),
            history=ai_request.context,
            computed={"response": result.response, "data": result.data},
            facts_only=facts_only,
            facts_prompt=GOALS_FACTS_PROMPT if parsed_intent.intent == IntentType.goal_status else None,
        )
        if reply:
            result.response = reply
            result.execution_status = "success"
    if parsed_intent.intent == IntentType.goal_status and result.data and result.data.get("count"):
        # Added by the server, whoever wrote the reply, so it can never be left out
        result.response += f"\n\n{goals.DISCLAIMER}"
    return result

# Monthly Expense Summary
@app.get("/users/{user_id}/expenses/summary", response_model=schemas.ExpenseSummaryResponse)
def monthly_summary(
    user_id: int,
    month: int = Query(..., ge=1, le=12),
    year: int = Query(..., ge=2000, le=2100),
    db: Session = Depends(get_db),
    current_user: dict = Depends(auth.get_current_user)
):
    _require_self(user_id, current_user)
    if not crud.get_user_by_id(db, user_id):
        raise HTTPException(status_code=404, detail="User not found")

    summary = crud.get_monthly_expense_summary(db, user_id, month, year)
    return schemas.ExpenseSummaryResponse(user_id=user_id, month=month, year=year, **summary)

# Get current authenticated user's profile
@app.get("/users/me", response_model=schemas.UserResponse)
def get_current_user_profile(
    db: Session = Depends(get_db),
    current_user: dict = Depends(auth.get_current_user)
):
    """Get current authenticated user's profile"""
    user = crud.get_user_by_id(db, current_user['user_id'])
    
    if not user or user.deleted_at:
        raise HTTPException(status_code=404, detail="User not found")
    
    return user

# Save a chat message
@app.post("/users/{user_id}/chat", response_model=schemas.ChatMessageResponse)
def save_chat_message(
    user_id: int,
    chat: schemas.ChatMessageCreate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(auth.get_current_user)
):
    _require_self(user_id, current_user)
    db_chat = models.ChatMessage(
        user_id=user_id,
        sender=chat.sender,
        message=chat.message
    )
    db.add(db_chat)
    db.commit()
    db.refresh(db_chat)
    return db_chat

# Get chat history
@app.get("/users/{user_id}/chat", response_model=list[schemas.ChatMessageResponse])
def get_chat_history(user_id: int, db: Session = Depends(get_db), current_user: dict = Depends(auth.get_current_user)):
    if user_id != current_user['user_id']:
        raise HTTPException(status_code=403, detail="Not authorized")
    return db.query(models.ChatMessage)\
             .filter(models.ChatMessage.user_id == user_id)\
             .order_by(models.ChatMessage.created_at)\
             .all()

# Get all categories
@app.get("/categories", response_model=List[schemas.CategoryResponse])
def get_all_categories(
    db: Session = Depends(get_db),
    current_user: dict = Depends(auth.get_current_user)
):
    return crud.get_user_categories(db, current_user['user_id'])

@app.get("/expenses", response_model=List[schemas.ExpenseResponse])
def get_user_expenses(
    db: Session = Depends(get_db),
    current_user: dict = Depends(auth.get_current_user)
):
    """Get all expenses for authenticated user"""
    user = crud.get_user_by_id(db, current_user['user_id'])
    if not user or user.deleted_at:
        raise HTTPException(status_code=404, detail="User not found")
    
    expenses = db.query(models.Expense)\
        .filter(models.Expense.user_id == current_user['user_id'])\
        .filter(models.Expense.deleted_at == None)\
        .order_by(models.Expense.expense_date.desc())\
        .all()
    
    return expenses

@app.get("/expenses/trend")
def get_expense_trend(
    months: int = Query(6, ge=1, le=24),
    db: Session = Depends(get_db),
    current_user: dict = Depends(auth.get_current_user)
):
    """Return monthly spending totals for the past N months, oldest first."""
    user = crud.get_user_by_id(db, current_user['user_id'])
    if not user or user.deleted_at:
        raise HTTPException(status_code=404, detail="User not found")

    result = []
    current = datetime.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    for _ in range(months):
        m, y = current.month, current.year
        start, end = crud.month_bounds(y, m)
        total = db.query(func.sum(models.Expense.amount)).filter(
            models.Expense.user_id == current_user['user_id'],
            models.Expense.deleted_at == None,
            models.Expense.expense_date >= start,
            models.Expense.expense_date < end
        ).scalar() or 0.0

        result.append({
            "month": m,
            "year": y,
            "label": current.strftime("%b %Y"),
            "total": round(float(total), 2)
        })

        current = (current - timedelta(days=1)).replace(day=1)

    result.reverse()
    return {"trend": result}


@app.get("/expenses/summary", response_model=schemas.ExpenseSummaryResponse)
def get_expense_summary(
    month: int = Query(..., ge=1, le=12),
    year: int = Query(..., ge=2000, le=2100),
    db: Session = Depends(get_db),
    current_user: dict = Depends(auth.get_current_user)
):
    """Get expense summary for authenticated user"""
    user = crud.get_user_by_id(db, current_user['user_id'])
    if not user or user.deleted_at:
        raise HTTPException(status_code=404, detail="User not found")

    summary = crud.get_monthly_expense_summary(db, current_user['user_id'], month, year)
    return schemas.ExpenseSummaryResponse(
        user_id=current_user['user_id'], 
        month=month, 
        year=year, 
        **summary
    )