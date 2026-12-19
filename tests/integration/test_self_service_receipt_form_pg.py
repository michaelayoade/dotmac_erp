"""Self-service expense form against real PostgreSQL (receipts on dotmac-files).

Storage is faked at ``prepare_upload`` only: the tenant file record, the claim,
the commit/rollback and the real download handler's ``download_target`` all run
on the integration database. Requires the integration lane (PostgreSQL).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import date
from decimal import Decimal
from io import BytesIO
from unittest.mock import MagicMock, patch

import pytest
from dotmac_files import PreparedFile, TenantStoredFile
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from starlette.datastructures import Headers, UploadFile

from app.db.session_context import prime_tenant_context
from app.models.expense.expense_claim import (
    ExpenseCategory,
    ExpenseClaim,
    ExpenseClaimItem,
)
from app.models.people.hr.employee import Employee, EmployeeStatus
from app.models.person import Person
from app.services.expense.web import ExpenseClaimsWebService
from app.services.people.self_service_web import ExpenseService, SelfServiceWebService

pytestmark = pytest.mark.integration

PREPARE = "app.services.expense.receipt_files.prepare_upload"


def _fake_prepare(store: dict):
    def prepare(provider, *, scope, original_filename, chunks, **_):
        data = b"".join(chunks)
        file_id = uuid.uuid4()
        store[file_id] = data
        return PreparedFile(
            id=file_id,
            scope=scope,
            provider_code="erp_s3",
            storage_key=f"tenants/{scope.tenant_id}/files/{file_id}",
            original_filename=original_filename,
            size_bytes=len(data),
            declared_media_type="application/pdf",
            detected_media_type="application/pdf",
            checksum_sha256="sha256:" + "a" * 64,
        )

    return prepare


@pytest.fixture
def form_setup(db, org_id):
    prime_tenant_context(db, org_id)
    person = Person(
        organization_id=org_id,
        first_name="Synthetic",
        last_name="Employee",
        email=f"{uuid.uuid4()}@example.test",
    )
    employee = Employee(
        organization_id=org_id,
        person=person,
        employee_code=uuid.uuid4().hex[:20],
        date_of_joining=date(2026, 1, 1),
        status=EmployeeStatus.ACTIVE,
    )
    category = ExpenseCategory(
        category_id=uuid.uuid4(),
        organization_id=org_id,
        category_code="FUEL",
        category_name="Fuel",
        requires_receipt=False,
        is_active=True,
        max_amount_per_claim=Decimal("100.00"),
    )
    db.add_all([person, employee, category])
    # Commit so the form's rollback cannot discard the fixtures.
    db.commit()
    auth = MagicMock()
    auth.organization_id = str(org_id)
    auth.person_id = str(person.id)
    return auth, category


def _form(db, auth, category, amount, store):
    upload = UploadFile(
        filename="r.pdf",
        file=BytesIO(b"%PDF-1.7 body"),
        headers=Headers({"content-type": "application/pdf"}),
    )
    with (
        patch(PREPARE, side_effect=_fake_prepare(store)),
        patch(
            "app.services.expense.receipt_files.get_dotmac_files_provider",
            return_value=MagicMock(),
        ),
        patch.object(ExpenseService, "_next_claim_number", return_value="EXP-PG-1"),
        # Approver roles and permissions are not under test here.
        patch.object(
            SelfServiceWebService, "_is_active_expense_approver", return_value=True
        ),
    ):
        return SelfServiceWebService().expense_claim_create_response(
            auth,
            db,
            claim_date=date(2026, 2, 17),
            purpose="PG test",
            expense_date=date(2026, 2, 17),
            items=[
                {
                    "category_id": str(category.category_id),
                    "description": "Fuel",
                    "claimed_amount": amount,
                }
            ],
            receipt_files=[upload],
        )


def _stored_files(db, org_id) -> int:
    return db.scalar(
        select(func.count())
        .select_from(TenantStoredFile)
        .where(TenantStoredFile.tenant_id == org_id)
    )


def test_form_saves_claim_and_receipt_opens(db, org_id, form_setup):
    auth, category = form_setup
    store: dict = {}

    response = _form(db, auth, category, "50.00", store)

    assert response.status_code == 303
    assert response.headers["location"] == "/people/self/expenses"
    item = db.scalar(
        select(ExpenseClaimItem).where(ExpenseClaimItem.organization_id == org_id)
    )
    file_id = uuid.UUID(item.receipt_url)  # a bare file id, not a legacy key
    assert _stored_files(db, org_id) == 1

    def open_object(provider, *, target):
        readable = MagicMock()
        readable.__enter__.return_value = readable
        readable.__exit__.return_value = False
        readable.read.side_effect = [store[file_id], b""]
        return readable

    with (
        patch("app.services.storage.get_dotmac_files_provider", return_value=None),
        patch("dotmac_files.open_object", side_effect=open_object),
    ):
        opened = ExpenseClaimsWebService.claim_receipt_response(
            claim_id=str(item.claim_id),
            item_id=str(item.item_id),
            auth=auth,
            db=db,
        )

    assert isinstance(opened, StreamingResponse)

    async def collect():
        return b"".join([c async for c in opened.body_iterator])

    assert asyncio.run(collect()) == b"%PDF-1.7 body"


def test_claim_failing_after_upload_leaves_no_file_record(db, org_id, form_setup):
    auth, category = form_setup
    store: dict = {}
    before = _stored_files(db, org_id)

    # 500.00 exceeds the category limit, so create_claim refuses after the
    # receipt was staged in the same transaction.
    with pytest.raises(Exception, match="exceeds category limit"):
        _form(db, auth, category, "500.00", store)

    assert len(store) == 1  # the object was written ...
    assert _stored_files(db, org_id) == before  # ... but no file record remains
    assert (
        db.scalar(
            select(func.count())
            .select_from(ExpenseClaim)
            .where(ExpenseClaim.organization_id == org_id)
        )
        == 0
    )
