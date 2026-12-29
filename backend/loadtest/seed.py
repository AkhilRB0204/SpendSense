"""Seed the local load-test database: N registered users, each with categories, ~6 months of
expenses, budgets, recurring bills and a savings goal. Every user's password is LOADTEST_PASSWORD.

    venv/bin/python -m loadtest.seed --users 300       # from backend/, local database only
"""
import argparse
import os
import random
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from loadtest.localonly import require_local_database  # noqa: E402

require_local_database()

import auth  # noqa: E402
from database import crud, models  # noqa: E402
from database.database import SessionLocal, engine  # noqa: E402
from database.migrations import run_migrations  # noqa: E402

LOADTEST_PASSWORD = "LoadTest1!"
EMAIL = "loadtest-{}@example.test"
DESCRIPTIONS = {"Food": ["Groceries", "Lunch", "Coffee", "Takeaway"], "Rent": ["Rent"],
                "Transportation": ["Train", "Fuel", "Bus pass"], "Utilities": ["Electric", "Internet"],
                "Entertainment": ["Cinema", "Streaming"], "Shopping": ["Clothes", "Books"], "Health": ["Pharmacy"]}


def seed(n_users: int, seed_value: int = 7) -> None:
    models.Base.metadata.create_all(bind=engine)
    run_migrations(engine)
    rng = random.Random(seed_value)
    hashed = auth.hash_password(LOADTEST_PASSWORD)   # one bcrypt hash, shared: seeding stays fast
    today = date.today()
    db = SessionLocal()
    try:
        existing = {e for (e,) in db.query(models.User.email).filter(models.User.email.like("loadtest-%"))}
        for i in range(n_users):
            email = EMAIL.format(i)
            if email in existing:
                continue
            u = models.User(name=f"Load {i}", email=email, password=hashed)
            db.add(u)
            db.flush()
            crud.ensure_default_categories(db, u.user_id)
            cats = {c.name: c.category_id for c in crud.get_user_categories(db, u.user_id)}
            for d in range(180, 0, -1):
                if rng.random() < 0.35:
                    cat = rng.choice(list(DESCRIPTIONS))
                    when = datetime.combine(today - timedelta(days=d), datetime.min.time()).replace(hour=12)
                    amt = Decimal("1200.00") if cat == "Rent" else Decimal(f"{rng.uniform(3, 120):.2f}")
                    db.add(models.Expense(user_id=u.user_id, category_id=cats[cat], amount=amt,
                                          description=rng.choice(DESCRIPTIONS[cat]), expense_date=when))
            start = datetime.combine(today.replace(day=1), datetime.min.time())
            for cat, amt in (("Food", "400.00"), ("Entertainment", "120.00"), (None, "2500.00")):
                db.add(models.Budget(user_id=u.user_id, category_id=cats[cat] if cat else None,
                                     amount=Decimal(amt), period="monthly", start_date=start, is_active=1))
            for name, cat, amt, day in (("Rent", "Rent", "1200.00", 1), ("Internet", "Utilities", "45.00", 15)):
                nd = today.replace(day=day) if today.day <= day else (today.replace(day=1) + timedelta(days=32)).replace(day=day)
                db.add(models.RecurringBill(user_id=u.user_id, category_id=cats[cat], name=name, amount=Decimal(amt),
                                            frequency="monthly", next_due_date=nd, anchor_day=day, is_active=True))
            db.add(models.SavingsGoal(user_id=u.user_id, name="Holiday", target_amount=Decimal("1500.00"),
                                      target_date=today + timedelta(days=240)))
            if i % 50 == 49:
                db.commit()
        db.commit()
        total = db.query(models.User).filter(models.User.email.like("loadtest-%")).count()
        print(f"seeded: {total} load-test users")
    finally:
        db.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--users", type=int, default=300)
    seed(ap.parse_args().users)
