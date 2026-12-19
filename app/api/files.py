"""
Authenticated file download endpoints.

All files are stored in S3 (MinIO) and streamed through the app
so that every download goes through authentication middleware.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.api.deps import get_db_with_org, require_organization_id
from app.models.finance.automation.generated_document import GeneratedDocument
from app.services import file_access
from app.services.download_headers import content_disposition
from app.services.finance.common.attachment import attachment_service
from app.web.deps import WebAuthContext, get_db_for_org, require_web_auth
from app.services.storage import (
    StorageObjectMissing,
    StorageReadUnavailable,
    get_dotmac_files_provider,
    get_storage,
)

# Characters unsafe in Content-Disposition filenames
_UNSAFE_FILENAME_RE = re.compile(r'[\x00-\x1f\x7f"\\]')
_INLINE_SAFE_MIME_TYPES = frozenset(
    {
        "application/pdf",
        "text/plain",
        "text/csv",
    }
)

router = APIRouter(prefix="/files", tags=["files"])
legacy_router = APIRouter(prefix="/uploads", tags=["files"])


def _stream_s3_file(
    s3_key: str,
    *,
    filename: str | None = None,
    media_type: str | None = None,
    disposition: Literal["attachment", "inline", "auto"] = "attachment",
) -> StreamingResponse:
    """Stream a file from S3 as a FastAPI response."""
    try:
        storage = get_storage()
        if not storage.exists(s3_key):
            raise HTTPException(status_code=404, detail="File not found")

        chunks, content_type, content_length = storage.stream(s3_key)
    except StorageObjectMissing:
        raise HTTPException(status_code=404, detail="File not found")
    except StorageReadUnavailable:
        raise HTTPException(
            status_code=503,
            detail="File storage is temporarily unavailable",
            headers={"Retry-After": "5"},
        ) from None
    effective_type = media_type or content_type or "application/octet-stream"

    headers: dict[str, str] = {}
    if content_length is not None:
        headers["Content-Length"] = str(content_length)
    if filename:
        effective_disposition: Literal["attachment", "inline"]
        if disposition != "auto":
            effective_disposition = disposition
        elif effective_type in _INLINE_SAFE_MIME_TYPES or effective_type.startswith(
            "image/"
        ):
            effective_disposition = "inline"
        else:
            effective_disposition = "attachment"
        headers["Content-Disposition"] = content_disposition(
            effective_disposition, filename
        )

    return StreamingResponse(
        chunks,
        media_type=effective_type,
        headers=headers,
    )


# ---------------------------------------------------------------------------
# Resume downloads
# ---------------------------------------------------------------------------


def _open_staged(db: Session, organization_id: UUID, file_id: UUID, *, scope=None):
    """Open a staged file: FileError/ObjectMissing -> None, other storage
    trouble -> 503."""
    from dotmac_files import FileError, ObjectMissing, download_target, open_object
    from dotmac_files.providers import StorageError

    from app.tenancy import OrganizationTenantContext

    scope = (
        scope
        or OrganizationTenantContext.for_organization(organization_id).tenant_scope
    )
    try:
        target = download_target(db, scope=scope, file_id=file_id)
        readable = open_object(get_dotmac_files_provider(), target=target)
    except (FileError, ObjectMissing):
        return None
    except StorageError:
        raise HTTPException(
            status_code=503,
            detail="File storage is temporarily unavailable",
            headers={"Retry-After": "5"},
        ) from None
    return target, readable


def _stream_staged_resume(db: Session, organization_id: UUID, file_id: str):
    """Stream a post-cutover staged resume, or None when it is not staged."""
    try:
        staged_id = UUID(str(file_id))
    except (TypeError, ValueError):
        return None

    opened = _open_staged(db, organization_id, staged_id)
    if opened is None:
        return None
    target, readable = opened
    return _stream_readable(target, readable, target.original_filename)


def _stream_readable(target, readable, filename, media_type=None):
    def _chunks():
        with readable:
            while chunk := readable.read(64 * 1024):
                yield chunk

    return StreamingResponse(
        _chunks(),
        media_type=media_type
        or target.detected_media_type
        or "application/octet-stream",
        headers={
            "Content-Disposition": content_disposition("inline", filename, "file"),
            "Content-Length": str(target.size_bytes),
        },
    )


def _serve_resume(
    route: str,
    db: Session,
    auth: WebAuthContext,
    *,
    org_id: UUID | None,
    filename: str | None,
    file_id: str,
):
    """One resolver for every resume URL form.

    Owner: the applicant (same organisation) whose resume link names this
    file; permission: the HR module, as the applicant page.
    """
    organization_id = auth.organization_id
    if organization_id is None or (org_id is not None and org_id != organization_id):
        raise file_access.refuse(route, auth, file_id, file_access.WRONG_OWNER)
    if filename is not None and Path(filename).name != filename:
        raise file_access.refuse(route, auth, file_id, file_access.NO_RECORD)
    if not file_access.has_hr_access(auth):
        raise file_access.refuse(route, auth, file_id, file_access.NOT_PERMITTED)
    forms = file_access.resume_reference_forms(organization_id, filename, file_id)
    if file_access.applicant_with_resume(db, organization_id, forms) is None:
        raise file_access.refuse(route, auth, file_id, file_access.NO_RECORD)
    staged = _stream_staged_resume(db, organization_id, file_id)
    if staged is None:
        raise file_access.refuse(route, auth, file_id, file_access.MISSING)
    return staged


@router.get("/resumes/{org_id}/{filename}")
def download_resume(
    org_id: UUID,
    filename: str,
    auth: WebAuthContext = Depends(require_web_auth),
    db: Session = Depends(get_db_for_org),
):
    """Download a resume file (HR module)."""
    return _serve_resume(
        "resume_path",
        db,
        auth,
        org_id=org_id,
        filename=filename,
        file_id=Path(filename).stem,
    )


@router.get("/resumes/{file_id}")
def download_resume_by_id(
    file_id: str,
    auth: WebAuthContext = Depends(require_web_auth),
    db: Session = Depends(get_db_for_org),
):
    """Download a resume file by ID (HR module)."""
    return _serve_resume(
        "resume_id", db, auth, org_id=None, filename=None, file_id=file_id
    )


# ---------------------------------------------------------------------------
# Generated document downloads
# ---------------------------------------------------------------------------


def _generated_pdf(doc: GeneratedDocument, file_path: str) -> StreamingResponse:
    # file_path may be an S3 key already or a legacy relative path
    s3_key = file_path
    if not s3_key.startswith("generated_docs/"):
        s3_key = f"generated_docs/{file_path}"

    filename = Path(file_path).name
    if doc.document_number:
        filename = f"{doc.document_number}.pdf"

    return _stream_s3_file(s3_key, filename=filename, media_type="application/pdf")


@router.get("/generated/{document_id}")
def download_generated_document(
    document_id: UUID,
    auth: WebAuthContext = Depends(require_web_auth),
    db: Session = Depends(get_db_for_org),
):
    """Download a generated document (permission of its owner type)."""
    route = "generated"
    doc = db.get(GeneratedDocument, document_id)
    if not doc or doc.organization_id != auth.organization_id:
        raise file_access.refuse(route, auth, document_id, file_access.NO_RECORD)
    reason = file_access.generated_document_access(auth, doc.entity_type)
    if reason:
        raise file_access.refuse(route, auth, document_id, reason)
    if not doc.file_path:
        raise file_access.refuse(route, auth, document_id, file_access.MISSING)
    return _generated_pdf(doc, doc.file_path)


# ---------------------------------------------------------------------------
# Attachment downloads
# ---------------------------------------------------------------------------


@router.get("/attachments/{attachment_id}")
def download_attachment(
    attachment_id: str,
    auth: WebAuthContext = Depends(require_web_auth),
    db: Session = Depends(get_db_for_org),
):
    """Download an attachment (permission of the record that owns it)."""
    route = "attachment"
    organization_id = auth.organization_id
    if organization_id is None:
        raise file_access.refuse(route, auth, attachment_id, file_access.NO_RECORD)
    try:
        attachment = attachment_service.get(db, organization_id, attachment_id)
    except (ValueError, TypeError, HTTPException):
        attachment = None
    if not attachment:
        raise file_access.refuse(route, auth, attachment_id, file_access.NO_RECORD)
    reason = file_access.attachment_access(auth, attachment.entity_type)
    if reason:
        raise file_access.refuse(route, auth, attachment_id, reason)

    from app.services.finance.common.attachment import staged_file_id

    file_id = staged_file_id(attachment)
    opened = _open_staged(db, organization_id, file_id) if file_id is not None else None
    if opened is None:
        raise file_access.refuse(route, auth, attachment_id, file_access.MISSING)
    target, readable = opened
    return _stream_readable(
        target,
        readable,
        attachment.file_name,
        media_type=target.detected_media_type,
    )


# ---------------------------------------------------------------------------
# Dynamic form attachment downloads
# ---------------------------------------------------------------------------


@router.get("/form_attachments/{org_id}/staged/{file_id}")
def download_staged_form_attachment(
    org_id: UUID,
    file_id: UUID,
    auth: WebAuthContext = Depends(require_web_auth),
    db: Session = Depends(get_db_for_org),
):
    """Download a staged job-application form file (HR module)."""
    route = "form_attachment"
    organization_id = auth.organization_id
    if org_id != organization_id:
        raise file_access.refuse(route, auth, file_id, file_access.WRONG_OWNER)
    if not file_access.has_hr_access(auth):
        raise file_access.refuse(route, auth, file_id, file_access.NOT_PERMITTED)
    path = f"/files/form_attachments/{org_id}/staged/{file_id}"
    if file_access.form_answer_applicant(db, organization_id, path) is None:
        raise file_access.refuse(route, auth, file_id, file_access.NO_RECORD)
    opened = _open_staged(db, organization_id, file_id)
    if opened is None:
        raise file_access.refuse(route, auth, file_id, file_access.MISSING)
    target, readable = opened
    return _stream_readable(target, readable, target.original_filename)


# ---------------------------------------------------------------------------
# Avatar downloads (public to authenticated users)
# ---------------------------------------------------------------------------


@router.get("/avatars/{filename}")
def download_avatar(
    filename: str,
    organization_id: UUID = Depends(require_organization_id),
    db: Session = Depends(get_db_with_org),
):
    """Download an avatar image (authenticated).

    URLs carry the ``dotmac-files`` file id and stream through the
    module's authorized target. (Pre-cutover filename URLs were
    retired with the legacy serving branches on 2026-10-27; the avatar
    backfill had already rewritten every stored URL.)
    """
    if Path(filename).name != filename:
        raise HTTPException(status_code=400, detail="Invalid filename")

    try:
        file_id = UUID(filename)
    except ValueError:
        raise HTTPException(status_code=404, detail="File not found") from None

    from dotmac_files import FileError, download_target, open_object

    from app.tenancy import platform_scope

    try:
        target = download_target(db, scope=platform_scope(), file_id=file_id)
        readable = open_object(get_dotmac_files_provider(), target=target)
    except FileError:
        raise HTTPException(status_code=404, detail="File not found") from None

    def _chunks():
        with readable:
            while chunk := readable.read(64 * 1024):
                yield chunk

    return StreamingResponse(
        _chunks(),
        media_type=target.detected_media_type,
        headers={"Content-Length": str(target.size_bytes)},
    )


# ---------------------------------------------------------------------------
# Branding asset downloads (public to authenticated users)
# ---------------------------------------------------------------------------


@router.get("/branding/{org_id}/{filename}")
def download_branding(
    org_id: UUID,
    filename: str,
):
    """Download a branding asset (public — logos/favicons are not sensitive).

    Branding assets are referenced from public pages (login, careers) so this
    endpoint must be accessible without authentication.  Path-traversal is
    prevented by validating the filename component.
    """
    if Path(filename).name != filename:
        raise HTTPException(status_code=400, detail="Invalid filename")

    s3_key = f"branding/{org_id}/{filename}"
    return _stream_s3_file(s3_key, filename=filename)


# ---------------------------------------------------------------------------
# Legacy URL compatibility
# ---------------------------------------------------------------------------


@legacy_router.get("/resumes/{org_id}/{filename}")
def legacy_download_resume(
    org_id: UUID,
    filename: str,
    auth: WebAuthContext = Depends(require_web_auth),
    db: Session = Depends(get_db_for_org),
):
    """Legacy resume URL support: same resolver as the main route."""
    return _serve_resume(
        "resume_legacy",
        db,
        auth,
        org_id=org_id,
        filename=filename,
        file_id=Path(filename).stem,
    )


@legacy_router.get("/generated_docs/{org_id}/{filename}")
def legacy_download_generated(
    org_id: UUID,
    filename: str,
    auth: WebAuthContext = Depends(require_web_auth),
    db: Session = Depends(get_db_for_org),
):
    """Legacy generated document URL: owner record, then its permission."""
    route = "generated_legacy"
    if org_id != auth.organization_id or Path(filename).name != filename:
        raise file_access.refuse(route, auth, filename, file_access.WRONG_OWNER)
    doc = file_access.generated_document_for_path(
        db, auth.organization_id, str(org_id), filename
    )
    if doc is None:
        raise file_access.refuse(route, auth, filename, file_access.NO_RECORD)
    reason = file_access.generated_document_access(auth, doc.entity_type)
    if reason:
        raise file_access.refuse(route, auth, doc.document_id, reason)
    return _generated_pdf(doc, doc.file_path)


@legacy_router.get("/branding/{org_id}/{filename}")
def legacy_download_branding(
    org_id: UUID,
    filename: str,
):
    """Legacy branding URL support (public, delegates to main handler)."""
    return download_branding(org_id, filename)
