"""A cash advance is never decided by its owner; links adjust by a positive amount."""

from __future__ import annotations

import uuid
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

from app.models.expense import CashAdvanceStatus
from app.schemas.expense import LinkAdvanceRequest
from app.schemas.people.expense import LinkAdvanceRequest as PeopleLinkAdvanceRequest
from app.services.expense import ExpenseService
from app.services.expense.service_common import ExpenseServiceError
from app.services.people.expense.expense_service import (
    ExpenseService as PeopleExpenseService,
)
from app.services.people.expense.expense_service import (
    ExpenseServiceError as PeopleExpenseServiceError,
)

ORG = uuid.uuid4()
OWNER, OTHER, PERSON = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

SERVICES = [
    pytest.param(ExpenseService, ExpenseServiceError, id="expense"),
    pytest.param(PeopleExpenseService, PeopleExpenseServiceError, id="people"),
]


def _service(cls, rows):
    db = MagicMock()
    db.execute.return_value.all.return_value = rows
    svc = cls(db)
    advance = SimpleNamespace(
        employee_id=OWNER,
        status=CashAdvanceStatus.SUBMITTED,
        requested_amount=Decimal("10"),
    )
    return svc, advance


@pytest.mark.parametrize("cls,error", SERVICES)
@pytest.mark.parametrize("action", ["approve", "reject"])
def test_the_owner_cannot_decide_their_own_advance(cls, error, action):
    svc, advance = _service(cls, [])
    kwargs = {"reason": "r"} if action == "reject" else {}
    with patch.object(cls, "get_advance", return_value=advance):
        with pytest.raises(error):
            getattr(svc, f"{action}_advance")(
                ORG, uuid.uuid4(), approver_id=OWNER, **kwargs
            )
    assert advance.status == CashAdvanceStatus.SUBMITTED


@pytest.mark.parametrize("cls,error", SERVICES)
@pytest.mark.parametrize("action", ["approve", "reject"])
def test_another_record_of_the_same_person_is_refused(cls, error, action):
    svc, advance = _service(cls, [(OWNER, PERSON), (OTHER, PERSON)])
    kwargs = {"reason": "r"} if action == "reject" else {}
    with patch.object(cls, "get_advance", return_value=advance):
        with pytest.raises(error):
            getattr(svc, f"{action}_advance")(
                ORG, uuid.uuid4(), approver_id=OTHER, **kwargs
            )


@pytest.mark.parametrize("cls,error", SERVICES)
@pytest.mark.parametrize("action", ["approve", "reject"])
def test_someone_else_may_decide(cls, error, action):
    svc, advance = _service(cls, [(OWNER, PERSON), (OTHER, uuid.uuid4())])
    kwargs = {"reason": "r"} if action == "reject" else {}
    with patch.object(cls, "get_advance", return_value=advance):
        getattr(svc, f"{action}_advance")(
            ORG, uuid.uuid4(), approver_id=OTHER, **kwargs
        )
    assert advance.status != CashAdvanceStatus.SUBMITTED


@pytest.mark.parametrize("schema", [LinkAdvanceRequest, PeopleLinkAdvanceRequest])
@pytest.mark.parametrize("amount", ["0", "-1", "-0.01"])
def test_a_link_amount_must_be_above_zero(schema, amount):
    with pytest.raises(ValidationError):
        schema(advance_id=uuid.uuid4(), amount_to_adjust=Decimal(amount))


@pytest.mark.parametrize("schema", [LinkAdvanceRequest, PeopleLinkAdvanceRequest])
def test_a_positive_link_amount_is_accepted(schema):
    schema(advance_id=uuid.uuid4(), amount_to_adjust=Decimal("0.01"))


# ---- the API answers 403 for a refused own-advance decision -----------------------


def _api_client(module, db_scalar_me):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.deps import get_db_with_org, require_organization_id
    from app.services import auth_dependencies as auth_deps

    app = FastAPI()
    app.include_router(module.router)
    app.dependency_overrides[auth_deps.require_tenant_auth] = lambda: {
        "person_id": str(uuid.uuid4()),
        "organization_id": str(ORG),
        "roles": ["admin"],
        "scopes": [],
    }
    db = MagicMock()
    db.scalar.return_value = db_scalar_me
    app.dependency_overrides[auth_deps._get_db] = lambda: db
    app.dependency_overrides[require_organization_id] = lambda: ORG
    app.dependency_overrides[get_db_with_org] = lambda: db
    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize("module_name", ["expense", "people"])
@pytest.mark.parametrize("action", ["approve", "reject"])
def test_the_api_answers_403_when_the_owner_decides(module_name, action):
    from app.api import expense as sister
    from app.api.people import expense as people

    module = sister if module_name == "expense" else people
    error = (
        __import__(
            "app.services.expense.service_advances", fromlist=["x"]
        ).OwnAdvanceDecisionError
        if module_name == "expense"
        else __import__(
            "app.services.people.expense.expense_service", fromlist=["x"]
        ).OwnAdvanceDecisionError
    )
    client = _api_client(module, uuid.uuid4())
    with patch.object(module, "ExpenseService") as service:
        getattr(service.return_value, f"{action}_advance").side_effect = error(
            "Cannot decide your own cash advance"
        )
        response = client.post(
            f"/expenses/advances/{uuid.uuid4()}/{action}", params={"reason": "r"}
        )
    assert response.status_code == 403, response.text
