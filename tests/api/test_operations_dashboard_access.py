"""The operations dashboard follows the inventory page rule."""

from __future__ import annotations

import uuid
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import web_home
from app.web import deps as web_deps

ORG = uuid.UUID("00000000-0000-0000-0000-000000000001")


class Auth:
    def __init__(self, *, admin=False, modules=()):
        self.organization_id = ORG
        self.is_admin = admin
        self._m = set(modules)

    def has_module_access(self, m):
        return self.is_admin or m in self._m


def _get(auth):
    app = FastAPI()
    app.include_router(web_home.router)
    app.dependency_overrides[web_deps.require_web_auth] = lambda: auth
    app.dependency_overrides[web_deps.get_db] = lambda: MagicMock()
    client = TestClient(app, raise_server_exceptions=False)
    with (
        patch.object(web_home, "base_context", return_value={"request": None}),
        patch.object(
            web_home.templates, "TemplateResponse", return_value="ok"
        ) as render,
        patch(
            "app.services.operations.dashboard_web.operations_dashboard_web_service"
        ) as service,
    ):
        service.dashboard_context.return_value = {}
        response = client.get("/operations/dashboard")
    return response, render


def test_a_signed_in_user_without_inventory_access_is_refused():
    response, render = _get(Auth())
    assert response.status_code == 403
    render.assert_not_called()


@pytest.mark.parametrize("who", [Auth(admin=True), Auth(modules={"inventory"})])
def test_inventory_access_passes(who):
    response, render = _get(who)
    assert response.status_code != 403
    render.assert_called_once()
