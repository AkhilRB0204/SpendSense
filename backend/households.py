"""
Shared budgets for roommates and couples: households, members, roles and invites.

Authorization happens here, on every request, from the token's user only:
- The browser may say which view it wants (household_id), never who it is or what role it has.
  resolve_view() looks up the user's *active* membership in the database each time, so a removed
  member is refused on their very next request.
- Not a member (or removed, or the household is deleted): 404, exactly like a household that
  doesn't exist, so ids can't be probed.
- A member whose role doesn't allow a visible action: 403 with the reason.

Roles: owner (everything, incl. members, invites, budgets, settings), editor (add and edit shared
expenses, add categories, delete only expenses they added), viewer (read only). Exactly one
owner, enforced by a partial unique index; ownership moves with transfer_ownership().
"""
import hashlib
import secrets
from datetime import datetime, timedelta
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from database import crud, models
from scope import View

INVITE_DAYS = 7
MAX_MEMBERS = 10
MAX_HOUSEHOLDS_PER_USER = 5
GUEST_MESSAGE = "Create an account to use shared budgets"

# What each role may do (anything not listed is refused with 403 for members)
CAN = {
    "view": {"owner", "editor", "viewer"},
    "edit": {"owner", "editor"},       # add / edit shared expenses, add categories
    "manage": {"owner"},               # members, invites, budgets, settings, category rename/delete
}


def utcnow() -> datetime:
    return datetime.utcnow()


def not_found(what: str = "Household"):
    return HTTPException(status_code=404, detail=f"{what} not found")


def forbidden(detail: str):
    return HTTPException(status_code=403, detail=detail)


# ---------------------------------------------------------------- membership lookups

def active_membership(db: Session, user_id: int, household_id: int) -> Optional[models.HouseholdMember]:
    """The user's active membership of a live household, or None."""
    return (db.query(models.HouseholdMember)
            .join(models.Household, models.Household.household_id == models.HouseholdMember.household_id)
            .filter(models.HouseholdMember.household_id == household_id,
                    models.HouseholdMember.user_id == user_id,
                    models.HouseholdMember.removed_at.is_(None),
                    models.Household.deleted_at.is_(None))
            .first())


def require(db: Session, user_id: int, household_id: int, action: str = "view") -> View:
    """View for a household the user may act on, or raise 404 (not a member) / 403 (role)."""
    m = active_membership(db, user_id, household_id)
    if not m:
        raise not_found()
    if m.role not in CAN[action]:
        raise forbidden({
            "edit": "Viewers can't change shared expenses",
            "manage": "Only the household owner can do that",
        }[action])
    return View(user_id=user_id, household_id=household_id, role=m.role)


def resolve_view(db: Session, user_id: int, household_id: Optional[int], action: str = "view"):
    """The personal view (plain user id, unchanged behavior) or a checked household View."""
    if household_id is None:
        return user_id
    return require(db, user_id, household_id, action)


def require_row(db: Session, user_id: int, row, action: str = "view", what: str = "Item"):
    """Authorize an existing expense / budget / category from the row's own household_id,
    never from anything the browser sent. Returns the View the row belongs to."""
    if row is None:
        raise not_found(what)
    if row.household_id is None:
        if row.user_id != user_id:
            raise not_found(what)
        return user_id
    m = active_membership(db, user_id, row.household_id)
    if not m:
        raise not_found(what)
    v = View(user_id=user_id, household_id=row.household_id, role=m.role)
    if action == "delete_expense":
        # Owners delete any shared expense; editors only the ones they added
        if m.role == "owner" or (m.role == "editor" and row.user_id == user_id):
            return v
        raise forbidden("Viewers can't change shared expenses" if m.role == "viewer"
                        else "Editors can only delete expenses they added")
    if m.role not in CAN[action]:
        raise forbidden("Viewers can't change shared expenses" if action == "edit"
                        else "Only the household owner can do that")
    return v


def user_households(db: Session, user_id: int):
    """[(household, my role)] for the user's active memberships."""
    return (db.query(models.Household, models.HouseholdMember.role)
            .join(models.HouseholdMember, models.HouseholdMember.household_id == models.Household.household_id)
            .filter(models.HouseholdMember.user_id == user_id,
                    models.HouseholdMember.removed_at.is_(None),
                    models.Household.deleted_at.is_(None))
            .order_by(models.Household.name, models.Household.household_id)
            .all())


def active_members(db: Session, household_id: int):
    return (db.query(models.HouseholdMember)
            .filter(models.HouseholdMember.household_id == household_id,
                    models.HouseholdMember.removed_at.is_(None))
            .order_by(models.HouseholdMember.joined_at, models.HouseholdMember.member_id)
            .all())


def count_members(db: Session, household_id: int) -> int:
    return db.query(func.count(models.HouseholdMember.member_id)).filter(
        models.HouseholdMember.household_id == household_id, models.HouseholdMember.removed_at.is_(None)).scalar()


def refuse_guest(user: models.User):
    if user.is_guest:
        raise forbidden(GUEST_MESSAGE)


# ---------------------------------------------------------------- households

def create_household(db: Session, user: models.User, name: str) -> models.Household:
    refuse_guest(user)
    if len(user_households(db, user.user_id)) >= MAX_HOUSEHOLDS_PER_USER:
        raise HTTPException(status_code=422, detail=f"You can be in at most {MAX_HOUSEHOLDS_PER_USER} households")
    h = models.Household(name=name, created_by=user.user_id)
    db.add(h)
    db.flush()
    db.add(models.HouseholdMember(household_id=h.household_id, user_id=user.user_id, role="owner"))
    db.commit()
    crud.ensure_default_categories(db, View(user_id=user.user_id, household_id=h.household_id))
    db.refresh(h)
    return h


def delete_household(db: Session, view: View):
    if count_members(db, view.household_id) > 1:
        raise HTTPException(status_code=409, detail="Remove the other members (or transfer ownership and leave) first")
    h = db.get(models.Household, view.household_id)
    h.deleted_at = utcnow()
    for m in active_members(db, view.household_id):
        m.removed_at = h.deleted_at
    db.commit()


def member_or_404(db: Session, household_id: int, user_id: int) -> models.HouseholdMember:
    m = (db.query(models.HouseholdMember)
         .filter(models.HouseholdMember.household_id == household_id,
                 models.HouseholdMember.user_id == user_id,
                 models.HouseholdMember.removed_at.is_(None))
         .first())
    if not m:
        raise not_found("Member")
    return m


def set_role(db: Session, view: View, user_id: int, role: str):
    m = member_or_404(db, view.household_id, user_id)
    if m.role == "owner":
        raise HTTPException(status_code=409, detail="Transfer ownership to change the owner's role")
    m.role = role
    db.commit()
    return m


def remove_member(db: Session, view: View, user_id: int):
    """Owner removes a member. Access ends immediately; their shared expenses stay, attributed."""
    m = member_or_404(db, view.household_id, user_id)
    if m.role == "owner":
        raise HTTPException(status_code=409, detail="The owner can't be removed; transfer ownership first")
    m.removed_at = utcnow()
    db.commit()


def leave(db: Session, view: View):
    m = member_or_404(db, view.household_id, view.user_id)
    if m.role == "owner":
        raise HTTPException(status_code=409, detail="Transfer ownership before leaving")
    m.removed_at = utcnow()
    db.commit()


def transfer_ownership(db: Session, view: View, new_owner_id: int):
    """One transaction: the old owner becomes an editor, the chosen member becomes owner."""
    if new_owner_id == view.user_id:
        raise HTTPException(status_code=409, detail="You're already the owner")
    target = member_or_404(db, view.household_id, new_owner_id)
    current = member_or_404(db, view.household_id, view.user_id)
    try:
        current.role = "editor"
        db.flush()           # free the single owner slot before taking it (partial unique index)
        target.role = "owner"
        db.commit()
    except Exception:
        db.rollback()
        raise


# ---------------------------------------------------------------- account deletion

def blocking_household(db: Session, user_id: int) -> Optional[models.Household]:
    """The first household (by name) the user owns that still has other active members.
    Deleting the account would orphan it, so the owner must transfer ownership first."""
    for h, role in user_households(db, user_id):
        if role == "owner" and count_members(db, h.household_id) > 1:
            return h
    return None


def release_account(db: Session, user_id: int) -> None:
    """Before an account is soft-deleted: refuse (409) if it owns a household with other members;
    otherwise soft-delete the households it owns alone and end every membership. Shared expenses
    are left untouched, so they stay with the household, attributed to the user. The caller
    commits, together with the user's own deletion."""
    blocked = blocking_household(db, user_id)
    if blocked:
        raise HTTPException(status_code=409,
                            detail=f"Transfer ownership of {blocked.name} before deleting your account.")
    now = utcnow()
    for h, role in user_households(db, user_id):
        if role == "owner":   # the only active member (checked above)
            h.deleted_at = now
    (db.query(models.HouseholdMember)
       .filter(models.HouseholdMember.user_id == user_id, models.HouseholdMember.removed_at.is_(None))
       .update({"removed_at": now}, synchronize_session=False))


# ---------------------------------------------------------------- invites

def hash_code(code: str) -> str:
    return hashlib.sha256(code.strip().encode()).hexdigest()


def create_invite(db: Session, view: View, role: str):
    if count_members(db, view.household_id) >= MAX_MEMBERS:
        raise HTTPException(status_code=422, detail=f"A household can have at most {MAX_MEMBERS} members")
    code = secrets.token_urlsafe(32)
    now = utcnow()
    inv = models.HouseholdInvite(household_id=view.household_id, role=role, code_hash=hash_code(code),
                                 created_by=view.user_id, created_at=now, expires_at=now + timedelta(days=INVITE_DAYS))
    db.add(inv)
    db.commit()
    db.refresh(inv)
    return inv, code   # the code is returned once and never stored


def open_invites(db: Session, household_id: int):
    now = utcnow()
    return (db.query(models.HouseholdInvite)
            .filter(models.HouseholdInvite.household_id == household_id,
                    models.HouseholdInvite.used_at.is_(None),
                    models.HouseholdInvite.revoked_at.is_(None),
                    models.HouseholdInvite.expires_at > now)
            .order_by(models.HouseholdInvite.created_at.desc())
            .all())


def revoke_invite(db: Session, view: View, invite_id: int):
    inv = db.query(models.HouseholdInvite).filter(
        models.HouseholdInvite.invite_id == invite_id,
        models.HouseholdInvite.household_id == view.household_id).first()
    if not inv or inv.used_at or inv.revoked_at:
        raise not_found("Invite")
    inv.revoked_at = utcnow()
    db.commit()


INVALID_INVITE = "Invite not found, expired or already used"


def join(db: Session, user: models.User, code: str) -> models.HouseholdMember:
    """Use an invite once. Every unusable code (unknown, expired, used, revoked, household gone)
    gets the same 404, so codes can't be probed."""
    refuse_guest(user)
    now = utcnow()
    inv = db.query(models.HouseholdInvite).filter(models.HouseholdInvite.code_hash == hash_code(code)).first()
    household = db.get(models.Household, inv.household_id) if inv else None
    if (not inv or inv.used_at or inv.revoked_at or inv.expires_at <= now
            or not household or household.deleted_at):
        raise HTTPException(status_code=404, detail=INVALID_INVITE)
    if active_membership(db, user.user_id, inv.household_id):
        raise HTTPException(status_code=409, detail="You're already a member of this household")
    if len(user_households(db, user.user_id)) >= MAX_HOUSEHOLDS_PER_USER:
        raise HTTPException(status_code=422, detail=f"You can be in at most {MAX_HOUSEHOLDS_PER_USER} households")
    if count_members(db, inv.household_id) >= MAX_MEMBERS:
        raise HTTPException(status_code=422, detail=f"A household can have at most {MAX_MEMBERS} members")
    # Mark used first, guarded on used_at IS NULL, so two simultaneous joins can't both succeed
    claimed = db.query(models.HouseholdInvite).filter(
        models.HouseholdInvite.invite_id == inv.invite_id,
        models.HouseholdInvite.used_at.is_(None),
        models.HouseholdInvite.revoked_at.is_(None),
    ).update({"used_at": now, "used_by": user.user_id}, synchronize_session=False)
    if not claimed:
        db.rollback()
        raise HTTPException(status_code=404, detail=INVALID_INVITE)
    m = models.HouseholdMember(household_id=inv.household_id, user_id=user.user_id, role=inv.role)
    db.add(m)
    db.commit()
    db.refresh(m)
    return m


# ---------------------------------------------------------------- display

def user_names(db: Session, ids) -> dict:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    return {uid: name for uid, name in db.query(models.User.user_id, models.User.name).filter(models.User.user_id.in_(ids))}
