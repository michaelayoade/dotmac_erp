"""Expense claim API: every route needs its expense permission.

The router's routes are walked, so a route added later fails until it is
given a permission here.
"""

from __future__ import annotations

import re
import sys
import uuid
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.api.deps import get_db_with_org, require_organization_id
from app.api.people import expense as expense_api
from app.services import auth_dependencies as auth_deps

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.seed_rbac import ROLE_PERMISSIONS  # noqa: E402

ORG = uuid.UUID("00000000-0000-0000-0000-000000000001")
BASE = {"expense:access", "expense:claims:read"}

PERMISSIONS = {}


def _add(perm, *routes):
    for route in routes:
        method, path = route.split(" ", 1)
        PERMISSIONS[(method, path)] = perm


_add(
    "expense:categories:read",
    "GET /expenses/categories",
    "GET /expenses/categories/{category_id}",
)
_add(
    "expense:categories:manage",
    "POST /expenses/categories",
    "PATCH /expenses/categories/{category_id}",
    "DELETE /expenses/categories/{category_id}",
)
_add("expense:claims:read", "GET /expenses/claims", "GET /expenses/claims/{claim_id}")
_add("expense:claims:create", "POST /expenses/claims")
_add(
    "expense:claims:update",
    "PATCH /expenses/claims/{claim_id}",
    "POST /expenses/claims/{claim_id}/items",
    "DELETE /expenses/claims/{claim_id}/items/{item_id}",
    "POST /expenses/claims/{claim_id}/cancel",
    "POST /expenses/claims/{claim_id}/resubmit",
    "POST /expenses/claims/{claim_id}/link-advance",
)
_add("expense:claims:delete", "DELETE /expenses/claims/{claim_id}")
_add("expense:claims:submit", "POST /expenses/claims/{claim_id}/submit")
_add("expense:claims:approve:tier1", "POST /expenses/claims/{claim_id}/approve")
_add("expense:claims:reject", "POST /expenses/claims/{claim_id}/reject")
_add("expense:claims:reimburse", "POST /expenses/claims/{claim_id}/mark-paid")
_add(
    "expense:advances:read",
    "GET /expenses/advances",
    "GET /expenses/advances/{advance_id}",
)
_add(
    "expense:advances:create",
    "POST /expenses/advances",
    "PATCH /expenses/advances/{advance_id}",
    "DELETE /expenses/advances/{advance_id}",
)
_add(
    "expense:advances:approve:tier1",
    "POST /expenses/advances/{advance_id}/approve",
    "POST /expenses/advances/{advance_id}/reject",
)
_add("expense:advances:disburse", "POST /expenses/advances/{advance_id}/disburse")
_add("expense:advances:settle", "POST /expenses/advances/{advance_id}/settle")
_add("expense:cards:read", "GET /expenses/cards", "GET /expenses/cards/{card_id}")
_add(
    "expense:cards:manage",
    "POST /expenses/cards",
    "PATCH /expenses/cards/{card_id}",
    "DELETE /expenses/cards/{card_id}",
)
_add(
    "expense:cards:transactions:read",
    "GET /expenses/transactions",
    "GET /expenses/transactions/{transaction_id}",
)
_add(
    "expense:cards:transactions:reconcile",
    "POST /expenses/transactions",
    "PATCH /expenses/transactions/{transaction_id}",
    "POST /expenses/transactions/{transaction_id}/match",
)
_add(
    "expense:reports:read",
    "GET /expenses/stats",
    "GET /expenses/employees/{employee_id}/summary",
)

ALL_PERMISSIONS = set(PERMISSIONS.values()) | BASE


def _routes():
    out = []
    for route in expense_api.router.routes:
        if isinstance(route, APIRoute):
            for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
                out.append((method, route.path, route))
    assert out
    return out


def _client(scopes, *, roles=(), employee_id=None, person_id=None):
    person = person_id or uuid.uuid4()
    db = MagicMock()
    # No permission rows: only the scopes in the sign-in count.
    db.scalar.return_value = employee_id
    app = FastAPI()
    app.include_router(expense_api.router)
    app.dependency_overrides[auth_deps.require_tenant_auth] = lambda: {
        "person_id": str(person),
        "organization_id": str(ORG),
        "roles": list(roles),
        "scopes": list(scopes),
    }
    app.dependency_overrides[auth_deps._get_db] = lambda: _PermissionDb()
    app.dependency_overrides[require_organization_id] = lambda: ORG
    app.dependency_overrides[get_db_with_org] = lambda: db
    return TestClient(app, raise_server_exceptions=False), db


class _PermissionDb:
    """Database seen by the permission check: no permission rows exist."""

    def scalar(self, *_args, **_kwargs):
        return None

    def __getattr__(self, name):
        return MagicMock()


def _call(client, method, route):
    path = re.sub(r"\{[^}]+\}", str(uuid.uuid4()), route.path)
    return client.request(method, path, headers={"Idempotency-Key": "k-1"})


def test_every_route_has_a_permission_and_the_map_has_no_extras():
    keys = {(m, p) for m, p, _ in _routes()}
    assert keys == set(PERMISSIONS)


def test_a_signed_in_user_without_permissions_is_refused_everywhere():
    client, _ = _client(set())
    statuses = {_call(client, m, r).status_code for m, _, r in _routes()}
    assert statuses == {403}


@pytest.mark.parametrize("role", ["employee", "technician"])
def test_staff_roles_are_refused_everywhere(role):
    client, _ = _client(set(ROLE_PERMISSIONS[role]))
    results = [(m, p, _call(client, m, r).status_code) for m, p, r in _routes()]
    assert {s for _, _, s in results} == {403}, results


def test_each_route_needs_its_own_permission():
    for method, path, route in _routes():
        own = PERMISSIONS[(method, path)]
        without = ALL_PERMISSIONS - {own}
        client, _ = _client(without)
        assert _call(client, method, route).status_code == 403, (method, path)


def test_the_right_permissions_let_each_route_through():
    for method, path, route in _routes():
        scopes = BASE | {PERMISSIONS[(method, path)]}
        client, _ = _client(scopes, employee_id=uuid.uuid4())
        status = _call(client, method, route).status_code
        assert status not in (401, 403), (method, path, status)


def test_the_router_needs_the_access_and_read_permissions():
    for missing in sorted(BASE):
        client, _ = _client(ALL_PERMISSIONS - {missing})
        statuses = {_call(client, m, r).status_code for m, _, r in _routes()}
        assert statuses == {403}, missing


def test_admin_passes_every_route():
    client, _ = _client(set(), roles=["admin"], employee_id=uuid.uuid4())
    for method, path, route in _routes():
        assert _call(client, method, route).status_code not in (401, 403), path


# ---- the approver is the signed-in person -----------------------------------

APPROVE = [
    ("POST", "/expenses/claims/{claim_id}/approve", "expense:claims:approve:tier1"),
    ("POST", "/expenses/claims/{claim_id}/reject", "expense:claims:reject"),
    (
        "POST",
        "/expenses/advances/{advance_id}/approve",
        "expense:advances:approve:tier1",
    ),
    (
        "POST",
        "/expenses/advances/{advance_id}/reject",
        "expense:advances:approve:tier1",
    ),
]


def _approve_request(client, path, approver=None):
    url = re.sub(r"\{[^}]+\}", str(uuid.uuid4()), path)
    params = {"reason": "r"}
    body = None
    if approver:
        params["approver_id"] = str(approver)
    if "/claims/" in path and path.endswith("/approve"):
        body = {"approver_id": str(approver)} if approver else {}
        params = {}
    return client.post(
        url, params=params, json=body, headers={"Idempotency-Key": "k-1"}
    )


@pytest.mark.parametrize("method,path,perm", APPROVE)
def test_a_different_approver_is_refused_and_nothing_is_called(method, path, perm):
    own = uuid.uuid4()
    client, _ = _client(BASE | {perm}, employee_id=own)
    with patch.object(expense_api, "ExpenseService") as service:
        response = _approve_request(client, path, approver=uuid.uuid4())
    assert response.status_code == 403
    service.assert_not_called()


@pytest.mark.parametrize("method,path,perm", APPROVE)
def test_no_employee_record_is_refused(method, path, perm):
    client, _ = _client(BASE | {perm}, employee_id=None)
    with patch.object(expense_api, "ExpenseService") as service:
        response = _approve_request(client, path, approver=uuid.uuid4())
    assert response.status_code == 403
    service.assert_not_called()


@pytest.mark.parametrize("method,path,perm", APPROVE)
def test_an_absent_approver_is_filled_in_with_the_callers_own_record(
    method, path, perm
):
    own = uuid.uuid4()
    client, _ = _client(BASE | {perm}, employee_id=own)
    with (
        patch.object(expense_api, "ExpenseService") as service,
        patch.object(expense_api, "check_or_reserve_idempotency", return_value=None),
        patch.object(expense_api.IdempotencyService, "update_response"),
    ):
        _approve_request(client, path)
    calls = [
        c
        for c in service.return_value.method_calls
        if "approve" in c[0] or "reject" in c[0]
    ]
    assert calls, service.return_value.method_calls
    assert calls[0].kwargs["approver_id"] == own


@pytest.mark.parametrize("method,path,perm", APPROVE)
def test_naming_the_callers_own_record_is_accepted(method, path, perm):
    own = uuid.uuid4()
    client, _ = _client(BASE | {perm}, employee_id=own)
    with (
        patch.object(expense_api, "ExpenseService") as service,
        patch.object(expense_api, "check_or_reserve_idempotency", return_value=None),
        patch.object(expense_api.IdempotencyService, "update_response"),
    ):
        _approve_request(client, path, approver=own)
    calls = [
        c
        for c in service.return_value.method_calls
        if "approve" in c[0] or "reject" in c[0]
    ]
    assert calls and calls[0].kwargs["approver_id"] == own
