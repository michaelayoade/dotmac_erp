"""A receipt uploaded on the self-service form opens in the download handler.

Stores are faked at the dotmac-files seam only; the form and the real
``claim_receipt_response`` handler run unmodified, so a receipt_url the
handler cannot open (the old ``expense_receipts/...`` key) fails here.
"""

from __future__ import annotations

import json
from urllib.parse import unquote
from datetime import date
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

import pytest
from dotmac_files import FileError
from fastapi.responses import RedirectResponse, StreamingResponse
from starlette.datastructures import Headers, UploadFile

from app.services.expense.web import ExpenseClaimsWebService
from app.services.file_upload import FileUploadError
from app.services.people.self_service_web import SelfServiceWebService

ORG = UUID("00000000-0000-0000-0000-000000000001")
OTHER_ORG = UUID("00000000-0000-0000-0000-000000000099")
STAGE = "app.services.expense.receipt_files.stage_receipt"


class FakeStore:
    """In-memory stand-in for staged tenant files."""

    def __init__(self):
        self.files: dict[UUID, tuple[UUID, bytes, str]] = {}

    def stage(self, db, org_id, *, file_data, content_type, original_filename):
        if content_type not in ("application/pdf", "image/png"):
            raise FileUploadError("File type not allowed")
        file_id = uuid4()
        self.files[file_id] = (org_id, file_data, original_filename)
        return SimpleNamespace(id=file_id)

    def download_target(self, db, *, scope, file_id):
        record = self.files.get(file_id)
        if record is None or record[0] != scope.tenant_id:
            raise FileError("not found")
        return SimpleNamespace(
            original_filename=record[2],
            detected_media_type="application/pdf",
            size_bytes=len(record[1]),
            data=record[1],
        )

    def open_object(self, provider, *, target):
        readable = MagicMock()
        readable.__enter__.return_value = readable
        readable.__exit__.return_value = False
        readable.read.side_effect = [target.data, b""]
        return readable


def _upload(name, data=b"%PDF-1.7 body", ctype="application/pdf"):
    return UploadFile(
        filename=name, file=BytesIO(data), headers=Headers({"content-type": ctype})
    )


def _submit_form(store, uploads, n_items=1):
    """Run the real form; return the items handed to create_claim."""
    svc = SelfServiceWebService()
    auth = MagicMock()
    auth.organization_id = str(ORG)
    auth.person_id = str(uuid4())
    db = MagicMock()
    items = [
        {
            "category_id": str(uuid4()),
            "description": f"line {i}",
            "claimed_amount": "10.00",
        }
        for i in range(n_items)
    ]
    with (
        patch.object(svc, "_get_employee_id", return_value=uuid4()),
        patch.object(svc, "_validate_expense_approver_selection"),
        patch(STAGE, side_effect=store.stage),
        patch("app.services.people.self_service_web.ExpenseService") as expense_service,
    ):
        response = svc.expense_claim_create_response(
            auth,
            db,
            claim_date=date(2026, 2, 17),
            purpose="Test",
            expense_date=date(2026, 2, 17),
            items=items,
            receipt_files=uploads,
        )
    created = expense_service.return_value.create_claim
    return response, created, db


def _open(store, receipt_url, org_id, *, index=0, claim_org=ORG, other_owner=False):
    item = MagicMock()
    item.receipt_url = receipt_url
    db = MagicMock()
    statements = []

    def scalar(stmt):
        statements.append(stmt)
        return item if org_id == claim_org else None

    db.scalar.side_effect = scalar
    auth = MagicMock()
    auth.organization_id = str(org_id)
    with (
        patch(
            "app.services.storage.get_dotmac_files_provider", return_value=MagicMock()
        ),
        patch("dotmac_files.download_target", side_effect=store.download_target),
        patch("dotmac_files.open_object", side_effect=store.open_object),
        patch(
            "app.services.file_access.file_has_other_owner", return_value=other_owner
        ),
    ):
        response = ExpenseClaimsWebService.claim_receipt_response(
            claim_id=str(uuid4()),
            item_id=str(uuid4()),
            auth=auth,
            db=db,
            index=index,
        )
    return response, statements


def _body(response):
    import asyncio

    async def collect():
        return b"".join([chunk async for chunk in response.body_iterator])

    return asyncio.run(collect())


def test_uploaded_receipt_opens_through_download_handler():
    store = FakeStore()
    response, created, db = _submit_form(store, [_upload("a.pdf", b"%PDF-A")])
    assert response.status_code == 303
    items = created.call_args.kwargs["items"]
    receipt_url = items[0]["receipt_url"]
    assert "expense_receipts" not in receipt_url
    assert UUID(receipt_url) in store.files

    opened, _ = _open(store, receipt_url, ORG)

    assert isinstance(opened, StreamingResponse)
    assert _body(opened) == b"%PDF-A"
    db.commit.assert_called_once()


def test_several_files_each_open_by_index():
    store = FakeStore()
    _, created, _ = _submit_form(
        store, [_upload("a.pdf", b"%PDF-A"), _upload("b.pdf", b"%PDF-B")]
    )
    receipt_url = created.call_args.kwargs["items"][0]["receipt_url"]
    entries = json.loads(receipt_url)
    assert len(entries) == 2

    first, _ = _open(store, receipt_url, ORG, index=0)
    second, _ = _open(store, receipt_url, ORG, index=1)

    assert _body(first) == b"%PDF-A"
    assert _body(second) == b"%PDF-B"


def test_several_lines_share_the_one_stored_file_per_upload():
    # The files plane keys a record by file id, not by claim line, and
    # fleet reimbursements already share one staged id across lines; the
    # form stages each upload once and every line references it.
    store = FakeStore()
    _, created, _ = _submit_form(store, [_upload("a.pdf", b"%PDF-A")], n_items=3)
    items = created.call_args.kwargs["items"]
    assert len(items) == 3
    assert len({i["receipt_url"] for i in items}) == 1
    assert len(store.files) == 1
    for index in range(3):
        opened, _ = _open(store, items[index]["receipt_url"], ORG)
        assert _body(opened) == b"%PDF-A"


def test_bad_file_type_leaves_nothing_behind():
    store = FakeStore()
    response, created, db = _submit_form(
        store, [_upload("a.exe", b"MZ", "application/x-msdownload")]
    )
    assert response.status_code == 303
    assert response.headers["location"].startswith("/people/self/expenses?error=")
    assert store.files == {}
    created.assert_not_called()
    db.commit.assert_not_called()


def test_other_organisation_cannot_open_the_receipt():
    store = FakeStore()
    _, created, _ = _submit_form(store, [_upload("a.pdf")])
    receipt_url = created.call_args.kwargs["items"][0]["receipt_url"]

    # Same claim queried from another organisation: the handler's query
    # filters on the claim's organisation, so no row comes back.
    opened, statements = _open(store, receipt_url, OTHER_ORG, claim_org=ORG)
    assert isinstance(opened, RedirectResponse)
    assert "Receipt+not+found" in opened.headers["location"]
    assert "expense_claim.organization_id" in str(statements[0])

    # Even if a row were wrongly returned, the files plane refuses a file
    # staged for a different tenant.
    leaked, _ = _open(store, receipt_url, OTHER_ORG, claim_org=OTHER_ORG)
    assert isinstance(leaked, RedirectResponse)
    assert "Receipt+not+found" in leaked.headers["location"]


def _disposition(upload_name):
    store = FakeStore()
    _, created, _ = _submit_form(store, [_upload(upload_name)])
    receipt_url = created.call_args.kwargs["items"][0]["receipt_url"]
    opened, _ = _open(store, receipt_url, ORG)
    assert isinstance(opened, StreamingResponse)
    return opened.headers["content-disposition"]


@pytest.mark.parametrize(
    "name",
    [
        "receipt.pdf",
        "Screenshot 2026-12-19 at 2.15.00\u202fPM.png",  # Mac: narrow no-break space
        "Receipt \u2013 fuel.pdf",  # long dash
        "\u20a65000.jpg",  # naira sign
        'a"b\\c\r\nd.pdf',  # quotes, backslash, CR/LF
    ],
)
def test_receipt_opens_for_any_stored_file_name(name):
    header = _disposition(name)

    header.encode("latin-1")  # the header stays Latin-1 safe
    plain, _, extended = header.partition("; filename*=UTF-8''")
    assert plain.startswith('inline; filename="') and plain.endswith('"')
    plain_name = plain[len('inline; filename="') : -1]
    assert plain_name.isascii() and plain_name.isprintable()
    assert not any(c in plain_name for c in '"\\\r\n')
    assert unquote(extended) == name  # the real name is kept, percent-encoded
    assert "\r" not in header and "\n" not in header


def test_plain_name_is_unchanged_for_an_ordinary_file():
    assert _disposition("receipt.pdf") == (
        "inline; filename=\"receipt.pdf\"; filename*=UTF-8''receipt.pdf"
    )
