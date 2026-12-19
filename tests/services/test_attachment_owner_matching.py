"""Module wrappers act only on their own records' files (unit level)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from app.services import file_access
from app.services.finance.ap.web import ap_web_service
from app.services.finance.ar.web import ar_web_service
from app.services.operations.inv_web import OperationsInventoryWebService
from app.services.pm.web.project_parts import attachments_import, tasks
from app.services.support.web_attachments import AttachmentWebService

ORG = uuid.UUID("00000000-0000-0000-0000-000000000001")


class Auth:
    def __init__(self, *, admin=False, modules=(), perms=()):
        self.organization_id = ORG
        self.user_id = uuid.uuid4()
        self.person_id = uuid.uuid4()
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


def _att(entity_type, **kw):
    return SimpleNamespace(
        organization_id=ORG,
        entity_type=entity_type,
        entity_id=uuid.uuid4(),
        attachment_id=uuid.uuid4(),
        **kw,
    )


# ---- AP / AR / inventory wrappers ------------------------------------------

AP_ALL_READ = {
    "ap:invoices:read",
    "ap:payments:read",
    "ap:purchase_orders:read",
    "ap:goods_receipts:read",
    "ap:suppliers:read",
}
AP_ALL_UPDATE = set(file_access.AP_UPDATE_PERMS.values())


def _run(service, method, attachment, auth, **kw):
    mod = __import__(type(service).__module__, fromlist=["x"])
    with patch.object(mod, "attachment_service") as svc:
        svc.get.return_value = attachment
        return getattr(service, method)(str(uuid.uuid4()), auth, MagicMock()), svc


def _location(response):
    return response.headers["location"]


@pytest.mark.parametrize("entity_type", file_access.AP_TYPES)
def test_ap_download_accepts_own_type_with_permission(entity_type):
    auth = Auth(perms=AP_ALL_READ)
    response, _ = _run(
        ap_web_service, "download_attachment_response", _att(entity_type), auth
    )
    assert _location(response).startswith("/files/attachments/")


@pytest.mark.parametrize("entity_type", ["PROJECT", "CUSTOMER_INVOICE", "TASK", "X"])
def test_ap_download_refuses_other_modules_types(entity_type):
    auth = Auth(admin=True, perms=AP_ALL_READ)
    response, _ = _run(
        ap_web_service, "download_attachment_response", _att(entity_type), auth
    )
    assert "Attachment+not+found" in _location(response)


def test_ap_download_needs_the_permission_of_that_type():
    auth = Auth(perms={"ap:invoices:read"})
    response, _ = _run(
        ap_web_service, "download_attachment_response", _att("SUPPLIER_PAYMENT"), auth
    )
    assert "Attachment+not+found" in _location(response)


def test_ap_delete_needs_the_matching_update_permission_and_keeps_the_row():
    attachment = _att("SUPPLIER_INVOICE")
    read_only = Auth(perms=AP_ALL_READ)
    wrong_update = Auth(perms=AP_ALL_UPDATE - {"ap:invoices:update"})
    for auth in (read_only, wrong_update):
        response, svc = _run(
            ap_web_service, "delete_attachment_response", attachment, auth
        )
        assert "Attachment+not+found" in _location(response)
        svc.delete.assert_not_called()
    right = Auth(perms={"ap:invoices:update", "ap:invoices:read"})
    response, svc = _run(
        ap_web_service, "delete_attachment_response", attachment, right
    )
    svc.delete.assert_called_once()


@pytest.mark.parametrize(
    "method", ["download_attachment_response", "delete_attachment_response"]
)
@pytest.mark.parametrize(
    "entity_type", ["SUPPLIER_INVOICE", "INVENTORY_RETURN", "PROJECT"]
)
def test_ar_refuses_other_modules_types(method, entity_type):
    auth = Auth(admin=True)
    response, svc = _run(ar_web_service, method, _att(entity_type), auth)
    assert "Attachment+not+found" in _location(response)
    svc.delete.assert_not_called()


@pytest.mark.parametrize("entity_type", file_access.AR_TYPES)
def test_ar_download_redirects_to_the_files_route_like_ap(entity_type):
    response, _ = _run(
        ar_web_service,
        "download_attachment_response",
        _att(entity_type),
        Auth(modules={"finance"}),
    )
    assert response.status_code == 302
    assert _location(response).startswith("/files/attachments/")


def test_ar_wrapper_no_longer_reads_local_disk():
    import inspect

    from app.services.finance.ar import web as ar_pkg

    assert "get_file_path" not in inspect.getsource(ar_pkg)


@pytest.mark.parametrize(
    "method", ["download_attachment_response", "delete_attachment_response"]
)
@pytest.mark.parametrize(
    "entity_type", ["SUPPLIER_INVOICE", "CUSTOMER_INVOICE", "PROJECT"]
)
def test_inventory_refuses_other_modules_types(method, entity_type):
    auth = Auth(admin=True)
    response, svc = _run(
        OperationsInventoryWebService(), method, _att(entity_type), auth
    )
    assert "Attachment+not+found" in _location(response)
    svc.delete.assert_not_called()


def test_inventory_accepts_its_own_type_with_the_module():
    service = OperationsInventoryWebService()
    response, _ = _run(
        service,
        "download_attachment_response",
        _att("INVENTORY_RETURN"),
        Auth(modules={"inventory"}),
    )
    assert _location(response).startswith("/files/attachments/")
    response, _ = _run(
        service, "download_attachment_response", _att("INVENTORY_RETURN"), Auth()
    )
    assert "Attachment+not+found" in _location(response)


# ---- projects and tasks -----------------------------------------------------


def _project_env(attachment, project_id):
    project = SimpleNamespace(project_id=project_id, project_code="P-1", task_code=None)
    return project, attachment


def _project_call(fn, attachment, project):
    from app.services.pm import attachment as pm_attachment

    with (
        patch.object(attachments_import, "_resolve_project_ref", return_value=project),
        patch.object(
            pm_attachment.project_attachment_service,
            "get_attachment",
            return_value=attachment,
        ),
        patch.object(
            pm_attachment.project_attachment_service,
            "delete_attachment",
            return_value=(True, None),
        ) as delete,
        patch.object(
            pm_attachment,
            "staged_download_response",
            return_value="STREAMED",
        ),
    ):
        try:
            return fn(
                MagicMock(),
                "P-1",
                str(attachment.attachment_id),
                auth=Auth(),
                db=MagicMock(),
            ), delete
        except HTTPException as exc:
            return exc, delete


def test_project_download_and_delete_match_type_and_project():
    project = SimpleNamespace(project_id=uuid.uuid4(), project_code="P-1")
    own = _att("PROJECT")
    own.entity_id = project.project_id
    result, _ = _project_call(
        attachments_import.download_project_attachment, own, project
    )
    assert result == "STREAMED"
    _, delete = _project_call(
        attachments_import.delete_project_attachment, own, project
    )
    delete.assert_called_once()

    other_project = _att("PROJECT")  # another project's file
    wrong_type = _att("TASK")
    wrong_type.entity_id = project.project_id
    ap_file = _att("SUPPLIER_INVOICE")
    ap_file.entity_id = project.project_id
    for attachment in (other_project, wrong_type, ap_file):
        result, _ = _project_call(
            attachments_import.download_project_attachment, attachment, project
        )
        assert isinstance(result, HTTPException) and result.status_code == 404
        assert result.detail == "Attachment not found"
        _, delete = _project_call(
            attachments_import.delete_project_attachment, attachment, project
        )
        delete.assert_not_called()


def test_task_delete_matches_type_and_task():
    project = SimpleNamespace(project_id=uuid.uuid4(), project_code="P-1")
    task = SimpleNamespace(task_id=uuid.uuid4(), task_code="T-1")
    from app.services.pm import attachment as pm_attachment

    def run(attachment):
        with (
            patch.object(tasks, "_resolve_project_ref", return_value=project),
            patch.object(tasks, "_resolve_task_ref", return_value=task),
            patch.object(
                pm_attachment.project_attachment_service,
                "get_attachment",
                return_value=attachment,
            ),
            patch.object(
                pm_attachment.project_attachment_service,
                "delete_attachment",
                return_value=(True, None),
            ) as delete,
        ):
            tasks.delete_task_attachment(
                MagicMock(),
                "P-1",
                "T-1",
                str(attachment.attachment_id),
                auth=Auth(),
                db=MagicMock(),
            )
            return delete

    own = _att("TASK")
    own.entity_id = task.task_id
    run(own).assert_called_once()
    other_task = _att("TASK")
    project_file = _att("PROJECT")
    project_file.entity_id = task.task_id
    for attachment in (other_task, project_file):
        run(attachment).assert_not_called()


# ---- tickets ----------------------------------------------------------------


def _ticket_run(method, attachment, ticket):
    from app.services.support import web_attachments as mod

    with (
        patch.object(mod.ticket_service, "get_ticket", return_value=ticket),
        patch.object(mod.ticket_service, "get_ticket_by_number", return_value=ticket),
        patch.object(mod.attachment_service, "get_attachment", return_value=attachment),
        patch.object(mod.attachment_service, "delete_attachment") as delete,
        patch("app.services.support.attachment.staged_file_id", return_value=None),
    ):
        response = getattr(AttachmentWebService(), method)(
            MagicMock(), Auth(), MagicMock(), str(uuid.uuid4()), str(uuid.uuid4())
        )
        return response, delete


def test_ticket_download_and_delete_need_the_ticket_to_own_the_file():
    ticket = SimpleNamespace(ticket_id=uuid.uuid4())
    own = SimpleNamespace(ticket_id=ticket.ticket_id, filename="x.pdf", content_type="")
    other = SimpleNamespace(ticket_id=uuid.uuid4(), filename="x.pdf", content_type="")

    response, delete = _ticket_run("delete_attachment_response", own, ticket)
    delete.assert_called_once()
    response, delete = _ticket_run("delete_attachment_response", other, ticket)
    delete.assert_not_called()

    response, _ = _ticket_run("download_attachment_response", other, ticket)
    assert "Attachment+not+found" in response.headers["location"]
    response, _ = _ticket_run("download_attachment_response", own, None)
    assert "Attachment+not+found" in response.headers["location"]
    response, _ = _ticket_run("download_attachment_response", own, ticket)
    assert "Attachment+not+found" not in response.headers["location"]


# ---- discipline file API ----------------------------------------------------


def test_discipline_document_download_requires_the_case_read_guard():
    import inspect

    from app.api.people import discipline as api
    from app.web.deps import require_discipline_cases_read

    deps = [
        p.default.dependency
        for p in inspect.signature(api.download_document).parameters.values()
        if hasattr(p.default, "dependency")
    ]
    assert require_discipline_cases_read in deps
