"""Workflow task routes pass the caller's own employee id to the service."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import workflow_tasks as api
from app.api.deps import get_db_with_org
from app.services.auth_dependencies import require_tenant_auth

ORG = uuid.UUID("00000000-0000-0000-0000-000000000001")
ME = uuid.uuid4()


def _client(has_employee=True):
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[require_tenant_auth] = lambda: {
        "person_id": str(uuid.uuid4()),
        "organization_id": str(ORG),
    }
    app.dependency_overrides[get_db_with_org] = lambda: MagicMock()
    employee = SimpleNamespace(employee_id=ME) if has_employee else None
    patcher = patch.object(api, "EmployeeService")
    service = patcher.start()
    service.return_value.get_employee_by_person.return_value = employee
    return TestClient(app, raise_server_exceptions=False), patcher


CALLS = [
    ("PATCH", "/workflow-tasks/{id}/status", {"status": "COMPLETED"}),
    ("POST", "/workflow-tasks/{id}/complete", None),
    ("POST", "/workflow-tasks/{id}/snooze", {"days": 1}),
]


@pytest.mark.parametrize("method,path,body", CALLS)
def test_the_service_gets_the_callers_employee_id(method, path, body):
    client, patcher = _client()
    try:
        with patch.object(api, "WorkflowTaskService") as service:
            service.return_value.update_status.side_effect = ValueError("x")
            service.return_value.complete_task.side_effect = ValueError("x")
            service.return_value.snooze_task.side_effect = ValueError("x")
            response = client.request(method, path.format(id=uuid.uuid4()), json=body)
    finally:
        patcher.stop()
    assert response.status_code == 404
    seen = [
        c.kwargs
        for c in service.return_value.method_calls
        if c[0] in ("update_status", "complete_task", "snooze_task")
    ]
    assert seen and seen[0]["assignee_employee_id"] == ME


@pytest.mark.parametrize("method,path,body", CALLS)
def test_a_caller_without_an_employee_record_is_refused(method, path, body):
    client, patcher = _client(has_employee=False)
    try:
        with patch.object(api, "WorkflowTaskService") as service:
            response = client.request(method, path.format(id=uuid.uuid4()), json=body)
    finally:
        patcher.stop()
    assert response.status_code == 404
    service.assert_not_called()


# ---- the tasks page ----------------------------------------------------------


def _page_call(function_name, employee):
    import asyncio

    from app.web import workflow_tasks as page

    request = SimpleNamespace(headers={}, url=SimpleNamespace(path="/tasks"))
    auth = SimpleNamespace(
        is_authenticated=True, organization_id=ORG, person_id=uuid.uuid4()
    )
    function = getattr(page, function_name)
    kwargs = {
        "request": request,
        "task_id": str(uuid.uuid4()),
        "auth": auth,
        "db": None,
    }
    if function_name == "snooze_task":
        kwargs["days"] = 1
    if function_name == "update_task_status":
        kwargs["status"] = "COMPLETED"
    with (
        patch.object(page, "_get_employee_id", return_value=employee),
        patch.object(page, "WorkflowTaskService") as service,
    ):
        asyncio.run(function(**kwargs))
    return service


@pytest.mark.parametrize(
    "function,method",
    [
        ("complete_task", "complete_task"),
        ("snooze_task", "snooze_task"),
        ("update_task_status", "update_status"),
    ],
)
def test_the_tasks_page_passes_the_callers_employee_id(function, method):
    service = _page_call(function, ME)
    kwargs = getattr(service.return_value, method).call_args.kwargs
    assert kwargs["assignee_employee_id"] == ME


@pytest.mark.parametrize(
    "function,method",
    [
        ("complete_task", "complete_task"),
        ("snooze_task", "snooze_task"),
        ("update_task_status", "update_status"),
    ],
)
def test_the_tasks_page_does_nothing_without_an_employee_record(function, method):
    service = _page_call(function, None)
    getattr(service.return_value, method).assert_not_called()
