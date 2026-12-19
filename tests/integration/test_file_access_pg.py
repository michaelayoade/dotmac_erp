"""Download owner lookups on real rows, two organisations (PostgreSQL).

Forms tables have no row-level security, so the organisation filter in the
query is the only guard: each lookup is checked for its right owner, a
wrong owner and the other organisation. Storage is faked.
"""

from __future__ import annotations

import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy import text

from app.api import files as files_api
from app.models.finance.automation.generated_document import (
    DocumentStatus,
    GeneratedDocument,
    OutputFormat,
)
from app.models.finance.common.attachment import Attachment, AttachmentCategory
from app.models.finance.core_org.organization import Organization
from app.models.forms.form import DynamicFormAnswer, DynamicFormSubmission
from app.models.people.recruit.job_applicant import JobApplicant
from app.services import file_access

pytestmark = pytest.mark.integration


class Auth:
    def __init__(self, org_id, *, hr=False, admin=False, perms=()):
        self.organization_id = org_id
        self.person_id = uuid.uuid4()
        self.is_admin = admin
        self._hr = hr
        self._perms = set(perms)
        self.is_technician = False

    def has_module_access(self, module):
        return self.is_admin or (self._hr and module == "people")

    def has_permission(self, perm):
        return self.is_admin or perm in self._perms

    def has_any_permission(self, perms):
        return any(self.has_permission(p) for p in perms)


def _org(db, name):
    org = Organization(
        organization_code=f"FA-{uuid.uuid4().hex[:8].upper()}",
        legal_name=name,
        functional_currency_code="USD",
        presentation_currency_code="USD",
        fiscal_year_end_month=12,
        fiscal_year_end_day=31,
        is_active=True,
    )
    db.add(org)
    db.flush()
    return org.organization_id


@pytest.fixture
def two_orgs(db):
    # Foreign keys are not under test; the owner lookups are.
    db.execute(text("SET LOCAL session_replication_role = 'replica'"))
    return _org(db, "Org A"), _org(db, "Org B")


def _applicant(db, org_id, resume_url):
    row = JobApplicant(
        organization_id=org_id,
        application_number=f"APP-{uuid.uuid4().hex[:8]}",
        job_opening_id=uuid.uuid4(),
        first_name="Test",
        last_name="Applicant",
        email=f"{uuid.uuid4()}@example.test",
        applied_on=date(2026, 1, 1),
        resume_url=resume_url,
    )
    db.add(row)
    db.flush()
    return row


def _answer(db, org_id, file_url, subject_type="JOB_APPLICANT"):
    submission = DynamicFormSubmission(
        organization_id=org_id,
        form_version_id=uuid.uuid4(),
        subject_type=subject_type,
        subject_id=uuid.uuid4(),
    )
    db.add(submission)
    db.flush()
    answer = DynamicFormAnswer(
        submission_id=submission.submission_id,
        field_id=uuid.uuid4(),
        field_key_snapshot="cv",
        field_label_snapshot="CV",
        field_type_snapshot="file",
        file_url=file_url,
    )
    db.add(answer)
    db.flush()
    return answer


def _opened():
    target = SimpleNamespace(
        original_filename="cv.pdf", detected_media_type="application/pdf", size_bytes=4
    )
    readable = MagicMock()
    readable.__enter__.return_value = readable
    readable.__exit__.return_value = False
    readable.read.side_effect = [b"%PDF", b""]
    return target, readable


def test_resume_owner_lookup_is_organisation_scoped(db, two_orgs):
    org_a, org_b = two_orgs
    file_id = str(uuid.uuid4())
    _applicant(db, org_a, f"/files/resumes/{file_id}")
    forms = file_access.resume_reference_forms(org_a, None, file_id)

    assert file_access.applicant_with_resume(db, org_a, forms) is not None
    assert file_access.applicant_with_resume(db, org_b, forms) is None
    assert (
        file_access.applicant_with_resume(db, org_a, [f"/files/resumes/{uuid.uuid4()}"])
        is None
    )


def test_resume_route_right_owner_wrong_owner_other_organisation(db, two_orgs):
    org_a, org_b = two_orgs
    file_id = uuid.uuid4()
    _applicant(db, org_a, f"/files/resumes/{file_id}")
    unattached = uuid.uuid4()

    def call(auth, fid):
        with patch.object(files_api, "_open_staged", return_value=_opened()):
            return files_api.download_resume_by_id(str(fid), auth=auth, db=db)

    assert isinstance(call(Auth(org_a, hr=True), file_id), StreamingResponse)
    for auth, fid in [
        (Auth(org_a, hr=False), file_id),  # no HR access
        (Auth(org_a, hr=True), unattached),  # not an applicant's file
        (Auth(org_b, hr=True), file_id),  # another organisation
    ]:
        with pytest.raises(HTTPException) as exc:
            call(auth, fid)
        assert exc.value.status_code == 404 and exc.value.detail == "File not found"


def test_form_answer_lookup_requires_job_applicant_subject_and_organisation(
    db, two_orgs
):
    org_a, org_b = two_orgs
    file_id = uuid.uuid4()
    path = f"/files/form_attachments/{org_a}/staged/{file_id}"
    _answer(db, org_a, path)
    other_subject = uuid.uuid4()
    other_path = f"/files/form_attachments/{org_a}/staged/{other_subject}"
    _answer(db, org_a, other_path, subject_type="SOMETHING_ELSE")

    assert file_access.form_answer_applicant(db, org_a, path) is not None
    assert file_access.form_answer_applicant(db, org_b, path) is None
    assert file_access.form_answer_applicant(db, org_a, other_path) is None
    assert (
        file_access.form_answer_applicant(
            db, org_a, f"/files/form_attachments/{org_a}/staged/{uuid.uuid4()}"
        )
        is None
    )


def test_form_file_route_for_hr_owner_and_not_for_others(db, two_orgs):
    org_a, org_b = two_orgs
    file_id = uuid.uuid4()
    _answer(db, org_a, f"/files/form_attachments/{org_a}/staged/{file_id}")

    with patch.object(files_api, "_open_staged", return_value=_opened()):
        ok = files_api.download_staged_form_attachment(
            org_a, file_id, auth=Auth(org_a, hr=True), db=db
        )
        assert isinstance(ok, StreamingResponse)
        for auth, org in [
            (Auth(org_a), org_a),
            (Auth(org_b, hr=True), org_a),
            (Auth(org_b, hr=True), org_b),
        ]:
            with pytest.raises(HTTPException) as exc:
                files_api.download_staged_form_attachment(
                    org, file_id, auth=auth, db=db
                )
            assert exc.value.status_code == 404


def _attachment(db, org_id, entity_type):
    row = Attachment(
        organization_id=org_id,
        entity_type=entity_type,
        entity_id=uuid.uuid4(),
        file_name="a.pdf",
        file_path=f"tenants/{org_id}/files/{uuid.uuid4()}",
        file_size=4,
        content_type="application/pdf",
        category=AttachmentCategory.OTHER,
        storage_provider="S3",
        uploaded_by=uuid.uuid4(),
    )
    db.add(row)
    db.flush()
    return row


def test_attachment_route_by_owner_type_and_organisation(db, two_orgs):
    org_a, org_b = two_orgs
    invoice = _attachment(db, org_a, "SUPPLIER_INVOICE")
    project = _attachment(db, org_a, "PROJECT")

    def call(auth, row):
        with patch.object(files_api, "_open_staged", return_value=_opened()):
            return files_api.download_attachment(
                str(row.attachment_id), auth=auth, db=db
            )

    ap_user = Auth(org_a, perms={"ap:invoices:read"})
    assert isinstance(call(ap_user, invoice), StreamingResponse)
    for auth, row in [
        (ap_user, project),  # right user, wrong type
        (Auth(org_a), invoice),  # sign-in only
        (Auth(org_b, admin=True), invoice),  # other organisation
    ]:
        with pytest.raises(HTTPException) as exc:
            call(auth, row)
        assert exc.value.status_code == 404 and exc.value.detail == "File not found"


def test_generated_document_route_and_legacy_path(db, two_orgs):
    org_a, org_b = two_orgs
    doc = GeneratedDocument(
        organization_id=org_a,
        template_id=uuid.uuid4(),
        template_version=1,
        entity_type="JOB_OFFER",
        entity_id=uuid.uuid4(),
        document_number="OFFER-1",
        document_date=date(2026, 1, 1),
        output_format=OutputFormat.PDF,
        status=DocumentStatus.FINAL,
        created_by=uuid.uuid4(),
        file_path=f"generated_docs/{org_a}/offer.pdf",
    )
    db.add(doc)
    db.flush()

    with patch.object(
        files_api, "_stream_s3_file", return_value=StreamingResponse(iter([b""]))
    ):
        assert isinstance(
            files_api.download_generated_document(
                doc.document_id, auth=Auth(org_a, hr=True), db=db
            ),
            StreamingResponse,
        )
        assert isinstance(
            files_api.legacy_download_generated(
                org_a, "offer.pdf", auth=Auth(org_a, hr=True), db=db
            ),
            StreamingResponse,
        )
        for call in (
            lambda: files_api.download_generated_document(
                doc.document_id, auth=Auth(org_a), db=db
            ),
            lambda: files_api.download_generated_document(
                doc.document_id, auth=Auth(org_b, admin=True), db=db
            ),
            lambda: files_api.legacy_download_generated(
                org_a, "offer.pdf", auth=Auth(org_a), db=db
            ),
            lambda: files_api.legacy_download_generated(
                org_b, "offer.pdf", auth=Auth(org_b, admin=True), db=db
            ),
        ):
            with pytest.raises(HTTPException) as exc:
                call()
            assert exc.value.status_code == 404


def test_module_wrappers_refuse_other_types_and_keep_the_row(db, two_orgs):
    from app.services.finance.ap.web import ap_web_service
    from app.services.finance.ar.web import ar_web_service
    from app.services.operations.inv_web import operations_inv_web_service

    org_a, org_b = two_orgs
    invoice = _attachment(db, org_a, "SUPPLIER_INVOICE")
    customer_invoice = _attachment(db, org_a, "CUSTOMER_INVOICE")
    project = _attachment(db, org_a, "PROJECT")
    admin = Auth(org_a, admin=True)

    for service, row in [
        (ar_web_service, invoice),
        (operations_inv_web_service, invoice),
        (ap_web_service, customer_invoice),
        (ap_web_service, project),
        (ar_web_service, project),
        (operations_inv_web_service, customer_invoice),
    ]:
        att_id = str(row.attachment_id)
        down = service.download_attachment_response(att_id, admin, db)
        assert "Attachment+not+found" in down.headers["location"]
        gone = service.delete_attachment_response(att_id, admin, db)
        assert "Attachment+not+found" in gone.headers["location"]
        assert db.get(Attachment, row.attachment_id) is not None

    # another organisation's id is not found either
    other_org_admin = Auth(org_b, admin=True)
    down = ap_web_service.download_attachment_response(
        str(invoice.attachment_id), other_org_admin, db
    )
    assert "Attachment+not+found" in down.headers["location"]
    assert db.get(Attachment, invoice.attachment_id) is not None

    # the right module and permission is redirected to the files route
    ok = ap_web_service.download_attachment_response(
        str(invoice.attachment_id),
        Auth(org_a, perms={"ap:invoices:read"}),
        db,
    )
    assert ok.headers["location"] == f"/files/attachments/{invoice.attachment_id}"


# ---- A1: the CV link of an older form address, on real rows -----------------


def _form_with_fields(db, org_id, job):
    from tests.integration.test_file_other_owner_pg import _fill

    from app.models.forms.form import (
        DynamicForm,
        DynamicFormField,
        DynamicFormSection,
        DynamicFormVersion,
        FormFieldType,
        FormStatus,
    )

    form = _fill(
        DynamicForm,
        organization_id=org_id,
        owner_entity_type="RECRUIT_JOB",
        owner_entity_id=job.job_opening_id,
    )
    db.add(form)
    db.flush()
    version = _fill(
        DynamicFormVersion,
        form_id=form.form_id,
        organization_id=org_id,
        status=FormStatus.PUBLISHED,
    )
    db.add(version)
    db.flush()
    section = _fill(
        DynamicFormSection, form_version_id=version.form_version_id, sort_order=1
    )
    db.add(section)
    db.flush()
    fields = {}
    for order, (key, ftype, mapping, required) in enumerate(
        [
            ("full_name", FormFieldType.TEXT, "display_name", True),
            ("email", FormFieldType.EMAIL, "email", True),
            ("cv", FormFieldType.FILE, "resume", False),
        ]
    ):
        field = _fill(
            DynamicFormField,
            form_version_id=version.form_version_id,
            section_id=section.section_id,
            field_key=key,
            label=key,
            field_type=ftype,
            system_mapping=mapping,
            is_required=required,
            sort_order=order,
        )
        db.add(field)
        fields[key] = field
    job.application_form_version_id = version.form_version_id
    db.flush()
    return version, fields


def _open_job(db, org_id):
    from tests.integration.test_file_other_owner_pg import _fill

    from app.models.people.recruit.job_opening import JobOpening, JobOpeningStatus

    job = _fill(
        JobOpening,
        organization_id=org_id,
        job_code=f"J-{uuid.uuid4().hex[:6]}",
        status=JobOpeningStatus.OPEN,
    )
    db.add(job)
    db.flush()
    return job


def test_applicant_with_old_form_link_opens_the_linked_answer_for_hr_only(db, two_orgs):
    from app.services import file_access as fa

    org_a, org_b = two_orgs
    job = _open_job(db, org_a)
    _, fields = _form_with_fields(db, org_a, job)
    file_id = uuid.uuid4()
    path = f"/files/form_attachments/{org_a}/staged/{file_id}"
    applicant = _applicant(db, org_a, f"/files/form_attachments/{org_a}/a1b2c3d4.pdf")
    submission = DynamicFormSubmission(
        organization_id=org_a,
        form_version_id=fields["cv"].form_version_id,
        subject_type="JOB_APPLICANT",
        subject_id=applicant.applicant_id,
    )
    db.add(submission)
    db.flush()
    db.add(
        DynamicFormAnswer(
            submission_id=submission.submission_id,
            field_id=fields["cv"].field_id,
            field_key_snapshot="cv",
            field_label_snapshot="CV",
            field_type_snapshot="FILE",
            file_url=path,
        )
    )
    db.flush()

    from app.services.forms.form_engine import FormEngineService

    answers = FormEngineService(db).detail_answers(org_a, applicant.applicant_id)
    link = fa.applicant_cv_link(applicant.resume_url, answers)
    assert link == path

    with patch.object(files_api, "_open_staged", return_value=_opened()):
        assert isinstance(
            files_api.download_staged_form_attachment(
                org_a, file_id, auth=Auth(org_a, hr=True), db=db
            ),
            StreamingResponse,
        )
        with pytest.raises(HTTPException) as exc:
            files_api.download_staged_form_attachment(
                org_a, file_id, auth=Auth(org_a), db=db
            )
        assert exc.value.status_code == 404


# ---- A2: an earlier application is checked before the form is saved --------


def _apply(db, org_id, job, fields, email):
    from app.services.careers.careers_service import CareersService

    answers = {"full_name": "Test Person", "email": email}
    with patch("app.services.careers.careers_service.send_new_applicant_notification"):
        return CareersService(db).submit_dynamic_application(
            org_id, job.job_opening_id, answers
        )


def _counts(db, org_id):
    from sqlalchemy import func, select

    return (
        db.scalar(
            select(func.count())
            .select_from(DynamicFormSubmission)
            .where(DynamicFormSubmission.organization_id == org_id)
        ),
        db.scalar(
            select(func.count())
            .select_from(JobApplicant)
            .where(JobApplicant.organization_id == org_id)
        ),
    )


def test_a_repeat_application_saves_nothing_when_the_web_session_commits(db, two_orgs):
    from app.services.careers.careers_service import ApplicationSubmissionError

    org_a, _ = two_orgs
    job = _open_job(db, org_a)
    _, fields = _form_with_fields(db, org_a, job)
    _apply(db, org_a, job, fields, "repeat@example.test")
    assert _counts(db, org_a) == (1, 1)
    with pytest.raises(ApplicationSubmissionError, match="already applied"):
        _apply(db, org_a, job, fields, "repeat@example.test")
    db.commit()  # the web route commits after showing the refusal
    assert _counts(db, org_a) == (1, 1)


def test_a_repeat_application_through_the_api_leaves_one_submission(db, two_orgs):
    from app.services.careers.careers_service import ApplicationSubmissionError

    org_a, _ = two_orgs
    job = _open_job(db, org_a)
    _, fields = _form_with_fields(db, org_a, job)
    _apply(db, org_a, job, fields, "api@example.test")
    db.commit()
    with pytest.raises(ApplicationSubmissionError):
        _apply(db, org_a, job, fields, "api@example.test")
    db.rollback()  # the API route raises, so the request is undone
    assert _counts(db, org_a) == (1, 1)


def test_a_first_application_saves_its_answers_and_resume_link(db, two_orgs):
    org_a, _ = two_orgs
    job = _open_job(db, org_a)
    _, fields = _form_with_fields(db, org_a, job)
    file_id = uuid.uuid4()
    path = f"/files/form_attachments/{org_a}/staged/{file_id}"
    from app.services.careers.careers_service import CareersService

    answers = {
        "full_name": "First Person",
        "email": "first@example.test",
        "cv": {"file_url": path, "file_name": "cv.pdf"},
    }
    with (
        patch("app.services.careers.careers_service.send_new_applicant_notification"),
        patch("dotmac_files.download_target"),
    ):
        applicant = CareersService(db).submit_dynamic_application(
            org_a, job.job_opening_id, answers
        )
    assert applicant.resume_url == path
    submission = db.get(DynamicFormSubmission, applicant.form_submission_id)
    assert submission.subject_type == "JOB_APPLICANT"
    assert submission.subject_id == applicant.applicant_id
    assert [a.file_url for a in submission.answers if a.file_url] == [path]


# ---- the form-file rule stays fixed -----------------------------------------


def test_form_answer_with_no_subject_type_is_closed_to_hr_and_admin(db, two_orgs):
    org_a, _ = two_orgs
    file_id = uuid.uuid4()
    path = f"/files/form_attachments/{org_a}/staged/{file_id}"
    _answer(db, org_a, path, subject_type=None)
    assert file_access.form_answer_applicant(db, org_a, path) is None
    with patch.object(files_api, "_open_staged", return_value=_opened()):
        for auth in (Auth(org_a, hr=True), Auth(org_a, admin=True)):
            with pytest.raises(HTTPException) as exc:
                files_api.download_staged_form_attachment(
                    org_a, file_id, auth=auth, db=db
                )
            assert exc.value.status_code == 404
            assert exc.value.detail == "File not found"
