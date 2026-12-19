"""JSON APIs use the same access rule as the pages they sit beside.

Each listed router's routes are walked, at both mounts, so a route added
later is covered too.
"""

from __future__ import annotations

import importlib
import re
import uuid
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.api.deps import get_db_with_org, require_organization_id
from app.services.auth_dependencies import require_tenant_auth
from app.web import deps as web_deps

ORG = uuid.UUID("00000000-0000-0000-0000-000000000001")

# (router module, guard name, module the page rule asks for)
GUARDED = [
    ("app.api.finance.search", "require_finance_access", "finance"),
    ("app.api.finance.analysis", "require_finance_access", "finance"),
    ("app.api.finance.ncc", "require_finance_access", "finance"),
    ("app.api.people.ncc", "require_hr_access", "people"),
    ("app.api.people.training", "require_training_access", "people"),
    ("app.api.people.lifecycle", "require_hr_access", "people"),
    ("app.api.people.perf", "require_hr_access", "people"),
    ("app.api.people.attendance", "require_hr_access", "people"),
    ("app.api.people.leave", "require_hr_access", "people"),
]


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


def _router(module):
    return importlib.import_module(module).router


def _statuses(router, auth, prefix):
    app = FastAPI()
    app.include_router(router, prefix=prefix)
    app.dependency_overrides[web_deps.require_web_auth] = lambda: auth
    app.dependency_overrides[require_tenant_auth] = lambda: {
        "person_id": str(auth.person_id),
        "organization_id": str(ORG),
    }
    app.dependency_overrides[require_organization_id] = lambda: ORG
    app.dependency_overrides[get_db_with_org] = lambda: MagicMock()
    app.dependency_overrides[web_deps.get_db_for_org] = lambda: MagicMock()
    client = TestClient(app, raise_server_exceptions=False)
    routes = [r for r in router.routes if isinstance(r, APIRoute)]
    assert routes
    out = []
    for route in routes:
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            path = prefix + re.sub(r"\{[^}]+\}", str(uuid.uuid4()), route.path)
            response = client.request(method, path)
            refused = response.status_code in (401, 403) and (
                "access required" in response.text
            )
            out.append(
                (
                    method,
                    route.path,
                    403
                    if refused
                    else (
                        0
                        if response.status_code in (401, 403)
                        else response.status_code
                    ),
                )
            )
    return out


PARAMS = [pytest.param(*g, id=g[0].rsplit(".", 1)[-1]) for g in GUARDED]
MOUNTS = ["", "/api/v1"]


@pytest.mark.parametrize("prefix", MOUNTS)
@pytest.mark.parametrize("module,guard,area", PARAMS)
def test_a_signed_in_user_without_the_area_is_refused_everywhere(
    module, guard, area, prefix
):
    results = _statuses(_router(module), Auth(), prefix)
    assert {s for _, _, s in results} == {403}, results


@pytest.mark.parametrize("prefix", MOUNTS)
@pytest.mark.parametrize("module,guard,area", PARAMS)
def test_the_right_user_passes_every_route(module, guard, area, prefix):
    for who in (Auth(admin=True), Auth(modules={area})):
        results = _statuses(_router(module), who, prefix)
        assert all(s not in (401, 403) for _, _, s in results), results


@pytest.mark.parametrize("module,guard,area", PARAMS)
def test_the_guard_sits_on_the_router(module, guard, area):
    deps = [d.dependency for d in _router(module).dependencies]
    assert getattr(web_deps, guard) in deps
