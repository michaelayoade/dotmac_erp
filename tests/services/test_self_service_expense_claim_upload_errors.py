"""Self-service expense form: failures redirect and leave nothing staged."""

from __future__ import annotations

import logging
from datetime import date
from io import BytesIO
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
import urllib3.exceptions
from fastapi import HTTPException
from minio.error import MinioException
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


def _create(svc, db, receipt_files, receipt_url=None):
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
        receipt_url=receipt_url,
    )


def _run(db, receipt_files, stage_side_effect, receipt_url=None):
    svc = SelfServiceWebService()
    with (
        patch.object(
            svc, "_get_employee_id", return_value="00000000-0000-0000-0000-000000000003"
        ),
        patch.object(svc, "_validate_expense_approver_selection"),
        patch(STAGE, side_effect=stage_side_effect) as stage,
        patch("app.services.people.self_service_web.ExpenseService") as expense_service,
    ):
        response = _create(svc, db, receipt_files, receipt_url)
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
    assert "not%20allowed" in response.headers["location"]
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


@pytest.mark.parametrize(
    "error",
    [
        FileStorageError("host-secret-detail"),
        ConnectionError("host-secret-detail"),
        OSError("host-secret-detail"),
        urllib3.exceptions.HTTPError("host-secret-detail"),
        MinioException("host-secret-detail"),
    ],
    ids=lambda e: type(e).__name__,
)
def test_each_storage_error_type_is_reported_as_storage_unavailable(error, caplog):
    db = MagicMock()
    with caplog.at_level(logging.ERROR):
        response, _, expense_service = _run(db, [_pdf("r1.pdf")], error)

    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("/people/self/expenses?error=")
    assert "unavailable" in location
    assert "host-secret-detail" not in location
    # Only the error type is logged, never its text.
    assert type(error).__name__ in caplog.text
    assert "host-secret-detail" not in caplog.text
    db.rollback.assert_called_once()
    db.commit.assert_not_called()
    expense_service.assert_not_called()


@pytest.mark.parametrize("error", [TypeError("bug"), KeyError("bug"), ValueError("x")])
def test_programming_error_is_raised_not_reported_as_storage(error):
    db = MagicMock()
    svc = SelfServiceWebService()
    with (
        patch.object(
            svc, "_get_employee_id", return_value="00000000-0000-0000-0000-000000000003"
        ),
        patch.object(svc, "_validate_expense_approver_selection"),
        patch(STAGE, side_effect=error),
        patch("app.services.people.self_service_web.ExpenseService") as expense_service,
        pytest.raises(type(error)),
    ):
        _create(svc, db, [_pdf("r1.pdf")])

    db.rollback.assert_called_once()
    db.commit.assert_not_called()
    expense_service.assert_not_called()


def test_refused_approver_is_checked_before_any_upload():
    db = MagicMock()
    svc = SelfServiceWebService()
    with (
        patch.object(
            svc, "_get_employee_id", return_value="00000000-0000-0000-0000-000000000003"
        ),
        patch.object(
            svc,
            "_validate_expense_approver_selection",
            side_effect=HTTPException(status_code=400, detail="bad approver"),
        ),
        patch(STAGE) as stage,
        patch("app.services.people.self_service_web.ExpenseService") as expense_service,
        pytest.raises(HTTPException),
    ):
        _create(svc, db, [_pdf("r1.pdf")])

    stage.assert_not_called()
    expense_service.assert_not_called()


def test_invalid_amount_is_checked_before_any_upload():
    db = MagicMock()
    svc = SelfServiceWebService()
    with (
        patch.object(
            svc, "_get_employee_id", return_value="00000000-0000-0000-0000-000000000003"
        ),
        patch(STAGE) as stage,
        pytest.raises(HTTPException),
    ):
        svc.expense_claim_create_response(
            _make_auth(),
            db,
            claim_date=date(2026, 2, 17),
            purpose="Test",
            expense_date=date(2026, 2, 17),
            items=[
                {
                    "category_id": "00000000-0000-0000-0000-000000000010",
                    "description": "Test",
                    "claimed_amount": "not-a-number",
                }
            ],
            receipt_files=[_pdf("r1.pdf")],
        )

    stage.assert_not_called()


def test_too_many_files_are_refused_before_any_upload():
    db = MagicMock()

    # 12 ids fit in 500 characters; 13 do not.
    response, stage, expense_service = _run(
        db, [_pdf(f"r{i}.pdf") for i in range(13)], []
    )

    stage.assert_not_called()
    assert response.status_code == 303
    assert "Too+many+receipts" in response.headers["location"].replace("%20", "+")
    db.commit.assert_not_called()
    expense_service.assert_not_called()


def test_long_pasted_link_gets_its_own_message_before_any_upload():
    db = MagicMock()
    link = "https://example.test/" + "a" * 500

    for files in ([], [_pdf("r1.pdf")]):
        response, stage, expense_service = _run(db, files, [], receipt_url=link)

        stage.assert_not_called()
        location = response.headers["location"].replace("%20", "+")
        assert "link+is+too+long" in location
        assert "Too+many" not in location
        expense_service.assert_not_called()


def test_twelve_files_still_fit_in_the_column():
    db = MagicMock()

    def staged(*args, **kwargs):
        prepared = MagicMock()
        prepared.id = uuid4()
        return prepared

    response, stage, expense_service = _run(
        db, [_pdf(f"r{i}.pdf") for i in range(12)], staged
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/people/self/expenses"
    items = expense_service.return_value.create_claim.call_args.kwargs["items"]
    assert len(items[0]["receipt_url"]) <= 500
    db.commit.assert_called_once()
