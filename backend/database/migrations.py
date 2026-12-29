import logging
from datetime import datetime
from sqlalchemy import inspect, text, insert, select, distinct, union
from sqlalchemy.sql import sqltypes
from sqlalchemy.engine import Engine

from database import models
from database.crud import DEFAULT_CATEGORIES, period_bounds

"""
Startup migrations for databases created before a schema change.

create_all() only creates missing tables; it never alters existing ones, so changes
to existing tables are applied here. Each migration checks whether it has already
run and does nothing if so, so it is safe to run on every startup.
"""

logger = logging.getLogger(__name__)


def run_migrations(engine: Engine) -> None:
    migrate_categories_to_per_user(engine)
    migrate_budget_start_dates(engine)
    migrate_amounts_to_numeric(engine)
    migrate_user_guest_columns(engine)
    migrate_user_monthly_savings(engine)
    migrate_household_columns(engine)


def migrate_user_guest_columns(engine: Engine) -> None:
    """Add the demo-guest columns to an existing users table. Existing users become
    is_guest = false with no expiry, so registered accounts are unaffected. Runs once."""
    insp = inspect(engine)
    if "users" not in insp.get_table_names():
        return
    have = {c["name"] for c in insp.get_columns("users")}
    false_ = "false" if engine.dialect.name == "postgresql" else "0"
    wanted = [
        ("is_guest", f"BOOLEAN NOT NULL DEFAULT {false_}"),
        ("guest_expires_at", "TIMESTAMP"),
        ("ai_replies_date", "DATE"),
        ("ai_replies_used", "INTEGER NOT NULL DEFAULT 0"),
    ]
    missing = [(n, t) for n, t in wanted if n not in have]
    if not missing:
        return
    with engine.begin() as conn:
        for name, ddl in missing:
            conn.execute(text(f"ALTER TABLE users ADD COLUMN {name} {ddl}"))
    logger.info("Added users columns for demo guests: %s", ", ".join(n for n, _ in missing))


def migrate_user_monthly_savings(engine: Engine) -> None:
    """Add users.monthly_savings (savings-goal forecast). Existing users get NULL: no forecast
    until they set it. The goal tables themselves are new, so create_all() makes them. Runs once."""
    insp = inspect(engine)
    if "users" not in insp.get_table_names():
        return
    if "monthly_savings" in {c["name"] for c in insp.get_columns("users")}:
        return
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE users ADD COLUMN monthly_savings NUMERIC(12, 2)"))
    logger.info("Added users.monthly_savings for savings goals")


def migrate_household_columns(engine: Engine) -> None:
    """Add household_id to expenses, budgets and categories, and expenses.edited_by_user_id.
    Existing rows get NULL, i.e. they stay personal exactly as before. The household tables
    are new, so create_all() makes them. Runs once; safe on every startup."""
    insp = inspect(engine)
    tables = set(insp.get_table_names())
    wanted = {
        "expenses": [("household_id", "INTEGER REFERENCES households(household_id)"),
                     ("edited_by_user_id", "INTEGER REFERENCES users(user_id)")],
        "budgets": [("household_id", "INTEGER REFERENCES households(household_id)")],
        "categories": [("household_id", "INTEGER REFERENCES households(household_id)")],
    }
    added = []
    with engine.begin() as conn:
        for table, cols in wanted.items():
            if table not in tables:
                continue
            have = {c["name"] for c in insp.get_columns(table)}
            for name, ddl in cols:
                if name not in have:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
                    added.append(f"{table}.{name}")
            if "household_id" in [n for n, _ in cols]:
                conn.execute(text(f"CREATE INDEX IF NOT EXISTS ix_{table}_household_id ON {table} (household_id)"))
        if "categories" in tables:
            conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_categories_household_name "
                              "ON categories (household_id, name)"))
    if added:
        logger.info("Added household columns: %s", ", ".join(added))


# Largest value NUMERIC(12, 2) holds is 9,999,999,999.99. Anything at or above this rounds
# up to 10^10 and makes ALTER ... TYPE NUMERIC(12, 2) fail with "numeric field overflow".
NUMERIC_12_2_LIMIT = "9999999999.995"


def _out_of_range_ids(conn, table: str, id_col: str, dialect: str) -> list:
    """Ids of rows whose amount can't be stored in NUMERIC(12, 2). NaN counts too:
    Postgres sorts NaN above every number; SQLite stores NaN as NULL, which amount is not."""
    nan = " OR amount = 'NaN'::float8" if dialect == "postgresql" else ""
    rows = conn.execute(text(
        f"SELECT {id_col} FROM {table} WHERE abs(amount) >= {NUMERIC_12_2_LIMIT}{nan} ORDER BY {id_col}"))
    return [r[0] for r in rows]


def migrate_amounts_to_numeric(engine: Engine) -> dict:
    """
    expenses.amount and budgets.amount used to be FLOAT, which stored values like 12.345
    and let sums drift by fractions of a cent. Convert them to exact NUMERIC(12, 2).

    Existing values with more than 2 decimals are rounded to the nearest cent once, here.
    (New input with more than 2 decimals is rejected by the API instead.)
    SQLite can't change a column's type in place, so there the values are rounded and
    SQLAlchemy's Numeric type reads them back as Decimal.

    Safe on every deploy:
    - A table that is already NUMERIC (Postgres), or has nothing left to round (SQLite), is left alone.
    - If any row's amount is too large for NUMERIC(12, 2), that table is NOT converted and no
      row in it is changed. The ids are logged so they can be fixed by hand; the app still
      starts, and the next deploy converts the table once the rows are fixed.

    Returns {table: {"changed": n, "skipped_ids": [...]}} for logging and tests.
    """
    insp = inspect(engine)
    dialect = engine.dialect.name
    report = {}
    for table, id_col in (("expenses", "expense_id"), ("budgets", "budget_id")):
        if table not in insp.get_table_names():
            continue
        col = next((c for c in insp.get_columns(table) if c["name"] == "amount"), None)
        if col is None:
            continue
        if dialect == "postgresql" and not isinstance(col["type"], sqltypes.Float):
            logger.info("%s.amount is already NUMERIC; nothing to migrate", table)
            continue
        with engine.begin() as conn:
            bad = _out_of_range_ids(conn, table, id_col, dialect)
            if bad:
                logger.error(
                    "Skipped converting %s.amount to NUMERIC(12, 2): %d row(s) have amounts too large "
                    "to store (%s ids: %s). No rows were changed. Fix these rows and redeploy.",
                    table, len(bad), id_col, bad[:50])
                report[table] = {"changed": 0, "skipped_ids": bad}
                continue
            if dialect == "postgresql":
                changed = conn.execute(text(
                    f"SELECT count(*) FROM {table} WHERE amount::numeric <> round(amount::numeric, 2)")).scalar()
                conn.execute(text(
                    f"ALTER TABLE {table} ALTER COLUMN amount TYPE NUMERIC(12, 2) USING round(amount::numeric, 2)"))
            else:
                changed = conn.execute(text(
                    f"UPDATE {table} SET amount = round(amount, 2) WHERE amount <> round(amount, 2)")).rowcount
        report[table] = {"changed": changed, "skipped_ids": []}
        logger.info("Migrated %s.amount to exact cents: %d row(s) changed by rounding", table, changed)
    return report


def migrate_budget_start_dates(engine: Engine) -> None:
    """
    Budgets created without a start date used to start at the moment of creation, so
    spending earlier in that period was skipped. Move those back to their period start.

    Explicit start dates are parsed from MM/DD/YYYY, so they're always midnight; a start
    date with a time of day can only be an old creation timestamp. Once moved, a start
    date is midnight, so this does nothing on later runs.
    """
    insp = inspect(engine)
    if "budgets" not in insp.get_table_names():
        return
    budgets = models.Budget.__table__
    with engine.begin() as conn:
        rows = conn.execute(select(budgets.c.budget_id, budgets.c.period, budgets.c.start_date)).all()
        for budget_id, period, start_date in rows:
            if start_date is None or start_date.time() == datetime.min.time():
                continue
            start, _ = period_bounds(period, start_date)
            conn.execute(budgets.update().where(budgets.c.budget_id == budget_id).values(start_date=start))


def migrate_categories_to_per_user(engine: Engine) -> None:
    """
    Categories used to be global. Give each one an owner:
    - a category used by one user's expenses/budgets goes to that user
    - a category used by several users is copied, one per user, and their rows repointed
    - a category nobody uses keeps user_id NULL, which hides it from everyone
    Then every user gets any default categories they're missing.
    """
    insp = inspect(engine)
    if "categories" not in insp.get_table_names():
        return
    if "user_id" in {c["name"] for c in insp.get_columns("categories")}:
        return

    logger.info("Migrating categories to per-user ownership")
    categories = models.Category.__table__
    expenses = models.Expense.__table__
    budgets = models.Budget.__table__

    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE categories ADD COLUMN user_id INTEGER REFERENCES users(user_id)"))
        # Names were unique across all users; drop that so two users can both have "Food"
        conn.execute(text("DROP INDEX IF EXISTS ix_categories_name"))
        if engine.dialect.name == "postgresql":
            conn.execute(text("ALTER TABLE categories DROP CONSTRAINT IF EXISTS categories_name_key"))

        for category_id, name in conn.execute(select(categories.c.category_id, categories.c.name)).all():
            users_q = union(
                select(distinct(expenses.c.user_id)).where(expenses.c.category_id == category_id),
                select(distinct(budgets.c.user_id)).where(budgets.c.category_id == category_id),
            )
            owners = sorted(uid for (uid,) in conn.execute(users_q).all() if uid is not None)
            if not owners:
                continue

            conn.execute(categories.update().where(categories.c.category_id == category_id).values(user_id=owners[0]))
            for user_id in owners[1:]:
                new_id = conn.execute(insert(categories).values(name=name, user_id=user_id)).inserted_primary_key[0]
                for table in (expenses, budgets):
                    conn.execute(
                        table.update()
                        .where(table.c.category_id == category_id, table.c.user_id == user_id)
                        .values(category_id=new_id)
                    )

        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_categories_user_id ON categories (user_id)"))
        conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_categories_user_name ON categories (user_id, name)"))

        # Defaults for every existing user, skipping names they already have (any case)
        users = models.User.__table__
        for (user_id,) in conn.execute(select(users.c.user_id)).all():
            have = {n.lower() for (n,) in conn.execute(
                select(categories.c.name).where(categories.c.user_id == user_id)).all()}
            for name in DEFAULT_CATEGORIES:
                if name.lower() not in have:
                    conn.execute(insert(categories).values(name=name, user_id=user_id))
