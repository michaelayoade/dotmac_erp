"""Self-service expense form: failures redirect and leave nothing staged."""

from __future__ import annotations

from datetime import date
from io import BytesIO
from unittest.mock import MagicMock, patch

import pytest
from starlette.datastructures import Headers, UploadFile

from app.services.file_upload import (
    FileStorageError,
    FileTooLargeError,
    InvalidContentTypeError,
)
from app.services.people.self_service_web import SelfServiceWebService

STAGE = "app.services.expense.receipt_files.stage_receipt"


def _make_auth():
    auth = MagicMock()
    auth.organization_id = "00000000-0000-0000-0000-000000000001"
    auth.person_id = "00000000-0000-0000-0000-000000000002"
    return auth


def _pdf(name):
    return UploadFile(
        filename=name,
        file=BytesIO(b"%PDF-1.7 test"),
        headers=Headers({"content-type": "application/pdf"}),
    )


def _create(svc, db, receipt_files):
    return svc.expense_claim_create_response(
        _make_auth(),
        db,
        claim_date=date(2026, 2, 17),
        purpose="Test",
        expense_date=date(2026, 2, 17),
        items=[
            {
                "category_id": "00000000-0000-0000-0000-000000000010",
                "description": "Test",
                "claimed_amount": "12.34",
            }
        ],
        recipient_bank_code="001",
        recipient_account_number="1234567890",
        requested_approver_id="00000000-0000-0000-0000-000000000020",
        receipt_files=receipt_files,
    )


def _run(db, receipt_files, stage_side_effect):
    svc = SelfServiceWebService()
    with (
        patch.object(
            svc, "_get_employee_id", return_value="00000000-0000-0000-0000-000000000003"
        ),
        patch(STAGE, side_effect=stage_side_effect) as stage,
        patch("app.services.people.self_service_web.ExpenseService") as expense_service,
    ):
        response = _create(svc, db, receipt_files)
    return response, stage, expense_service


def test_invalid_receipt_type_redirects_with_message_and_stages_nothing():
    db = MagicMock()
    upload = UploadFile(
        filename="receipt.docx",
        file=BytesIO(b"PK\x03\x04..."),
        headers=Headers({"content-type": "application/msword"}),
    )

    response, stage, expense_service = _run(
        db, [upload], InvalidContentTypeError("Content type not allowed.")
    )

    assert response.status_code == 303
    assert response.headers["location"].startswith("/people/self/expenses?error=")
    assert "not+allowed" in response.headers["location"]
    db.rollback.assert_called_once()
    db.commit.assert_not_called()
    expense_service.assert_not_called()


def test_failure_part_way_rolls_back_staged_files_and_creates_no_claim():
    db = MagicMock()
    staged = MagicMock()
    staged.id = "11111111-1111-1111-1111-111111111111"

    response, stage, expense_service = _run(
        db,
        [_pdf("r1.pdf"), _pdf("r2.pdf")],
        [staged, FileTooLargeError("File too large")],
    )

    assert stage.call_count == 2
    assert response.status_code == 303
    assert response.headers["location"].startswith("/people/self/expenses?error=")
    # The first file's tenant record is in the same transaction: rolled back,
    # never committed, and no claim was created.
    db.rollback.assert_called_once()
    db.commit.assert_not_called()
    expense_service.assert_not_called()


def test_storage_outage_redirects_without_leaking_detail():
    db = MagicMock()

    response, _, expense_service = _run(
        db, [_pdf("r1.pdf")], FileStorageError("bucket-internal-detail down")
    )

    assert response.status_code == 303
    assert "bucket-internal-detail" not in response.headers["location"]
    assert "unavailable" in response.headers["location"]
    db.rollback.assert_called_once()
    expense_service.assert_not_called()


def test_claim_creation_failure_after_staging_rolls_back_and_raises():
    db = MagicMock()
    staged = MagicMock()
    staged.id = "11111111-1111-1111-1111-111111111111"
    svc = SelfServiceWebService()
    with (
        patch.object(
            svc, "_get_employee_id", return_value="00000000-0000-0000-0000-000000000003"
        ),
        patch.object(svc, "_validate_expense_approver_selection"),
        patch(STAGE, return_value=staged),
        patch("app.services.people.self_service_web.ExpenseService") as expense_service,
    ):
        expense_service.return_value.create_claim.side_effect = RuntimeError("boom")
        with pytest.raises(RuntimeError):
            _create(svc, db, [_pdf("r1.pdf")])

    db.rollback.assert_called_once()
    db.commit.assert_not_called()
