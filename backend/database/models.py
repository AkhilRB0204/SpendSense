from sqlalchemy import Boolean, Column, Date, Integer, String, Float, Numeric, ForeignKey, DateTime, Index, UniqueConstraint
from sqlalchemy.orm import relationship, declarative_base
from sqlalchemy.sql import false, text
from datetime import datetime

Base = declarative_base()

class ChatMessage(Base):
    __tablename__ = "chat_messages"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.user_id"), nullable=False)
    sender = Column(String, nullable=False)  # "User" or "AI"
    message = Column(String, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    user = relationship("User", back_populates="chats")

class User(Base):
    __tablename__ = "users"

    user_id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)         # User's name
    email = Column(String, unique=True, index=True, nullable=False)
    password = Column(String, nullable=False) # hashed password
    deleted_at = Column(DateTime, nullable=True) # delete column
    # "Try the demo" guests (see guest.py): deleted with all their data at guest_expires_at
    is_guest = Column(Boolean, nullable=False, default=False, server_default=false())
    guest_expires_at = Column(DateTime, nullable=True)
    # Guests' daily Claude-reply allowance for the chatbot
    ai_replies_date = Column(Date, nullable=True)
    ai_replies_used = Column(Integer, nullable=False, default=0, server_default="0")
    # "How much I can save per month", used by the savings-goal forecast (no income tracking)
    monthly_savings = Column(Numeric(12, 2), nullable=True)
    chats = relationship("ChatMessage", back_populates="user") # allows a user object to access its chat messages via user.chats
    budgets = relationship("Budget", back_populates="user")

    # Relationship with expenses
    expenses = relationship("Expense", back_populates="user", foreign_keys="Expense.user_id")


class Category(Base):
    __tablename__ = "categories"
    # Each user has their own categories; two users can both have "Food"
    __table_args__ = (UniqueConstraint("user_id", "name", name="uq_categories_user_name"),
                      Index("uq_categories_household_name", "household_id", "name", unique=True))

    category_id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)  # Category name
    # Owner. NULL only for legacy categories no user's data referenced; those are hidden from everyone
    user_id = Column(Integer, ForeignKey("users.user_id"), nullable=True, index=True)
    # Set for a household's categories (user_id is then NULL); NULL for personal ones
    household_id = Column(Integer, ForeignKey("households.household_id"), nullable=True, index=True)
    budgets = relationship("Budget", back_populates="category")

    # Relationship with expenses
    expenses = relationship("Expense", back_populates="category")


class Expense(Base):
    __tablename__ = "expenses"
    __table_args__ = (Index("ix_expenses_user_id_expense_date", "user_id", "expense_date"),)

    expense_id = Column(Integer, primary_key=True, index=True)

    user_id = Column(
        Integer, 
        ForeignKey("users.user_id"),
        nullable=False,
        index=True
    )

    category_id = Column(
        Integer, 
        ForeignKey("categories.category_id"),
        nullable=False,
        index=True
    )

    amount = Column(Numeric(12, 2), nullable=False)  # exact cents, never float
    description = Column(String, nullable=True)

    expense_date = Column(DateTime, default=datetime.utcnow)

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    deleted_at = Column(DateTime, nullable=True)
    # NULL = personal. Set = shared with that household; user_id is then the member who added it
    # (kept after they leave, so it stays attributed to them).
    household_id = Column(Integer, ForeignKey("households.household_id"), nullable=True, index=True)
    edited_by_user_id = Column(Integer, ForeignKey("users.user_id"), nullable=True)  # last editor

    # Relationships
    user = relationship("User", back_populates="expenses", foreign_keys=[user_id])
    category = relationship("Category", back_populates="expenses")

class Budget(Base):
    __tablename__ = "budgets"

    budget_id = Column(Integer, primary_key=True, index=True)
    
    user_id = Column(
        Integer, 
        ForeignKey("users.user_id"),
        nullable=False,
        index=True
    )
    
    category_id = Column(
        Integer, 
        ForeignKey("categories.category_id"),
        nullable=True,  # NULL means overall budget
        index=True
    )

    amount = Column(Numeric(12, 2), nullable=False)  # Budget limit, exact cents
    period = Column(String, nullable=False, default="monthly")  # monthly, weekly, yearly
    
    start_date = Column(DateTime, nullable=False)
    end_date = Column(DateTime, nullable=True)  # NULL means ongoing
    
    is_active = Column(Integer, default=1)  # 1=active, 0=inactive
    alert_threshold = Column(Float, default=0.8)  # Alert at 80% of budget
    
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    deleted_at = Column(DateTime, nullable=True)
    household_id = Column(Integer, ForeignKey("households.household_id"), nullable=True, index=True)  # NULL = personal

    # Relationships
    user = relationship("User", back_populates="budgets")
    category = relationship("Category", back_populates="budgets")

class RecurringBill(Base):
    """A bill that repeats (rent, subscriptions, utilities). Paying it creates an ordinary
    Expense; the bill itself holds only the schedule, so editing or deleting a bill never
    changes expenses that were already paid."""
    __tablename__ = "recurring_bills"
    __table_args__ = (Index("ix_recurring_bills_user_id_next_due", "user_id", "next_due_date"),)

    bill_id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.user_id"), nullable=False, index=True)
    category_id = Column(Integer, ForeignKey("categories.category_id"), nullable=False, index=True)
    name = Column(String(100), nullable=False)
    amount = Column(Numeric(12, 2), nullable=False)  # exact cents, never float
    frequency = Column(String(10), nullable=False)    # weekly | monthly | yearly
    next_due_date = Column(Date, nullable=False)       # first unpaid occurrence
    # Day of month the bill is really due (1-31). A bill due on the 31st is due Feb 28/29 in
    # February and back on the 31st in March; next_due_date alone would forget that.
    anchor_day = Column(Integer, nullable=False)
    is_active = Column(Boolean, nullable=False, default=True)  # False = paused
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    category = relationship("Category")


class SavingsGoal(Base):
    """A savings target. Progress is never stored: it is always SUM(contributions), computed in
    SQL when read (see goals.py), so it can't drift from the contributions."""
    __tablename__ = "savings_goals"

    goal_id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.user_id"), nullable=False, index=True)
    name = Column(String(100), nullable=False)
    target_amount = Column(Numeric(12, 2), nullable=False)  # exact cents, never float
    target_date = Column(Date, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    deleted_at = Column(DateTime, nullable=True)  # soft delete, like expenses and budgets


class GoalContribution(Base):
    """Money put towards a goal. Always positive; corrections are edits or deletes."""
    __tablename__ = "goal_contributions"
    __table_args__ = (Index("ix_goal_contributions_goal_id_date", "goal_id", "contributed_on"),)

    contribution_id = Column(Integer, primary_key=True, index=True)
    goal_id = Column(Integer, ForeignKey("savings_goals.goal_id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.user_id"), nullable=False, index=True)
    amount = Column(Numeric(12, 2), nullable=False)
    contributed_on = Column(Date, nullable=False)
    note = Column(String(255), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


HOUSEHOLD_ROLES = ("owner", "editor", "viewer")


class Household(Base):
    """A shared budget for roommates or couples. Its expenses, budgets and categories carry its
    household_id; members' personal data never does. Access is checked per request in
    households.py from the token's user and their active membership."""
    __tablename__ = "households"

    household_id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)
    created_by = Column(Integer, ForeignKey("users.user_id"), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    deleted_at = Column(DateTime, nullable=True)


class HouseholdMember(Base):
    """A membership. Removal and leaving set removed_at (the row stays for history); access needs
    removed_at IS NULL, checked on every request, so it ends immediately."""
    __tablename__ = "household_members"
    __table_args__ = (
        # At most one active membership per user per household
        Index("uq_household_members_active", "household_id", "user_id", unique=True,
              sqlite_where=text("removed_at IS NULL"), postgresql_where=text("removed_at IS NULL")),
        # Exactly one owner: the database refuses a second active owner
        Index("uq_household_members_one_owner", "household_id", unique=True,
              sqlite_where=text("role = 'owner' AND removed_at IS NULL"),
              postgresql_where=text("role = 'owner' AND removed_at IS NULL")),
    )

    member_id = Column(Integer, primary_key=True, index=True)
    household_id = Column(Integer, ForeignKey("households.household_id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.user_id"), nullable=False, index=True)
    role = Column(String(10), nullable=False)  # owner | editor | viewer
    joined_at = Column(DateTime, default=datetime.utcnow)
    removed_at = Column(DateTime, nullable=True)

    user = relationship("User")


class HouseholdInvite(Base):
    """A one-time invite. Only the SHA-256 of the code is stored; the code is shown once."""
    __tablename__ = "household_invites"

    invite_id = Column(Integer, primary_key=True, index=True)
    household_id = Column(Integer, ForeignKey("households.household_id"), nullable=False, index=True)
    role = Column(String(10), nullable=False)  # editor | viewer, never owner
    code_hash = Column(String(64), nullable=False, unique=True, index=True)
    created_by = Column(Integer, ForeignKey("users.user_id"), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    expires_at = Column(DateTime, nullable=False)
    used_at = Column(DateTime, nullable=True)
    used_by = Column(Integer, ForeignKey("users.user_id"), nullable=True)
    revoked_at = Column(DateTime, nullable=True)
