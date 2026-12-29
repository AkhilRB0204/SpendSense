"""
Savings goals: per-user queries, progress and the forecast.

Progress is never stored. It is always SUM(contributions) for the goal, computed in SQL when
read. The forecast is plain deterministic code over those sums and the user's "how much I can
save per month" setting; the LLM only ever phrases the sentences built here.

Every query filters by user_id: another user's goal or contribution looks exactly like one that
doesn't exist (the endpoints turn None into 404).

Forecast rules (estimates, not financial advice):
- The monthly figure is shared across goals in order of target date: the soonest goal gets all
  of it until it's reached, then the next one. So a goal's projected date counts the money still
  needed for every earlier unreached goal plus its own.
- Projected date = today + ceil(cumulative remaining / monthly) whole months.
- reached: saved >= target. target_date_passed: the target date is before today and not reached.
  no_forecast: no monthly figure set. Otherwise ahead (projected at least one month before the
  target date), on_track (by the target date) or behind (after it).
"""
import calendar
import math
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_UP
from typing import Dict, List, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

import csv_import
from bills import utc_today
from database import models

DISCLAIMER = "These are estimates, not financial advice."
CENT = Decimal("0.01")


# ---------------------------------------------------------------- text from the user

def clean_text(value: Optional[str]) -> Optional[str]:
    """Control characters removed, whitespace collapsed, card / account numbers masked
    (the same redaction as CSV import). Only the cleaned text is ever stored."""
    if value is None:
        return None
    v = " ".join(csv_import.redact(csv_import.clean_cell(value)).split())
    return v or None


def latest_contribution_date() -> date:
    """Contributions can't be in the future. The server runs on UTC, so allow one day ahead
    for users east of UTC whose "today" has already started."""
    return utc_today() + timedelta(days=1)


# ---------------------------------------------------------------- queries (always per user)

def _saved_sum():
    return func.coalesce(func.sum(models.GoalContribution.amount), 0)


def user_goals_with_saved(db: Session, user_id: int):
    """[(goal, saved)] for the user's goals, soonest target date first. saved is computed in SQL."""
    rows = (db.query(models.SavingsGoal, _saved_sum())
            .outerjoin(models.GoalContribution, models.GoalContribution.goal_id == models.SavingsGoal.goal_id)
            .filter(models.SavingsGoal.user_id == user_id, models.SavingsGoal.deleted_at.is_(None))
            .group_by(models.SavingsGoal.goal_id)
            .order_by(models.SavingsGoal.target_date, models.SavingsGoal.goal_id)
            .all())
    return [(g, _money(s)) for g, s in rows]


def count_goals(db: Session, user_id: int) -> int:
    return db.query(func.count(models.SavingsGoal.goal_id)).filter(
        models.SavingsGoal.user_id == user_id, models.SavingsGoal.deleted_at.is_(None)).scalar()


def get_user_goal(db: Session, goal_id: int, user_id: int):
    """A goal only if it belongs to the user and isn't deleted; otherwise None (404)."""
    return db.query(models.SavingsGoal).filter(
        models.SavingsGoal.goal_id == goal_id,
        models.SavingsGoal.user_id == user_id,
        models.SavingsGoal.deleted_at.is_(None),
    ).first()


def goal_contributions(db: Session, goal_id: int, user_id: int):
    return (db.query(models.GoalContribution)
            .filter(models.GoalContribution.goal_id == goal_id, models.GoalContribution.user_id == user_id)
            .order_by(models.GoalContribution.contributed_on.desc(), models.GoalContribution.contribution_id.desc())
            .all())


def count_contributions(db: Session, goal_id: int, user_id: int) -> int:
    return db.query(func.count(models.GoalContribution.contribution_id)).filter(
        models.GoalContribution.goal_id == goal_id, models.GoalContribution.user_id == user_id).scalar()


def get_user_contribution(db: Session, goal_id: int, contribution_id: int, user_id: int):
    """A contribution only if it's on this goal, belongs to the user and the goal isn't deleted."""
    return (db.query(models.GoalContribution)
            .join(models.SavingsGoal, models.SavingsGoal.goal_id == models.GoalContribution.goal_id)
            .filter(models.GoalContribution.contribution_id == contribution_id,
                    models.GoalContribution.goal_id == goal_id,
                    models.GoalContribution.user_id == user_id,
                    models.SavingsGoal.user_id == user_id,
                    models.SavingsGoal.deleted_at.is_(None))
            .first())


def monthly_savings(db: Session, user_id: int) -> Optional[Decimal]:
    return db.query(models.User.monthly_savings).filter(models.User.user_id == user_id).scalar()


# ---------------------------------------------------------------- forecast

def _money(v) -> Decimal:
    return Decimal(str(v or 0)).quantize(CENT)


def add_months(d: date, n: int) -> date:
    """Same day n months later, clamped to the month's last day (Jan 31 + 1 month = Feb 28/29)."""
    m = d.month - 1 + n
    y, m = d.year + m // 12, m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def months_until(today: date, target: date) -> int:
    """Whole months from today until the target date (at least 1)."""
    n = (target.year - today.year) * 12 + target.month - today.month - (1 if target.day < today.day else 0)
    return max(1, n)


def _fmt(v: Decimal) -> str:
    return f"${v:,.2f}"


def _month(d: date) -> str:
    return d.strftime("%B %Y")


def forecast_goals(goals_with_saved, monthly: Optional[Decimal], today: date) -> List[Dict]:
    """Progress and forecast for each goal, in the order given (soonest target date first)."""
    monthly = _money(monthly) if monthly else None
    queued = Decimal("0")  # money still needed for earlier unreached goals (they get the monthly figure first)
    out = []
    for goal, saved in goals_with_saved:
        target = _money(goal.target_amount)
        saved = _money(saved)
        remaining = max(target - saved, Decimal("0"))
        percent = float(min(saved / target * 100, Decimal("999"))) if target else 0.0
        f = {"status": None, "projected_date": None, "required_monthly": None, "is_estimate": True}
        projected = None
        after_others = queued > 0
        if remaining > 0 and monthly:
            queued += remaining
            projected = add_months(today, math.ceil(queued / monthly))
        name, tgt = goal.name, _fmt(target)
        sharing = " after funding earlier goals" if after_others else ""

        if remaining == 0:
            f["status"] = "reached"
            f["sentence"] = f"You've reached your {tgt} target for {name} ({_fmt(saved)} saved)."
        elif goal.target_date < today:
            f["status"] = "target_date_passed"
            f["projected_date"] = projected
            f["sentence"] = (f"The {_month(goal.target_date).split()[0]} {goal.target_date.day}, {goal.target_date.year} target date for {name} has passed with "
                             f"{_fmt(remaining)} of {tgt} still to go"
                             + (f"; at {_fmt(monthly)} a month{sharing} you'd reach it by about {_month(projected)}."
                                if projected else "."))
        elif not monthly:
            f["status"] = "no_forecast"
            f["sentence"] = (f"{_fmt(saved)} of {tgt} saved for {name}; set how much you can save per month "
                             "to see a forecast.")
        else:
            f["projected_date"] = projected
            lead = f"At {_fmt(monthly)} a month{sharing}, you'd reach {tgt} for {name} by about {_month(projected)}"
            if projected <= add_months(goal.target_date, -1):
                f["status"] = "ahead"
                f["sentence"] = f"{lead}, ahead of your {_month(goal.target_date)} target."
            elif projected <= goal.target_date:
                f["status"] = "on_track"
                f["sentence"] = f"{lead}, on track for your {_month(goal.target_date)} target."
            else:
                need = (remaining / months_until(today, goal.target_date)).quantize(CENT, rounding=ROUND_UP)
                f["status"] = "behind"
                f["required_monthly"] = need
                f["sentence"] = (f"{lead}, behind your {_month(goal.target_date)} target; it would take about "
                                 f"{_fmt(need)} a month for this goal alone to make it.")
        out.append({
            "goal_id": goal.goal_id, "name": name, "target_amount": target, "target_date": goal.target_date,
            "saved": saved, "remaining": remaining, "percent": round(percent, 1), "forecast": f,
            "created_at": goal.created_at, "updated_at": goal.updated_at,
        })
    return out


def user_forecasts(db: Session, user_id: int, today: Optional[date] = None) -> List[Dict]:
    return forecast_goals(user_goals_with_saved(db, user_id), monthly_savings(db, user_id), today or utc_today())


def summary(db: Session, user_id: int, today: Optional[date] = None) -> Dict:
    """Dashboard card and assistant answer: totals plus every goal's forecast."""
    goals = user_forecasts(db, user_id, today)
    monthly = monthly_savings(db, user_id)
    return {
        "count": len(goals),
        "total_saved": sum((g["saved"] for g in goals), Decimal("0")),
        "total_target": sum((g["target_amount"] for g in goals), Decimal("0")),
        "monthly_savings": _money(monthly) if monthly else None,
        "next_goal": next((g for g in goals if g["forecast"]["status"] != "reached"), None),
        "goals": goals,
        "disclaimer": DISCLAIMER,
    }
