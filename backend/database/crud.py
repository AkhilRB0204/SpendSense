from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy import func
from datetime import datetime, timedelta
from database import models
from scope import owns, as_view, personal_user, row_view
import bills
from auth import hash_password, verify_password
from typing import Dict, List
from decimal import Decimal

#  USERS 

def create_user(db: Session, name: str, email: str, password: str):
    # Hash the password and create a new user
    hashed_pwd = hash_password(password)
    db_user = models.User(name=name, email=email, password=hashed_pwd)
    db.add(db_user)
    db.commit()
    db.refresh(db_user)
    ensure_default_categories(db, db_user.user_id)
    return db_user

def update_user(db: Session, user_id: int, name: str = None, email: str = None, password: str = None):
    # Update user details
    user = get_user_by_id(db, user_id)
    if not user:
        return None
    if name:
        user.name = name
    if email:
        user.email = email
    if password:
        user.password = hash_password(password)
    db.commit()
    db.refresh(user)
    return user

def soft_delete_user(db: Session, user_id: int):
    # delete a user by setting deleted_at timestamp
    user = get_user_by_id(db, user_id)
    if not user:
        return None
    user.deleted_at = datetime.utcnow()
    db.commit()
    db.refresh(user)
    return user


def get_user_by_email(db: Session, email: str, include_deleted: bool = False):
    # Retrieve a user from the database by email (emails stay unique even after soft delete)
    query = db.query(models.User).filter(models.User.email == email)
    if not include_deleted:
        query = query.filter(models.User.deleted_at.is_(None))
    return query.first()

def get_user_by_id(db: Session, user_id: int):
    # Retrieve a user from the database by user_id
    return db.query(models.User).filter(models.User.user_id == user_id, models.User.deleted_at.is_(None)).first()


def verify_user_credentials(db: Session, email: str, password: str):
    # Verify user credentials; return user if valid, else None
    user = get_user_by_email(db, email)
    # Give the connection back before the deliberately slow bcrypt check (~0.2 s of CPU): under a
    # burst of logins, connections held during hashing exhausted the pool. close() detaches the
    # user with its loaded columns intact; the session reconnects if it's used again.
    db.close()
    # Demo guests have no usable password; they only ever sign in through POST /users/guest
    if user and not user.is_guest and verify_password(password, user.password):
        return user
    return None

#  CATEGORIES 

# Every new user starts with these, so the expense form and AI chat have categories to match
DEFAULT_CATEGORIES = ['Food', 'Rent', 'Transportation', 'Utilities', 'Entertainment', 'Shopping', 'Health']

def get_category_by_name(db: Session, name: str, user_id: int):
    # Retrieve one of the user's categories by name (case-insensitive)
    return db.query(models.Category).filter(
        owns(models.Category, user_id),
        func.lower(models.Category.name) == name.strip().lower()
    ).first()

def get_category_by_id(db: Session, category_id: int):
    # Retrieve a category by its ID, whoever owns it (internal lookups only)
    return db.query(models.Category).filter(models.Category.category_id == category_id).first()

def get_user_category(db: Session, category_id: int, user_id: int):
    # Retrieve a category only if it belongs to the user; endpoints use this so other users' IDs look missing
    return db.query(models.Category).filter(
        models.Category.category_id == category_id,
        owns(models.Category, user_id)
    ).first()

def get_user_categories(db: Session, user_id: int):
    return db.query(models.Category).filter(owns(models.Category, user_id))\
        .order_by(models.Category.name).all()

def create_category(db: Session, name: str, user_id: int):
    # Create a new category owned by the user
    v = as_view(user_id)  # household categories have household_id set and no owner user
    db_category = models.Category(name=name, user_id=None if v.is_household else v.user_id,
                                  household_id=v.household_id)
    db.add(db_category)
    db.commit()
    db.refresh(db_category)
    return db_category

def ensure_default_categories(db: Session, user_id: int):
    # Add any default category the user doesn't already have
    existing = {c.name.lower() for c in get_user_categories(db, user_id)}
    missing = [n for n in DEFAULT_CATEGORIES if n.lower() not in existing]
    for name in missing:
        v = as_view(user_id)
        db.add(models.Category(name=name, user_id=None if v.is_household else v.user_id,
                               household_id=v.household_id))
    if missing:
        db.commit()

#  EXPENSES 

def create_expense(db: Session, user_id: int, category_id: int, amount: float, description: str, expense_date: datetime = None):
    # Create a new expense linked to a user and category
    v = as_view(user_id)  # in a household view, user_id records who added it
    db_expense = models.Expense(
        user_id=v.user_id,
        household_id=v.household_id,
        category_id=category_id,
        amount=amount,
        description=description,
        expense_date=expense_date if expense_date else datetime.utcnow()
        # created_at will be set automatically by default in the model
    )
    db.add(db_expense)
    db.commit()
    db.refresh(db_expense)
    return db_expense

def get_expense_by_id(db: Session, expense_id: int):
    # Retrieve a (non-deleted) expense by its ID
    return db.query(models.Expense).filter(
        models.Expense.expense_id == expense_id,
        models.Expense.deleted_at.is_(None)
    ).first()

def update_expense(db: Session, expense_id: int, amount: float = None, description: str = None, category_id: int = None,
                   expense_date: datetime = None):
    # Update expense details
    expense = get_expense_by_id(db, expense_id)
    if not expense:
        return None
    if amount is not None:
        expense.amount = amount
    if description is not None:
        expense.description = description
    if category_id is not None:
        expense.category_id = category_id
    if expense_date is not None:
        expense.expense_date = expense_date
    # Write every field this edit sent, even ones equal to what this session read. Otherwise
    # SQLAlchemy writes only the changed columns, and two simultaneous edits can leave a mix of
    # both (one edit's category with the other's amount). This way the last edit wins as a whole.
    for field, value in (("amount", amount), ("description", description),
                         ("category_id", category_id), ("expense_date", expense_date)):
        if value is not None:
            flag_modified(expense, field)
    db.commit()
    db.refresh(expense)
    return expense

def soft_delete_expense(db: Session, expense_id: int):
    # Soft delete an expense by setting deleted_at timestamp
    expense = get_expense_by_id(db, expense_id)
    if not expense:
        return None
    expense.deleted_at = datetime.utcnow()
    db.commit()
    db.refresh(expense)
    return expense

def get_expenses(db: Session):
    # Retrieve all expenses
    return db.query(models.Expense).all()


def month_bounds(year: int, month: int):
    # First moment of the month and of the next one, for start <= date < end filters
    start_date = datetime(year, month, 1)
    if month == 12:
        return start_date, datetime(year + 1, 1, 1)
    return start_date, datetime(year, month + 1, 1)


def get_monthly_expense_summary(db: Session, user_id: int, month: int, year: int):
    # Compute start and end dates for the month
    start_date, end_date = month_bounds(year, month)

    # Total number of days in the month
    total_days = (end_date - start_date).days

    # Days the average is spread over: the whole month once it's over, only the days
    # so far (including today) while it's in progress, none for a future month
    today = datetime.now()
    is_current_month = start_date <= today < end_date
    if today >= end_date:
        days_elapsed = total_days
    elif is_current_month:
        days_elapsed = (today.date() - start_date.date()).days + 1
    else:
        days_elapsed = 0

    # Calculate total spent by user in the month 
    total_expense = (
        db.query(func.sum(models.Expense.amount))
        .filter(owns(models.Expense, user_id))
        .filter(models.Expense.deleted_at.is_(None))
        .filter(models.Expense.expense_date >= start_date)
        .filter(models.Expense.expense_date < end_date)
        .scalar()
    ) or Decimal("0")

    # Calculate average spending per day
    average_per_day = round(total_expense / days_elapsed, 2) if days_elapsed > 0 else Decimal("0")

    # Calculate spending breakdown by category
    category_data = (
        db.query(
            models.Category.name,
            func.sum(models.Expense.amount)
        )
        .join(models.Expense, models.Expense.category_id == models.Category.category_id)
        .filter(owns(models.Expense, user_id))
        .filter(models.Expense.deleted_at.is_(None))
        .filter(models.Expense.expense_date >= start_date)
        .filter(models.Expense.expense_date < end_date)
        .group_by(models.Category.name)
        .all()
    )

    # Format results as dictionary {category_name: total_amount}
    category_breakdown: Dict[str, float] = {name: round(total, 2) for name, total in category_data}

    # Return summary dictionary
    return {
        "total_expense": round(total_expense, 2),
        "average_per_day": average_per_day,
        "total_days": total_days,
        "days_elapsed": days_elapsed,
        "is_current_month": is_current_month,
        "start_date": start_date,
        "end_date": end_date,
        "by_category": category_breakdown
    }



def create_budget(db: Session, user_id: int, category_id: int = None, amount: float = 0, 
                  start_date: datetime = None, period: str = "monthly", 
                  end_date: datetime = None, alert_threshold: float = 0.8):
    """Create a new budget"""
    if not start_date:
        # Start at the beginning of the current period, so earlier spending this period counts
        start_date, _ = period_bounds(period, datetime.utcnow())
    v = as_view(user_id)
    db_budget = models.Budget(
        user_id=v.user_id,
        household_id=v.household_id,
        category_id=category_id,
        amount=amount,
        period=period,
        start_date=start_date,
        end_date=end_date,
        alert_threshold=alert_threshold,
        is_active=1
    )
    db.add(db_budget)
    db.commit()
    db.refresh(db_budget)
    return db_budget

def get_budget_by_id(db: Session, budget_id: int):
    """Retrieve a budget by its ID"""
    return db.query(models.Budget).filter(
        models.Budget.budget_id == budget_id,
        models.Budget.deleted_at.is_(None)
    ).first()

def get_user_budgets(db: Session, user_id: int, active_only: bool = True):
    """Get all budgets for a user"""
    query = db.query(models.Budget).filter(
        owns(models.Budget, user_id),
        models.Budget.deleted_at.is_(None)
    )
    if active_only:
        query = query.filter(models.Budget.is_active == 1)
    return query.all()

def get_budget_by_category(db: Session, user_id: int, category_id: int = None):
    """Get budget for a specific category (or overall budget if category_id is None)"""
    return db.query(models.Budget).filter(
        owns(models.Budget, user_id),
        models.Budget.category_id == category_id,
        models.Budget.is_active == 1,
        models.Budget.deleted_at.is_(None)
    ).first()

def update_budget(db: Session, budget_id: int, amount: float = None, 
                  period: str = None, end_date: datetime = None, 
                  is_active: int = None, alert_threshold: float = None):
    """Update an existing budget"""
    budget = get_budget_by_id(db, budget_id)
    if not budget:
        return None
    
    if amount is not None:
        budget.amount = amount
    if period is not None:
        budget.period = period
    if end_date is not None:
        budget.end_date = end_date
    if is_active is not None:
        budget.is_active = is_active
    if alert_threshold is not None:
        budget.alert_threshold = alert_threshold
    
    budget.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(budget)
    return budget

def soft_delete_budget(db: Session, budget_id: int):
    """Soft delete a budget by setting deleted_at timestamp"""
    budget = get_budget_by_id(db, budget_id)
    if not budget:
        return None
    
    budget.deleted_at = datetime.utcnow()
    db.commit()
    db.refresh(budget)
    return budget

def deactivate_budget(db: Session, budget_id: int):
    """Deactivate a budget (set is_active to 0)"""
    return update_budget(db, budget_id, is_active=0)

def activate_budget(db: Session, budget_id: int):
    """Activate a budget (set is_active to 1)"""
    return update_budget(db, budget_id, is_active=1)

def period_bounds(period: str, at: datetime):
    """Start and end (exclusive) of the daily/weekly/monthly/yearly period containing `at`."""
    day = datetime(at.year, at.month, at.day)
    if period == "daily":
        return day, day + timedelta(days=1)
    if period == "weekly":
        start = day - timedelta(days=day.weekday())  # Monday
        return start, start + timedelta(days=7)
    if period == "yearly":
        return datetime(at.year, 1, 1), datetime(at.year + 1, 1, 1)
    # monthly, and the default for anything unrecognized
    start = datetime(at.year, at.month, 1)
    end = datetime(at.year + 1, 1, 1) if at.month == 12 else datetime(at.year, at.month + 1, 1)
    return start, end

def get_budget_period_dates(budget: models.Budget):
    """Calculate the current period start and end dates for a budget"""
    start, end = period_bounds(budget.period, datetime.utcnow())

    # Respect budget start_date if it's later than calculated start
    if budget.start_date > start:
        start = budget.start_date
    
    # Respect budget end_date if set and earlier than calculated end
    if budget.end_date and budget.end_date < end:
        end = budget.end_date
    
    return start, end

def get_budget_status(db: Session, budget_id: int):
    """Get spending status for a specific budget"""
    budget = get_budget_by_id(db, budget_id)
    if not budget:
        return None
    
    start_date, end_date = get_budget_period_dates(budget)
    
    # Calculate total spent in current period
    query = db.query(func.sum(models.Expense.amount)).filter(
        owns(models.Expense, row_view(budget)),
        models.Expense.deleted_at.is_(None),
        models.Expense.expense_date >= start_date,
        models.Expense.expense_date < end_date
    )
    
    # Filter by category if budget is category-specific
    if budget.category_id:
        query = query.filter(models.Expense.category_id == budget.category_id)
    
    spent_amount = query.scalar() or Decimal("0")  # Decimal, like budget.amount

    # Known charges still to come this period: unpaid occurrences of the user's active bills
    # (this category's bills for a category budget, all bills for an overall budget)
    upcoming_bills = bills.bills_due_between(db, row_view(budget), start_date.date(), end_date.date(),
                                             category_id=budget.category_id)
    projected_amount = spent_amount + upcoming_bills

    remaining_amount = budget.amount - spent_amount
    percentage_used = (spent_amount / budget.amount * 100) if budget.amount > 0 else 0
    is_over_budget = spent_amount > budget.amount
    should_alert = percentage_used >= (budget.alert_threshold * 100)
    
    # Calculate days remaining in period
    now = datetime.utcnow()
    if now < end_date:
        days_remaining = (end_date - now).days
    else:
        days_remaining = 0
    
    # Get category name
    category_name = None
    if budget.category_id:
        category = get_category_by_id(db, budget.category_id)
        category_name = category.name if category else None
    else:
        category_name = "Overall Budget"
    
    return {
        "budget_id": budget.budget_id,
        "category_id": budget.category_id,
        "category_name": category_name,
        "budget_amount": budget.amount,
        "spent_amount": round(spent_amount, 2),
        "remaining_amount": round(remaining_amount, 2),
        "percentage_used": round(percentage_used, 2),
        "period": budget.period,
        "is_over_budget": is_over_budget,
        "should_alert": should_alert,
        "days_remaining": days_remaining,
        "upcoming_bills": round(upcoming_bills, 2),
        "projected_amount": round(projected_amount, 2),
        "projected_over_budget": projected_amount > budget.amount,
    }

def get_all_budget_statuses(db: Session, user_id: int) -> List[Dict]:
    """Get spending status for all active budgets of a user"""
    budgets = get_user_budgets(db, user_id, active_only=True)
    statuses = []
    
    for budget in budgets:
        status = get_budget_status(db, budget.budget_id)
        if status:
            statuses.append(status)
    
    return statuses