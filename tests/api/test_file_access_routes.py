"""Downloads resolve through their owning record (unit level).

Lookups are stubbed at the ``file_access`` seam and storage at ``_open_staged``;
the route functions and the permission table run for real.
"""

from __future__ import annotations

import logging
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from app.api import files as files_api
from app.services import file_access

ORG = uuid.UUID("00000000-0000-0000-0000-000000000001")
OTHER_ORG = uuid.UUID("00000000-0000-0000-0000-000000000002")


class FakeAuth:
    def __init__(self, *, admin=False, modules=(), perms=(), technician=False, org=ORG):
        self.is_admin = admin
        self.is_technician = technician
        self._modules = set(modules)
        self._perms = set(perms)
        self.organization_id = org
        self.person_id = uuid.uuid4()

    def has_module_access(self, module):
        return self.is_admin or module in self._modules

    def has_permission(self, perm):
        return self.is_admin or perm in self._perms

    def has_any_permission(self, perms):
        return any(self.has_permission(p) for p in perms)


def _opened(name="file.pdf", data=b"%PDF"):
    target = SimpleNamespace(
        original_filename=name, detected_media_type="application/pdf", size_bytes=4
    )
    readable = MagicMock()
    readable.__enter__.return_value = readable
    readable.__exit__.return_value = False
    readable.read.side_effect = [data, b""]
    return target, readable


def _refused(call):
    with pytest.raises(HTTPException) as exc:
        call()
    assert exc.value.status_code == 404
    assert exc.value.detail == "File not found"
    return exc.value


# ---- attachment table -------------------------------------------------------

RIGHT_USERS = {
    "SUPPLIER_INVOICE": dict(perms={"ap:invoices:read"}),
    "SUPPLIER_PAYMENT": dict(perms={"ap:payments:read"}),
    "PURCHASE_ORDER": dict(perms={"ap:purchase_orders:read"}),
    "GOODS_RECEIPT": dict(perms={"ap:goods_receipts:read"}),
    "SUPPLIER": dict(perms={"ap:suppliers:read"}),
    "CUSTOMER_INVOICE": dict(modules={"finance"}),
    "CUSTOMER_PAYMENT": dict(modules={"finance"}),
    "CREDIT_NOTE": dict(modules={"finance"}),
    "CUSTOMER": dict(modules={"finance"}),
    "INVENTORY_RETURN": dict(modules={"inventory"}),
    "FLEET_FUEL_LOG": dict(modules={"fleet"}, perms={"fleet:fuel:read"}),
    "FLEET_MAINTENANCE": dict(modules={"fleet"}, perms={"fleet:maintenance:manage"}),
    "FLEET_INCIDENT": dict(modules={"fleet"}, perms={"fleet:incidents:read"}),
    "EXPENSE_CLAIM_ITEM": dict(modules={"expense"}),
    "PROJECT": dict(modules={"projects"}),
    "TASK": dict(modules={"projects"}),
}


def test_every_known_type_is_in_the_table():
    assert set(RIGHT_USERS) == set(file_access.ATTACHMENT_RULES)


@pytest.mark.parametrize("entity_type", sorted(RIGHT_USERS))
def test_attachment_type_matches_module(entity_type):
    right = FakeAuth(**RIGHT_USERS[entity_type])
    assert file_access.attachment_access(right, entity_type) is None
    # signed in only: refused
    assert file_access.attachment_access(FakeAuth(), entity_type) == "not_permitted"
    # a user with every OTHER type's access but not this one is refused
    others = {"modules": set(), "perms": set()}
    for other, spec in RIGHT_USERS.items():
        if other != entity_type:
            others["modules"] |= spec.get("modules", set())
            others["perms"] |= spec.get("perms", set())
    own = RIGHT_USERS[entity_type]
    if entity_type == "EXPENSE_CLAIM_ITEM":
        others["modules"].discard("finance")  # finance also opens expense items
    others["modules"] -= own.get("modules", set())
    others["perms"] -= own.get("perms", set())
    assert (
        file_access.attachment_access(FakeAuth(**others), entity_type)
        == "not_permitted"
    )


def test_fleet_needs_module_and_matching_permission():
    only_module = FakeAuth(modules={"fleet"})
    only_perm = FakeAuth(perms={"fleet:fuel:read"})
    wrong_area = FakeAuth(modules={"fleet"}, perms={"fleet:maintenance:read"})
    for user in (only_module, only_perm, wrong_area):
        assert file_access.attachment_access(user, "FLEET_FUEL_LOG") == "not_permitted"


def test_expense_attachment_refuses_technician_and_accepts_finance():
    assert (
        file_access.attachment_access(
            FakeAuth(modules={"expense"}, technician=True), "EXPENSE_CLAIM_ITEM"
        )
        == "not_permitted"
    )
    assert (
        file_access.attachment_access(
            FakeAuth(modules={"finance"}), "EXPENSE_CLAIM_ITEM"
        )
        is None
    )


@pytest.mark.parametrize("entity_type", ["MYSTERY", "", None])
def test_unknown_type_is_refused_except_for_admin(entity_type):
    assert file_access.attachment_access(FakeAuth(), entity_type) == "unknown_type"
    assert (
        file_access.attachment_access(
            FakeAuth(modules={"finance", "projects"}), entity_type
        )
        == "unknown_type"
    )
    assert file_access.attachment_access(FakeAuth(admin=True), entity_type) is None


# ---- attachment route -------------------------------------------------------


def _attachment(entity_type="SUPPLIER_INVOICE"):
    return SimpleNamespace(
        entity_type=entity_type,
        file_name="Receipt \u2013 fuel.pdf",
        file_path=f"tenants/{ORG}/files/{uuid.uuid4()}",
        content_type="application/pdf",
    )


def _call_attachment(auth, attachment, opened="default"):
    if opened == "default":
        opened = _opened()
    with (
        patch.object(files_api.attachment_service, "get", return_value=attachment),
        patch.object(files_api, "_open_staged", return_value=opened),
    ):
        return files_api.download_attachment(
            str(uuid.uuid4()), auth=auth, db=MagicMock()
        )


def test_attachment_route_opens_for_the_rightful_user():
    response = _call_attachment(
        FakeAuth(perms={"ap:invoices:read"}), _attachment("SUPPLIER_INVOICE")
    )
    assert isinstance(response, StreamingResponse)
    response.headers["content-disposition"].encode("latin-1")


def test_attachment_route_same_404_for_every_refusal():
    attachment = _attachment("SUPPLIER_INVOICE")
    no_permission = _refused(lambda: _call_attachment(FakeAuth(), attachment))
    wrong_type = _refused(
        lambda: _call_attachment(
            FakeAuth(modules={"projects"}), _attachment("SUPPLIER_INVOICE")
        )
    )
    unknown = _refused(
        lambda: _call_attachment(FakeAuth(modules={"finance"}), _attachment("ZZZ"))
    )
    missing_file = _refused(
        lambda: _call_attachment(
            FakeAuth(perms={"ap:invoices:read"}), attachment, opened=None
        )
    )
    with patch.object(files_api.attachment_service, "get", return_value=None):
        no_record = _refused(
            lambda: files_api.download_attachment(
                str(uuid.uuid4()), auth=FakeAuth(admin=True), db=MagicMock()
            )
        )
    bodies = {
        e.detail for e in (no_permission, wrong_type, unknown, missing_file, no_record)
    }
    assert bodies == {"File not found"}


def test_attachment_lookup_is_scoped_to_the_users_organisation():
    auth = FakeAuth(admin=True)
    with patch.object(files_api.attachment_service, "get", return_value=None) as getter:
        _refused(
            lambda: files_api.download_attachment(
                str(uuid.uuid4()), auth=auth, db=MagicMock()
            )
        )
    assert getter.call_args.args[1] == auth.organization_id


def test_storage_outage_after_permission_is_503_not_404():
    auth = FakeAuth(perms={"ap:invoices:read"})
    with (
        patch.object(
            files_api.attachment_service,
            "get",
            return_value=_attachment("SUPPLIER_INVOICE"),
        ),
        patch.object(
            files_api,
            "_open_staged",
            side_effect=HTTPException(status_code=503, detail="down"),
        ),
        pytest.raises(HTTPException) as exc,
    ):
        files_api.download_attachment(str(uuid.uuid4()), auth=auth, db=MagicMock())
    assert exc.value.status_code == 503


def test_refusal_log_has_the_reason_and_no_file_name(caplog):
    attachment = _attachment("SUPPLIER_INVOICE")
    with caplog.at_level(logging.WARNING):
        _refused(lambda: _call_attachment(FakeAuth(), attachment))
    assert "reason=not_permitted" in caplog.text
    assert "route=attachment" in caplog.text
    assert "Receipt" not in caplog.text and "fuel" not in caplog.text


# ---- resumes and form files -------------------------------------------------

HR = dict(modules={"people"})


def _resume(auth, *, applicant, opened="default", **kw):
    file_id = str(uuid.uuid4())
    if opened == "default":
        opened = _opened("cv.pdf")
    with (
        patch.object(file_access, "applicant_with_resume", return_value=applicant),
        patch.object(files_api, "_open_staged", return_value=opened),
    ):
        return files_api.download_resume_by_id(file_id, auth=auth, db=MagicMock())


def test_resume_opens_for_hr_when_an_applicant_owns_it():
    response = _resume(FakeAuth(**HR), applicant=uuid.uuid4())
    assert isinstance(response, StreamingResponse)


def test_resume_download_resolves_applicant_in_the_users_organisation():
    auth = FakeAuth(**HR)
    with (
        patch.object(
            file_access, "applicant_with_resume", return_value=uuid.uuid4()
        ) as lookup,
        patch.object(files_api, "_open_staged", return_value=_opened()),
    ):
        files_api.download_resume_by_id(str(uuid.uuid4()), auth=auth, db=MagicMock())
    assert lookup.call_args.args[1] == auth.organization_id
    assert all(form.startswith("/files/resumes/") for form in lookup.call_args.args[2])


def test_resume_refused_without_hr_even_when_an_applicant_owns_it():
    _refused(lambda: _resume(FakeAuth(), applicant=uuid.uuid4()))


def test_resume_refused_for_a_file_no_applicant_owns():
    # a staff document, a receipt or an unattached file: no applicant record
    _refused(lambda: _resume(FakeAuth(**HR), applicant=None))
    _refused(lambda: _resume(FakeAuth(admin=True), applicant=None))


def test_resume_refused_when_the_object_is_missing():
    _refused(lambda: _resume(FakeAuth(**HR), applicant=uuid.uuid4(), opened=None))


def test_resume_path_form_refuses_another_organisation_and_odd_names():
    auth = FakeAuth(**HR)
    _refused(
        lambda: files_api.download_resume(
            OTHER_ORG, f"{uuid.uuid4()}.pdf", auth=auth, db=MagicMock()
        )
    )
    _refused(
        lambda: files_api.download_resume(ORG, "../x.pdf", auth=auth, db=MagicMock())
    )


def test_legacy_resume_route_goes_through_the_same_resolver():
    # The legacy route used to call the main one without a database.
    auth = FakeAuth(**HR)
    with (
        patch.object(
            file_access, "applicant_with_resume", return_value=uuid.uuid4()
        ) as lookup,
        patch.object(files_api, "_open_staged", return_value=_opened()),
    ):
        response = files_api.legacy_download_resume(
            ORG, f"{uuid.uuid4()}.pdf", auth=auth, db=MagicMock()
        )
    assert isinstance(response, StreamingResponse)
    forms = lookup.call_args.args[2]
    assert any(f.startswith("/uploads/resumes/") for f in forms)


def _form_file(auth, *, answer, opened="default", org_id=ORG):
    if opened == "default":
        opened = _opened()
    with (
        patch.object(file_access, "form_answer_applicant", return_value=answer),
        patch.object(files_api, "_open_staged", return_value=opened),
    ):
        return files_api.download_staged_form_attachment(
            org_id, uuid.uuid4(), auth=auth, db=MagicMock()
        )


def test_form_file_opens_for_hr_only_with_an_owning_answer():
    assert isinstance(
        _form_file(FakeAuth(**HR), answer=uuid.uuid4()), StreamingResponse
    )
    _refused(lambda: _form_file(FakeAuth(), answer=uuid.uuid4()))
    _refused(lambda: _form_file(FakeAuth(**HR), answer=None))
    _refused(lambda: _form_file(FakeAuth(**HR), answer=uuid.uuid4(), opened=None))
    _refused(lambda: _form_file(FakeAuth(**HR), answer=uuid.uuid4(), org_id=OTHER_ORG))


def test_form_file_lookup_uses_the_exact_path():
    auth = FakeAuth(**HR)
    file_id = uuid.uuid4()
    with (
        patch.object(
            file_access, "form_answer_applicant", return_value=uuid.uuid4()
        ) as lookup,
        patch.object(files_api, "_open_staged", return_value=_opened()),
    ):
        files_api.download_staged_form_attachment(
            ORG, file_id, auth=auth, db=MagicMock()
        )
    assert lookup.call_args.args[1:] == (
        ORG,
        f"/files/form_attachments/{ORG}/staged/{file_id}",
    )


# ---- generated documents ----------------------------------------------------


def _generated(auth, entity_type, *, found=True, file_path="generated_docs/x/a.pdf"):
    doc = SimpleNamespace(
        organization_id=ORG if found else OTHER_ORG,
        entity_type=entity_type,
        file_path=file_path,
        document_number="OFFER-1",
    )
    db = MagicMock()
    db.get.return_value = doc
    with patch.object(
        files_api, "_stream_s3_file", return_value=StreamingResponse(iter([b""]))
    ):
        return files_api.download_generated_document(uuid.uuid4(), auth=auth, db=db)


@pytest.mark.parametrize(
    "entity_type,right,wrong",
    [
        ("JOB_OFFER", FakeAuth(**HR), FakeAuth()),
        ("EMPLOYEE", FakeAuth(**HR), FakeAuth(modules={"finance"})),
        (
            "DISCIPLINE_CASE",
            FakeAuth(perms={"discipline:access", "discipline:cases:read"}),
            FakeAuth(perms={"discipline:access"}),
        ),
        ("INVOICE", FakeAuth(admin=True), FakeAuth(**HR)),
    ],
)
def test_generated_document_permission_by_owner_type(entity_type, right, wrong):
    assert isinstance(_generated(right, entity_type), StreamingResponse)
    _refused(lambda: _generated(wrong, entity_type))


def test_generated_document_other_organisation_or_no_file_is_refused():
    _refused(lambda: _generated(FakeAuth(admin=True), "JOB_OFFER", found=False))
    _refused(lambda: _generated(FakeAuth(admin=True), "JOB_OFFER", file_path=""))


def test_legacy_generated_route_resolves_the_document_and_checks_it():
    auth = FakeAuth(**HR)
    doc = SimpleNamespace(
        document_id=uuid.uuid4(),
        entity_type="JOB_OFFER",
        file_path=f"generated_docs/{ORG}/a.pdf",
        document_number="O-1",
    )
    with (
        patch.object(file_access, "generated_document_for_path", return_value=doc),
        patch.object(
            files_api, "_stream_s3_file", return_value=StreamingResponse(iter([b""]))
        ),
    ):
        ok = files_api.legacy_download_generated(
            ORG, "a.pdf", auth=auth, db=MagicMock()
        )
        assert isinstance(ok, StreamingResponse)
        _refused(
            lambda: files_api.legacy_download_generated(
                ORG, "a.pdf", auth=FakeAuth(), db=MagicMock()
            )
        )
        _refused(
            lambda: files_api.legacy_download_generated(
                OTHER_ORG, "a.pdf", auth=auth, db=MagicMock()
            )
        )
    with patch.object(file_access, "generated_document_for_path", return_value=None):
        _refused(
            lambda: files_api.legacy_download_generated(
                ORG, "a.pdf", auth=FakeAuth(admin=True), db=MagicMock()
            )
        )


# ---- structure ---------------------------------------------------------------


def test_each_download_route_looks_up_its_owner():
    # Every in-scope handler takes the signed-in context, not a bare org id.
    import inspect

    for fn in (
        files_api.download_resume,
        files_api.download_resume_by_id,
        files_api.download_generated_document,
        files_api.download_attachment,
        files_api.download_staged_form_attachment,
        files_api.legacy_download_resume,
        files_api.legacy_download_generated,
    ):
        assert "auth" in inspect.signature(fn).parameters, fn.__name__
        assert "organization_id" not in inspect.signature(fn).parameters, fn.__name__


def test_refusal_log_never_holds_typed_text(caplog):
    auth = FakeAuth(modules={"people"})
    typed = "Some Person offer letter.pdf"
    with (
        patch.object(file_access, "generated_document_for_path", return_value=None),
        caplog.at_level(logging.WARNING),
    ):
        _refused(
            lambda: files_api.legacy_download_generated(
                ORG, typed, auth=auth, db=MagicMock()
            )
        )
        _refused(
            lambda: files_api.download_attachment(
                "Some Person scan", auth=auth, db=MagicMock()
            )
        )
        _refused(
            lambda: files_api.download_resume_by_id(
                "Some Person cv", auth=FakeAuth(), db=MagicMock()
            )
        )
    assert "Some Person" not in caplog.text
    assert "offer letter" not in caplog.text
    assert "id=not-an-id" in caplog.text
