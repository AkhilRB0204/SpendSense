"""
Correct answers, computed with plain SQL over the seeded dataset.

Deliberately independent of ai/processor.py: these queries are written from the question's
meaning, not by calling the code under test, so a bug in the processor shows up as a mismatch.
"""
from datetime import date
from decimal import Decimal

from sqlalchemy import text


def month_range(y, m):
    start = date(y, m, 1)
    end = date(y + (m == 12), 1 if m == 12 else m + 1, 1)
    return start, end


def period_range(period):
    """period: {"month": m, "year": y} | {"year": y} | None (all time)."""
    if not period:
        return date(1900, 1, 1), date(2100, 1, 1)
    if period.get("month"):
        return month_range(period["year"], period["month"])
    return date(period["year"], 1, 1), date(period["year"] + 1, 1, 1)


def _q(db, sql, **params):
    return db.execute(text(sql), params).all()


_BASE = """FROM expenses e JOIN categories c ON c.category_id = e.category_id
           WHERE e.user_id = :uid AND e.deleted_at IS NULL
             AND e.expense_date >= :start AND e.expense_date < :end"""


def total(db, uid, period=None, category=None):
    start, end = period_range(period)
    sql = f"SELECT COALESCE(SUM(e.amount), 0) {_BASE}" + (" AND lower(c.name) = :cat" if category else "")
    (v,), = _q(db, sql, uid=uid, start=start, end=end, cat=category)
    return Decimal(str(v)).quantize(Decimal("0.01"))


def category_totals(db, uid, period=None):
    start, end = period_range(period)
    rows = _q(db, f"SELECT lower(c.name), SUM(e.amount) AS t {_BASE} GROUP BY c.name ORDER BY t DESC",
              uid=uid, start=start, end=end)
    return [(n, Decimal(str(t)).quantize(Decimal("0.01"))) for n, t in rows]


def largest_expense(db, uid, period=None):
    start, end = period_range(period)
    (amt, desc), = _q(db, f"SELECT e.amount, e.description {_BASE} ORDER BY e.amount DESC LIMIT 1",
                      uid=uid, start=start, end=end)
    return Decimal(str(amt)).quantize(Decimal("0.01")), desc


def months_back(today: date, n: int):
    """The n months ending with today's month, oldest first."""
    y, m, out = today.year, today.month, []
    for _ in range(n):
        out.append((y, m))
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return out[::-1]


def budget_spent(db, uid, category, today: date):
    return total(db, uid, {"month": today.month, "year": today.year}, category)


def compute(db, uid, spec, today: date):
    """Turn an answer spec into {"numbers": [...], "mode": ..., "text": [...]} with real values."""
    kind = spec["kind"]
    p = spec.get("period")
    cat = spec.get("category")
    if kind == "total":
        return {"numbers": [total(db, uid, p, cat)], "mode": "all"}
    if kind == "breakdown":  # the top three categories and their totals
        top = category_totals(db, uid, p)[:3]
        return {"numbers": [t for _, t in top], "mode": "all", "text": [n for n, _ in top]}
    if kind == "top_category":
        name, t = category_totals(db, uid, p)[0]
        return {"numbers": [t], "mode": "all", "text": [name]}
    if kind == "largest_expense":
        amt, desc = largest_expense(db, uid, p)
        return {"numbers": [amt], "mode": "all", "text": [desc.lower()]}
    if kind == "compare":
        return {"numbers": [total(db, uid, {"month": m, "year": y}) for y, m in spec["months"]], "mode": "all"}
    if kind == "trend":
        months = months_back(today, spec["n"])
        return {"numbers": [total(db, uid, {"month": m, "year": y}) for y, m in months],
                "mode": spec.get("mode", "all")}
    if kind == "anomalies":
        return {"numbers": [Decimal(a) for a in spec["amounts"]], "mode": "all"}
    if kind == "budget":
        return {"numbers": [budget_spent(db, uid, c, today) for c in spec["categories"]], "mode": "all"}
    if kind == "forecast":  # loose: any figure within 25% of the last 3 complete months' average
        complete = months_back(today, 4)[:-1]
        avg = sum(total(db, uid, {"month": m, "year": y}) for y, m in complete) / 3
        return {"numbers": [avg.quantize(Decimal("0.01"))], "mode": "approx", "tolerance": 0.25}
    raise ValueError(kind)
