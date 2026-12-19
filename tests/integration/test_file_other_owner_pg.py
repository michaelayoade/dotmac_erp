"""file_has_other_owner, once per source, and receipt downloads (PostgreSQL)."""

from __future__ import annotations

import datetime as dt
import decimal
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import sqlalchemy as sa
from sqlalchemy import text

from app.models.finance.common.attachment import Attachment, AttachmentCategory
from app.models.finance.core_org.organization import Organization
from app.models.fleet.vehicle_document import VehicleDocument
from app.models.forms.form import DynamicFormAnswer, DynamicFormSubmission
from app.models.help.models import HelpArticleOverride
from app.models.people.discipline.case_document import CaseDocument
from app.models.people.discipline.case_document import DocumentType as CaseDocumentType
from app.models.people.hr.employee_extended import EmployeeDocument
from app.models.people.hr.handbook import HRDocument
from app.models.people.hr.info_change_request import EmployeeInfoChangeRequest
from app.models.people.recruit.job_applicant import JobApplicant
from app.models.support.attachment import TicketAttachment
from app.services import file_access

pytestmark = pytest.mark.integration


def _fill(model, **given):
    """Build a row with every required column set from its type."""
    values = dict(given)
    for column in sa.inspect(model).columns:
        if column.key in values or column.nullable:
            continue
        if column.default is not None or column.server_default is not None:
            continue
        kind = column.type
        if isinstance(kind, sa.Enum):
            values[column.key] = (
                kind.enum_class(next(iter(kind.enum_class)))
                if kind.enum_class
                else kind.enums[0]
            )
        elif isinstance(kind, sa.Boolean):
            values[column.key] = False
        elif isinstance(kind, sa.DateTime):
            values[column.key] = dt.datetime(2026, 1, 1)
        elif isinstance(kind, sa.Date):
            values[column.key] = dt.date(2026, 1, 1)
        elif isinstance(kind, (sa.Integer, sa.BigInteger)):
            values[column.key] = 1
        elif isinstance(kind, sa.Numeric):
            values[column.key] = decimal.Decimal("1")
        elif isinstance(kind, sa.JSON) or "JSON" in type(kind).__name__:
            values[column.key] = {}
        elif "UUID" in type(kind).__name__.upper():
            values[column.key] = uuid.uuid4()
        else:
            values[column.key] = "x"
    return model(**values)


@pytest.fixture
def orgs(db):
    db.execute(text("SET LOCAL session_replication_role = 'replica'"))
    ids = []
    for name in ("A", "B"):
        org = Organization(
            organization_code=f"OW-{uuid.uuid4().hex[:8].upper()}",
            legal_name=f"Org {name}",
            functional_currency_code="USD",
            presentation_currency_code="USD",
            fiscal_year_end_month=12,
            fiscal_year_end_day=31,
            is_active=True,
        )
        db.add(org)
        db.flush()
        ids.append(org.organization_id)
    return ids


def _key(org, fid):
    return f"tenants/{org}/files/{fid}"


SOURCES = {
    "employee_document": lambda o, f: _fill(
        EmployeeDocument, organization_id=o, file_path=_key(o, f)
    ),
    "info_change": lambda o, f: _fill(
        EmployeeInfoChangeRequest,
        organization_id=o,
        pending_document_path=_key(o, f),
    ),
    # hr.document_type is created by two migrations; only the values both
    # define are safe to insert.
    "case_document": lambda o, f: _fill(
        CaseDocument, file_path=_key(o, f), document_type=CaseDocumentType.OTHER
    ),
    "hr_document": lambda o, f: _fill(
        HRDocument, organization_id=o, file_path=_key(o, f)
    ),
    "vehicle_document": lambda o, f: _fill(
        VehicleDocument, organization_id=o, file_path=_key(o, f)
    ),
    "ticket_attachment": lambda o, f: _fill(TicketAttachment, storage_path=_key(o, f)),
    "help_override": lambda o, f: _fill(HelpArticleOverride, file_path=_key(o, f)),
    "attachment_other_type": lambda o, f: _fill(
        Attachment,
        organization_id=o,
        entity_type="SUPPLIER_INVOICE",
        file_path=_key(o, f),
        category=AttachmentCategory.OTHER,
    ),
    "resume_link": lambda o, f: _fill(
        JobApplicant, organization_id=o, resume_url=f"/files/resumes/{f}"
    ),
}


@pytest.mark.parametrize("source", sorted(SOURCES))
def test_other_owner_is_found_per_source(db, orgs, source):
    org_a, org_b = orgs
    file_id = uuid.uuid4()
    assert file_access.file_has_other_owner(db, org_a, file_id) is False
    db.add(SOURCES[source](org_a, file_id))
    db.flush()
    assert file_access.file_has_other_owner(db, org_a, file_id) is True
    # a different file id is unaffected
    assert file_access.file_has_other_owner(db, org_a, uuid.uuid4()) is False


def test_form_answer_is_an_other_owner_in_its_organisation_only(db, orgs):
    org_a, org_b = orgs
    file_id = uuid.uuid4()
    submission = _fill(DynamicFormSubmission, organization_id=org_a)
    db.add(submission)
    db.flush()
    db.add(
        _fill(
            DynamicFormAnswer,
            submission_id=submission.submission_id,
            file_url=f"/files/form_attachments/{org_a}/staged/{file_id}",
        )
    )
    db.flush()
    assert file_access.file_has_other_owner(db, org_a, file_id) is True
    assert file_access.file_has_other_owner(db, org_b, file_id) is False


def test_an_expense_receipt_attachment_is_not_another_owner(db, orgs):
    org_a, _ = orgs
    file_id = uuid.uuid4()
    db.add(
        _fill(
            Attachment,
            organization_id=org_a,
            entity_type="EXPENSE_CLAIM_ITEM",
            file_path=_key(org_a, file_id),
            category=AttachmentCategory.RECEIPT,
        )
    )
    db.flush()
    assert file_access.file_has_other_owner(db, org_a, file_id) is False


def test_receipt_page_opens_only_receipts(db, orgs):
    from app.models.expense import ExpenseClaim, ExpenseClaimItem
    from app.services.expense.web import ExpenseClaimsWebService

    org_a, _ = orgs
    staff_file, plain_file = uuid.uuid4(), uuid.uuid4()
    db.add(
        _fill(
            EmployeeDocument, organization_id=org_a, file_path=_key(org_a, staff_file)
        )
    )
    claim = _fill(ExpenseClaim, organization_id=org_a, employee_id=uuid.uuid4())
    db.add(claim)
    db.flush()
    items = {}
    for name, fid in (("staff", staff_file), ("plain", plain_file)):
        item = _fill(
            ExpenseClaimItem,
            organization_id=org_a,
            claim_id=claim.claim_id,
            receipt_url=str(fid),
        )
        db.add(item)
        items[name] = item
    db.flush()

    target = SimpleNamespace(
        original_filename="r.pdf", detected_media_type="application/pdf", size_bytes=4
    )
    readable = MagicMock()
    readable.__enter__.return_value = readable
    readable.__exit__.return_value = False
    readable.read.side_effect = [b"%PDF", b""]
    auth = SimpleNamespace(organization_id=str(org_a))

    def call(item):
        with (
            patch("app.services.storage.get_dotmac_files_provider"),
            patch("dotmac_files.download_target", return_value=target),
            patch("dotmac_files.open_object", return_value=readable),
        ):
            return ExpenseClaimsWebService.claim_receipt_response(
                str(claim.claim_id), str(item.item_id), auth, db
            )

    refused = call(items["staff"])
    assert refused.status_code == 303
    assert "Receipt+not+found" in refused.headers["location"]
    opened = call(items["plain"])
    assert opened.status_code == 200
