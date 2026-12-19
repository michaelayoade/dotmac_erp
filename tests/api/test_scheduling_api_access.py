"""Scheduling API: manager routes follow the HR page rule.

The schedule workspace and staff swaps keep working for people without HR
access.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.api.deps import (
    get_db_with_org,
    require_current_employee_id,
    require_organization_id,
)
from app.api.people import scheduling as scheduling_api
from app.models.people.scheduling import SwapRequestStatus
from app.services.auth_dependencies import require_tenant_auth
from app.web import deps as web_deps

ORG = uuid.UUID("00000000-0000-0000-0000-000000000001")
ME = uuid.uuid4()
OTHER = uuid.uuid4()

MANAGER_PREFIXES = (
    "/scheduling/patterns",
    "/scheduling/assignments",
    "/scheduling/schedules",
)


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


def _client(auth, db=None):
    app = FastAPI()
    app.include_router(scheduling_api.router)
    app.dependency_overrides[web_deps.require_web_auth] = lambda: auth
    app.dependency_overrides[require_tenant_auth] = lambda: {
        "person_id": str(auth.person_id),
        "organization_id": str(ORG),
    }
    app.dependency_overrides[require_organization_id] = lambda: ORG
    app.dependency_overrides[require_current_employee_id] = lambda: ME
    db = db or MagicMock()
    app.dependency_overrides[get_db_with_org] = lambda: db
    return TestClient(app, raise_server_exceptions=False)


def _manager_routes():
    out = []
    for route in scheduling_api.router.routes:
        if not isinstance(route, APIRoute):
            continue
        if route.path.startswith(MANAGER_PREFIXES) or (
            route.path == "/scheduling/swaps"
        ):
            for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
                if route.path == "/scheduling/swaps" and method != "GET":
                    continue
                out.append((method, route.path))
    return out


def _url(path):
    return re.sub(r"\{[^}]+\}", str(uuid.uuid4()), path)


def _prefix():
    return scheduling_api.router.prefix


def _refused(response):
    return response.status_code == 403 and "access required" in response.text


def test_the_manager_routes_are_found():
    routes = _manager_routes()
    assert len(routes) >= 19, routes


def test_a_user_without_hr_access_is_refused_on_the_manager_routes():
    client = _client(Auth(perms={"hr:schedule:read", "hr:schedule:create"}))
    for method, path in _manager_routes():
        response = client.request(method, _url(path))
        assert _refused(response), (method, path, response.status_code)


@pytest.mark.parametrize("who", [Auth(admin=True), Auth(modules={"people"})])
def test_hr_access_passes_the_manager_routes(who):
    client = _client(who)
    for method, path in _manager_routes():
        response = client.request(method, _url(path))
        assert not _refused(response), (method, path)
        assert response.status_code != 401, (method, path)


def test_schedule_workspace_user_without_hr_access_still_works():
    who = Auth(perms={"hr:schedule:read", "hr:schedule:create"})
    client = _client(who)
    seen = 0
    for route in scheduling_api.router.routes:
        if isinstance(route, APIRoute) and route.path.startswith(
            "/scheduling/work-schedules"
        ):
            for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
                response = client.request(method, _url(route.path))
                assert not _refused(response), (method, route.path)
                assert response.status_code != 401
                seen += 1
    assert seen >= 8


@pytest.mark.parametrize(
    "method,path",
    [
        ("POST", "/swaps"),
        ("GET", "/swaps/my-requests"),
        ("GET", "/swaps/pending-acceptance"),
        ("POST", "/swaps/{id}/accept"),
        ("POST", "/swaps/{id}/cancel"),
    ],
)
def test_staff_swaps_still_work_without_hr_access(method, path):
    client = _client(Auth())
    response = client.request(method, _prefix() + _url(path), json={})
    assert not _refused(response), response.text
    assert response.status_code != 401


def _swap(requester, target):
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        swap_request_id=uuid.uuid4(),
        organization_id=ORG,
        requester_schedule_id=uuid.uuid4(),
        target_schedule_id=uuid.uuid4(),
        requester_id=requester,
        target_employee_id=target,
        status=list(SwapRequestStatus)[0],
        reason=None,
        target_accepted_at=None,
        reviewed_by_id=None,
        reviewed_at=None,
        review_notes=None,
        created_at=now,
        updated_at=None,
        requester=None,
        target_employee=None,
        requester_schedule=None,
        target_schedule=None,
    )


def _detail(auth, me, swap):
    db = MagicMock()
    db.scalar.return_value = me
    client = _client(auth, db)
    with patch.object(scheduling_api, "SwapService") as service:
        service.return_value.get_swap_request.return_value = swap
        return client.get(_prefix() + _url("/swaps/{request_id}"))


@pytest.mark.parametrize("role", ["requester", "target"])
def test_the_two_people_in_a_swap_may_read_it(role):
    swap = _swap(ME, OTHER) if role == "requester" else _swap(OTHER, ME)
    assert _detail(Auth(), ME, swap).status_code == 200


def test_someone_else_is_refused_as_if_missing():
    response = _detail(Auth(), ME, _swap(OTHER, uuid.uuid4()))
    assert response.status_code == 404


def test_someone_with_no_employee_record_is_refused():
    assert _detail(Auth(), None, _swap(ME, OTHER)).status_code == 404


def test_hr_access_may_read_any_swap():
    response = _detail(Auth(modules={"people"}), None, _swap(OTHER, uuid.uuid4()))
    assert response.status_code == 200
