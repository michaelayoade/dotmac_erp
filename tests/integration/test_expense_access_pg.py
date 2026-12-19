"""Expense access checks against real tables (PostgreSQL)."""

from __future__ import annotations

import datetime as dt
import decimal
import uuid
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy import text

from app.api import expense_access
from app.models.expense import CashAdvance, CashAdvanceStatus, ExpenseClaim
from app.models.finance.core_org.organization import Organization
from app.models.people.hr.employee import Employee
from app.services.expense import ExpenseService
from app.services.expense.service_common import ExpenseServiceError
from app.services.expense.web_claims import claim_action_allowed

pytestmark = pytest.mark.integration


def _fill(model, **given):
    """Build a row with every required column set from its type."""
    values = dict(given)
    for column in sa.inspect(model).columns:
        if column.key in values or column.nullable:
            continue
        if column.default is not None or column.server_default is not None:
            continue
        kind = column.type
        if isinstance(kind, sa.Enum):
            values[column.key] = (
                kind.enum_class(next(iter(kind.enum_class)))
                if kind.enum_class
                else kind.enums[0]
            )
        elif isinstance(kind, sa.Boolean):
            values[column.key] = False
        elif isinstance(kind, sa.DateTime):
            values[column.key] = dt.datetime(2026, 1, 1)
        elif isinstance(kind, sa.Date):
            values[column.key] = dt.date(2026, 1, 1)
        elif isinstance(kind, (sa.Integer, sa.BigInteger)):
            values[column.key] = 1
        elif isinstance(kind, sa.Numeric):
            values[column.key] = decimal.Decimal("1")
        elif isinstance(kind, sa.JSON) or "JSON" in type(kind).__name__:
            values[column.key] = {}
        elif "UUID" in type(kind).__name__.upper():
            values[column.key] = uuid.uuid4()
        else:
            values[column.key] = "x"
    return model(**values)


@pytest.fixture
def world(db):
    db.execute(text("SET LOCAL session_replication_role = 'replica'"))
    org = Organization(
        organization_code=f"EA-{uuid.uuid4().hex[:8].upper()}",
        legal_name="Org",
        functional_currency_code="USD",
        presentation_currency_code="USD",
        fiscal_year_end_month=12,
        fiscal_year_end_day=31,
        is_active=True,
    )
    db.add(org)
    db.flush()
    o = org.organization_id
    manager = _fill(
        Employee, organization_id=o, person_id=uuid.uuid4(), employee_code="M1"
    )
    staff = _fill(
        Employee,
        organization_id=o,
        person_id=uuid.uuid4(),
        employee_code="S1",
    )
    peer = _fill(
        Employee, organization_id=o, person_id=uuid.uuid4(), employee_code="P1"
    )
    db.add_all([manager, staff, peer])
    db.flush()
    staff.expense_approver_id = manager.employee_id
    claim = _fill(ExpenseClaim, organization_id=o, employee_id=staff.employee_id)
    advance = _fill(
        CashAdvance,
        organization_id=o,
        employee_id=staff.employee_id,
        status=CashAdvanceStatus.SUBMITTED,
    )
    db.add_all([claim, advance])
    db.flush()
    return SimpleNamespace(
        org=o, manager=manager, staff=staff, peer=peer, claim=claim, advance=advance
    )


def _auth(employee):
    return {"person_id": str(employee.person_id), "organization_id": "x", "scopes": []}


def test_the_claimants_approver_may_decide(db, world):
    expense_access.ensure_claim_decision_access(
        db, world.org, _auth(world.manager), world.claim.claim_id
    )


@pytest.mark.parametrize("who", ["peer", "staff"])
def test_nobody_else_may_decide(db, world, who):
    with pytest.raises(HTTPException) as caught:
        expense_access.ensure_claim_decision_access(
            db, world.org, _auth(getattr(world, who)), world.claim.claim_id
        )
    assert caught.value.status_code == 404


def test_a_missing_claim_looks_the_same(db, world):
    with pytest.raises(HTTPException) as caught:
        expense_access.ensure_claim_decision_access(
            db, world.org, _auth(world.peer), uuid.uuid4()
        )
    assert caught.value.status_code == 404


def test_a_new_record_without_an_employee_is_the_callers_own(db, world):
    own = expense_access.employee_for_new_record(
        db, world.org, _auth(world.staff), None, read_permission="expense:claims:read"
    )
    assert own == world.staff.employee_id
    with pytest.raises(HTTPException) as caught:
        expense_access.employee_for_new_record(
            db,
            world.org,
            {"person_id": str(uuid.uuid4()), "scopes": []},
            None,
            read_permission="expense:claims:read",
        )
    assert caught.value.status_code == 403


def test_the_page_check_finds_the_owner_only(db, world):
    class Auth:
        organization_id = world.org

        def __init__(self, person):
            self.person_id = person

        def has_module_access(self, _m):
            return False

        def has_permission(self, _p):
            return False

    cid = world.claim.claim_id
    assert claim_action_allowed(db, Auth(world.staff.person_id), cid)
    assert not claim_action_allowed(db, Auth(world.peer.person_id), cid)
    assert not claim_action_allowed(db, Auth(world.manager.person_id), cid)


def test_the_owner_cannot_approve_their_own_advance(db, world):
    svc = ExpenseService(db)
    with pytest.raises(ExpenseServiceError):
        svc.approve_advance(
            world.org, world.advance.advance_id, approver_id=world.staff.employee_id
        )
    assert world.advance.status == CashAdvanceStatus.SUBMITTED
    svc.approve_advance(
        world.org, world.advance.advance_id, approver_id=world.manager.employee_id
    )
    assert world.advance.status == CashAdvanceStatus.APPROVED


# ---- through the routes, on real tables ----------------------------------------------

from unittest.mock import patch  # noqa: E402

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.api import expense as expense_api  # noqa: E402
from app.api.deps import get_db_with_org, require_organization_id  # noqa: E402
from app.services import auth_dependencies as auth_deps  # noqa: E402


def _client(db, world, employee, scopes):
    app = FastAPI()
    app.include_router(expense_api.router)
    app.dependency_overrides[auth_deps.require_tenant_auth] = lambda: {
        "person_id": str(employee.person_id),
        "organization_id": str(world.org),
        "roles": [],
        "scopes": list(scopes),
    }
    app.dependency_overrides[auth_deps._get_db] = lambda: db
    app.dependency_overrides[require_organization_id] = lambda: world.org
    app.dependency_overrides[get_db_with_org] = lambda: db
    return TestClient(app, raise_server_exceptions=False)


def test_a_claim_without_an_employee_is_stored_under_the_callers_own_record(db, world):
    client = _client(
        db,
        world,
        world.staff,
        {"expense:access", "expense:claims:create", "expense:claims:update"},
    )
    with (
        patch.object(expense_api, "check_or_reserve_idempotency", return_value=None),
        patch.object(expense_api.IdempotencyService, "update_response"),
    ):
        response = client.post(
            "/expenses/claims",
            headers={"Idempotency-Key": "k-pg-1"},
            json={"claim_date": "2026-01-01", "purpose": "p"},
        )
    assert response.status_code == 201, response.text
    stored = db.get(ExpenseClaim, uuid.UUID(response.json()["claim_id"]))
    assert stored.employee_id == world.staff.employee_id
    # and the same person reaches it again (it is theirs)
    own = client.patch(f"/expenses/claims/{stored.claim_id}", json={"purpose": "q"})
    assert own.status_code not in (401, 403, 404), own.text


APPROVE = {"expense:access", "expense:advances:approve:tier1", "expense:advances:read"}


def _decide(db, world, who, action, **params):
    client = _client(db, world, who, APPROVE)
    params.setdefault("reason", "r")
    return client.post(
        f"/expenses/advances/{world.advance.advance_id}/{action}", params=params
    )


@pytest.mark.parametrize("action", ["approve", "reject"])
def test_the_owner_cannot_decide_their_own_advance_even_naming_someone_else(
    db, world, action
):
    named = _decide(
        db, world, world.staff, action, approver_id=str(world.manager.employee_id)
    )
    assert named.status_code == 403
    unnamed = _decide(db, world, world.staff, action)
    assert unnamed.status_code == 403
    db.refresh(world.advance)
    assert world.advance.status == CashAdvanceStatus.SUBMITTED


@pytest.mark.parametrize("action", ["approve", "reject"])
def test_a_colleague_cannot_decide_in_someone_elses_name(db, world, action):
    response = _decide(
        db, world, world.peer, action, approver_id=str(world.manager.employee_id)
    )
    assert response.status_code == 403
    db.refresh(world.advance)
    assert world.advance.status == CashAdvanceStatus.SUBMITTED


def test_the_recorded_approver_is_the_signed_in_person(db, world):
    response = _decide(db, world, world.manager, "approve")
    assert response.status_code == 200, response.text
    db.refresh(world.advance)
    assert world.advance.approver_id == world.manager.employee_id
    assert world.advance.status == CashAdvanceStatus.APPROVED
