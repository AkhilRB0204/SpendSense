import re
from decimal import Decimal
from typing import Any, Dict, Optional, List
from sqlalchemy.orm import Session
from sqlalchemy import func, case, and_, or_
from sqlalchemy.exc import SQLAlchemyError
import logging
import uuid
from datetime import datetime, timedelta
from statistics import mean, stdev
from collections import defaultdict

from database import models
from scope import owns, as_view, personal_user, row_view
from .schemas import (
    AIResponse,
    IntentType,
    ParsedIntent,
    TimeRange
)

from database import crud as db_crud
import bills as bills_mod
import goals as goals_mod
import budget_alerts
from budget_alerts import pluralize

logger = logging.getLogger(__name__)


# Main entry point to process AI queries
def process_ai_query(parsed_intent: ParsedIntent, db: Session, user_id: int) -> AIResponse:
    """Process the AI query based on the parsed intent and return an appropriate response."""
    try:

        if parsed_intent.intent == IntentType.unknown:
            return AIResponse(
                response=(
                    "Sorry, I didn't catch that. Try something like "
                    "\"How much did I spend on food this month?\", \"Show my spending trend\" "
                    "or \"I spent $20 on lunch\"."
                ),
                execution_status="failed"
            )

        elif parsed_intent.intent == IntentType.advice:
            return generate_personalized_advice(db, user_id)

        elif parsed_intent.intent == IntentType.monthly_total:
            return monthly_total(parsed_intent, db, user_id)
    
        elif parsed_intent.intent == IntentType.category_breakdown:
            return category_breakdown(parsed_intent, db, user_id)
    
        elif parsed_intent.intent == IntentType.spending_trend:
            return spending_trend(parsed_intent, db, user_id)

        elif parsed_intent.intent == IntentType.highest_spend_category:
            return highest_spend_category(parsed_intent, db, user_id)
    
        elif parsed_intent.intent == IntentType.compare_months:
            return compare_months(parsed_intent, db, user_id)
    
        elif parsed_intent.intent == IntentType.forecast:
            return forecast_spending(parsed_intent, db, user_id)

        elif parsed_intent.intent == IntentType.detect_anomalies:
            return detect_anomalies(parsed_intent, db, user_id)

        elif parsed_intent.intent == IntentType.budget_suggestions:
            return budget_suggestions(parsed_intent, db, user_id)

        elif parsed_intent.intent == IntentType.highest_expense:
            return highest_expense(parsed_intent, db, user_id)
        
        elif parsed_intent.intent == IntentType.create_expense:
            return create_expense_from_nl(parsed_intent, db, user_id)

        elif parsed_intent.intent == IntentType.goal_status:
            return goal_status(db, user_id)

        elif parsed_intent.intent == IntentType.budget_check:
            return check_budget_alerts(db, user_id)
        elif parsed_intent.intent == IntentType.suggest_budget:
            category_id = None
            if parsed_intent.category:
                category = db.query(models.Category).filter(
                    owns(models.Category, user_id),
                    models.Category.name.ilike(f"%{parsed_intent.category}%")
                ).first()
                if category:
                    category_id = category.category_id
            return suggest_budget_from_history(db, user_id, category_id)
        else :
            return AIResponse(
                response="I couldn’t fully understand that request yet.",
                execution_status="failed"
                )
    except SQLAlchemyError:
        raise   # database trouble: the endpoint's handler answers 503
    except Exception:
        # Never show internal error text (it can include hosts, SQL or credentials): the user gets a
        # short reference id, and the full traceback is logged under the same id.
        ref = uuid.uuid4().hex[:8]
        logger.exception("[ref %s] assistant failed for intent %s", ref, parsed_intent.intent)
        return AIResponse(
            response=f"Sorry, something went wrong answering that. Please try again (reference {ref}).",
            data={"request_id": ref},
            execution_status="failed"
        )


# Helper: restrict a query to a day, month or year using a date range
def _filter_by_time(query, time: Optional[TimeRange]):
    if not time or not (time.year or time.month):
        return query
    year = time.year or datetime.now().year
    if time.month and time.day:
        start = datetime(year, time.month, time.day)
        end = start + timedelta(days=1)
    elif time.month:
        start, end = db_crud.month_bounds(year, time.month)
    else:
        start, end = datetime(year, 1, 1), datetime(year + 1, 1, 1)
    return query.filter(models.Expense.expense_date >= start, models.Expense.expense_date < end)


# Helper: monthly total
def get_monthly_expense_summary(db: Session, user_id: int, month: int, year: int) -> float:
    """Fetch total spending for a given month and year."""
    start, end = db_crud.month_bounds(year, month)
    return (
        db.query(func.sum(models.Expense.amount))
        .filter(
            owns(models.Expense, user_id),
            models.Expense.deleted_at.is_(None),
            models.Expense.expense_date >= start,
            models.Expense.expense_date < end
        )
        .scalar() or Decimal("0")  # Decimal even when empty, so it mixes with other sums
    )


def monthly_total(parsed_intent: ParsedIntent, db: Session, user_id: int) -> AIResponse:
    """Calculate the total spending for a given month and year."""
    query = db.query(func.sum(models.Expense.amount)).filter(
        owns(models.Expense, user_id),
        models.Expense.deleted_at.is_(None)
    )
    
    query = _filter_by_time(query, parsed_intent.time)

    # Narrow to a category if the user named one (e.g. "food in October")
    on_cat = ""
    if parsed_intent.category:
        query = query.join(models.Category, models.Expense.category_id == models.Category.category_id)\
            .filter(models.Category.name.ilike(f"%{parsed_intent.category}%"))
        on_cat = f" on {parsed_intent.category}"

    total_spending = query.scalar() or Decimal("0")

    if parsed_intent.time and parsed_intent.time.month and parsed_intent.time.year:
        label = datetime(parsed_intent.time.year, parsed_intent.time.month, 1).strftime("%B %Y")
        response_text = f"You spent ${total_spending:.2f}{on_cat} in {label}."
    elif parsed_intent.time and parsed_intent.time.year:
        response_text = f"You spent ${total_spending:.2f}{on_cat} in {parsed_intent.time.year}."
    elif parsed_intent.category:
        response_text = f"You've spent ${total_spending:.2f}{on_cat} across all recorded expenses."
    else:
        now = datetime.now()
        this_month = get_monthly_expense_summary(db, user_id, now.month, now.year)
        response_text = (
            f"You've spent ${this_month:.2f} so far in {now.strftime('%B')}, "
            f"and ${total_spending:.2f} across all recorded expenses."
        )

    return AIResponse(
        response=response_text,
        data={"total_spending": round(total_spending, 2), "category": parsed_intent.category},
        execution_status="success"
    )


# Category breakdown
def category_breakdown(parsed_intent: ParsedIntent, db: Session, user_id: int) -> AIResponse:
    """Provide a breakdown of spending by category for a given month and year."""
    query = db.query(models.Category.name, func.sum(models.Expense.amount))\
        .join(models.Expense, models.Expense.category_id == models.Category.category_id)\
        .filter(owns(models.Expense, user_id))\
        .filter(models.Expense.deleted_at.is_(None))

    query = _filter_by_time(query, parsed_intent.time)

    query = query.group_by(models.Category.name)
    results = query.all()

    if not results:
        return AIResponse(
            response="No expenses found for the specified period.",
            data={"by_category": {}},
            execution_status="success"
        )

    breakdown = {name: float(amount) for name, amount in results}
    total = sum(breakdown.values()) or 1
    ranked = sorted(breakdown.items(), key=lambda kv: kv[1], reverse=True)
    top = ", ".join(f"{name} ${amt:.2f} ({amt / total * 100:.0f}%)" for name, amt in ranked[:3])

    return AIResponse(
        response=f"Your top categories: {top}.",
        data={"by_category": breakdown},
        execution_status="success"
    )


# Highest spend category
def highest_spend_category(parsed_intent: ParsedIntent, db: Session, user_id: int) -> AIResponse:
    """Identify the category with the highest spending for a given month and year."""
    query = db.query(
        models.Category.name,
        func.sum(models.Expense.amount).label("total_amount")
    ).join(models.Expense, models.Expense.category_id == models.Category.category_id)\
     .filter(owns(models.Expense, user_id), models.Expense.deleted_at.is_(None))

    query = _filter_by_time(query, parsed_intent.time)

    result = query.group_by(models.Category.name).order_by(func.sum(models.Expense.amount).desc()).first()

    if not result:
        return AIResponse(
            response="No expenses found for the specified time range.",
            execution_status="failed"
        )

    category, total_amount = result
    return AIResponse(
        response=f"Your highest spending category is '{category}' with ${total_amount:.2f}.",
        data={"category": category, "amount": float(total_amount)},
        execution_status="success"
    )


# Highest expense
def highest_expense(parsed_intent: ParsedIntent, db: Session, user_id: int) -> AIResponse:
    """Identify the single highest expense for a given month and year."""
    query = db.query(models.Expense).filter(
        owns(models.Expense, user_id),
        models.Expense.deleted_at.is_(None)
    )

    query = _filter_by_time(query, parsed_intent.time)

    highest_exp = query.order_by(models.Expense.amount.desc()).first()

    if not highest_exp:
        return AIResponse(
            response="No expenses found for the specified time range.",
            execution_status="failed"
        )

    return AIResponse(
        response=f"Your highest expense is ${highest_exp.amount:.2f} for '{highest_exp.description}'.",
        data={
            "expense_id": highest_exp.expense_id,
            "amount": float(highest_exp.amount),
            "description": highest_exp.description,
            "date": (highest_exp.expense_date or highest_exp.created_at).isoformat()
        },
        execution_status="success"
    )


# Compare months
# "...and where should I cut back?" and similar: the user also wants to know what to trim
CUT_BACK = re.compile(r"\b(cut back|cut down|cut costs|where (should|can|could) i (cut|save|spend less)|"
                      r"spend less|save money|reduce|trim)\b")


def _category_totals(db: Session, user_id: int, month: int, year: int) -> Dict[str, Decimal]:
    start, end = db_crud.month_bounds(year, month)
    rows = db.query(models.Category.name, func.sum(models.Expense.amount))\
        .join(models.Expense, models.Expense.category_id == models.Category.category_id)\
        .filter(owns(models.Expense, user_id), models.Expense.deleted_at.is_(None),
                models.Expense.expense_date >= start, models.Expense.expense_date < end)\
        .group_by(models.Category.name).all()
    return {name: total or Decimal("0") for name, total in rows}


def _month_total(db: Session, user_id: int, month: int, year: int, category: Optional[str]) -> Decimal:
    if not category:
        return get_monthly_expense_summary(db, user_id, month, year)
    start, end = db_crud.month_bounds(year, month)
    return db.query(func.sum(models.Expense.amount))\
        .join(models.Category, models.Expense.category_id == models.Category.category_id)\
        .filter(owns(models.Expense, user_id), models.Expense.deleted_at.is_(None),
                models.Expense.expense_date >= start, models.Expense.expense_date < end,
                func.lower(models.Category.name) == category.lower()).scalar() or Decimal("0")


# "on groceries compared to...", "for dining vs...": the word(s) the user spent on
_SPENT_ON = re.compile(r"\b(?:on|for)\s+(?:my\s+)?([a-z][a-z &'-]*?)\s+"
                       r"(?:compared|compare|vs|versus|this|last|in|between|from|against)\b")
_NOT_A_CATEGORY = {"it", "everything", "stuff", "things", "average", "total", "spending", "expenses", "all"}


def resolve_category(db: Session, user_id: int, raw_query: str, parsed: Optional[str]):
    """Match the question against the user's own category names (case-insensitive, whole words).
    Returns (category name as the user spelled it, None), or (None, the unmatched word) when the
    user named a category they don't have, or (None, None) when no category was asked about."""
    query = (raw_query or "").lower()
    names = [n for (n,) in db.query(models.Category.name).filter(owns(models.Category, user_id)).all()]
    for name in sorted(names, key=len, reverse=True):   # "Fast Food" before "Food"
        if re.search(rf"(?<!\w){re.escape(name.lower())}(?!\w)", query):
            return name, None
    m = _SPENT_ON.search(re.sub(r"[^\w\s&'-]", " ", query))
    if m and m.group(1).strip() not in _NOT_A_CATEGORY:
        return None, m.group(1).strip()
    return None, parsed


def _largest_increases(db: Session, user_id: int, month1: int, year1: int, month2: int, year2: int, limit: int = 3):
    """Categories with the largest month-over-month increase, computed in SQL:
    [(name, change, before, after)], biggest increase first, increases only."""
    s1, e1 = db_crud.month_bounds(year1, month1)
    s2, e2 = db_crud.month_bounds(year2, month2)
    d = models.Expense.expense_date
    before = func.coalesce(func.sum(case((and_(d >= s1, d < e1), models.Expense.amount), else_=0)), 0)
    after = func.coalesce(func.sum(case((and_(d >= s2, d < e2), models.Expense.amount), else_=0)), 0)
    change = (after - before).label("change")
    rows = db.query(models.Category.name, change, before.label("before"), after.label("after"))\
        .join(models.Expense, models.Expense.category_id == models.Category.category_id)\
        .filter(owns(models.Expense, user_id), models.Expense.deleted_at.is_(None),
                or_(and_(d >= s1, d < e1), and_(d >= s2, d < e2)))\
        .group_by(models.Category.name).having(change > 0)\
        .order_by(change.desc(), models.Category.name).limit(limit).all()
    money = lambda v: Decimal(str(v)).quantize(Decimal("0.01"))
    return [(name, money(c), money(b), money(a)) for name, c, b, a in rows]


def _cut_back(db: Session, user_id: int, month1: int, year1: int, month2: int, year2: int, label2: str):
    """Where to cut back, from the data: categories that grew most between the two months, and
    budgets that are over or close to their limit. Returns (text, data)."""
    increases = _largest_increases(db, user_id, month1, year1, month2, year2)
    summary = budget_alerts.summarize_budgets(db_crud.get_all_budget_statuses(db, user_id))
    pressured = summary["over_budget"] + summary["going_over_with_bills"] + summary["approaching_limit"]

    parts = []
    if increases:
        parts.append("Biggest increases: " + "; ".join(
            f"{name} up ${d:.2f} (${b:.2f} to ${a:.2f})" for name, d, b, a in increases) + ".")
    else:
        after = _category_totals(db, user_id, month2, year2)
        if after:
            top, amt = max(after.items(), key=lambda kv: kv[1])
            parts.append(f"No category grew; your largest in {label2} was {top} at ${amt:.2f}.")
    for item in summary["over_budget"]:
        parts.append(f"{item['category']} is over budget: ${item['spent']:.2f} of ${item['budget']:.2f}.")
    for item in summary["going_over_with_bills"]:
        parts.append(f"{item['category']} will go over budget with upcoming bills: ${item['projected']:.2f} "
                     f"of ${item['budget']:.2f}.")
    for item in summary["approaching_limit"]:
        parts.append(f"{item['category']} is at {item['percentage']:.0f}% of its "
                     f"${item['budget']:.2f} budget (${item['remaining']:.2f} left).")
    if not parts:
        parts.append("There's no spending to compare yet.")
    data = {
        "largest_increases": [{"category": n, "change": d, "before": b, "after": a} for n, d, b, a in increases],
        "budgets_over_or_near_limit": [{"category": it["category"], "spent": it["spent"], "budget": it["budget"],
                                        "is_over_budget": it in summary["over_budget"]} for it in pressured],
    }
    return "Where to cut back: " + " ".join(parts), data


def compare_months(parsed_intent: ParsedIntent, db: Session, user_id: int) -> AIResponse:
    """Compare spending between two months, for one category if the user named one of theirs, and
    say where to cut back if they asked."""
    filters = parsed_intent.filters or {}
    month1, year1 = filters.get("month1"), filters.get("year1")
    month2, year2 = filters.get("month2"), filters.get("year2")

    if not all([month1, year1, month2, year2]):
        return AIResponse(
            response="Please provide both months and years to compare.",
            execution_status="failed"
        )

    category, unknown = resolve_category(db, user_id, parsed_intent.raw_query, parsed_intent.category)
    if unknown:
        names = sorted(n for (n,) in db.query(models.Category.name).filter(owns(models.Category, user_id)))
        listing = f" Your categories are: {', '.join(names)}." if names else " You haven't created any categories yet."
        return AIResponse(
            response=f"You don't have a category called \"{unknown}\".{listing}",
            data={"unknown_category": unknown, "categories": names},
            execution_status="failed"
        )

    t1 = _month_total(db, user_id, month1, year1, category)
    t2 = _month_total(db, user_id, month2, year2, category)
    label1 = datetime(year1, month1, 1).strftime("%B %Y")
    label2 = datetime(year2, month2, 1).strftime("%B %Y")
    diff = t2 - t1
    change = f"{'up' if diff >= 0 else 'down'} ${abs(diff):.2f}" + (f" ({abs(diff) / t1 * 100:.0f}%)" if t1 else "")
    on_cat = f" on {category}" if category else ""

    response = f"You spent ${t1:.2f}{on_cat} in {label1} and ${t2:.2f}{on_cat} in {label2}, {change}."
    data = {"month1_total": t1, "month2_total": t2, "month1_label": label1, "month2_label": label2,
            "category": category}
    if CUT_BACK.search((parsed_intent.raw_query or "").lower()):
        text, cut = _cut_back(db, user_id, month1, year1, month2, year2, label2)
        response += "\n" + text
        data["cut_back"] = cut

    return AIResponse(response=response, data=data, execution_status="success")


# Spending trend
def spending_trend(parsed_intent: ParsedIntent, db: Session, user_id: int) -> AIResponse:
    """Analyze spending trend over the past N months."""
    filters = parsed_intent.filters or {}
    n_months = filters.get("n_months", 6)
    end_date = datetime.now()
    start_date = end_date.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    for _ in range(n_months - 1):
        start_date = (start_date.replace(day=1) - timedelta(days=1)).replace(day=1)
    next_month = (end_date.replace(day=28) + timedelta(days=4)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    query = db.query(
        func.extract('year', models.Expense.expense_date).label('year'),
        func.extract('month', models.Expense.expense_date).label('month'),
        func.sum(models.Expense.amount).label('total_amount')
    ).filter(
        owns(models.Expense, user_id),
        models.Expense.deleted_at.is_(None),
        models.Expense.expense_date >= start_date,
        models.Expense.expense_date < next_month
    ).group_by(
        func.extract('year', models.Expense.expense_date),
        func.extract('month', models.Expense.expense_date)
    ).order_by(
        func.extract('year', models.Expense.expense_date),
        func.extract('month', models.Expense.expense_date)
    )

    totals = {(int(year), int(month)): float(total_amount) for year, month, total_amount in query.all()}

    if not totals:
        return AIResponse(
            response="No spending data available for trend analysis.",
            execution_status="failed"
        )

    # One point per month (including zero months) so the chart is continuous
    trend = []
    cursor = start_date
    while cursor <= end_date:
        trend.append({
            "year": cursor.year,
            "month": cursor.month,
            "label": cursor.strftime("%b %Y"),
            "total_amount": round(totals.get((cursor.year, cursor.month), 0.0), 2),
        })
        cursor = (cursor.replace(day=28) + timedelta(days=4)).replace(day=1)

    peak = max(trend, key=lambda t: t["total_amount"])
    avg = sum(t["total_amount"] for t in trend) / len(trend)
    last, prev = trend[-1]["total_amount"], trend[-2]["total_amount"] if len(trend) > 1 else 0.0
    if prev:
        change = (last - prev) / prev * 100
        direction = f"{'up' if change >= 0 else 'down'} {abs(change):.0f}% from {trend[-2]['label']}"
    else:
        direction = "no spending the month before to compare against"

    return AIResponse(
        response=(
            f"Over the last {pluralize(len(trend), 'month')} you averaged ${avg:.2f}/month. "
            f"Your highest month was {peak['label']} at ${peak['total_amount']:.2f}. "
            f"{trend[-1]['label']} is at ${last:.2f} so far ({direction})."
        ),
        data={"trend": trend},
        execution_status="success"
    )


# Forecast spending
def _month_start(d, add=0):
    m = d.month - 1 + add
    return d.replace(year=d.year + m // 12, month=m % 12 + 1, day=1)


def scheduled_bills(db: Session, user_id: int, months: int, today=None) -> Dict[str, Any]:
    """Bills due this month (rest of it) and in each of the next `months` months, plus what's
    been spent so far this month. SQL sums the spending; bills.py expands the bill schedule."""
    today = today or bills_mod.utc_today()
    this_start, next_start = _month_start(today), _month_start(today, 1)
    spent = db.query(func.sum(models.Expense.amount)).filter(
        owns(models.Expense, user_id),
        models.Expense.deleted_at.is_(None),
        models.Expense.expense_date >= datetime.combine(this_start, datetime.min.time()),
        models.Expense.expense_date < datetime.combine(next_start, datetime.min.time()),
    ).scalar() or Decimal("0")
    # Unpaid occurrences anywhere in this month, including overdue ones (they're not in `spent` yet)
    rest = bills_mod.bills_due_between(db, user_id, this_start, next_start)
    by_month = [float(bills_mod.bills_due_between(db, user_id, _month_start(today, i), _month_start(today, i + 1)))
                for i in range(1, months + 1)]
    return {
        "this_month_spent": round(float(spent), 2),
        "this_month_bills": round(float(rest), 2),
        "this_month_minimum": round(float(spent + rest), 2),
        "bills_by_month": by_month,
    }


def forecast_spending(parsed_intent: ParsedIntent, db: Session, user_id: int) -> AIResponse:
    """Forecast future spending based on historical data (average of past N months)."""
    filters = parsed_intent.filters or {}
    n_months = filters.get("n_months", 6)
    forecast_periods = filters.get("forecast_periods", 3)

    end_date = datetime.now()
    start_date = end_date.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    for _ in range(n_months):
        start_date = (start_date - timedelta(days=1)).replace(day=1)

    query = db.query (
        func.extract('year', models.Expense.expense_date).label('year'),
        func.extract('month', models.Expense.expense_date).label('month'),
        func.sum(models.Expense.amount).label('total_amount')
    ).filter(
        owns(models.Expense, user_id),
        models.Expense.deleted_at.is_(None),
        models.Expense.expense_date >= start_date,
        models.Expense.expense_date < end_date
    ).group_by(
        func.extract('year', models.Expense.expense_date),
        func.extract('month', models.Expense.expense_date)
    ).order_by(
        func.extract('year', models.Expense.expense_date),
        func.extract('month', models.Expense.expense_date)
    )

    results = query.all()

    if len(results) < 3:
        return AIResponse(
            response="Not enough historical data for accurate forecasting. Need at least 3 months of expense data.",
            execution_status="failed"
        )

    # Extract spending amounts
    historical_spending = [float(r.total_amount) for r in results]
    
    # Calculate trend
    if len(historical_spending) >= 2:
        recent_avg = mean(historical_spending[-3:]) if len(historical_spending) >= 3 else historical_spending[-1]
        older_avg = mean(historical_spending[:-3]) if len(historical_spending) > 3 else historical_spending[0]
        monthly_trend = (recent_avg - older_avg) / max(len(historical_spending) - 3, 1)
    else:
        monthly_trend = 0
        recent_avg = historical_spending[0]
    
    # Generate forecasts with dampening
    forecasts = []
    base_value = recent_avg
    
    for i in range(1, forecast_periods + 1):
        dampening_factor = 1 / (1 + i * 0.1)
        forecast_value = base_value + (monthly_trend * i * dampening_factor)
        forecasts.append(round(max(0, forecast_value), 2))
    
    # Determine trend direction
    avg_spending = mean(historical_spending)
    
    if abs(monthly_trend) < avg_spending * 0.05:
        trend_direction = "stable"
    elif monthly_trend > 0:
        trend_direction = "increasing"
    else:
        trend_direction = "decreasing"
    
    # Calculate confidence
    recent_volatility = stdev(historical_spending[-3:]) if len(historical_spending) >= 3 else 0
    
    if avg_spending > 0:
        confidence = max(50, min(95, 100 - (recent_volatility / avg_spending * 50)))
    else:
        confidence = 50
    
    # Known charges: scheduled bills. Past bill payments are already in the history, so they
    # aren't added on top of the trend; a month's forecast is just never below its scheduled bills.
    known = scheduled_bills(db, user_id, forecast_periods)
    forecasts = [round(max(f, b), 2) for f, b in zip(forecasts, known["bills_by_month"])]

    response_text = f"Based on {pluralize(len(historical_spending), 'month')} of data, your spending is {trend_direction}. "
    response_text += f"Forecasted monthly spending: {', '.join([f'${f:.2f}' for f in forecasts])}. "
    if known["this_month_bills"] > 0:
        response_text += (f"This month you've spent ${known['this_month_spent']:.2f} and have "
                          f"${known['this_month_bills']:.2f} in bills still due, so it will be at least "
                          f"${known['this_month_minimum']:.2f}. ")
    response_text += f"Confidence: {confidence:.0f}%."
    
    return AIResponse(
        response=response_text,
        data={
            "historical_spending": historical_spending,
            "forecasts": forecasts,
            "trend_direction": trend_direction,
            "monthly_trend": round(monthly_trend, 2),
            "average_monthly": round(avg_spending, 2),
            "confidence_score": round(confidence, 1),
            "forecast_periods": forecast_periods,
            "scheduled_bills_by_month": known["bills_by_month"],
            "this_month_spent": known["this_month_spent"],
            "this_month_bills_due": known["this_month_bills"],
            "this_month_minimum": known["this_month_minimum"],
        },
        execution_status="success"
    )


# Detect anomalies
def detect_anomalies(parsed_intent: ParsedIntent, db: Session, user_id: int) -> AIResponse:
    """Detect spending anomalies in the user's expenses using IQR(Interquartile Range) Method."""
    end_date = datetime.now()
    start_date = end_date - timedelta(days=180)
    
    expenses = db.query(models.Expense).filter(
        owns(models.Expense, user_id),
        models.Expense.deleted_at.is_(None),
        models.Expense.expense_date >= start_date
    ).all()

    if not expenses:
        return AIResponse(
            response="No expenses found to analyze for anomalies.",
            execution_status="failed"
        )

    # Simple anomaly: >2 standard deviations from category average
    category_data = defaultdict(list)
    for exp in expenses:
        category_data[exp.category_id].append({
            'amount': float(exp.amount),
            'date': exp.expense_date,
            'description': exp.description,
            'expense_id': exp.expense_id
        })

    anomalies = []

    for category_id, transactions in category_data.items():
        if len(transactions) < 5:
            continue
        
        amounts = [t['amount'] for t in transactions]
        sorted_amounts = sorted(amounts)
        
        # Calculate IQR
        n = len(sorted_amounts)
        q1_idx = n // 4
        q3_idx = (3 * n) // 4
        q1 = sorted_amounts[q1_idx]
        q3 = sorted_amounts[q3_idx]
        iqr = q3 - q1
        
        upper_bound = q3 + 1.5 * iqr
        avg_amount = mean(amounts)
        
        # Find anomalies
        for transaction in transactions:
            amount = transaction['amount']

            if amount > upper_bound and iqr > 0:
                if avg_amount > 0:
                    deviation_pct = ((amount - avg_amount) / avg_amount * 100)
                else:
                    deviation_pct = 0

                severity = "high" if amount > q3 + 3 * iqr else "medium"

                anomalies.append({
                    "expense_id": transaction['expense_id'],
                    "category_id": category_id,
                    "amount": amount,
                    "description": transaction['description'],
                    "date": transaction['date'].isoformat(),
                    "category_average": round(avg_amount, 2),
                    "deviation_percent": round(deviation_pct, 1),
                    "severity": severity
                })

    anomalies.sort(key=lambda x: (x['severity'] == 'high', x['amount']), reverse=True)

    if not anomalies:
        return AIResponse(
            response="No unusual spending patterns detected. Your expenses look consistent!",
            data={"anomalies": []},
            execution_status="success"
        )

    top = anomalies[0]
    response_text = f"Found {pluralize(len(anomalies), 'unusual transaction')}. "
    response_text += f"Most significant: ${top['amount']:.2f} for '{top['description']}' "
    response_text += f"({top['deviation_percent']:+.0f}% vs usual)."

    return AIResponse(
        response=response_text,
        data={"anomalies": anomalies[:10], "total_anomalies": len(anomalies)},
        execution_status="success"
    )

# Smart categorize
def smart_categorize(expense_description: str) -> str:
    """Basic keyword-based categorization."""
    categories = ["food", "entertainment", "transportation", "utilities", "health", "shopping"]
    expense_description = expense_description.lower()
    for cat in categories:
        if cat in expense_description:
            return cat
    return "other"


# Budget suggestions
def budget_suggestions(parsed_intent: ParsedIntent, db: Session, user_id: int) -> AIResponse:
    """Generate dynamic budget suggestions based on historical spending trends."""
    # Fetch last 6 months of spending by category
    end_date = datetime.now()
    start_date = end_date - timedelta(days=180)
    
    query = db.query(
        models.Category.name,
        models.Category.category_id,
        func.sum(models.Expense.amount).label('total_amount'),
        func.extract('month', models.Expense.expense_date).label('month'),
        func.extract('year', models.Expense.expense_date).label('year')
    ).join(
        models.Expense,
        models.Expense.category_id == models.Category.category_id
    ).filter(
        owns(models.Expense, user_id),
        models.Expense.deleted_at.is_(None),
        models.Expense.expense_date >= start_date
    ).group_by(
        models.Category.name,
        models.Category.category_id,
        'month',
        'year'
    ).order_by('year', 'month').all()

    if not query:
        return AIResponse(
            response="Not enough spending data to generate personalized suggestions.",
            execution_status="failed"
        )

    # Organize data by category
    category_spending = defaultdict(list)
    for cat_name, cat_id, total, month, year in query:
        category_spending[cat_name].append(float(total))

    suggestions = []
    total_potential_savings = 0
    
    for category, monthly_amounts in category_spending.items():
        if len(monthly_amounts) < 3:
            continue
        
        avg_spending = mean(monthly_amounts)
        recent_spending = mean(monthly_amounts[-2:])
        
        if len(monthly_amounts) > 2:
            trend = recent_spending - mean(monthly_amounts[:-2])
        else:
            trend = 0
        
        if len(monthly_amounts) > 1:
            volatility = stdev(monthly_amounts)
        else:
            volatility = 0
        
        advice_items = []
        potential_savings = 0
        priority = "low"
        
        # Check for increasing trend
        if trend > avg_spending * 0.15:
            pct_increase = (trend / avg_spending * 100)
            advice_items.append(f"Spending up {pct_increase:.0f}% recently")
            potential_savings = trend * 0.5
            priority = "high"
        
        # Check for high volatility
        if volatility > avg_spending * 0.3:
            advice_items.append("Spending is inconsistent - consider setting a monthly limit")
            if priority == "low":
                priority = "medium"
        
        # Check if above average
        if recent_spending > avg_spending * 1.2:
            excess = recent_spending - avg_spending
            advice_items.append(f"Currently ${excess:.0f}/month above your average")
            potential_savings += excess * 0.3
            priority = "high"
        
        # Add category-specific tips
        category_tips = get_category_tips(category, avg_spending)
        if category_tips:
            advice_items.extend(category_tips)
        
        if advice_items:
            suggestions.append({
                "category": category,
                "current_monthly_avg": round(recent_spending, 2),
                "historical_avg": round(avg_spending, 2),
                "trend": "increasing" if trend > 0 else "decreasing",
                "priority": priority,
                "advice": advice_items,
                "potential_monthly_savings": round(potential_savings, 2),
                "suggested_budget": round(avg_spending * 1.1, 2)
            })
            total_potential_savings += potential_savings

    # Sort by priority
    priority_order = {"high": 0, "medium": 1, "low": 2}
    suggestions.sort(key=lambda x: (priority_order[x['priority']], -x['potential_monthly_savings']))
    
    if not suggestions:
        return AIResponse(
            response="Great job! Your spending patterns look healthy across all categories.",
            data={"suggestions": [], "total_potential_savings": 0},
            execution_status="success"
        )
    
    top = suggestions[0]
    response_text = f"Found {len(suggestions)} areas for improvement. "
    response_text += f"Potential savings: ${total_potential_savings:.2f}/month (${total_potential_savings * 12:.2f}/year). "
    response_text += f"Priority focus: {top['category']} category."

    return AIResponse(
        response=response_text,
        data={
            "suggestions": suggestions,
            "total_potential_savings": round(total_potential_savings, 2),
            "annual_potential_savings": round(total_potential_savings * 12, 2)
        },
        execution_status="success"
    )


def get_category_tips(category: str, avg_spending: float) -> List[str]:
    """Generate category-specific saving tips based on spending level."""
    category_lower = category.lower()
    tips = []
    
    if "food" in category_lower and avg_spending > 400:
        tips.extend([
            "Try meal planning to reduce impulse purchases",
            "Consider cooking at home more often"
        ])
    elif "entertainment" in category_lower and avg_spending > 200:
        tips.extend([
            "Look for free local events",
            "Share streaming subscriptions with family"
        ])
    elif "transportation" in category_lower and avg_spending > 300:
        tips.extend([
            "Consider carpooling or public transit",
            "Check for fuel rewards programs"
        ])
    elif "shopping" in category_lower and avg_spending > 250:
        tips.extend([
            "Wait 24 hours before non-essential purchases",
            "Use price comparison tools"
        ])
    elif "utilities" in category_lower and avg_spending > 200:
        tips.extend([
            "Review for unused subscriptions",
            "Consider energy-efficient upgrades"
        ])
    
    return tips



def create_expense_from_nl(parsed_intent: ParsedIntent, db: Session, user_id: int) -> AIResponse:
    """Parse natural language like 'I spent $45 on groceries' and return structured data for the frontend to confirm."""
    query = parsed_intent.raw_query or ""

    amount_match = (
        re.search(r'\$\s*(\d+(?:\.\d{1,2})?)', query)
        or re.search(r'(\d+(?:\.\d{1,2})?)\s*(?:dollars?|bucks?)', query, re.IGNORECASE)
        or re.search(r'\b(?:spent|paid|bought|expense of)\s+(\d+(?:\.\d{1,2})?)\b', query, re.IGNORECASE)
    )
    if not amount_match:
        return AIResponse(response="I couldn't find an amount. Try: 'I spent $45 on groceries'", execution_status="failed")

    amount = float(amount_match.group(1))

    desc_match = re.search(r'(?:on|for)\s+(.+?)(?:\s+(?:today|yesterday|this|last|in|at)\b|$)', query, re.IGNORECASE)
    description = desc_match.group(1).strip() if desc_match else query.strip()

    CATEGORY_KEYWORDS = {
        'food':           ['food', 'groceries', 'grocery', 'restaurant', 'lunch', 'dinner', 'breakfast', 'coffee', 'eat', 'meal', 'pizza', 'burger', 'sushi'],
        'transportation': ['uber', 'lyft', 'gas', 'fuel', 'transport', 'bus', 'train', 'taxi', 'parking', 'toll', 'flight'],
        'entertainment':  ['movie', 'netflix', 'spotify', 'game', 'entertainment', 'concert', 'bar', 'ticket', 'show', 'youtube', 'disney'],
        'health':         ['doctor', 'pharmacy', 'gym', 'medicine', 'health', 'medical', 'dentist', 'workout', 'vitamin'],
        'shopping':       ['amazon', 'clothes', 'shopping', 'store', 'mall', 'clothing', 'shoes', 'bag', 'online'],
        'rent':           ['rent', 'landlord', 'lease'],
        'utilities':      ['electricity', 'water', 'internet', 'phone', 'bill', 'utility', 'insurance', 'subscription'],
    }

    detected_category = None
    q_lower = query.lower()
    for cat, keywords in CATEGORY_KEYWORDS.items():
        # keyword must start a word: "rent"/"rental" yes, "current"/"parent" no; "eat" isn't in "theater"
        if any(re.search(rf'\b{kw}', q_lower) for kw in keywords):
            detected_category = cat
            break

    cat_text = f" in {detected_category}" if detected_category else ""
    return AIResponse(
        response=f"Got it — ${amount:.2f} for '{description}'{cat_text}. Confirm below to add it.",
        data={"action": "create_expense", "amount": amount, "description": description, "suggested_category": detected_category},
        execution_status="success"
    )


def generate_personalized_advice(db: Session, user_id: int) -> AIResponse:
    """Generate comprehensive personalized financial advice."""
    end_date = datetime.now()
    start_date = end_date - timedelta(days=90)
    
    total_spending = db.query(func.sum(models.Expense.amount)).filter(
        owns(models.Expense, user_id),
        models.Expense.deleted_at.is_(None),
        models.Expense.expense_date >= start_date
    ).scalar() or 0.0
    
    expense_count = db.query(func.count(models.Expense.expense_id)).filter(
        owns(models.Expense, user_id),
        models.Expense.deleted_at.is_(None),
        models.Expense.expense_date >= start_date
    ).scalar() or 0
    
    monthly_avg = total_spending / 3
    
    advice_points = []
    advice_points.append(f"Your average monthly spending is ${monthly_avg:.2f}")
    
    if expense_count > 0:
        avg_per_transaction = total_spending / expense_count
        advice_points.append(f"Average transaction: ${avg_per_transaction:.2f}")
    
    advice_points.extend([
        "Track expenses consistently for better insights",
        "Set category-specific budgets to control spending",
        "Review your subscriptions monthly for potential savings"
    ])
    
    response_text = "Here are some personalized tips based on your spending: " + ". ".join(advice_points)
    
    return AIResponse(
        response=response_text,
        data={
            "advice": advice_points,
            "monthly_average": round(monthly_avg, 2),
            "total_expenses": expense_count
        },
        execution_status="success"
    )

def check_budget_alerts(db: Session, user_id: int) -> AIResponse:
    "Check if user is approaching or exceeding their budgets. Same wording as the dashboard alerts."

    statuses = db_crud.get_all_budget_statuses(db, user_id)

    if not statuses:
        return AIResponse(
            response="You haven't set any budgets yet. Would you like to set some budget limits?",
            data={"has_budgets": False},
            execution_status="success"
        )

    summary = budget_alerts.summarize_budgets(statuses)
    over_budget, going_over = summary["over_budget"], summary["going_over_with_bills"]
    approaching_limit, on_track, overall = summary["approaching_limit"], summary["on_track"], summary["overall"]

    response_parts = []
    if over_budget:
        response_parts.append(f" Budget Alert: You're over budget in {pluralize(len(over_budget), 'category')}!")
        response_parts += [f"- {item['message']}" for item in over_budget]
    if going_over:
        response_parts.append(f" Upcoming bills will put you over budget in {pluralize(len(going_over), 'category')}:")
        response_parts += [f"- {item['message']}" for item in going_over]
    if approaching_limit:   # always listed, like the dashboard banners
        response_parts.append(f" You're approaching your budget limit in {pluralize(len(approaching_limit), 'category')}.")
        response_parts += [f"- {item['message']}" for item in approaching_limit]
    if not response_parts and not (overall and overall["level"] == "over"):
        response_parts.append(" Great job! You're on track with all your budgets.")
        response_parts += [f"- {item['message']}" for item in on_track[:3]]  # Show top 3
    if overall:
        response_parts.append(overall["message"])

    return AIResponse(
        response="\n".join(response_parts),
        data={**{k: [{f: v for f, v in item.items() if f != "message"} for item in summary[k]]
                 for k in ("over_budget", "going_over_with_bills", "approaching_limit", "on_track")},
              "overall": ({k: overall[k] for k in ("budget", "spent", "remaining", "percentage", "is_over_budget")}
                          if overall else None),
              "total_budgets": len(statuses)},
        execution_status="success"
    )



def suggest_budget_from_history(db: Session, user_id: int, category_id: Optional[int] = None) -> AIResponse:
    # Suggest a budget amount based on historical spending patterns.

    # Get last 3 months of spending
    end_date = datetime.now()
    start_date = end_date - timedelta(days=90)
    
    query = db.query(func.sum(models.Expense.amount)).filter(
        owns(models.Expense, user_id),
        models.Expense.deleted_at.is_(None),
        models.Expense.expense_date >= start_date,
        models.Expense.expense_date < end_date
    )
    
    if category_id:
        query = query.filter(models.Expense.category_id == category_id)
        category = db_crud.get_category_by_id(db, category_id)
        category_name = category.name if category else "Unknown"
    else:
        category_name = "Overall"
    
    # Suggestions are derived figures (averages, +/-10%); float is fine once the sum itself is exact
    total_spent = float(query.scalar() or 0)
    monthly_avg = total_spent / 3
    
    # Suggest budget with 10% buffer
    suggested_budget = monthly_avg * 1.1
    
    # Calculate stretch goal (reduce by 10%)
    stretch_goal = monthly_avg * 0.9
    
    if monthly_avg == 0:
        return AIResponse(
            response=f"No spending history found for {category_name}. Consider setting a budget based on your expected expenses.",
            data={"suggested_budget": 0},
            execution_status="success"
        )
    
    response_text = f"Based on your spending history:\n"
    response_text += f"- Average {category_name} spending: ${monthly_avg:.2f}/month\n"
    response_text += f"- Recommended budget: ${suggested_budget:.2f}/month (with 10% buffer)\n"
    response_text += f"- Stretch goal: ${stretch_goal:.2f}/month (10% reduction)"
    
    return AIResponse(
        response=response_text,
        data={
            "category": category_name,
            "average_monthly": round(monthly_avg, 2),
            "suggested_budget": round(suggested_budget, 2),
            "stretch_goal": round(stretch_goal, 2),
            "confidence": "high" if monthly_avg > 100 else "medium"
        },
        execution_status="success"
    )


def budget_suggestions_with_limits(parsed_intent: ParsedIntent, db: Session, user_id: int) -> AIResponse:
    # Enhanced budget suggestions that considers existing budget limits.
    # This REPLACES the existing budget_suggestions function.


    # Get existing budget suggestions
    base_suggestions = budget_suggestions(parsed_intent, db, user_id)
    
    # Get user's current budgets
    budgets = db_crud.get_user_budgets(db, user_id, active_only=True)
    budget_by_category = {}
    
    for budget in budgets:
        if budget.category_id:
            category = db_crud.get_category_by_id(db, budget.category_id)
            if category:
                budget_by_category[category.name] = {
                    "budget_amount": budget.amount,
                    "period": budget.period
                }
    
    # Enhance suggestions with budget info
    if base_suggestions.data and "suggestions" in base_suggestions.data:
        for suggestion in base_suggestions.data["suggestions"]:
            category = suggestion["category"]
            if category in budget_by_category:
                budget_info = budget_by_category[category]
                suggestion["has_budget"] = True
                suggestion["budget_limit"] = budget_info["budget_amount"]
                suggestion["budget_period"] = budget_info["period"]
                
                # Compare suggested budget to existing
                if suggestion["suggested_budget"] < budget_info["budget_amount"]:
                    suggestion["recommendation"] = f"Your current budget (${budget_info['budget_amount']:.2f}) could be reduced"
            else:
                suggestion["has_budget"] = False
                suggestion["recommendation"] = f"Consider setting a budget of ${suggestion['suggested_budget']:.2f}/month"
    
    # Update response text
    if budget_by_category:
        base_suggestions.response += f" You have {pluralize(len(budget_by_category), 'active budget')}."
    else:
        base_suggestions.response += " Consider setting budget limits to track your progress."
    
    return base_suggestions

def goal_status(db: Session, user_id: int) -> AIResponse:
    """Savings-goal progress and forecasts, from goals.py (SQL sums + deterministic forecast).
    The "estimates, not financial advice" label is added by the endpoint, not here."""
    if personal_user(user_id) is None:   # savings goals are personal
        return AIResponse(response="Savings goals are personal. Switch to your Personal view to see them.",
                          data={"goals": [], "count": 0, "personal_only": True}, execution_status="success")
    summary = goals_mod.summary(db, user_id)
    if not summary["count"]:
        return AIResponse(response="You haven't set any savings goals yet. Add one on the Goals page.",
                          data={"goals": [], "count": 0}, execution_status="success")
    lines = [f"You have {pluralize(summary['count'], 'savings goal')}: ${summary['total_saved']:,.2f} saved "
             f"of ${summary['total_target']:,.2f}."]
    lines += [f"- {g['forecast']['sentence']}" for g in summary["goals"]]
    data = {k: summary[k] for k in ("count", "total_saved", "total_target", "monthly_savings")}
    data["goals"] = [{"name": g["name"], "target_amount": g["target_amount"], "target_date": g["target_date"],
                      "saved": g["saved"], "remaining": g["remaining"], "percent": g["percent"],
                      "status": g["forecast"]["status"], "projected_date": g["forecast"]["projected_date"],
                      "required_monthly": g["forecast"]["required_monthly"], "sentence": g["forecast"]["sentence"]}
                     for g in summary["goals"]]
    return AIResponse(response="\n".join(lines), data=data, execution_status="success")
