"""Who may act on which expense record.

Shared by the expense JSON APIs. A caller who cannot read everyone's records
acts only on their own; the answer for someone else's record is the same as
for a record that does not exist.
"""

from __future__ import annotations

from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.expense import CashAdvance, ExpenseClaim
from app.models.people.hr.employee import Employee
from app.models.rbac import Permission, PersonRole, Role, RolePermission


def auth_person_id(auth: dict) -> UUID | None:
    person_id = auth.get("person_id")
    return UUID(str(person_id)) if person_id else None


def caller_employee_id(db: Session, organization_id: UUID, auth: dict) -> UUID | None:
    person_id = auth_person_id(auth)
    if not person_id:
        return None
    return db.scalar(
        select(Employee.employee_id).where(
            Employee.organization_id == organization_id,
            Employee.person_id == person_id,
        )
    )


def has_permission(db: Session, auth: dict, key: str) -> bool:
    """Does the caller hold this permission? (Same sources as the route guard.)"""
    if "admin" in set(auth.get("roles") or []) or key in set(auth.get("scopes") or []):
        return True
    person_id = auth_person_id(auth)
    if not person_id:
        return False
    permission = db.scalar(
        select(Permission).where(Permission.key == key, Permission.is_active.is_(True))
    )
    if not permission:
        return False
    return (
        db.scalar(
            select(RolePermission)
            .join(Role, RolePermission.role_id == Role.id)
            .join(PersonRole, PersonRole.role_id == Role.id)
            .where(PersonRole.person_id == person_id)
            .where(RolePermission.permission_id == permission.id)
            .where(Role.is_active.is_(True))
            .limit(1)
        )
        is not None
    )


def signed_in_approver(
    db: Session, organization_id: UUID, auth: dict, sent: UUID | None
) -> UUID:
    """The approver is the signed-in person's own employee record.

    A different approver in the request is refused; an absent one is filled in.
    """
    employee_id = caller_employee_id(db, organization_id, auth)
    if employee_id is None:
        raise HTTPException(status_code=403, detail="Approver record required")
    if sent is not None and sent != employee_id:
        raise HTTPException(
            status_code=403, detail="Approver must be the signed-in user"
        )
    return employee_id


def _ensure_owner(
    db: Session,
    organization_id: UUID,
    auth: dict,
    *,
    read_permission: str,
    owner_of,
    missing: str,
) -> None:
    if has_permission(db, auth, read_permission):
        return
    own = caller_employee_id(db, organization_id, auth)
    owner = db.scalar(owner_of)
    if own is None or owner is None or owner != own:
        raise HTTPException(status_code=404, detail=missing)


def ensure_claim_access(
    db: Session, organization_id: UUID, auth: dict, claim_id: UUID
) -> None:
    _ensure_owner(
        db,
        organization_id,
        auth,
        read_permission="expense:claims:read",
        owner_of=select(ExpenseClaim.employee_id).where(
            ExpenseClaim.organization_id == organization_id,
            ExpenseClaim.claim_id == claim_id,
        ),
        missing="Expense claim not found",
    )


def ensure_advance_access(
    db: Session, organization_id: UUID, auth: dict, advance_id: UUID
) -> None:
    _ensure_owner(
        db,
        organization_id,
        auth,
        read_permission="expense:advances:read",
        owner_of=select(CashAdvance.employee_id).where(
            CashAdvance.organization_id == organization_id,
            CashAdvance.advance_id == advance_id,
        ),
        missing="Cash advance not found",
    )


def employee_for_new_record(
    db: Session,
    organization_id: UUID,
    auth: dict,
    sent: UUID | None,
    *,
    read_permission: str,
) -> UUID:
    """The employee id to store on a new record.

    Absent means the caller's own record (403 when they have none). Someone
    who reads everything may name another employee; everyone else only
    themselves.
    """
    own = caller_employee_id(db, organization_id, auth)
    if own is None:
        raise HTTPException(status_code=403, detail="Employee record required")
    if sent is None or sent == own:
        return own
    if has_permission(db, auth, read_permission):
        return sent
    raise HTTPException(status_code=403, detail="Forbidden")


def ensure_claim_decision_access(
    db: Session, organization_id: UUID, auth: dict, claim_id: UUID
) -> None:
    """Approve or reject: readers of all claims, or the claimant's approver."""
    if has_permission(db, auth, "expense:claims:read"):
        return
    own = caller_employee_id(db, organization_id, auth)
    approver = db.scalar(
        select(Employee.expense_approver_id)
        .join(ExpenseClaim, ExpenseClaim.employee_id == Employee.employee_id)
        .where(
            ExpenseClaim.organization_id == organization_id,
            ExpenseClaim.claim_id == claim_id,
        )
    )
    if own is None or approver is None or approver != own:
        raise HTTPException(status_code=404, detail="Expense claim not found")
