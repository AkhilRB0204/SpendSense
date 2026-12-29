"""
Which data a request may see: the personal view or one household.

Every expense, budget and category query goes through `owns(Model, who)`. `who` is either a
plain user id (the personal view, exactly as before households existed) or a `View` built by
the endpoint from the token's user after checking their membership (households.resolve_view).

- Personal: rows with user_id = me AND household_id IS NULL. A member's household expenses
  never show up in their personal totals.
- Household: rows with household_id = H, whoever added them. Nobody's personal rows ever do.

Functions across crud.py, ai/processor.py and ai/llm.py keep their `user_id` parameter name
for compatibility, but it may hold a View; they only ever pass it on to `owns`.
"""
from dataclasses import dataclass
from typing import Optional, Union

from sqlalchemy import and_


@dataclass(frozen=True)
class View:
    user_id: int                      # the requesting user, always from the token
    household_id: Optional[int] = None
    role: Optional[str] = None        # owner | editor | viewer (household views only)

    @property
    def is_household(self) -> bool:
        return self.household_id is not None


Who = Union[int, View]


def as_view(who: Who) -> View:
    return who if isinstance(who, View) else View(user_id=who)


def owns(model, who: Who):
    """SQL condition limiting `model` (Expense, Budget or Category) to the view's rows."""
    v = as_view(who)
    if v.is_household:
        return model.household_id == v.household_id
    return and_(model.user_id == v.user_id, model.household_id.is_(None))


def personal_user(who: Who) -> Optional[int]:
    """The user id for personal-only features (bills, goals); None in a household view."""
    v = as_view(who)
    return None if v.is_household else v.user_id


def row_view(row) -> View:
    """The view a stored expense / budget / category belongs to."""
    return View(user_id=row.user_id, household_id=row.household_id) if row.household_id else View(user_id=row.user_id)
