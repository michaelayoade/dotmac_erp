"""Expense API: callers who cannot read everyone's records act on their own.

The answer for a colleague's record is the same as for one that does not exist.
"""

from __future__ import annotations

import re
import sys
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.api import expense as expense_api
from app.api.deps import get_db_with_org, require_organization_id
from app.services import auth_dependencies as auth_deps

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.seed_rbac import ROLE_PERMISSIONS  # noqa: E402

ORG = uuid.UUID("00000000-0000-0000-0000-000000000001")
OWN = uuid.uuid4()
OTHER = uuid.uuid4()

CLAIM_ROUTES = [
    ("PATCH", "/expenses/claims/{id}", "expense:claims:update"),
    ("DELETE", "/expenses/claims/{id}", "expense:claims:delete"),
    ("POST", "/expenses/claims/{id}/items", "expense:claims:update"),
    ("DELETE", "/expenses/claims/{id}/items/{item}", "expense:claims:update"),
    ("POST", "/expenses/claims/{id}/submit", "expense:claims:submit"),
    ("POST", "/expenses/claims/{id}/cancel", "expense:claims:update"),
    ("POST", "/expenses/claims/{id}/resubmit", "expense:claims:update"),
    ("POST", "/expenses/claims/{id}/link-advance", "expense:claims:update"),
    ("POST", "/expenses/claims/{id}/approve", "expense:claims:approve:tier1"),
    ("POST", "/expenses/claims/{id}/reject", "expense:claims:reject"),
    ("POST", "/expenses/claims/{id}/mark-paid", "expense:claims:reimburse"),
]
ADVANCE_ROUTES = [
    ("PATCH", "/expenses/advances/{id}", "expense:advances:create"),
    ("DELETE", "/expenses/advances/{id}", "expense:advances:create"),
    ("POST", "/expenses/advances/{id}/submit", "expense:advances:create"),
    ("POST", "/expenses/advances/{id}/approve", "expense:advances:approve:tier1"),
    ("POST", "/expenses/advances/{id}/reject", "expense:advances:approve:tier1"),
    ("POST", "/expenses/advances/{id}/disburse", "expense:advances:disburse"),
    ("POST", "/expenses/advances/{id}/settle", "expense:advances:settle"),
]


class _Db:
    """Answers the lookups the access checks make, by table."""

    def __init__(self, *, me, claim_owner=None, advance_owner=None, approver_of=None):
        self.me, self.claim_owner, self.advance_owner = me, claim_owner, advance_owner
        self.approver_of = approver_of

    def scalar(self, stmt, *_a, **_k):
        text = str(stmt)
        if "expense_approver_id" in text:
            return self.approver_of
        if "hr.employee" in text:
            return self.me
        if "expense_claim" in text and "FROM" in text:
            return self.claim_owner
        if "cash_advance" in text and "FROM" in text:
            return self.advance_owner
        return None

    def __getattr__(self, name):
        raise AttributeError(name)


@pytest.fixture(autouse=True)
def _no_leave_lookup(monkeypatch):
    monkeypatch.setattr(
        auth_deps, "_enforce_staff_leave_write_restriction", lambda *a, **k: None
    )


def _client(scopes, db):
    app = FastAPI()
    app.include_router(expense_api.router)
    app.dependency_overrides[auth_deps.require_tenant_auth] = lambda: {
        "person_id": str(uuid.uuid4()),
        "organization_id": str(ORG),
        "roles": [],
        "scopes": list(scopes),
    }
    app.dependency_overrides[auth_deps._get_db] = lambda: db
    app.dependency_overrides[require_organization_id] = lambda: ORG
    app.dependency_overrides[get_db_with_org] = lambda: db
    return TestClient(app, raise_server_exceptions=False)


def _body(method, path):
    if path.endswith("/approve") and "/claims/" in path:
        return {}
    if path.endswith("/reject") and "/claims/" in path:
        return {"reason": "r"}
    if method == "PATCH":
        return {}
    if path.endswith("/items"):
        return {
            "expense_date": "2026-01-01",
            "category_id": str(uuid.uuid4()),
            "description": "d",
            "claimed_amount": "1",
        }
    if path.endswith("/link-advance"):
        return {"advance_id": str(uuid.uuid4()), "amount_to_adjust": "1"}
    if path.endswith("/disburse"):
        return {}
    if path.endswith("/settle"):
        return {"settled_amount": "1"}
    if path.endswith("/mark-paid"):
        return {"payment_reference": "p"}
    return None


def _call(client, method, path, **kw):
    url = re.sub(r"\{[^}]+\}", str(uuid.uuid4()), path)
    return client.request(
        method,
        url,
        headers={"Idempotency-Key": "k-1"},
        params={"reason": "r", "approver_id": str(OWN)}
        if "approve" in path or "reject" in path
        else None,
        json=_body(method, path),
    )


ROUTES = CLAIM_ROUTES + ADVANCE_ROUTES


@pytest.mark.parametrize("method,path,perm", ROUTES)
def test_a_colleagues_record_is_refused_as_if_missing(method, path, perm):
    base = {"expense:access", perm}
    results = []
    for owner in (OTHER, None):
        db = _Db(
            me=OWN,
            claim_owner=owner if "/claims/" in path else None,
            advance_owner=owner if "/advances/" in path else None,
        )
        with patch.object(expense_api, "ExpenseService") as service:
            response = _call(_client(base, db), method, path)
        service.assert_not_called()
        results.append((response.status_code, response.json()))
    assert results[0] == results[1]
    assert results[0][0] == 404


@pytest.mark.parametrize("method,path,perm", ROUTES)
def test_the_callers_own_record_passes_the_check(method, path, perm):
    db = _Db(
        me=OWN,
        claim_owner=OWN if "/claims/" in path else None,
        advance_owner=OWN if ("/advances/" in path or "link-advance" in path) else None,
    )
    if "approve" in path or "reject" in path:
        pytest.skip("approval is checked in its own test")
    with patch.object(expense_api, "ExpenseService"):
        response = _call(_client({"expense:access", perm}, db), method, path)
    assert response.status_code not in (401, 403, 404), response.text


@pytest.mark.parametrize("method,path,perm", ROUTES)
def test_someone_who_reads_everything_may_act_on_any_record(method, path, perm):
    reads = {"expense:claims:read", "expense:advances:read"}
    db = _Db(
        me=OWN,
        claim_owner=OTHER if "/claims/" in path else None,
        advance_owner=OTHER
        if ("/advances/" in path or "link-advance" in path)
        else None,
    )
    if "approve" in path or "reject" in path:
        pytest.skip("approval is checked in its own test")
    with patch.object(expense_api, "ExpenseService"):
        response = _call(_client({"expense:access", perm} | reads, db), method, path)
    assert response.status_code not in (401, 403, 404), response.text


@pytest.mark.parametrize("role", ["employee", "technician"])
def test_staff_can_still_work_on_their_own_claims(role):
    scopes = set(ROLE_PERMISSIONS[role])
    db = _Db(me=OWN, claim_owner=OWN, advance_owner=OWN)
    with (
        patch.object(expense_api, "ExpenseService"),
        patch.object(expense_api, "check_or_reserve_idempotency", return_value=None),
        patch.object(expense_api.IdempotencyService, "update_response"),
    ):
        client = _client(scopes, db)
        checked = 0
        for method, path, perm in ROUTES:
            if perm not in scopes:
                continue
            checked += 1
            status = _call(client, method, path).status_code
            assert status not in (401, 403, 404), (method, path, status)
        # create: no employee named, or their own
        for body in ({}, {"employee_id": str(OWN)}):
            response = client.post(
                "/expenses/claims",
                headers={"Idempotency-Key": "k-2"},
                json={"claim_date": "2026-01-01", "purpose": "p", **body},
            )
            assert response.status_code not in (401, 403, 404), response.text
    assert checked >= 6


@pytest.mark.parametrize("role", ["employee", "technician"])
def test_staff_cannot_create_in_a_colleagues_name(role):
    db = _Db(me=OWN)
    with patch.object(expense_api, "ExpenseService") as service:
        client = _client(set(ROLE_PERMISSIONS[role]), db)
        claim = client.post(
            "/expenses/claims",
            headers={"Idempotency-Key": "k-3"},
            json={
                "claim_date": "2026-01-01",
                "purpose": "p",
                "employee_id": str(OTHER),
            },
        )
        advance = client.post(
            "/expenses/advances",
            json={
                "employee_id": str(OTHER),
                "request_date": "2026-01-01",
                "purpose": "p",
                "requested_amount": "10",
            },
        )
    assert claim.status_code == 403
    assert advance.status_code == 403
    service.assert_not_called()


def test_someone_who_reads_everything_may_create_for_a_colleague():
    db = _Db(me=OWN)
    scopes = {"expense:access", "expense:advances:create", "expense:advances:read"}
    with patch.object(expense_api, "ExpenseService"):
        response = _client(scopes, db).post(
            "/expenses/advances",
            json={
                "employee_id": str(OTHER),
                "request_date": "2026-01-01",
                "purpose": "p",
                "requested_amount": "10",
            },
        )
    assert response.status_code != 403, response.text


APPROVALS = [
    ("/expenses/claims/{id}/approve", "expense:claims:approve:tier1", "claims"),
    ("/expenses/claims/{id}/reject", "expense:claims:reject", "claims"),
    ("/expenses/advances/{id}/approve", "expense:advances:approve:tier1", "advances"),
    ("/expenses/advances/{id}/reject", "expense:advances:approve:tier1", "advances"),
]


def _approve(client, path, approver=None):
    url = re.sub(r"\{[^}]+\}", str(uuid.uuid4()), path)
    if "/claims/" in path:
        body = {"approver_id": str(approver)} if approver else {}
        if path.endswith("reject"):
            body["reason"] = "r"
        return client.post(url, json=body, headers={"Idempotency-Key": "k-4"})
    params = {"reason": "r"}
    if approver:
        params["approver_id"] = str(approver)
    return client.post(url, params=params)


@pytest.mark.parametrize("path,perm,kind", APPROVALS)
def test_a_different_approver_is_refused(path, perm, kind):
    reads = {"expense:claims:read", "expense:advances:read"}
    db = _Db(me=OWN, claim_owner=OTHER, advance_owner=OTHER)
    with patch.object(expense_api, "ExpenseService") as service:
        response = _approve(
            _client({"expense:access", perm} | reads, db), path, approver=uuid.uuid4()
        )
    assert response.status_code == 403
    service.assert_not_called()


@pytest.mark.parametrize("path,perm,kind", APPROVALS)
def test_no_employee_record_is_refused(path, perm, kind):
    reads = {"expense:claims:read", "expense:advances:read"}
    db = _Db(me=None, claim_owner=OTHER, advance_owner=OTHER)
    with patch.object(expense_api, "ExpenseService") as service:
        response = _approve(_client({"expense:access", perm} | reads, db), path)
    assert response.status_code == 403
    service.assert_not_called()


@pytest.mark.parametrize("sent", [None, OWN])
@pytest.mark.parametrize("path,perm,kind", APPROVALS)
def test_the_callers_own_record_reaches_the_service(path, perm, kind, sent):
    reads = {"expense:claims:read", "expense:advances:read"}
    db = _Db(me=OWN, claim_owner=OTHER, advance_owner=OTHER)
    with (
        patch.object(expense_api, "ExpenseService") as service,
        patch.object(expense_api, "check_or_reserve_idempotency", return_value=None),
        patch.object(expense_api.IdempotencyService, "update_response"),
    ):
        _approve(_client({"expense:access", perm} | reads, db), path, approver=sent)
    calls = [
        c
        for c in service.return_value.method_calls
        if "approve" in c[0] or "reject" in c[0]
    ]
    assert calls and calls[0].kwargs["approver_id"] == OWN


def test_the_router_has_routes_for_every_guarded_path():
    have = {
        (m, r.path)
        for r in expense_api.router.routes
        if isinstance(r, APIRoute)
        for m in r.methods
    }
    for method, path, _ in ROUTES:
        kind = "claim_id" if "/claims/" in path else "advance_id"
        real = path.replace("{id}", "{" + kind + "}").replace("{item}", "{item_id}")
        assert (method, real) in have, (method, real)


# ---- department manager (seeded role): decisions on the team's claims -------------

MANAGER = set(ROLE_PERMISSIONS["department_manager"])
DECISIONS = [
    ("/expenses/claims/{id}/approve", None),
    ("/expenses/claims/{id}/reject", None),
]


def _decide(db, path):
    with (
        patch.object(expense_api, "ExpenseService") as service,
        patch.object(expense_api, "check_or_reserve_idempotency", return_value=None),
        patch.object(expense_api.IdempotencyService, "update_response"),
    ):
        response = _approve(_client(MANAGER, db), path)
    return response, service


@pytest.mark.parametrize("path,_", DECISIONS)
def test_a_manager_decides_on_their_own_teams_claim(path, _):
    db = _Db(me=OWN, claim_owner=OTHER, approver_of=OWN)
    response, service = _decide(db, path)
    assert response.status_code not in (403, 404), response.text
    calls = [
        c
        for c in service.return_value.method_calls
        if "approve" in c[0] or "reject" in c[0]
    ]
    assert calls and calls[0].kwargs["approver_id"] == OWN


@pytest.mark.parametrize("path,_", DECISIONS)
def test_a_manager_gets_not_found_for_another_teams_claim(path, _):
    db = _Db(me=OWN, claim_owner=OTHER, approver_of=uuid.uuid4())
    response, service = _decide(db, path)
    assert response.status_code == 404
    service.assert_not_called()


@pytest.mark.parametrize("path,_", DECISIONS)
def test_a_managers_own_claim_is_refused(path, _):
    # their own claim is approved by someone else
    db = _Db(me=OWN, claim_owner=OWN, approver_of=uuid.uuid4())
    response, service = _decide(db, path)
    assert response.status_code == 404
    service.assert_not_called()


# ---- a created record names the caller when it names nobody ------------------------


def _create_claim(scopes, db, body):
    with (
        patch.object(expense_api, "ExpenseService") as service,
        patch.object(expense_api, "check_or_reserve_idempotency", return_value=None),
        patch.object(expense_api.IdempotencyService, "update_response"),
    ):
        response = _client(scopes, db).post(
            "/expenses/claims",
            headers={"Idempotency-Key": "k-9"},
            json={"claim_date": "2026-01-01", "purpose": "p", **body},
        )
    return response, service


@pytest.mark.parametrize("role", ["employee", "technician"])
def test_an_absent_employee_is_the_callers_own_record(role):
    db = _Db(me=OWN)
    _, service = _create_claim(set(ROLE_PERMISSIONS[role]), db, {})
    assert service.return_value.create_claim.call_args.kwargs["employee_id"] == OWN


def test_no_employee_record_is_refused_on_create():
    db = _Db(me=None)
    response, service = _create_claim(
        {"expense:access", "expense:claims:create"}, db, {}
    )
    assert response.status_code == 403
    service.assert_not_called()


def test_a_reader_may_name_another_employee_and_an_absent_one_is_their_own():
    scopes = {"expense:access", "expense:claims:create", "expense:claims:read"}
    db = _Db(me=OWN)
    _, service = _create_claim(scopes, db, {"employee_id": str(OTHER)})
    assert service.return_value.create_claim.call_args.kwargs["employee_id"] == OTHER
    _, service = _create_claim(scopes, db, {})
    assert service.return_value.create_claim.call_args.kwargs["employee_id"] == OWN


def test_an_absent_employee_on_an_advance_is_the_callers_own_record():
    db = _Db(me=OWN)
    with patch.object(expense_api, "ExpenseService") as service:
        _client({"expense:access", "expense:advances:create"}, db).post(
            "/expenses/advances",
            json={
                "request_date": "2026-01-01",
                "purpose": "p",
                "requested_amount": "1",
            },
        )
    assert service.return_value.create_advance.call_args.kwargs["employee_id"] == OWN


# ---- linking an advance needs access to the advance ----------------------------------


def test_linking_a_colleagues_advance_is_refused():
    db = _Db(me=OWN, claim_owner=OWN, advance_owner=OTHER)
    with patch.object(expense_api, "ExpenseService") as service:
        response = _client({"expense:access", "expense:claims:update"}, db).post(
            f"/expenses/claims/{uuid.uuid4()}/link-advance",
            headers={"Idempotency-Key": "k-5"},
            json={"advance_id": str(uuid.uuid4()), "amount_to_adjust": "1"},
        )
    assert response.status_code == 404
    service.assert_not_called()


# ---- the phone app's written design, step by step, with seeded roles only -----------


def _walk(role, db, steps):
    """Run (name, method, path, body) steps; return {name: status}."""
    out = {}
    with (
        patch.object(expense_api, "ExpenseService"),
        patch.object(expense_api, "check_or_reserve_idempotency", return_value=None),
        patch.object(expense_api.IdempotencyService, "update_response"),
    ):
        client = _client(set(ROLE_PERMISSIONS[role]), db)
        for name, method, path, body in steps:
            url = path.format(id=uuid.uuid4(), item=uuid.uuid4())
            response = client.request(
                method, url, headers={"Idempotency-Key": f"k-{name}"}, json=body
            )
            out[name] = response.status_code
    return out


STAFF_STEPS = [
    (
        "create",
        "POST",
        "/expenses/claims",
        {"claim_date": "2026-01-01", "purpose": "p"},
    ),
    ("update", "PATCH", "/expenses/claims/{id}", {}),
    ("add-item", "POST", "/expenses/claims/{id}/items", _body("POST", "/items")),
    ("remove-item", "DELETE", "/expenses/claims/{id}/items/{item}", None),
    ("submit", "POST", "/expenses/claims/{id}/submit", None),
    ("cancel", "POST", "/expenses/claims/{id}/cancel", {}),
    ("resubmit", "POST", "/expenses/claims/{id}/resubmit", None),
    ("delete", "DELETE", "/expenses/claims/{id}", None),
    (
        "advance",
        "POST",
        "/expenses/advances",
        {"request_date": "2026-01-01", "purpose": "p", "requested_amount": "1"},
    ),
    ("advance-update", "PATCH", "/expenses/advances/{id}", {}),
    ("advance-submit", "POST", "/expenses/advances/{id}/submit", None),
]


@pytest.mark.parametrize("role", ["employee", "technician"])
def test_staff_walk_of_the_phone_design(role):
    db = _Db(me=OWN, claim_owner=OWN, advance_owner=OWN)
    results = _walk(role, db, STAFF_STEPS)
    assert all(code not in (401, 403, 404) for code in results.values()), results


def test_manager_walk_of_the_phone_design():
    team_claim = _Db(me=OWN, claim_owner=OTHER, approver_of=OWN)
    steps = [
        ("approve", "POST", "/expenses/claims/{id}/approve", {}),
        ("reject", "POST", "/expenses/claims/{id}/reject", {"reason": "r"}),
    ]
    results = _walk("department_manager", team_claim, steps)
    assert all(code not in (401, 403, 404) for code in results.values()), results
    # a colleague's claim outside their team stays unreachable for everything else
    other_team = _Db(me=OWN, claim_owner=OTHER, approver_of=uuid.uuid4())
    refused = _walk(
        "department_manager",
        other_team,
        steps + [("update", "PATCH", "/expenses/claims/{id}", {})],
    )
    assert set(refused.values()) <= {403, 404}, refused
