"""
Careers web service - handles all logic for the public careers portal.

This service handles:
- Job listing and detail retrieval
- Application form submission
- Status verification requests
- Resume uploads
"""

import logging
import uuid
from dataclasses import dataclass
from pathlib import PurePosixPath
from urllib.parse import urlparse

from sqlalchemy.orm import Session

from app.models.finance.core_org.organization import Organization
from app.models.people.recruit.job_opening import JobOpening
from app.services.careers.captcha import (
    get_captcha_site_key,
    is_captcha_enabled,
    verify_captcha,
)
from app.services.careers.careers_service import (
    ApplicationSubmissionError,
    CareersService,
    JobNotFoundError,
)
from app.services.careers.resume_service import (
    InvalidFileTypeError,
    ResumeService,
)
from app.services.file_upload import FileUploadError, get_form_attachment_upload
from app.services.forms import FormEngineService

logger = logging.getLogger(__name__)

_SUPPRESSED_APPLICATION_CONFIRMATION_JOB_CODES = {"FA1"}


def _stage_form_file(
    db: Session,
    organization_id: uuid.UUID,
    *,
    file_data: bytes,
    content_type: str | None,
    original_filename: str | None,
):
    """Upload and stage one dynamic form attachment on the tenant plane."""
    from dotmac_files import FileError, prepare_upload
    from dotmac_files.providers import StorageError

    from app.services.file_object_cleanup import (
        CleanupUnsafeReferenceView,
        stage_tenant_file_if_unreserved,
    )
    from app.services.file_upload import (
        FileStorageError,
        policy_from_upload_config,
        resolve_declared_media_type,
    )
    from app.services.storage import get_dotmac_files_provider
    from app.services.tenant_projection import reconcile_organization_tenant
    from app.tenancy import OrganizationTenantContext

    config = get_form_attachment_upload().config
    policy = policy_from_upload_config(config)
    scope = OrganizationTenantContext.for_organization(organization_id).tenant_scope
    try:
        prepared = prepare_upload(
            get_dotmac_files_provider(),
            scope=scope,
            policy=policy,
            original_filename=original_filename or "attachment",
            declared_media_type=resolve_declared_media_type(
                original_filename, content_type
            ),
            chunks=iter([file_data]),
        )
    except FileError as exc:
        raise FileUploadError(str(exc)) from exc
    except StorageError as exc:
        raise FileStorageError(str(exc)) from exc
    if db.get_bind().dialect.name == "postgresql":
        organization = db.get(Organization, organization_id)
        if organization is not None:
            reconcile_organization_tenant(db, organization)
            db.flush()
    try:
        stage_tenant_file_if_unreserved(db, prepared=prepared)
    except CleanupUnsafeReferenceView as exc:
        raise FileUploadError(str(exc)) from exc
    return prepared


@dataclass
class OrganizationContext:
    """Context data for a careers portal organization."""

    org: Organization
    org_id: uuid.UUID
    org_slug: str
    org_name: str
    org_logo: str | None
    brand: dict


@dataclass
class JobListResult:
    """Result of job listing query."""

    jobs: list[JobOpening]
    total: int
    page: int
    page_size: int
    total_pages: int
    departments: list[tuple[uuid.UUID, str, int]]
    locations: list[str]


@dataclass
class ApplicationResult:
    """Result of application submission."""

    success: bool
    application_number: str | None = None
    error: str | None = None


class CareersWebService:
    """
    Web service for the public careers portal.

    Encapsulates all business logic for careers routes.
    """

    def __init__(self, db: Session):
        self.db = db
        self._careers_service = CareersService(db)
        self._resume_service = ResumeService()

    @staticmethod
    def _to_public_careers_branding_url(
        org_slug: str, org_id: uuid.UUID, raw_url: str | None
    ) -> str | None:
        """Map authenticated branding URLs to public careers branding URLs."""
        if not raw_url:
            return None

        try:
            parsed = urlparse(raw_url)
        except ValueError:
            return None
        raw_path = parsed.path or raw_url
        path = PurePosixPath(raw_path)
        parts = path.parts
        if len(parts) < 5:
            return raw_url

        # Supports both /files/branding/{org_id}/{filename} and
        # /uploads/branding/{org_id}/{filename}.
        prefix, bucket, org_part, filename = parts[-4:]
        if prefix not in {"files", "uploads"} or bucket != "branding":
            return raw_url

        try:
            if uuid.UUID(org_part) != org_id:
                return raw_url
        except ValueError:
            return raw_url

        return f"/careers/{org_slug}/branding/{filename}"

    def _should_send_application_confirmation(self, job: JobOpening) -> bool:
        """Return whether ERP should email the applicant for this opening."""
        job_code = (job.job_code or "").strip().upper()
        return job_code not in _SUPPRESSED_APPLICATION_CONFIRMATION_JOB_CODES

    def get_organization_context(self, slug: str) -> OrganizationContext | None:
        """
        Get organization context for template rendering.

        Returns None if organization not found.
        """
        org = self._careers_service.get_organization_by_slug(slug)
        if not org:
            return None

        org_name = org.trading_name or org.legal_name

        # Build brand dict with branding if available
        brand: dict = {
            "name": org_name,
            "tagline": "Careers",
            "logo_url": org.logo_url,
            "mark": (org_name or "C")[:2].upper(),
            "css": "",
            "fonts_url": None,
            "favicon_url": None,
            "primary_color": None,
        }

        if org.branding:
            from app.services.finance.branding import CSSGenerator

            branding = org.branding
            brand["logo_url"] = branding.logo_url or org.logo_url
            brand["favicon_url"] = branding.favicon_url
            brand["primary_color"] = branding.primary_color
            if branding.brand_mark:
                brand["mark"] = branding.brand_mark

            css_gen = CSSGenerator(branding)
            brand["css"] = css_gen.generate()
            brand["fonts_url"] = css_gen.get_google_fonts_url()

        logo_url = self._to_public_careers_branding_url(
            slug, org.organization_id, brand["logo_url"]
        )
        brand["logo_url"] = logo_url
        brand["favicon_url"] = self._to_public_careers_branding_url(
            slug, org.organization_id, brand["favicon_url"]
        )

        return OrganizationContext(
            org=org,
            org_id=org.organization_id,
            org_slug=slug,
            org_name=org_name,
            org_logo=logo_url,
            brand=brand,
        )

    def list_jobs(
        self,
        org_id: uuid.UUID,
        *,
        search: str | None = None,
        department_id: list[uuid.UUID] | None = None,
        location: str | None = None,
        employment_type: str | None = None,
        is_remote: bool | None = None,
        page: int = 1,
        page_size: int = 12,
    ) -> JobListResult:
        """
        List open jobs with filters and pagination.
        """
        page = max(1, page)
        page_size = min(max(1, page_size), 50)
        offset = (page - 1) * page_size

        jobs, total = self._careers_service.list_open_jobs(
            org_id,
            search=search,
            department_id=department_id,
            location=location,
            employment_type=employment_type,
            is_remote=is_remote,
            limit=page_size,
            offset=offset,
        )

        total_pages = (total + page_size - 1) // page_size if total > 0 else 1
        departments = self._careers_service.get_departments_with_openings(org_id)
        locations = self._careers_service.get_locations_with_openings(org_id)

        return JobListResult(
            jobs=jobs,
            total=total,
            page=page,
            page_size=page_size,
            total_pages=total_pages,
            departments=departments,
            locations=locations,
        )

    def get_job_by_code(self, org_id: uuid.UUID, job_code: str) -> JobOpening | None:
        """Get a job opening by its code."""
        return self._careers_service.get_job_by_code(org_id, job_code)

    def get_job_application_form(
        self, org_id: uuid.UUID, job: JobOpening
    ) -> dict | None:
        """Get the published dynamic application form for a job."""
        form_svc = FormEngineService(self.db)
        version = form_svc.get_job_form_version(
            org_id, job.job_opening_id, job.application_form_version_id
        )
        if not version:
            return None
        return form_svc.serialize_version(version)

    def get_public_job(self, org_id: uuid.UUID, job_id: uuid.UUID) -> JobOpening | None:
        """Get a job opening by ID."""
        return self._careers_service.get_public_job(org_id, job_id)

    async def upload_resume(
        self,
        org_id: uuid.UUID,
        filename: str,
        content: bytes,
    ) -> tuple[str | None, str | None]:
        """
        Upload a resume file.

        Returns (file_id, error_message).
        """
        try:
            file_id, _ = self._resume_service.save_resume(
                self.db, org_id, filename, content
            )
            return file_id, None
        except InvalidFileTypeError as e:
            return None, str(e)

    async def upload_form_attachment(
        self,
        org_id: uuid.UUID,
        filename: str,
        content: bytes,
        content_type: str | None = None,
    ) -> tuple[dict | None, str | None]:
        """Upload a dynamic form attachment and return a file token object.

        The staged tenant file record commits here: the returned token is
        embedded in form answers submitted later, so the file must be
        durable before any application exists.
        """
        try:
            prepared = _stage_form_file(
                self.db,
                org_id,
                file_data=content,
                content_type=content_type,
                original_filename=filename,
            )
            self.db.commit()
        except FileUploadError as e:
            self.db.rollback()
            return None, str(e)
        return {
            "file_url": f"/files/form_attachments/{org_id}/staged/{prepared.id}",
            "file_name": filename,
            "s3_key": prepared.storage_key,
            "file_size": prepared.size_bytes,
        }, None

    async def submit_application(
        self,
        org_id: uuid.UUID,
        job_code: str,
        *,
        first_name: str,
        last_name: str,
        email: str,
        phone: str | None = None,
        resume_file_id: str | None = None,
        cover_letter: str | None = None,
        current_employer: str | None = None,
        current_job_title: str | None = None,
        years_of_experience: int | None = None,
        highest_qualification: str | None = None,
        skills: str | None = None,
        city: str | None = None,
        country_code: str | None = None,
        captcha_token: str | None = None,
        client_ip: str | None = None,
    ) -> ApplicationResult:
        """
        Submit a job application with all validations.
        """
        # Get job by code
        job = self._careers_service.get_job_by_code(org_id, job_code)
        if not job:
            return ApplicationResult(
                success=False,
                error="Job not found or no longer accepting applications",
            )

        # Verify CAPTCHA if enabled
        if is_captcha_enabled():
            if not captcha_token:
                return ApplicationResult(
                    success=False,
                    error="Please complete the CAPTCHA verification.",
                )
            is_valid = await verify_captcha(captcha_token, client_ip)
            if not is_valid:
                return ApplicationResult(
                    success=False,
                    error="CAPTCHA verification failed. Please try again.",
                )

        # Submit application
        try:
            applicant = self._careers_service.submit_application(
                org_id,
                job.job_opening_id,
                first_name=first_name,
                last_name=last_name,
                email=email,
                phone=phone,
                resume_file_id=resume_file_id,
                cover_letter=cover_letter,
                current_employer=current_employer,
                current_job_title=current_job_title,
                years_of_experience=years_of_experience,
                highest_qualification=highest_qualification,
                skills=skills,
                city=city,
                country_code=country_code,
            )

            # Get org for confirmation email
            org = self.db.get(Organization, org_id)
            if org and self._should_send_application_confirmation(job):
                try:
                    self._careers_service.send_application_confirmation(applicant, org)
                except Exception as e:
                    logger.warning("Failed to send confirmation email: %s", e)

            self.db.commit()

            return ApplicationResult(
                success=True,
                application_number=applicant.application_number,
            )

        except JobNotFoundError as e:
            return ApplicationResult(success=False, error=str(e))

    async def submit_dynamic_application(
        self,
        org_id: uuid.UUID,
        job_code: str,
        *,
        answers: dict,
        captcha_token: str | None = None,
        client_ip: str | None = None,
    ) -> ApplicationResult:
        """Submit an application using a job's dynamic form."""
        job = self._careers_service.get_job_by_code(org_id, job_code)
        if not job:
            return ApplicationResult(
                success=False,
                error="Job not found or no longer accepting applications",
            )
        if is_captcha_enabled():
            if not captcha_token:
                return ApplicationResult(
                    success=False,
                    error="Please complete the CAPTCHA verification.",
                )
            is_valid = await verify_captcha(captcha_token, client_ip)
            if not is_valid:
                return ApplicationResult(
                    success=False,
                    error="CAPTCHA verification failed. Please try again.",
                )
        try:
            applicant = self._careers_service.submit_dynamic_application(
                org_id, job.job_opening_id, answers
            )
            org = self.db.get(Organization, org_id)
            if org and self._should_send_application_confirmation(job):
                try:
                    self._careers_service.send_application_confirmation(applicant, org)
                except Exception as e:
                    logger.warning("Failed to send confirmation email: %s", e)
            self.db.commit()
            return ApplicationResult(
                success=True,
                application_number=applicant.application_number,
            )
        except (JobNotFoundError, ApplicationSubmissionError) as e:
            return ApplicationResult(success=False, error=str(e))

    def request_status_check(
        self,
        org_id: uuid.UUID,
        email: str,
        application_number: str | None = None,
    ) -> bool:
        """
        Request application status check via email.

        Always returns True to prevent email enumeration.
        """
        self._careers_service.request_status_check(
            org_id,
            email=email,
            application_number=application_number,
        )
        self.db.commit()
        return True

    def verify_status_token(self, org_id: uuid.UUID, token: str) -> dict | None:
        """
        Verify status token and return application details.
        """
        return self._careers_service.verify_status_token(org_id, token)

    def get_captcha_config(self) -> dict:
        """Get CAPTCHA configuration for client-side rendering."""
        return {
            "enabled": is_captcha_enabled(),
            "site_key": get_captcha_site_key() if is_captcha_enabled() else None,
        }
