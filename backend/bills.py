"""
Recurring bills: schedule math, upcoming totals, and detection of recurring expenses.

The figures (what's due, how much, in which budget period) are computed here, in plain
deterministic code over rows fetched with SQL filtered by user_id. The LLM only ever phrases
numbers produced here; it never computes them. The schedule is expanded in Python rather than
SQL because the month-end rule (a bill due on the 31st is due Feb 28, then Mar 31) has no
portable SQL form across SQLite and Postgres.
"""
import calendar
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from statistics import median

from sqlalchemy.orm import Session

from database import models
from scope import personal_user

FREQUENCIES = ("weekly", "monthly", "yearly")
UPCOMING_DAYS = 30


# ---------------------------------------------------------------- schedule math

def _clamp(year: int, month: int, day: int) -> date:
    return date(year, month, min(day, calendar.monthrange(year, month)[1]))


def advance(due: date, frequency: str, anchor_day: int) -> date:
    """The occurrence after `due`. Monthly/yearly bills keep their anchor day where the month
    has it and fall back to the month's last day where it doesn't (31st -> Feb 28 -> Mar 31;
    Feb 29 yearly -> Feb 28 in non-leap years -> Feb 29 again in leap years)."""
    if frequency == "weekly":
        return due + timedelta(days=7)
    if frequency == "monthly":
        y, m = (due.year + 1, 1) if due.month == 12 else (due.year, due.month + 1)
        return _clamp(y, m, anchor_day)
    if frequency == "yearly":
        return _clamp(due.year + 1, due.month, anchor_day)
    raise ValueError(f"Unknown frequency {frequency!r}")


def occurrences(bill, start: date, end: date, limit: int = 400):
    """Unpaid due dates of `bill` in [start, end). Starts at next_due_date (the first unpaid one)."""
    out, d = [], bill.next_due_date
    while d < end and len(out) < limit:
        if d >= start:
            out.append(d)
        d = advance(d, bill.frequency, bill.anchor_day)
    return out


def utc_today() -> date:
    # Budget periods are computed from utcnow(); bills use the same clock so they line up
    return datetime.utcnow().date()


# ---------------------------------------------------------------- queries (always per user)

def user_bills(db: Session, user_id, active_only: bool = False):
    """The user's bills. Bills are personal: in a household view (scope.View) there are none."""
    user_id = personal_user(user_id)
    if user_id is None:
        return []
    q = db.query(models.RecurringBill).filter(models.RecurringBill.user_id == user_id)
    if active_only:
        q = q.filter(models.RecurringBill.is_active.is_(True))
    return q.order_by(models.RecurringBill.next_due_date, models.RecurringBill.bill_id).all()


def get_user_bill(db: Session, bill_id: int, user_id: int):
    """A bill only if it belongs to the user; other users' bills look missing (404)."""
    return db.query(models.RecurringBill).filter(
        models.RecurringBill.bill_id == bill_id,
        models.RecurringBill.user_id == user_id,
    ).first()


def upcoming(db: Session, user_id: int, today: date = None, days: int = UPCOMING_DAYS):
    """Every unpaid occurrence of the user's active bills due before today + days, including
    overdue ones, with the total."""
    today = today or utc_today()
    end = today + timedelta(days=days + 1)  # inclusive of the 30th day
    items = []
    for b in user_bills(db, user_id, active_only=True):
        for d in occurrences(b, date.min, end):
            items.append({
                "bill_id": b.bill_id, "name": b.name, "amount": b.amount,
                "category_id": b.category_id, "category_name": b.category.name if b.category else None,
                "frequency": b.frequency, "due_date": d, "overdue": d < today,
                "is_next": d == b.next_due_date,
            })
    items.sort(key=lambda i: (i["due_date"], i["bill_id"]))
    total = sum((i["amount"] for i in items), Decimal("0"))
    return {"days": days, "bills": items, "total": total}


def bills_due_between(db: Session, user_id: int, start: date, end: date, category_id: int = None) -> Decimal:
    """Total of unpaid occurrences of active bills due in [start, end), optionally one category."""
    total = Decimal("0")
    for b in user_bills(db, user_id, active_only=True):
        if category_id is not None and b.category_id != category_id:
            continue
        total += b.amount * len(occurrences(b, start, end))
    return total


# ---------------------------------------------------------------- detection

# Gap between consecutive charges (days) that counts as each frequency
INTERVALS = {"weekly": (6, 8), "monthly": (27, 33), "yearly": (358, 372)}
# A series is still going if the last charge is at most this many days ago
STALE_AFTER = {"weekly": 10, "monthly": 45, "yearly": 400}
MIN_OCCURRENCES = 3
AMOUNT_TOLERANCE = Decimal("0.10")  # each charge within 10% of the median
HISTORY_DAYS = 800


def normalize(description: str) -> str:
    """'NETFLIX.COM 8829' and 'Netflix.com #1121' group together: lowercase, drop digits/punctuation."""
    return re.sub(r"\s+", " ", re.sub(r"[^a-z]+", " ", (description or "").lower())).strip()


def _frequency_of(gaps):
    for freq, (lo, hi) in INTERVALS.items():
        if all(lo <= g <= hi for g in gaps):
            return freq
    return None


def detect_recurring(expenses, existing_bill_names=(), today: date = None):
    """expenses: iterable of objects with expense_date, amount, description, category_id.
    A suggestion needs >= 3 charges with the same normalized description, every gap matching one
    frequency, every amount within 10% of the median, and the series still current. Returns
    suggestions only; nothing is created."""
    today = today or utc_today()
    taken = {normalize(n) for n in existing_bill_names}
    groups = defaultdict(list)
    for e in expenses:
        key = normalize(e.description)
        if key and key not in taken:
            groups[key].append(e)

    suggestions = []
    for key, items in groups.items():
        items.sort(key=lambda e: e.expense_date)
        if len(items) < MIN_OCCURRENCES:
            continue
        dates = [e.expense_date.date() if isinstance(e.expense_date, datetime) else e.expense_date for e in items]
        gaps = [(b - a).days for a, b in zip(dates, dates[1:])]
        freq = _frequency_of(gaps)
        if not freq:
            continue
        amounts = [Decimal(e.amount) for e in items]
        mid = Decimal(median(amounts))
        if mid <= 0 or any(abs(a - mid) > mid * AMOUNT_TOLERANCE for a in amounts):
            continue
        last = dates[-1]
        if (today - last).days > STALE_AFTER[freq]:
            continue
        # The day it's really due: the most common day of month (latest wins a tie)
        anchor = Counter(d.day for d in dates).most_common()
        anchor_day = max(day for day, n in anchor if n == anchor[0][1])
        next_due = advance(last, freq, anchor_day if freq != "weekly" else last.day)
        while next_due < today:  # suggest the next date still to come, not an overdue one
            next_due = advance(next_due, freq, anchor_day)
        latest = items[-1]
        suggestions.append({
            "name": latest.description.strip()[:100],
            "amount": amounts[-1],
            "category_id": latest.category_id,
            "frequency": freq,
            "next_due_date": next_due,
            "occurrences": len(items),
            "last_date": last,
        })
    suggestions.sort(key=lambda s: s["next_due_date"])
    return suggestions


def suggestions_for_user(db: Session, user_id: int, today: date = None):
    today = today or utc_today()
    expenses = db.query(models.Expense).filter(
        models.Expense.user_id == user_id,
        models.Expense.deleted_at.is_(None),
        models.Expense.expense_date >= datetime.combine(today - timedelta(days=HISTORY_DAYS), datetime.min.time()),
    ).all()
    names = [b.name for b in user_bills(db, user_id)]
    return detect_recurring(expenses, names, today)
