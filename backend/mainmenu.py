from fastapi import FastAPI, HTTPException, Depends, Query, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.orm import Session
from sqlalchemy import func
from datetime import datetime, timedelta, time
from typing import List
import os
from dotenv import load_dotenv

# Rate limiting
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from fastapi import Request


import csv_import
import auth  # Import the module, not individual functions yet
from database import models, database, schemas, crud
from database.database import engine, SessionLocal
from database.migrations import run_migrations

from ai.processor import process_ai_query
from ai.parser import parse_intent
from ai.llm import llm_enabled, build_financial_context, generate_llm_reply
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
        db.query(models.Budget.budget_id).filter(models.Budget.category_id == category_id).first()
    if in_use:
        raise HTTPException(status_code=400, detail="Category is in use by expenses or budgets")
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
    if not expense:
        raise HTTPException(status_code=404, detail="Expense not found")
    if expense.user_id != current_user['user_id']:
        raise HTTPException(status_code=403, detail="Not authorized")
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
    if not expense:
        raise HTTPException(status_code=404, detail="Expense not found")
    if expense.user_id != current_user['user_id']:
        raise HTTPException(status_code=403, detail="Not authorized")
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
    amount_col: int = Query(..., ge=0),
    day_first: bool = False,
    positive_is_spending: bool = False,
    db: Session = Depends(get_db),
    current_user: dict = Depends(auth.get_current_user),
):
    """Every row parsed with the chosen mapping: good rows with a suggested category and a
    duplicate flag, plus the rows that couldn't be parsed and why. Nothing is saved."""
    headers, records = _read_csv_or_400(await _read_csv_body(request))
    uid = current_user["user_id"]
    mapping = {"date": date_col, "description": description_col, "amount": amount_col}
    try:
        result = csv_import.parse_rows(headers, records, mapping, _user_categories(db, uid), set(),
                                       day_first=day_first, positive_is_spending=positive_is_spending)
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
    and description) are skipped."""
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
        if key in keys:  # matches an existing expense or an earlier row in this upload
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


@app.get("/budgets/{budget_id}", response_model=schemas.BudgetResponse)
def get_budget(
    budget_id: int,
    db: Session = Depends(get_db),
    current_user: dict = Depends(auth.get_current_user)
):
    """Get specific budget"""
    budget = crud.get_budget_by_id(db, budget_id)
    if not budget:
        raise HTTPException(status_code=404, detail="Budget not found")
    if budget.user_id != current_user['user_id']:
        raise HTTPException(status_code=403, detail="Not authorized")
    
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
    if not budget:
        raise HTTPException(status_code=404, detail="Budget not found")
    if budget.user_id != current_user['user_id']:
        raise HTTPException(status_code=403, detail="Not authorized")
    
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
    if not budget:
        raise HTTPException(status_code=404, detail="Budget not found")
    if budget.user_id != current_user['user_id']:
        raise HTTPException(status_code=403, detail="Not authorized")
    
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
    if llm_enabled() and parsed_intent.intent != IntentType.create_expense:
        reply = generate_llm_reply(
            query=ai_request.query,
            financial_context=build_financial_context(db, current_user['user_id']),
            history=ai_request.context,
            computed={"response": result.response, "data": result.data},
        )
        if reply:
            result.response = reply
            result.execution_status = "success"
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