"""Service hook, scheduler and opening balance APIs follow their admin pages.

Each router's routes are walked, at both mounts, so a route added later is
covered too.
"""

from __future__ import annotations

import re
import uuid
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.api import scheduler as scheduler_api
from app.api.people import assets as assets_api
from app.api import service_hooks as hooks_api
from app.api.deps import get_db_with_org, require_organization_id
from app.api.finance import opening_balance as opening_api
from app.db import get_db_session
from app.services.auth_dependencies import (
    get_current_org_id,
    get_current_user_id,
    require_tenant_auth,
)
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


def _client(router, auth, prefix):
    app = FastAPI()
    app.include_router(router, prefix=prefix)
    app.dependency_overrides[web_deps.require_web_auth] = lambda: auth
    app.dependency_overrides[require_tenant_auth] = lambda: {
        "person_id": str(auth.person_id),
        "organization_id": str(ORG),
    }
    app.dependency_overrides[require_organization_id] = lambda: ORG
    app.dependency_overrides[get_db_with_org] = lambda: MagicMock()
    app.dependency_overrides[get_db_session] = lambda: MagicMock()
    app.dependency_overrides[get_current_org_id] = lambda: ORG
    app.dependency_overrides[get_current_user_id] = lambda: auth.person_id
    return TestClient(app, raise_server_exceptions=False)


def _statuses(router, auth, prefix):
    client = _client(router, auth, prefix)
    out = []
    routes = [r for r in router.routes if isinstance(r, APIRoute)]
    assert routes
    for route in routes:
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            path = prefix + re.sub(r"\{[^}]+\}", str(uuid.uuid4()), route.path)
            out.append((method, route.path, client.request(method, path).status_code))
    return out


MOUNTS = ["", "/api/v1"]
ADMIN_ROUTERS = [hooks_api.router, scheduler_api.router, assets_api.router]
ADMIN_IDS = ["service-hooks", "scheduler", "asset-records"]
OTHER_SCOPES = Auth(
    modules={"finance", "people", "operations"},
    perms={
        "integrations:manage",
        "settings:manage",
        "scheduler:manage",
        "scheduler:read",
        "import:execute",
    },
)


@pytest.mark.parametrize("prefix", MOUNTS)
@pytest.mark.parametrize("router", ADMIN_ROUTERS, ids=ADMIN_IDS)
@pytest.mark.parametrize(
    "who", [Auth(), OTHER_SCOPES], ids=["signed-in", "other-scopes"]
)
def test_admin_routers_refuse_everyone_but_an_administrator(router, who, prefix):
    results = _statuses(router, who, prefix)
    assert {s for _, _, s in results} == {403}, results


@pytest.mark.parametrize("prefix", MOUNTS)
@pytest.mark.parametrize("router", ADMIN_ROUTERS, ids=ADMIN_IDS)
def test_admin_routers_let_an_administrator_through_every_route(router, prefix):
    results = _statuses(router, Auth(admin=True), prefix)
    assert all(s not in (401, 403) for _, _, s in results), results


@pytest.mark.parametrize("router", ADMIN_ROUTERS, ids=ADMIN_IDS)
def test_admin_routers_carry_the_admin_guard_at_router_level(router):
    deps = [d.dependency for d in router.dependencies]
    assert web_deps.require_admin_access in deps


@pytest.mark.parametrize("prefix", MOUNTS)
def test_opening_balance_refuses_finance_access_without_admin(prefix):
    for who in (Auth(), Auth(modules={"finance"}), OTHER_SCOPES):
        results = _statuses(opening_api.router, who, prefix)
        assert {s for _, _, s in results} == {403}, results


@pytest.mark.parametrize("prefix", MOUNTS)
def test_opening_balance_lets_a_finance_administrator_through(prefix):
    results = _statuses(
        opening_api.router, Auth(admin=True, modules={"finance"}), prefix
    )
    assert all(s not in (401, 403) for _, _, s in results), results


def test_opening_balance_carries_the_finance_admin_guard_at_router_level():
    deps = [d.dependency for d in opening_api.router.dependencies]
    assert web_deps.require_finance_admin in deps
