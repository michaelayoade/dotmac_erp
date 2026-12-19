"""Who may open a stored file: owner record and permission lookups.

Owner and permission only. This module never opens or deletes stored
objects (it must not import the storage provider).

Rule for every route that serves a stored file:

1. find the record that owns the file, in the user's organisation;
2. check that the record belongs to the route;
3. check the permission that the record's own page uses;
4. only then open the file.

Every refusal gives the same answer, 404 "File not found".
"""

from __future__ import annotations

import logging
import re
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

NOT_FOUND = "File not found"

# Refusal reasons (the only values that reach the log).
NO_RECORD = "no_record"
NOT_PERMITTED = "not_permitted"
WRONG_OWNER = "wrong_owner"
UNKNOWN_TYPE = "unknown_type"
MISSING = "missing"

#: Attachment ``entity_type`` -> how the owner's own page is guarded.
#: ("perm", key) one permission; ("module", name) module access;
#: ("fleet", prefix) fleet module and a read/manage permission of that area;
#: ("expense",) expense or finance module, not technician.
ATTACHMENT_RULES: dict[str, tuple[str, ...]] = {
    "SUPPLIER_INVOICE": ("perm", "ap:invoices:read"),
    "SUPPLIER_PAYMENT": ("perm", "ap:payments:read"),
    "PURCHASE_ORDER": ("perm", "ap:purchase_orders:read"),
    "GOODS_RECEIPT": ("perm", "ap:goods_receipts:read"),
    "SUPPLIER": ("perm", "ap:suppliers:read"),
    "CUSTOMER_INVOICE": ("module", "finance"),
    "CUSTOMER_PAYMENT": ("module", "finance"),
    "CREDIT_NOTE": ("module", "finance"),
    "CUSTOMER": ("module", "finance"),
    "INVENTORY_RETURN": ("module", "inventory"),
    "FLEET_FUEL_LOG": ("fleet", "fleet:fuel"),
    "FLEET_MAINTENANCE": ("fleet", "fleet:maintenance"),
    "FLEET_INCIDENT": ("fleet", "fleet:incidents"),
    "EXPENSE_CLAIM_ITEM": ("expense",),
    "PROJECT": ("module", "projects"),
    "TASK": ("module", "projects"),
}


def _log_ref(ref: object) -> str:
    """Only a valid id is logged; typed text from an address never is."""
    try:
        return str(UUID(str(ref)))
    except (ValueError, TypeError, AttributeError):
        return "not-an-id"


def refuse(route: str, auth: Any, ref: object, reason: str) -> HTTPException:
    """Log the refusal (no names, no link text) and build the one 404."""
    logger.warning(
        "file download refused route=%s user=%s org=%s id=%s reason=%s",
        route,
        getattr(auth, "person_id", None),
        getattr(auth, "organization_id", None),
        _log_ref(ref),
        reason,
    )
    return HTTPException(status_code=404, detail=NOT_FOUND)


def has_hr_access(auth: Any) -> bool:
    return bool(auth.has_module_access("people"))


def can_read_discipline(auth: Any) -> bool:
    """Same test as ``require_discipline_cases_read``."""
    if not (
        auth.is_admin
        or auth.has_permission("discipline:access")
        or auth.has_module_access("people")
    ):
        return False
    return bool(
        auth.is_admin
        or auth.has_module_access("people")
        or auth.has_permission("discipline:cases:read")
    )


def attachment_access(auth: Any, entity_type: str | None) -> str | None:
    """None when the user may open it, else the refusal reason."""
    rule = ATTACHMENT_RULES.get(entity_type or "")
    if rule is None:
        # Unknown owner type: administrators only, so support can look into it.
        return None if auth.is_admin else UNKNOWN_TYPE
    kind = rule[0]
    if kind == "perm":
        ok = auth.has_permission(rule[1])
    elif kind == "module":
        ok = auth.has_module_access(rule[1])
    elif kind == "fleet":
        ok = auth.has_module_access("fleet") and auth.has_any_permission(
            [f"{rule[1]}:read", f"{rule[1]}:manage"]
        )
    else:  # expense
        ok = not auth.is_technician and (
            auth.has_module_access("expense") or auth.has_module_access("finance")
        )
    return None if ok else NOT_PERMITTED


def generated_document_access(auth: Any, entity_type: str | None) -> str | None:
    if entity_type in {"JOB_OFFER", "EMPLOYEE"}:
        ok = has_hr_access(auth)
    elif entity_type == "DISCIPLINE_CASE":
        ok = can_read_discipline(auth)
    else:
        ok = bool(auth.is_admin)
    return None if ok else NOT_PERMITTED


def resume_reference_forms(
    org_id: UUID, filename: str | None, file_id: str
) -> list[str]:
    """Every stored form of a resume link that names this file."""
    forms = [f"/files/resumes/{file_id}"]
    if filename is not None:
        forms += [
            f"/files/resumes/{org_id}/{filename}",
            f"/uploads/resumes/{org_id}/{filename}",
        ]
    return forms


def applicant_with_resume(db: Session, org_id: UUID, forms: list[str]):
    """The applicant (same organisation) whose resume link is one of ``forms``."""
    from app.models.people.recruit.job_applicant import JobApplicant

    return db.scalar(
        select(JobApplicant.applicant_id).where(
            JobApplicant.organization_id == org_id,
            JobApplicant.resume_url.in_(forms),
        )
    )


def form_answer_applicant(db: Session, org_id: UUID, path: str):
    """Answer (same organisation, job-applicant form) holding exactly ``path``."""
    from app.models.forms.form import DynamicFormAnswer, DynamicFormSubmission

    return db.scalar(
        select(DynamicFormAnswer.answer_id)
        .join(
            DynamicFormSubmission,
            DynamicFormSubmission.submission_id == DynamicFormAnswer.submission_id,
        )
        .where(
            DynamicFormSubmission.organization_id == org_id,
            DynamicFormSubmission.subject_type == "JOB_APPLICANT",
            DynamicFormAnswer.file_url == path,
        )
        .limit(1)
    )


def generated_document_for_path(
    db: Session, org_id: UUID, org_folder: str, filename: str
):
    """GeneratedDocument (same organisation) stored at one of the path forms."""
    from app.models.finance.automation.generated_document import GeneratedDocument

    return db.scalar(
        select(GeneratedDocument).where(
            GeneratedDocument.organization_id == org_id,
            GeneratedDocument.file_path.in_(
                [
                    f"generated_docs/{org_folder}/{filename}",
                    f"{org_folder}/{filename}",
                ]
            ),
        )
    )


#: Attachment types each module's own download/delete wrappers handle.
AP_TYPES = (
    "SUPPLIER_INVOICE",
    "SUPPLIER_PAYMENT",
    "PURCHASE_ORDER",
    "GOODS_RECEIPT",
    "SUPPLIER",
)
AR_TYPES = ("CUSTOMER_INVOICE", "CUSTOMER_PAYMENT", "CREDIT_NOTE", "CUSTOMER")
INVENTORY_TYPES = ("INVENTORY_RETURN",)

#: AP type -> permission that edits the record (needed to delete its files).
AP_UPDATE_PERMS = {
    "SUPPLIER_INVOICE": "ap:invoices:update",
    "SUPPLIER_PAYMENT": "ap:payments:update",
    "PURCHASE_ORDER": "ap:purchase_orders:update",
    "GOODS_RECEIPT": "ap:goods_receipts:update",
    "SUPPLIER": "ap:suppliers:update",
}


def module_attachment_ok(
    auth: Any,
    entity_type: str | None,
    own_types: tuple[str, ...],
    *,
    delete: bool = False,
) -> bool:
    """True when a module wrapper may act on this attachment.

    Only the module's own types; the read permission of that type for a
    download, and for AP the matching update permission for a delete.
    """
    if entity_type not in own_types:
        return False
    if delete and entity_type in AP_UPDATE_PERMS:
        return bool(auth.has_permission(AP_UPDATE_PERMS[entity_type]))
    return attachment_access(auth, entity_type) is None


def staged_key(org_id: UUID, file_id: UUID) -> str:
    """Storage key a record keeps for a staged file."""
    return f"tenants/{org_id}/files/{file_id}"


def file_has_other_owner(db: Session, org_id: UUID, file_id: UUID) -> bool:
    """True when another record (not an expense receipt) already holds the file.

    Used before a receipt link or a public form value may point at a stored
    file: a receipt may only name a file that is not some other record's.
    """
    from app.models.fleet.vehicle_document import VehicleDocument
    from app.models.finance.common.attachment import Attachment
    from app.models.forms.form import DynamicFormAnswer, DynamicFormSubmission
    from app.models.help.models import HelpArticleOverride
    from app.models.people.discipline.case_document import CaseDocument
    from app.models.people.hr.employee_extended import EmployeeDocument
    from app.models.people.hr.handbook import HRDocument
    from app.models.people.hr.info_change_request import EmployeeInfoChangeRequest
    from app.models.people.recruit.job_applicant import JobApplicant
    from app.models.support.attachment import TicketAttachment

    key = staged_key(org_id, file_id)
    for column in (
        EmployeeDocument.file_path,
        EmployeeInfoChangeRequest.pending_document_path,
        CaseDocument.file_path,
        HRDocument.file_path,
        VehicleDocument.file_path,
        TicketAttachment.storage_path,
        HelpArticleOverride.file_path,
    ):
        if db.scalar(select(column).where(column == key).limit(1)) is not None:
            return True
    if (
        db.scalar(
            select(Attachment.attachment_id)
            .where(
                Attachment.organization_id == org_id,
                Attachment.file_path == key,
                Attachment.entity_type != "EXPENSE_CLAIM_ITEM",
            )
            .limit(1)
        )
        is not None
    ):
        return True
    resume_forms = [f"/files/resumes/{file_id}"]
    if (
        db.scalar(
            select(JobApplicant.applicant_id)
            .where(
                JobApplicant.organization_id == org_id,
                JobApplicant.resume_url.in_(resume_forms),
            )
            .limit(1)
        )
        is not None
    ):
        return True
    answer_path = f"/files/form_attachments/{org_id}/staged/{file_id}"
    return (
        db.scalar(
            select(DynamicFormAnswer.answer_id)
            .join(
                DynamicFormSubmission,
                DynamicFormSubmission.submission_id == DynamicFormAnswer.submission_id,
            )
            .where(
                DynamicFormSubmission.organization_id == org_id,
                DynamicFormAnswer.file_url == answer_path,
            )
            .limit(1)
        )
        is not None
    )


_LINK_BAD_CHARS = re.compile(r"[\x00-\x20\x7f\\]")


def stored_link_target(value: str | None) -> str | None:
    """Where a stored file link opens, or None when it is not one we open.

    For showing what is already stored (the applicant page). Accepted:
    ``/files/...``, the older ``/uploads/resumes/{org}/{name}`` (opened at
    its ``/files/resumes/...`` form) and web links with a host (scheme in
    any case, opened with the scheme in lower case). Anything else
    (``javascript:``, ``data:``, ``//host``, relative paths, spaces or
    control characters) is not a link.
    """
    from urllib.parse import urlparse

    if not value or _LINK_BAD_CHARS.search(value):
        return None
    if value.startswith("//"):
        return None
    if value.startswith("/files/") and len(value) > len("/files/"):
        return value
    if value.startswith("/uploads/resumes/") and len(value) > len("/uploads/resumes/"):
        return "/files/resumes/" + value[len("/uploads/resumes/") :]
    try:
        parsed = urlparse(value)
    except ValueError:
        return None
    if parsed.scheme.lower() in {"http", "https"} and parsed.netloc:
        return parsed.scheme.lower() + value[len(parsed.scheme) :]
    return None


_OLD_FORM_LINK = re.compile(r"/files/form_attachments/[^/]+/[^/]+")
_STAGED_FORM_LINK = re.compile(r"/files/form_attachments/[^/]+/staged/[0-9a-f-]{36}")


def applicant_cv_link(resume_url, answers) -> str | None:
    """Where the applicant's CV opens; an older form link opens its stored answer.

    ``answers`` are this applicant's own form answers (same organisation).
    Exactly one staged answer mapped to ``resume`` is its file; none or
    several: no link. The download route still checks owner and permission.
    """
    if not resume_url or not _OLD_FORM_LINK.fullmatch(resume_url):
        return stored_link_target(resume_url)
    links = {
        a.file_url
        for a in answers or []
        if getattr(getattr(a, "field", None), "system_mapping", None) == "resume"
        and _STAGED_FORM_LINK.fullmatch(a.file_url or "")
    }
    return links.pop() if len(links) == 1 else None
