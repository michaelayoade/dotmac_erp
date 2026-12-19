"""
Careers service for public job portal operations.

Provides methods for:
- Listing open job positions
- Submitting applications
- Status verification via email tokens
"""

import logging
import secrets
import uuid
from datetime import date, datetime, timedelta, timezone


try:
    from datetime import UTC  # type: ignore
except ImportError:  # pragma: no cover
    UTC = timezone.utc

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload

from app.config import settings
from app.models.finance.core_org.organization import Organization
from app.models.people.hr.department import Department
from app.models.people.recruit.job_applicant import ApplicantStatus, JobApplicant
from app.models.people.recruit.job_offer import JobOffer, OfferStatus
from app.models.people.recruit.job_opening import JobOpening, JobOpeningStatus
from app.db.session_context import prime_tenant_context
from app.services.careers.candidate_notifications import CandidateNotificationService
from app.services.careers.resume_service import ResumeService
from app.services.forms import FormEngineService, FormValidationError
from app.services.people.recruit.notifications import (
    send_new_applicant_notification,
    send_offer_response_notification,
)

logger = logging.getLogger(__name__)

# Token expiration time
STATUS_TOKEN_EXPIRY_HOURS = 24


class CareersServiceError(Exception):
    """Base exception for careers service errors."""

    pass


class OrganizationNotFoundError(CareersServiceError):
    """Organization not found by slug."""

    pass


class JobNotFoundError(CareersServiceError):
    """Job opening not found or not available."""

    pass


class ApplicationSubmissionError(CareersServiceError):
    """Error during application submission."""

    pass


class CareersService:
    """
    Service for public careers portal operations.

    Provides read-only access to job listings and handles
    application submissions with proper validation.
    """

    def __init__(self, db: Session):
        self.db = db
        self.resume_service = ResumeService()
        self.notification_service = CandidateNotificationService()

    @staticmethod
    def split_locations(value: str | None) -> list[str]:
        """Split comma-separated job locations into display/filter values."""
        if not value:
            return []
        return [item.strip() for item in value.split(",") if item.strip()]

    def get_organization_by_slug(self, slug: str) -> Organization | None:
        """
        Get organization by its URL slug.

        Args:
            slug: Organization slug

        Returns:
            Organization if found, None otherwise
        """
        stmt = select(Organization).where(
            Organization.slug == slug,
            Organization.is_active == True,
        )
        org = self.db.scalar(stmt)
        if not org:
            # Allow UUIDs in the public URL to resolve by organization_id.
            try:
                org_id = uuid.UUID(str(slug))
            except (ValueError, TypeError):
                return None

            stmt = select(Organization).where(
                Organization.organization_id == org_id,
                Organization.is_active == True,
            )
            org = self.db.scalar(stmt)

        if org:
            # Prime BOTH tenant layers: the PostgreSQL GUC (consumed by
            # native RLS policies) AND the SQLAlchemy ORM listener
            # (consumed by ``session.info["organization_id"]``). The
            # dual-layer helper fuses both so a future reader can't
            # drop one silently — same guarantee as session_for_org /
            # get_db_with_org for the open-already-primed flow.
            prime_tenant_context(self.db, org.organization_id)
            return org
        return None

    def list_open_jobs(
        self,
        org_id: uuid.UUID,
        *,
        search: str | None = None,
        department_id: uuid.UUID | list[uuid.UUID] | None = None,
        location: str | None = None,
        employment_type: str | None = None,
        is_remote: bool | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[JobOpening], int]:
        """
        List open job positions for an organization.

        Args:
            org_id: Organization UUID
            search: Optional search term for job title/description
            department_id: Filter by one or more departments
            location: Filter by location (partial match)
            employment_type: Filter by employment type
            is_remote: Filter remote jobs
            limit: Maximum results to return
            offset: Results offset for pagination

        Returns:
            Tuple of (jobs, total_count)
        """
        # Base query for open jobs
        base_conditions = [
            JobOpening.organization_id == org_id,
            JobOpening.status == JobOpeningStatus.OPEN,
            # Only show jobs with remaining positions
            JobOpening.positions_filled < JobOpening.number_of_positions,
        ]

        # Apply filters
        if search:
            search_term = f"%{search}%"
            base_conditions.append(
                or_(
                    JobOpening.job_title.ilike(search_term),
                    JobOpening.description.ilike(search_term),
                    JobOpening.job_code.ilike(search_term),
                )
            )

        if department_id is not None:
            # Accept a single UUID or a list of UUIDs
            if isinstance(department_id, uuid.UUID):
                base_conditions.append(JobOpening.department_id == department_id)
            elif len(department_id) == 1:
                base_conditions.append(JobOpening.department_id == department_id[0])
            else:
                base_conditions.append(JobOpening.department_id.in_(department_id))

        if location:
            base_conditions.append(JobOpening.location.ilike(f"%{location}%"))

        if employment_type:
            base_conditions.append(JobOpening.employment_type == employment_type)

        if is_remote is not None:
            base_conditions.append(JobOpening.is_remote == is_remote)

        # Get total count
        count_stmt = (
            select(func.count()).select_from(JobOpening).where(*base_conditions)
        )
        total = self.db.scalar(count_stmt) or 0

        # Get paginated results with eager loading
        stmt = (
            select(JobOpening)
            .options(joinedload(JobOpening.department))
            .where(*base_conditions)
            .order_by(JobOpening.posted_on.desc(), JobOpening.job_title)
            .limit(limit)
            .offset(offset)
        )

        jobs = list(self.db.scalars(stmt).unique().all())
        return jobs, total

    def get_public_job(self, org_id: uuid.UUID, job_id: uuid.UUID) -> JobOpening | None:
        """
        Get a single job opening for public view.

        Args:
            org_id: Organization UUID
            job_id: Job opening UUID

        Returns:
            JobOpening if found and open, None otherwise
        """
        stmt = (
            select(JobOpening)
            .options(joinedload(JobOpening.department))
            .where(
                JobOpening.organization_id == org_id,
                JobOpening.job_opening_id == job_id,
                JobOpening.status == JobOpeningStatus.OPEN,
            )
        )
        return self.db.scalar(stmt)

    def get_job_by_code(self, org_id: uuid.UUID, job_code: str) -> JobOpening | None:
        """
        Get a job opening by its code (for public URLs).

        Args:
            org_id: Organization UUID
            job_code: Job code (e.g., "JOB-2024-001")

        Returns:
            JobOpening if found and open, None otherwise
        """
        stmt = (
            select(JobOpening)
            .options(joinedload(JobOpening.department))
            .where(
                JobOpening.organization_id == org_id,
                JobOpening.job_code == job_code,
                JobOpening.status == JobOpeningStatus.OPEN,
            )
        )
        return self.db.scalar(stmt)

    def get_departments_with_openings(
        self, org_id: uuid.UUID
    ) -> list[tuple[uuid.UUID, str, int]]:
        """
        Get departments that have open positions.

        Args:
            org_id: Organization UUID

        Returns:
            List of (department_id, department_name, job_count) tuples
        """
        stmt = (
            select(
                Department.department_id,
                Department.department_name,
                func.count(JobOpening.job_opening_id).label("job_count"),
            )
            .select_from(JobOpening)
            .join(Department, JobOpening.department_id == Department.department_id)
            .where(
                JobOpening.organization_id == org_id,
                JobOpening.status == JobOpeningStatus.OPEN,
                JobOpening.positions_filled < JobOpening.number_of_positions,
            )
            .group_by(Department.department_id, Department.department_name)
            .order_by(Department.department_name)
        )

        results = self.db.execute(stmt).all()
        return [(r[0], r[1], r[2]) for r in results]

    def get_locations_with_openings(self, org_id: uuid.UUID) -> list[str]:
        """
        Get unique locations that have open positions.

        Args:
            org_id: Organization UUID

        Returns:
            List of location strings
        """
        stmt = (
            select(JobOpening.location)
            .where(
                JobOpening.organization_id == org_id,
                JobOpening.status == JobOpeningStatus.OPEN,
                JobOpening.positions_filled < JobOpening.number_of_positions,
                JobOpening.location.isnot(None),
                JobOpening.location != "",
            )
            .distinct()
            .order_by(JobOpening.location)
        )

        locations: set[str] = set()
        for raw_location in self.db.scalars(stmt).all():
            locations.update(self.split_locations(raw_location))
        return sorted(locations)

    def _generate_application_number(self, org_id: uuid.UUID) -> str:
        """Generate a unique application number.

        Uses global MAX (not per-org COUNT) because ``application_number``
        has a table-wide unique constraint.
        """
        year = date.today().year
        prefix = f"APP-{year}-"

        # Find the highest existing number across ALL orgs this year
        stmt = select(func.max(JobApplicant.application_number)).where(
            JobApplicant.application_number.like(f"{prefix}%"),
        )
        max_number: str | None = self.db.scalar(stmt)

        if max_number:
            # Extract numeric suffix, e.g. "APP-2026-00042" → 42
            try:
                last_seq = int(max_number.replace(prefix, ""))
            except (ValueError, TypeError):
                last_seq = 0
        else:
            last_seq = 0

        return f"{prefix}{last_seq + 1:05d}"

    def submit_application(
        self,
        org_id: uuid.UUID,
        job_id: uuid.UUID,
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
    ) -> JobApplicant:
        """
        Submit a job application.

        Args:
            org_id: Organization UUID
            job_id: Job opening UUID
            first_name: Applicant's first name
            last_name: Applicant's last name
            email: Applicant's email
            phone: Optional phone number
            resume_file_id: Optional uploaded resume file ID
            cover_letter: Optional cover letter text
            current_employer: Optional current employer
            current_job_title: Optional current job title
            years_of_experience: Optional years of experience
            highest_qualification: Optional education level
            skills: Optional comma-separated skills
            city: Optional city
            country_code: Optional 2-letter country code

        Returns:
            Created JobApplicant

        Raises:
            JobNotFoundError: If job doesn't exist or is closed
            ApplicationSubmissionError: If submission fails
        """
        # Verify job exists and is open
        job = self.get_public_job(org_id, job_id)
        if not job:
            raise JobNotFoundError(
                "Job position not found or no longer accepting applications"
            )

        # Check for duplicate application (same email + job)
        existing = self.db.scalar(
            select(JobApplicant).where(
                JobApplicant.organization_id == org_id,
                JobApplicant.job_opening_id == job_id,
                JobApplicant.email == email.lower(),
            )
        )
        if existing:
            raise ApplicationSubmissionError(
                "You have already applied for this position. "
                f"Your application number is {existing.application_number}."
            )

        # Build resume URL if file was uploaded
        resume_url = None
        if resume_file_id:
            resume_url = self.resume_service.get_resume_url(
                self.db, org_id, resume_file_id
            )
            if resume_url is not None:
                from app.services import file_access

                if file_access.file_has_other_owner(
                    self.db, org_id, uuid.UUID(str(resume_file_id))
                ):
                    raise ApplicationSubmissionError("Please upload the file again.")

        # Create application
        application_number = self._generate_application_number(org_id)

        applicant = JobApplicant(
            organization_id=org_id,
            application_number=application_number,
            job_opening_id=job_id,
            first_name=first_name.strip(),
            last_name=last_name.strip(),
            email=email.lower().strip(),
            phone=phone.strip() if phone else None,
            resume_url=resume_url,
            cover_letter=cover_letter,
            current_employer=current_employer,
            current_job_title=current_job_title,
            years_of_experience=years_of_experience,
            highest_qualification=highest_qualification,
            skills=skills,
            city=city,
            country_code=country_code,
            applied_on=date.today(),
            source="WEBSITE",
            status=ApplicantStatus.NEW,
        )

        self.db.add(applicant)
        self.db.flush()

        logger.info(
            "Application submitted: %s for job %s (org %s)",
            application_number,
            job.job_code,
            org_id,
        )
        send_new_applicant_notification(self.db, org_id, applicant, job)

        return applicant

    def submit_dynamic_application(
        self,
        org_id: uuid.UUID,
        job_id: uuid.UUID,
        answers: dict,
    ) -> JobApplicant:
        """Submit an application using a fully dynamic form definition."""
        job = self.get_public_job(org_id, job_id)
        if not job:
            raise JobNotFoundError(
                "Job position not found or no longer accepting applications"
            )
        form_svc = FormEngineService(self.db)
        form_version = form_svc.get_job_form_version(
            org_id,
            job.job_opening_id,
            job.application_form_version_id,
        )
        if not form_version:
            raise ApplicationSubmissionError(
                "This job does not have an application form."
            )

        # Check the answers and look for an earlier application first, so a
        # repeat application saves nothing.
        try:
            _, mapped = form_svc.validate_answers(form_version, answers)
        except FormValidationError as exc:
            raise ApplicationSubmissionError(str(exc)) from exc

        email = str(mapped["email"]).lower().strip()
        existing = self.db.scalar(
            select(JobApplicant).where(
                JobApplicant.organization_id == org_id,
                JobApplicant.job_opening_id == job_id,
                JobApplicant.email == email,
            )
        )
        if existing:
            raise ApplicationSubmissionError(
                "You have already applied for this position. "
                f"Your application number is {existing.application_number}."
            )

        try:
            submission, mapped = form_svc.submit(org_id, form_version, answers)
        except FormValidationError as exc:
            raise ApplicationSubmissionError(str(exc)) from exc

        display_name = str(mapped["display_name"]).strip()
        first_name = str(mapped.get("first_name") or display_name).strip()[:80]
        last_name = str(mapped.get("last_name") or "-").strip()[:80]
        resume_value = mapped.get("resume")
        resume_url = None
        if isinstance(resume_value, dict):
            resume_url = resume_value.get("file_url")
        elif resume_value:
            resume_url = str(resume_value)

        applicant = JobApplicant(
            organization_id=org_id,
            application_number=self._generate_application_number(org_id),
            job_opening_id=job_id,
            form_submission_id=submission.submission_id,
            first_name=first_name or display_name[:80],
            last_name=last_name or "-",
            email=email,
            phone=str(mapped.get("phone")).strip() if mapped.get("phone") else None,
            resume_url=resume_url,
            applied_on=date.today(),
            source="WEBSITE",
            status=ApplicantStatus.NEW,
        )
        self.db.add(applicant)
        self.db.flush()
        form_svc.attach_submission_to_subject(
            submission, "JOB_APPLICANT", applicant.applicant_id
        )
        logger.info(
            "Dynamic application submitted: %s for job %s (org %s)",
            applicant.application_number,
            job.job_code,
            org_id,
        )
        send_new_applicant_notification(self.db, org_id, applicant, job)
        return applicant

    def request_status_check(
        self,
        org_id: uuid.UUID,
        email: str,
        application_number: str | None = None,
    ) -> bool:
        """
        Request application status check via email verification.

        Sends a verification email with a token to access application status.

        Args:
            org_id: Organization UUID
            email: Applicant email
            application_number: Optional specific application number

        Returns:
            True if verification email was sent (or would be sent)
        """
        # Find applicant(s) by email
        conditions = [
            JobApplicant.organization_id == org_id,
            JobApplicant.email == email.lower(),
        ]
        if application_number:
            conditions.append(JobApplicant.application_number == application_number)

        stmt = select(JobApplicant).where(*conditions).limit(1)
        applicant = self.db.scalar(stmt)

        # Always return True to prevent email enumeration
        # But only actually send if found
        if not applicant:
            logger.debug("Status check requested for unknown email: %s", email)
            return True

        # Get organization for branding
        org = self.db.get(Organization, org_id)
        if not org:
            return True

        # Generate verification token
        token = secrets.token_urlsafe(32)
        expires = datetime.now(UTC) + timedelta(hours=STATUS_TOKEN_EXPIRY_HOURS)

        # Update applicant with token
        applicant.verification_token = token
        applicant.verification_token_expires = expires
        self.db.flush()

        # Build verification URL
        verification_url = f"{settings.app_url}/careers/{self._public_org_identifier(org)}/status/{token}"

        # Send verification email
        self.notification_service.send_status_verification_email(
            db=self.db,
            applicant_email=applicant.email,
            applicant_name=applicant.first_name,
            verification_url=verification_url,
            org_name=org.legal_name or org.trading_name or "Our Company",
            organization_id=org.organization_id,
        )

        logger.info("Status verification email sent to %s", email)
        return True

    def verify_status_token(self, org_id: uuid.UUID, token: str) -> dict | None:
        """
        Verify a status token and return application status.

        Args:
            org_id: Organization UUID
            token: Verification token

        Returns:
            Dict with application status details, or None if invalid
        """
        if not token:
            return None

        stmt = (
            select(JobApplicant)
            .options(joinedload(JobApplicant.job_opening))
            .where(
                JobApplicant.organization_id == org_id,
                JobApplicant.verification_token == token,
            )
        )
        applicant = self.db.scalar(stmt)

        if not applicant:
            return None

        # Check expiration
        if applicant.verification_token_expires:
            if datetime.now(UTC) > applicant.verification_token_expires:
                logger.debug(
                    "Status token expired for %s", applicant.application_number
                )
                return None

        # Mark email as verified
        if not applicant.email_verified:
            applicant.email_verified = True
            self.db.flush()

        # Build status response (no sensitive data)
        return {
            "application_number": applicant.application_number,
            "job_title": applicant.job_opening.job_title
            if applicant.job_opening
            else "Unknown Position",
            "status": applicant.status.value,
            "status_display": self._format_status(applicant.status),
            "applied_on": applicant.applied_on.isoformat()
            if applicant.applied_on
            else None,
            "applicant_name": f"{applicant.first_name} {applicant.last_name}",
        }

    def get_offer_by_token(
        self,
        org_id: uuid.UUID,
        token: str,
    ) -> JobOffer | None:
        """Get a job offer by candidate portal token."""
        if not token:
            return None

        stmt = (
            select(JobOffer)
            .options(
                joinedload(JobOffer.applicant),
                joinedload(JobOffer.job_opening),
                joinedload(JobOffer.designation),
                joinedload(JobOffer.department),
            )
            .where(
                JobOffer.organization_id == org_id,
                JobOffer.candidate_access_token == token,
            )
        )
        offer = self.db.scalar(stmt)
        if not offer:
            return None

        if (
            offer.candidate_access_expires
            and datetime.now(UTC) > offer.candidate_access_expires
        ):
            return None

        return offer

    def accept_offer_by_token(self, org_id: uuid.UUID, token: str) -> JobOffer | None:
        """Accept an offer using the candidate portal token."""
        offer = self.get_offer_by_token(org_id, token)
        if not offer:
            return None
        if offer.status == OfferStatus.ACCEPTED:
            return offer
        from app.services.people.recruit import RecruitmentService

        svc = RecruitmentService(self.db)
        updated = svc.accept_offer(org_id, offer.offer_id)
        applicant = self.db.get(JobApplicant, updated.applicant_id)
        if applicant:
            send_offer_response_notification(
                self.db, org_id, applicant, updated, "ACCEPTED"
            )
        return updated

    def decline_offer_by_token(
        self,
        org_id: uuid.UUID,
        token: str,
        *,
        reason: str | None = None,
    ) -> JobOffer | None:
        """Decline an offer using the candidate portal token."""
        offer = self.get_offer_by_token(org_id, token)
        if not offer:
            return None
        if offer.status == OfferStatus.DECLINED:
            return offer
        from app.services.people.recruit import RecruitmentService

        svc = RecruitmentService(self.db)
        updated = svc.decline_offer(org_id, offer.offer_id, reason=reason)
        applicant = self.db.get(JobApplicant, updated.applicant_id)
        if applicant:
            send_offer_response_notification(
                self.db, org_id, applicant, updated, "DECLINED"
            )
        return updated

    def _format_status(self, status: ApplicantStatus) -> str:
        """Format status enum for display."""
        status_labels = {
            ApplicantStatus.NEW: "Application Received",
            ApplicantStatus.SCREENING: "Under Review",
            ApplicantStatus.SHORTLISTED: "Shortlisted",
            ApplicantStatus.INTERVIEW_SCHEDULED: "Interview Scheduled",
            ApplicantStatus.INTERVIEW_COMPLETED: "Interview Completed",
            ApplicantStatus.SELECTED: "Selected",
            ApplicantStatus.OFFER_EXTENDED: "Offer Extended",
            ApplicantStatus.OFFER_ACCEPTED: "Offer Accepted",
            ApplicantStatus.OFFER_DECLINED: "Offer Declined",
            ApplicantStatus.HIRED: "Hired",
            ApplicantStatus.REJECTED: "Not Selected",
            ApplicantStatus.WITHDRAWN: "Withdrawn",
        }
        return status_labels.get(status, status.value.replace("_", " ").title())

    def _public_org_identifier(self, org: Organization) -> str:
        """Return slug if present, else fallback to organization_id for public URLs."""
        return org.slug or str(org.organization_id)

    def send_application_confirmation(
        self, applicant: JobApplicant, org: Organization
    ) -> bool:
        """
        Send application confirmation email.

        Args:
            applicant: The job applicant
            org: The organization

        Returns:
            True if email sent successfully
        """
        return self.notification_service.send_application_confirmation(
            db=self.db,
            applicant_email=applicant.email,
            applicant_name=applicant.first_name,
            job_title=applicant.job_opening.job_title
            if applicant.job_opening
            else "Position",
            application_number=applicant.application_number,
            org_name=org.legal_name or org.trading_name or "Our Company",
            org_slug=self._public_org_identifier(org),
            organization_id=org.organization_id,
        )
