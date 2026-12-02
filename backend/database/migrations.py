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


def migrate_amounts_to_numeric(engine: Engine) -> None:
    """
    expenses.amount and budgets.amount used to be FLOAT, which stored values like 12.345
    and let sums drift by fractions of a cent. Convert them to exact NUMERIC(12, 2).

    Existing values with more than 2 decimals are rounded to the nearest cent once, here.
    (New input with more than 2 decimals is rejected by the API instead.)
    SQLite can't change a column's type in place, so there the values are rounded and
    SQLAlchemy's Numeric type reads them back as Decimal.
    """
    insp = inspect(engine)
    for table in ("expenses", "budgets"):
        if table not in insp.get_table_names():
            continue
        col = next((c for c in insp.get_columns(table) if c["name"] == "amount"), None)
        if col is None:
            continue
        with engine.begin() as conn:
            if engine.dialect.name == "postgresql":
                if not isinstance(col["type"], sqltypes.Float):
                    continue  # already NUMERIC
                rounded = conn.execute(text(
                    f"SELECT count(*) FROM {table} WHERE amount::numeric <> round(amount::numeric, 2)")).scalar()
                conn.execute(text(
                    f"ALTER TABLE {table} ALTER COLUMN amount TYPE NUMERIC(12, 2) USING round(amount::numeric, 2)"))
            else:
                rounded = conn.execute(text(
                    f"UPDATE {table} SET amount = round(amount, 2) WHERE amount <> round(amount, 2)")).rowcount
            if rounded:
                logger.warning("Rounded %d %s amount(s) to whole cents", rounded, table)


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
