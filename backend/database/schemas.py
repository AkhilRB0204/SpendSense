from pydantic import AfterValidator, BaseModel, ConfigDict, EmailStr, Field, PlainSerializer, field_validator
from typing import Annotated, Dict, List, Literal, Optional
from datetime import datetime, date
from decimal import Decimal

# Money is exact: Decimal in, Numeric(12, 2) in the database.
MAX_AMOUNT = Decimal("9999999999.99")  # largest value Numeric(12, 2) holds
MAX_EXPENSE_AMOUNT = Decimal("1000000.00")  # per-expense limit; keep in sync with the frontend form
EXPENSE_AMOUNT_MSG = "Amount must be greater than 0 and at most 1,000,000.00"

def _to_cents(v: Decimal) -> Decimal:
    # Reject rather than round: we never silently change an amount the user entered
    if not v.is_finite():
        raise ValueError("Amount must be a number")
    if abs(v) > MAX_AMOUNT:
        raise ValueError("Amount is too large")
    if v != v.quantize(Decimal("0.01")):
        raise ValueError("Amount can have at most 2 decimal places")
    return v.quantize(Decimal("0.01"))

# Dates arrive as MM/DD/YYYY (what the app's forms use) or ISO YYYY-MM-DD (API clients).
# Both parse to midnight, which the budget start-date migration relies on.
DATE_FORMATS = ("%m/%d/%Y", "%Y-%m-%d")

def parse_user_date(v) -> datetime:
    if isinstance(v, str):
        for fmt in DATE_FORMATS:
            try:
                return datetime.strptime(v.strip(), fmt)
            except ValueError:
                pass
    raise ValueError("Date must be MM/DD/YYYY or YYYY-MM-DD, e.g., 12/15/2025 or 2025-12-15")

MoneyIn = Annotated[Decimal, AfterValidator(_to_cents)]


def validate_expense_amount(v: Decimal) -> Decimal:
    """The one expense-amount rule, shared by manual entry and CSV import:
    greater than 0, at most 1,000,000.00, at most 2 decimal places."""
    if not v.is_finite() or v <= 0 or v > MAX_EXPENSE_AMOUNT:
        raise ValueError(EXPENSE_AMOUNT_MSG)
    return _to_cents(v)

# Range is checked before the cents/size check, so 10,000,000,000 gets the range message too
ExpenseAmountIn = Annotated[Decimal, AfterValidator(validate_expense_amount)]
# Pydantic writes Decimal as a JSON string by default; the frontend expects a number.
# A 2-decimal value converts to float without losing a cent.
Money = Annotated[Decimal, PlainSerializer(float, return_type=float)]

# User Schemas
class UserCreate(BaseModel):
    name: str
    email: EmailStr
    password: str  # hashed password expected

class GuestUpgrade(BaseModel):
    """Turn a demo guest into a real account; same rules as sign-up."""
    name: str
    email: EmailStr
    password: str


class GuestTokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_at: Optional[datetime] = None   # guests: when the demo and its data are deleted


class UserLogin(BaseModel):
    email: str
    password: str

class UserResponse(BaseModel):
    user_id: int
    name: str
    email: str
    # Demo guests only; registered accounts get false / null
    is_guest: bool = False
    guest_expires_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


# Category Schemas
MAX_CATEGORY_NAME = 50
MAX_EXPENSE_DESCRIPTION = 255   # the same limit CSV import stores


class CategoryCreate(BaseModel):
    name: str = Field(max_length=MAX_CATEGORY_NAME)

    @field_validator("name")
    @classmethod
    def name_not_blank(cls, v):
        v = v.strip()
        if not v:
            raise ValueError("Category name cannot be empty")
        return v

class CategoryUpdate(CategoryCreate):
    """A rename. A name over the limit is accepted only if it's the name already stored."""
    name: str


class CategoryResponse(BaseModel):
    category_id: int
    name: str

    model_config = ConfigDict(from_attributes=True)

class CategoryExpenseSummary(BaseModel):
    category_name: str
    total: float


# Expense Schemas
class ExpenseCreate(BaseModel):
    category_id: int
    amount: ExpenseAmountIn
    description: str = Field(max_length=MAX_EXPENSE_DESCRIPTION)
    created_at: Optional[datetime] = Field(default=None, validate_default=True)

    @field_validator("created_at", mode="before")
    @classmethod
    def parse_created_at(cls, v):
        if v is None:
            return datetime.utcnow()
        if isinstance(v, datetime):
            return v
        return parse_user_date(v)



class ExpenseUpdate(ExpenseCreate):
    """Like ExpenseCreate, but a description longer than the limit is accepted when it is the one
    already stored (limits apply to new input only; stored data is never truncated). The endpoint
    enforces the limit on any changed description."""
    description: str


# CSV import: rows the user reviewed in the browser. Never trusted: re-validated,
# re-redacted and owned by the logged-in user (there is deliberately no user_id field).
class ImportRow(BaseModel):
    model_config = ConfigDict(extra="forbid")
    row: Optional[int] = None  # row number in the file, echoed back in messages
    date: date
    description: str = Field(min_length=1, max_length=500)
    amount: ExpenseAmountIn
    category_id: int
    keep_duplicate: bool = False  # the user reviewed a flagged duplicate and chose to keep it


class ImportCommit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rows: List[ImportRow] = Field(min_length=1, max_length=5000)


class ImportResult(BaseModel):
    imported: int
    skipped_duplicates: int
    skipped_rows: List[Optional[int]]


class ExpenseResponse(BaseModel):
    expense_id: int
    user_id: int
    category_id: int
    amount: Money
    description: str
    expense_date: datetime
    created_at: datetime
    updated_at: datetime
    deleted_at: Optional[datetime] = None 
    model_config = ConfigDict(from_attributes=True)


# Expense Summary Schemas
class ExpenseSummaryResponse(BaseModel):
    user_id: int
    month: int
    year: int
    day: Optional[int] = None
    week: Optional[int] = None
    quarter: Optional[int] = None
    total_expense: float
    by_category: Dict[str, float]  # e.g., {"Food": 120.5, "Transport": 50}
    total_days: int          # days in the month
    days_elapsed: int        # days the average covers: all of them for a past month, so far for this one
    is_current_month: bool
    average_per_day: float
    start_date: datetime
    end_date: datetime

    model_config = ConfigDict(from_attributes=True)
    
class CategoryExpenseSummary(BaseModel):
    category_name: str
    total: float

# 
class ChatMessageCreate(BaseModel):
    # Used when creating a new chat message
    user_id: int
    sender: str
    message: str

    @field_validator("sender")
    @classmethod
    def sender_must_be_valid(cls, v):
        if v not in ("User", "AI"):
            raise ValueError("sender must be 'User' or 'AI'")
        return v

    @field_validator("message")
    @classmethod
    def message_not_blank(cls, v):
        if not v.strip():
            raise ValueError("Message cannot be empty")
        return v

class ChatMessageResponse(BaseModel):
    # Used when returning messages to frontend
    id: int
    user_id: int
    sender: str
    message: str
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)

class BudgetCreate(BaseModel):
    category_id: Optional[int] = None
    amount: MoneyIn  # Positive, at most 2 decimal places
    start_date: Optional[datetime] = None
    period: str = "monthly"
    end_date: Optional[datetime] = None
    alert_threshold: float = 0.8  # Alert at 80%

    @field_validator("amount")
    @classmethod
    def amount_must_be_positive(cls, v):
        if v <= 0:
            raise ValueError("Budget amount must be positive")
        return v
    
    @field_validator("period")
    @classmethod
    def period_must_be_valid(cls, v):
        valid_periods = ["monthly", "weekly", "yearly", "daily"]
        if v.lower() not in valid_periods:
            raise ValueError(f"Period must be one of: {', '.join(valid_periods)}")
        return v.lower()
    
    @field_validator("alert_threshold")
    @classmethod
    def threshold_must_be_valid(cls, v):
        if v < 0 or v > 1:
            raise ValueError("Alert threshold must be between 0 and 1")
        return v
    
    @field_validator("start_date", "end_date", mode="before")
    @classmethod
    def parse_dates(cls, v):
        if v is None:
            return None
        if isinstance(v, datetime):
            return v
        return parse_user_date(v)


class BudgetUpdate(BaseModel):
    """Schema for updating an existing budget"""
    amount: Optional[MoneyIn] = None
    period: Optional[str] = None
    end_date: Optional[datetime] = None
    is_active: Optional[bool] = None
    alert_threshold: Optional[float] = None

    @field_validator("amount")
    @classmethod
    def amount_must_be_positive(cls, v):
        if v is not None and v <= 0:
            raise ValueError("Budget amount must be positive")
        return v
    
    @field_validator("is_active")
    @classmethod
    def is_active_must_be_valid(cls, v):
        if v is not None and v not in [0, 1]:
            raise ValueError("is_active must be 0 or 1")
        return v

    @field_validator("period")
    @classmethod
    def period_must_be_valid(cls, v):
        if v is None:
            return v
        valid_periods = ["monthly", "weekly", "yearly", "daily"]
        if v.lower() not in valid_periods:
            raise ValueError(f"Period must be one of: {', '.join(valid_periods)}")
        return v.lower()

    @field_validator("alert_threshold")
    @classmethod
    def threshold_must_be_valid(cls, v):
        if v is not None and (v < 0 or v > 1):
            raise ValueError("Alert threshold must be between 0 and 1")
        return v
    


class BudgetResponse(BaseModel):
    """Schema for budget response"""
    budget_id: int
    user_id: int
    category_id: Optional[int]
    category_name: Optional[str] = None
    amount: Money
    period: str
    start_date: datetime
    end_date: Optional[datetime]
    is_active: bool
    alert_threshold: float
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class BudgetStatus(BaseModel):
    """Schema for budget status with spending info"""
    budget_id: int
    category_id: Optional[int]
    category_name: Optional[str]
    budget_amount: float
    spent_amount: float
    remaining_amount: float
    percentage_used: float
    period: str
    is_over_budget: bool
    should_alert: bool
    days_remaining: Optional[int] = None
    # Known charges: unpaid recurring bills due in the rest of this budget period
    upcoming_bills: float = 0.0
    projected_amount: float = 0.0          # spent + upcoming bills
    projected_over_budget: bool = False

    model_config = ConfigDict(from_attributes=True)


# Recurring bills. Paying a bill creates an expense, so its amount follows the expense rule.
BillFrequency = Literal["weekly", "monthly", "yearly"]


def _bill_date(v):
    if v is None or isinstance(v, date) and not isinstance(v, datetime):
        d = v
    elif isinstance(v, datetime):
        d = v.date()
    else:
        d = parse_user_date(v).date()
    if d is not None and not 2000 <= d.year <= 2100:
        raise ValueError("Date must be between 2000 and 2100")
    return d


def _bill_name(v):
    if v is None:
        return v
    v = " ".join(v.split())
    if not v:
        raise ValueError("Name is required")
    return v


class BillCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(max_length=100)
    amount: ExpenseAmountIn  # same rule as a manual expense
    category_id: int
    frequency: BillFrequency
    next_due_date: date
    is_active: bool = True

    _name = field_validator("name")(classmethod(lambda cls, v: _bill_name(v)))
    _date = field_validator("next_due_date", mode="before")(classmethod(lambda cls, v: _bill_date(v)))


class BillUpdate(BaseModel):
    """Only the fields sent are changed. Changing the amount affects future payments only:
    expenses already created by paying the bill are separate rows and are never touched."""
    model_config = ConfigDict(extra="forbid")
    name: Optional[str] = Field(default=None, max_length=100)
    amount: Optional[ExpenseAmountIn] = None
    category_id: Optional[int] = None
    frequency: Optional[BillFrequency] = None
    next_due_date: Optional[date] = None
    is_active: Optional[bool] = None

    _name = field_validator("name")(classmethod(lambda cls, v: _bill_name(v)))
    _date = field_validator("next_due_date", mode="before")(classmethod(lambda cls, v: _bill_date(v)))


class BillPay(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # The due date the client is paying. If the bill has moved on (already paid in another tab
    # or a double click), the request is refused instead of paying twice.
    due_date: Optional[date] = None
    paid_on: Optional[date] = None  # expense date; defaults to today

    _dates = field_validator("due_date", "paid_on", mode="before")(classmethod(lambda cls, v: _bill_date(v)))


class BillResponse(BaseModel):
    bill_id: int
    name: str
    amount: Money
    category_id: int
    category_name: Optional[str] = None
    frequency: str
    next_due_date: date
    is_active: bool

    model_config = ConfigDict(from_attributes=True)


class UpcomingBill(BaseModel):
    bill_id: int
    name: str
    amount: Money
    category_id: int
    category_name: Optional[str] = None
    frequency: str
    due_date: date
    overdue: bool
    is_next: bool  # the occurrence that "mark as paid" pays


class UpcomingBills(BaseModel):
    days: int
    bills: List[UpcomingBill]
    total: Money


class BillPayResult(BaseModel):
    bill: BillResponse
    expense: ExpenseResponse


class BillSuggestion(BaseModel):
    name: str
    amount: Money
    category_id: int
    frequency: str
    next_due_date: date
    occurrences: int
    last_date: date


# ---------------------------------------------------------------- savings goals
# Names and notes are also redacted (card / account numbers) in goals.py before they're stored.

MAX_GOALS_PER_USER = 50
MAX_CONTRIBUTIONS_PER_GOAL = 1000  # keeps SUM(contributions) far inside NUMERIC(12, 2)


def _goal_date(v):
    if v is None or isinstance(v, date) and not isinstance(v, datetime):
        d = v
    elif isinstance(v, datetime):
        d = v.date()
    else:
        d = parse_user_date(v).date()
    if d is not None and not 1900 <= d.year <= 2100:
        raise ValueError("Date must be between 1900 and 2100")
    return d


def _goal_name(v):
    if v is None:
        return v
    v = " ".join(v.split())
    if not v:
        raise ValueError("Name is required")
    return v


def _note(v):
    if v is None:
        return v
    v = " ".join(v.split())
    return v or None


class GoalCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(max_length=100)
    target_amount: ExpenseAmountIn  # same limits as an expense
    target_date: date               # must be after today (checked in the endpoint, on the server's clock)

    _name = field_validator("name")(classmethod(lambda cls, v: _goal_name(v)))
    _date = field_validator("target_date", mode="before")(classmethod(lambda cls, v: _goal_date(v)))


class GoalUpdate(BaseModel):
    """Only the fields sent are changed. An edit may keep a target date that has passed."""
    model_config = ConfigDict(extra="forbid")
    name: Optional[str] = Field(default=None, max_length=100)
    target_amount: Optional[ExpenseAmountIn] = None
    target_date: Optional[date] = None

    _name = field_validator("name")(classmethod(lambda cls, v: _goal_name(v)))
    _date = field_validator("target_date", mode="before")(classmethod(lambda cls, v: _goal_date(v)))


class ContributionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount: ExpenseAmountIn          # always positive; withdrawals aren't tracked
    contributed_on: Optional[date] = None  # defaults to today; can't be in the future
    note: Optional[str] = Field(default=None, max_length=255)

    _date = field_validator("contributed_on", mode="before")(classmethod(lambda cls, v: _goal_date(v)))
    _note = field_validator("note")(classmethod(lambda cls, v: _note(v)))


class ContributionUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount: Optional[ExpenseAmountIn] = None
    contributed_on: Optional[date] = None
    note: Optional[str] = Field(default=None, max_length=255)  # null or "" clears it

    _date = field_validator("contributed_on", mode="before")(classmethod(lambda cls, v: _goal_date(v)))
    _note = field_validator("note")(classmethod(lambda cls, v: _note(v)))


class SavingsSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    monthly_savings: Optional[ExpenseAmountIn] = None  # null = not set (no forecast)


class SavingsSettingsResponse(BaseModel):
    monthly_savings: Optional[Money] = None


class ContributionResponse(BaseModel):
    contribution_id: int
    goal_id: int
    amount: Money
    contributed_on: date
    note: Optional[str] = None


class GoalForecast(BaseModel):
    status: Literal["reached", "ahead", "on_track", "behind", "target_date_passed", "no_forecast"]
    projected_date: Optional[date] = None
    required_monthly: Optional[Money] = None  # for "behind": what it would take to make the target date
    sentence: str
    is_estimate: bool = True


class GoalResponse(BaseModel):
    goal_id: int
    name: str
    target_amount: Money
    target_date: date
    saved: Money       # SUM(contributions), computed when read
    remaining: Money
    percent: float
    forecast: GoalForecast
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class GoalDetailResponse(GoalResponse):
    contributions: List[ContributionResponse]


class GoalsSummary(BaseModel):
    count: int
    total_saved: Money
    total_target: Money
    monthly_savings: Optional[Money] = None
    next_goal: Optional[GoalResponse] = None  # the earliest unreached goal
    disclaimer: str


# ---------------------------------------------------------------- households (shared budgets)
# Roles and membership are never accepted from the client except as the *target* of an
# owner's action (change role, transfer to member X); the acting user always comes from the token.

HouseholdRole = Literal["editor", "viewer"]   # owner is only ever reached by transfer


class HouseholdCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(max_length=100)

    _name = field_validator("name")(classmethod(lambda cls, v: _goal_name(v)))


class HouseholdUpdate(HouseholdCreate):
    pass


class HouseholdResponse(BaseModel):
    household_id: int
    name: str
    role: Literal["owner", "editor", "viewer"]  # the requesting user's role
    member_count: int


class MemberResponse(BaseModel):
    user_id: int
    name: str
    role: Literal["owner", "editor", "viewer"]
    joined_at: Optional[datetime] = None


class HouseholdDetailResponse(HouseholdResponse):
    members: List[MemberResponse]


class RoleUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: HouseholdRole


class OwnershipTransfer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: int


class InviteCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: HouseholdRole = "editor"


class InviteResponse(BaseModel):
    invite_id: int
    role: HouseholdRole
    created_at: datetime
    expires_at: datetime


class InviteCreated(InviteResponse):
    code: str   # shown once; only its hash is stored
    link: str   # frontend URL with ?join=CODE


class JoinRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(min_length=1, max_length=200)


class HouseholdExpenseResponse(ExpenseResponse):
    """A shared expense: who added it and who last edited it. Personal views keep ExpenseResponse."""
    household_id: int
    added_by: Optional[str] = None
    edited_by: Optional[str] = None
