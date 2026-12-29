"""
Demo ("Try the demo") guest accounts.

A guest is an ordinary user row with is_guest=True, so every existing query that filters by
user_id isolates guests exactly like registered users. Guests have:
  - a random, unguessable placeholder email on the reserved .invalid domain and a random
    password nobody knows, so nobody can ever log in as one (login also refuses guests);
  - sample data seeded from a fixed seed (about two months of expenses, two budgets, three bills);
  - guest_expires_at = creation + 24h. After that, auth rejects their token, and
    cleanup_expired_guests() hard-deletes the user and every row they own.
Upgrading (upgrade_guest) turns the same row into a normal account, keeping the data.
"""
import random
import secrets
from datetime import date, datetime, timedelta
from decimal import Decimal

from sqlalchemy.orm import Session

from auth import hash_password
from database import crud, models
import goals as goals_mod

GUEST_LIFETIME = timedelta(hours=24)
GUEST_EMAIL_DOMAIN = "guest.spendsense.invalid"   # .invalid is reserved: can never be a real address
GUEST_NAME = "Demo user"
GUEST_DAILY_AI_REPLIES = 10        # Claude-written chatbot replies per guest per UTC day
SEED = 20261228                    # same sample data for every guest, relative to their start date
SEED_DAYS = 60

# Generic sample data only: no real people, no real account details.
_RECURRING = [  # (category, description, amount, day of month)
    ("Rent", "Apartment rent", "1450.00", 1),
    ("Utilities", "Electric utility", None, 12),      # amount varies
    ("Utilities", "Phone plan", "45.00", 20),
    ("Entertainment", "Streaming subscription", "15.49", 5),
]
_VARIABLE = [  # (category, descriptions, low, high, visits per week)
    ("Food", ["Grocery store", "Farmers market", "Corner deli", "Bakery"], 12, 95, 2.5),
    ("Food", ["Coffee shop", "Lunch spot", "Pizza place", "Noodle bar"], 4, 28, 3.0),
    ("Transportation", ["Gas station", "Transit pass top-up", "Rideshare", "Parking garage"], 6, 55, 1.5),
    ("Shopping", ["Department store", "Online order", "Hardware store", "Bookshop"], 15, 140, 0.6),
    ("Entertainment", ["Movie theater", "Concert tickets", "Bowling alley"], 12, 70, 0.4),
    ("Health", ["Pharmacy", "Gym day pass", "Clinic copay"], 8, 60, 0.3),
]
_BUDGETS = [("Food", "750.00"), (None, "3500.00")]   # None = overall; set to land near, not over, the limits
_BILLS = [  # (category, name, amount, frequency, day of month)
    ("Rent", "Apartment rent", "1450.00", "monthly", 1),
    ("Utilities", "Phone plan", "45.00", "monthly", 20),
    ("Entertainment", "Streaming subscription", "15.49", "monthly", 5),
]


def utcnow() -> datetime:
    return datetime.utcnow()


def is_expired(user: models.User, now: datetime = None) -> bool:
    return bool(user.is_guest and user.guest_expires_at and user.guest_expires_at <= (now or utcnow()))


def create_guest(db: Session, now: datetime = None) -> models.User:
    """A new, seeded guest. Expired guests are cleaned up first."""
    now = now or utcnow()
    cleanup_expired_guests(db, now)
    user = models.User(
        name=GUEST_NAME,
        email=f"guest-{secrets.token_hex(12)}@{GUEST_EMAIL_DOMAIN}",
        password=hash_password(secrets.token_urlsafe(32)),
        is_guest=True,
        guest_expires_at=now + GUEST_LIFETIME,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    crud.ensure_default_categories(db, user.user_id)
    seed_sample_data(db, user.user_id, now.date())
    return user


def _amount(rng, lo, hi) -> Decimal:
    return Decimal(str(round(rng.uniform(lo, hi), 2))).quantize(Decimal("0.01"))


def sample_expenses(today: date):
    """[(date, category, description, amount)] for the SEED_DAYS days ending today. Deterministic."""
    rng = random.Random(SEED)
    start = today - timedelta(days=SEED_DAYS - 1)
    rows = []
    d = start
    while d <= today:
        for cat, desc, amt, day in _RECURRING:
            if d.day == day:
                rows.append((d, cat, desc, Decimal(amt) if amt else _amount(rng, 70, 130)))
        for cat, descs, lo, hi, per_week in _VARIABLE:
            if rng.random() < per_week / 7:
                rows.append((d, cat, rng.choice(descs), _amount(rng, lo, hi)))
        d += timedelta(days=1)
    return rows


def _next_on_day(today: date, day: int) -> date:
    import bills
    d = bills._clamp(today.year, today.month, day)
    return d if d > today else bills.advance(d, "monthly", day)


SAMPLE_MONTHLY_SAVINGS = Decimal("300.00")
SAMPLE_GOAL = {"name": "Emergency fund", "target": Decimal("3000.00"), "months": 8,
               "contributions": [(2, "400.00", "Starting balance"), (1, "300.00", None)]}


def seed_sample_data(db: Session, user_id: int, today: date) -> None:
    cats = {c.name: c.category_id for c in crud.get_user_categories(db, user_id)}
    stamp = datetime.combine(today, datetime.min.time())
    for d, cat, desc, amt in sample_expenses(today):
        when = datetime.combine(d, datetime.min.time()).replace(hour=12)
        db.add(models.Expense(user_id=user_id, category_id=cats[cat], amount=amt, description=desc,
                              expense_date=when, created_at=when, updated_at=when))
    month_start = stamp.replace(day=1)
    for cat, amt in _BUDGETS:
        db.add(models.Budget(user_id=user_id, category_id=cats[cat] if cat else None, amount=Decimal(amt),
                             period="monthly", start_date=month_start, is_active=1, alert_threshold=0.8))
    for cat, name, amt, freq, day in _BILLS:
        db.add(models.RecurringBill(user_id=user_id, category_id=cats[cat], name=name, amount=Decimal(amt),
                                    frequency=freq, next_due_date=_next_on_day(today, day), anchor_day=day,
                                    is_active=True))
    # One sample savings goal with a monthly figure, so the Goals page shows a forecast
    db.query(models.User).filter(models.User.user_id == user_id).update({"monthly_savings": SAMPLE_MONTHLY_SAVINGS})
    goal = models.SavingsGoal(user_id=user_id, name=SAMPLE_GOAL["name"], target_amount=SAMPLE_GOAL["target"],
                              target_date=goals_mod.add_months(today, SAMPLE_GOAL["months"]))
    db.add(goal)
    db.flush()
    for months_ago, amt, note in SAMPLE_GOAL["contributions"]:
        db.add(models.GoalContribution(goal_id=goal.goal_id, user_id=user_id, amount=Decimal(amt),
                                       contributed_on=goals_mod.add_months(today, -months_ago), note=note))
    db.commit()


def cleanup_expired_guests(db: Session, now: datetime = None) -> int:
    """Hard-delete guests whose 24 hours are up, and everything they own. Returns how many."""
    now = now or utcnow()
    ids = [uid for (uid,) in db.query(models.User.user_id).filter(
        models.User.is_guest.is_(True), models.User.guest_expires_at <= now)]
    if not ids:
        return 0
    # Children before parents (foreign keys): bills, expenses and budgets reference categories.
    for model in (models.GoalContribution, models.SavingsGoal, models.RecurringBill, models.Expense,
                  models.Budget, models.ChatMessage, models.Category):
        db.query(model).filter(model.user_id.in_(ids)).delete(synchronize_session=False)
    db.query(models.User).filter(models.User.user_id.in_(ids)).delete(synchronize_session=False)
    db.commit()
    return len(ids)


def upgrade_guest(db: Session, user: models.User, name: str, email: str, password: str) -> models.User:
    """Turn a guest into a regular account in place; all their data stays. Caller validates input."""
    user.name = name.strip() or user.name
    user.email = email
    user.password = hash_password(password)
    user.is_guest = False
    user.guest_expires_at = None
    db.commit()
    db.refresh(user)
    return user


def take_ai_reply(db: Session, user: models.User, today: date = None) -> bool:
    """For guests: use one of today's Claude replies if any are left. Registered users: always True."""
    if not user.is_guest:
        return True
    today = today or utcnow().date()
    if user.ai_replies_date != today:
        user.ai_replies_date, user.ai_replies_used = today, 0
    if user.ai_replies_used >= GUEST_DAILY_AI_REPLIES:
        db.commit()
        return False
    user.ai_replies_used += 1
    db.commit()
    return True
