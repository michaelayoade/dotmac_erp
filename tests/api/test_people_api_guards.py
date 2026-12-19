"""People JSON API: payroll and recruit need HR access; discipline its own guards.

The routers' routes are walked, so a route added later is covered too.
"""

from __future__ import annotations

import re
import uuid
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.api.deps import get_db_with_org, require_organization_id
from app.api.people import discipline as discipline_api
from app.api.people import hr as hr_api
from app.api.people import payroll as payroll_api
from app.api.people import recruit as recruit_api
from app.services.auth_dependencies import require_tenant_auth
from app.web import deps as web_deps

ORG = uuid.UUID("00000000-0000-0000-0000-000000000001")


class Auth:
    def __init__(self, *, admin=False, modules=(), perms=()):
        self.organization_id = ORG
        self.person_id = uuid.uuid4()
        self.user_id = self.person_id
        self.is_admin = admin
        self.is_technician = False
        self._m = set(modules)
        self._p = set(perms)

    def has_module_access(self, m):
        return self.is_admin or m in self._m

    def has_permission(self, p):
        return self.is_admin or p in self._p

    def has_any_permission(self, ps):
        return any(self.has_permission(p) for p in ps)


def _client(router, auth):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[web_deps.require_web_auth] = lambda: auth
    app.dependency_overrides[require_tenant_auth] = lambda: {
        "person_id": str(auth.person_id),
        "organization_id": str(ORG),
    }
    app.dependency_overrides[require_organization_id] = lambda: ORG
    app.dependency_overrides[get_db_with_org] = lambda: MagicMock()
    return TestClient(app, raise_server_exceptions=False)


def _routes(router):
    routes = [r for r in router.routes if isinstance(r, APIRoute)]
    assert routes, "router has no routes"
    return routes


def _path(route):
    return re.sub(r"\{[^}]+\}", str(uuid.uuid4()), route.path)


def _statuses(router, auth):
    client = _client(router, auth)
    out = []
    for route in _routes(router):
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            response = client.request(method, _path(route))
            out.append((method, route.path, response.status_code))
    return out


HR = dict(modules={"people"})


@pytest.mark.parametrize(
    "module", [payroll_api, recruit_api, hr_api], ids=["payroll", "recruit", "hr"]
)
def test_hr_routers_need_the_hr_module(module):
    results = _statuses(module.router, Auth())
    assert results
    assert {s for _, _, s in results} == {403}, results


@pytest.mark.parametrize(
    "module", [payroll_api, recruit_api, hr_api], ids=["payroll", "recruit", "hr"]
)
@pytest.mark.parametrize("who", [Auth(**HR), Auth(admin=True)], ids=["hr", "admin"])
def test_hr_routers_let_hr_and_admin_through_every_route(module, who):
    # Employment-type routes also check a token permission of their own,
    # which this harness does not issue.
    results = [
        r for r in _statuses(module.router, who) if "/employment-types" not in r[1]
    ]
    assert results
    assert all(s not in (401, 403) for _, _, s in results), results


@pytest.mark.parametrize(
    "module", [payroll_api, recruit_api, hr_api], ids=["payroll", "recruit", "hr"]
)
def test_hr_routers_carry_the_hr_guard_at_router_level(module):
    deps = [d.dependency for d in module.router.dependencies]
    assert web_deps.require_hr_access in deps


def test_discipline_refuses_a_signed_in_user_without_access_on_every_route():
    results = _statuses(discipline_api.router, Auth())
    assert results
    assert {s for _, _, s in results} == {403}, results


def test_discipline_reader_can_read_but_not_write():
    reader = Auth(perms={"discipline:access", "discipline:cases:read"})
    results = _statuses(discipline_api.router, reader)
    reads = [s for m, _, s in results if m == "GET"]
    writes = [s for m, _, s in results if m != "GET"]
    assert reads and writes
    assert all(s != 403 for s in reads), results
    assert {s for s in writes} == {403}, results


def _write_statuses(perms):
    results = _statuses(discipline_api.router, Auth(perms=perms))
    return {(m, p): st for m, p, st in results if m != "GET"}


BASE = {"discipline:access", "discipline:cases:read"}
CREATE_ROUTE = ("POST", "/discipline/cases")
WORKFLOW_SUFFIXES = (
    "/issue-query",
    "/respond",
    "/schedule-hearing",
    "/record-hearing",
    "/decision",
    "/appeal",
    "/appeal-decision",
    "/close",
    "/withdraw",
    "/generate-query-letter",
    "-warning-letter",
    "-termination-letter",
)


def test_discipline_create_needs_the_create_permission_only_for_create():
    writes = _write_statuses(BASE | {"discipline:cases:create"})
    assert writes[CREATE_ROUTE] != 403
    others = [st for key, st in writes.items() if key != CREATE_ROUTE]
    assert others and set(others) == {403}


def test_discipline_record_edits_need_the_update_permission():
    writes = _write_statuses(BASE | {"discipline:cases:update"})
    allowed = {k for k, st in writes.items() if st != 403}
    assert allowed
    for method, path in allowed:
        assert not path.endswith(WORKFLOW_SUFFIXES), path
        assert (method, path) != CREATE_ROUTE
    assert ("PATCH", "/discipline/cases/{case_id}") in allowed


def test_discipline_workflow_routes_need_the_workflow_permission():
    writes = _write_statuses(BASE | {"discipline:workflow:manage"})
    allowed = {k for k, st in writes.items() if st != 403}
    assert allowed
    for _, path in allowed:
        assert path.endswith(WORKFLOW_SUFFIXES), path
    refused = [k for k, st in writes.items() if st == 403]
    assert any(p.endswith("/witnesses") for _, p in refused)


def test_discipline_all_three_permissions_can_write_every_route():
    results = _write_statuses(
        BASE
        | {
            "discipline:cases:create",
            "discipline:cases:update",
            "discipline:workflow:manage",
        }
    )
    assert all(st not in (401, 403) for st in results.values()), results


def test_discipline_hr_and_admin_can_do_everything():
    for who in (Auth(**HR), Auth(admin=True)):
        results = _statuses(discipline_api.router, who)
        assert all(s not in (401, 403) for _, _, s in results), results


def test_discipline_update_permission_alone_is_not_read_access():
    only_update = Auth(perms={"discipline:access", "discipline:cases:update"})
    results = _statuses(discipline_api.router, only_update)
    assert {s for _, _, s in results} == {403}, results


def test_removing_a_guard_would_fail_these_tests():
    # The tests above fail if the router-level guard list loses its entry.
    assert web_deps.require_hr_access in [
        d.dependency for d in payroll_api.router.dependencies
    ]
    assert web_deps.require_hr_access in [
        d.dependency for d in recruit_api.router.dependencies
    ]
    assert web_deps.require_hr_access in [
        d.dependency for d in hr_api.router.dependencies
    ]
    assert discipline_api.require_discipline_api_access in [
        d.dependency for d in discipline_api.router.dependencies
    ]
