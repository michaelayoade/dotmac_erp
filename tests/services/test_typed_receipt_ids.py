"""A typed receipt value is a web link, not a stored-file id (unit level)."""

from __future__ import annotations

import json
import logging
import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from dotmac_files import FileError
from pydantic import ValidationError

from app.schemas.expense import ExpenseClaimItemCreate, ExpenseClaimItemRead
from app.schemas.people.expense import (
    ExpenseClaimItemCreate as PeopleItemCreate,
)
from app.services.careers.careers_service import (
    ApplicationSubmissionError,
    CareersService,
)
from app.services.expense.receipt_files import typed_receipt_ok
from app.services.file_access import stored_link_target
from app.services.forms.form_engine import FormEngineService, FormValidationError
from app.services.people.self_service_web import SelfServiceWebService

ORG = uuid.UUID("00000000-0000-0000-0000-000000000001")
OTHER = uuid.UUID("00000000-0000-0000-0000-000000000002")
FILE_ID = "11111111-1111-1111-1111-111111111111"
LINE_A = "22222222-2222-2222-2222-222222222222"
LINE_B = "33333333-3333-3333-3333-333333333333"
LINK = "https://example.test/receipts/1.pdf"


# ---- the rule ---------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        LINK,
        "http://example.test/a",
        json.dumps([LINK, "https://example.test/b"]),
    ],
)
def test_typed_value_accepts_web_links_and_empty(value):
    assert typed_receipt_ok(value)


@pytest.mark.parametrize(
    "value",
    [
        FILE_ID,
        "expense_receipts/2026/a.pdf",
        "/files/attachments/abc",
        "https://",
        "ftp://example.test/a",
        "javascript:alert(1)",
        json.dumps([LINK, FILE_ID]),
        json.dumps([FILE_ID]),
    ],
)
def test_typed_value_refuses_ids_paths_and_lists_holding_them(value):
    assert not typed_receipt_ok(value)


def test_unchanged_line_is_accepted_but_another_lines_id_is_not():
    on_line = json.dumps([LINK, LINE_A])
    assert typed_receipt_ok(on_line, existing=on_line)
    assert typed_receipt_ok(LINE_A, existing=on_line)
    assert not typed_receipt_ok(LINE_B, existing=on_line)
    assert not typed_receipt_ok(LINE_B, existing=None)


# ---- schemas ----------------------------------------------------------------


def _item_payload(**kw):
    return {
        "category_id": str(uuid.uuid4()),
        "expense_date": date(2026, 1, 1),
        "description": "x",
        "claimed_amount": "1.00",
        **kw,
    }


@pytest.mark.parametrize("schema", [ExpenseClaimItemCreate, PeopleItemCreate])
def test_create_schema_refuses_ids_and_accepts_links(schema):
    assert schema(**_item_payload(receipt_url=LINK)).receipt_url == LINK
    assert schema(**_item_payload()).receipt_url is None
    for bad in (FILE_ID, json.dumps([FILE_ID])):
        with pytest.raises(ValidationError):
            schema(**_item_payload(receipt_url=bad))


def test_read_schema_still_reads_an_old_stored_id():
    row = SimpleNamespace(
        **_item_payload(receipt_url=FILE_ID),
        item_id=uuid.uuid4(),
        organization_id=ORG,
        claim_id=uuid.uuid4(),
        approved_amount=None,
        sequence=1,
        category=None,
        expense_account_id=None,
        cost_center_id=None,
        receipt_number=None,
        vendor_name=None,
        is_travel_expense=False,
        travel_from=None,
        travel_to=None,
        distance_km=None,
        notes=None,
    )
    assert ExpenseClaimItemRead.model_validate(row).receipt_url == FILE_ID


def test_service_methods_carry_no_receipt_check():
    import inspect

    from app.services.expense import service_claims

    source = inspect.getsource(service_claims)
    assert "typed_receipt_ok" not in source


# ---- create and edit forms --------------------------------------------------


def _auth():
    auth = MagicMock()
    auth.organization_id = str(ORG)
    auth.person_id = str(uuid.uuid4())
    return auth


def _create(receipt_url):
    svc = SelfServiceWebService()
    db = MagicMock()
    with (
        patch.object(svc, "_get_employee_id", return_value=uuid.uuid4()),
        patch.object(svc, "_validate_expense_approver_selection"),
        patch("app.services.expense.receipt_files.stage_receipt") as stage,
        patch("app.services.people.self_service_web.ExpenseService") as expense,
    ):
        response = svc.expense_claim_create_response(
            _auth(),
            db,
            claim_date=date(2026, 2, 17),
            purpose="Test",
            expense_date=date(2026, 2, 17),
            items=[
                {
                    "category_id": str(uuid.uuid4()),
                    "description": "d",
                    "claimed_amount": "5.00",
                }
            ],
            receipt_url=receipt_url,
        )
    return response, expense, stage, db


@pytest.mark.parametrize(
    "bad", [FILE_ID, "expense_receipts/a.pdf", json.dumps([FILE_ID])]
)
def test_create_form_refuses_a_typed_id_and_writes_nothing(bad):
    response, expense, stage, db = _create(bad)
    assert response.status_code == 303
    assert "Use%20a%20web%20link" in response.headers["location"]
    expense.assert_not_called()
    stage.assert_not_called()
    db.commit.assert_not_called()


def test_create_form_accepts_a_web_link():
    response, expense, _, _ = _create(LINK)
    expense.return_value.create_claim.assert_called_once()
    items = expense.return_value.create_claim.call_args.kwargs["items"]
    assert items[0]["receipt_url"] == LINK


def _edit(items, current):
    svc = SelfServiceWebService()
    db = MagicMock()
    claim = SimpleNamespace(
        employee_id=uuid.uuid4(),
        status=__import__(
            "app.models.expense", fromlist=["ExpenseClaimStatus"]
        ).ExpenseClaimStatus.DRAFT,
        items=[
            SimpleNamespace(item_id=uuid.UUID(k), receipt_url=v)
            for k, v in current.items()
        ],
        recipient_bank_name=None,
        recipient_bank_code=None,
    )
    with (
        patch.object(svc, "_get_employee_id", return_value=claim.employee_id),
        patch.object(svc, "_validate_expense_approver_selection"),
        patch("app.services.people.self_service_web.ExpenseService") as expense,
    ):
        expense.return_value.get_claim.return_value = claim
        response = svc.expense_claim_update_response(
            _auth(), db, claim_id=uuid.uuid4(), items=items
        )
    return response, expense.return_value, db


def _line(item_id, receipt_url):
    return {
        "item_id": item_id,
        "expense_date": date(2026, 1, 1),
        "category_id": str(uuid.uuid4()),
        "description": "d",
        "claimed_amount": "1.00",
        "receipt_url": receipt_url,
    }


def test_edit_form_keeps_an_unchanged_line_and_accepts_links():
    response, svc, db = _edit(
        [_line(LINE_A, FILE_ID), _line(LINE_B, LINK)],
        {LINE_A: FILE_ID, LINE_B: None},
    )
    svc.update_claim.assert_called_once()
    assert svc.update_claim_item.call_count == 2
    db.commit.assert_called_once()


def test_edit_form_refuses_an_id_copied_from_another_line_and_writes_nothing():
    response, svc, db = _edit(
        [_line(LINE_A, FILE_ID), _line(LINE_B, FILE_ID)],
        {LINE_A: FILE_ID, LINE_B: None},
    )
    assert "Use+a+web+link" in response.headers["location"]
    svc.update_claim.assert_not_called()
    svc.update_claim_item.assert_not_called()
    svc.add_claim_item.assert_not_called()
    db.commit.assert_not_called()


def test_edit_form_refuses_a_bare_id_on_a_new_line():
    response, svc, db = _edit([_line(None, FILE_ID)], {LINE_A: FILE_ID})
    assert "Use+a+web+link" in response.headers["location"]
    svc.add_claim_item.assert_not_called()


# ---- receipt page -----------------------------------------------------------


def test_receipt_page_refuses_a_file_another_record_holds(caplog):
    from app.services.expense.web import ExpenseClaimsWebService

    item = MagicMock()
    item.receipt_url = FILE_ID
    db = MagicMock()
    db.scalar.return_value = item
    auth = MagicMock()
    auth.organization_id = str(ORG)
    with (
        patch("app.services.file_access.file_has_other_owner", return_value=True),
        patch("dotmac_files.download_target") as target,
        caplog.at_level(logging.WARNING),
    ):
        response = ExpenseClaimsWebService.claim_receipt_response(
            claim_id=str(uuid.uuid4()),
            item_id=str(uuid.uuid4()),
            auth=auth,
            db=db,
        )
    assert response.status_code == 303
    assert "Receipt+not+found" in response.headers["location"]
    target.assert_not_called()
    assert "reason=wrong_owner" in caplog.text


# ---- public job form --------------------------------------------------------


def _engine_check(file_url, *, exists=True, other_owner=False):
    engine = FormEngineService(MagicMock())
    with (
        patch(
            "dotmac_files.download_target",
            side_effect=None if exists else FileError("missing"),
        ),
        patch(
            "app.services.file_access.file_has_other_owner", return_value=other_owner
        ),
    ):
        engine._check_form_file(ORG, file_url)


GOOD = f"/files/form_attachments/{ORG}/staged/{FILE_ID}"


def test_form_file_accepts_this_organisations_staged_upload():
    _engine_check(GOOD)


@pytest.mark.parametrize(
    "value",
    [
        f"/files/form_attachments/{OTHER}/staged/{FILE_ID}",  # another organisation
        f"/files/resumes/{FILE_ID}",
        f"/files/attachments/{FILE_ID}",
        FILE_ID,
        "https://example.test/x.pdf",
        f"/files/form_attachments/{ORG}/staged/not-a-uuid",
        f"/files/form_attachments/{ORG}/staged/{FILE_ID}/../x",
        f"/files/form_attachments/{ORG}/staged/ABCDEF01-0000-0000-0000-000000000000",
    ],
)
def test_form_file_refuses_anything_else(value):
    with pytest.raises(FormValidationError, match="upload the file again"):
        _engine_check(value)


def test_form_file_refuses_a_missing_file_and_one_another_record_holds():
    with pytest.raises(FormValidationError, match="upload the file again"):
        _engine_check(GOOD, exists=False)
    with pytest.raises(FormValidationError, match="upload the file again"):
        _engine_check(GOOD, other_owner=True)


def test_validate_answers_checks_file_fields():
    from app.models.forms.form import FormFieldType

    engine = FormEngineService(MagicMock())
    field = SimpleNamespace(
        field_key="cv",
        label="CV",
        field_type=FormFieldType.FILE,
        is_required=False,
        system_mapping="",
        options=[],
    )
    version = SimpleNamespace(
        organization_id=ORG,
        sections=[SimpleNamespace(fields=[field])],
    )
    with pytest.raises(FormValidationError, match="upload the file again"):
        engine.validate_answers(
            version, {"cv": {"file_url": "/files/resumes/x", "file_name": "a.pdf"}}
        )


# ---- resume_file_id ---------------------------------------------------------


def test_resume_file_id_held_by_another_record_is_refused():
    db = MagicMock()
    db.scalar.return_value = None
    service = CareersService(db)
    job = SimpleNamespace(job_opening_id=uuid.uuid4())
    with (
        patch.object(service, "get_public_job", return_value=job),
        patch.object(
            service.resume_service,
            "get_resume_url",
            return_value=f"/files/resumes/{FILE_ID}",
        ),
        patch("app.services.file_access.file_has_other_owner", return_value=True),
        pytest.raises(ApplicationSubmissionError, match="upload the file again"),
    ):
        service.submit_application(
            ORG,
            uuid.uuid4(),
            first_name="A",
            last_name="B",
            email="a@example.test",
            resume_file_id=FILE_ID,
        )


# ---- template ---------------------------------------------------------------


def test_applicant_page_uses_the_shared_link_function():
    from pathlib import Path

    text = Path("templates/people/recruit/applicant_detail.html").read_text()
    assert text.count("| stored_link") >= 2
    assert "| applicant_cv_link(dynamic_answers)" in text
    assert "startswith(" not in text
    from app.templates import templates

    assert templates.env.filters["stored_link"] is stored_link_target


@pytest.mark.parametrize(
    "value,expected",
    [
        ("/files/resumes/abc", "/files/resumes/abc"),
        (
            f"/files/form_attachments/{ORG}/staged/{FILE_ID}",
            f"/files/form_attachments/{ORG}/staged/{FILE_ID}",
        ),
        (f"/uploads/resumes/{ORG}/cv.pdf", f"/files/resumes/{ORG}/cv.pdf"),
        ("https://example.test/cv.pdf", "https://example.test/cv.pdf"),
        ("http://example.test/cv.pdf", "http://example.test/cv.pdf"),
        ("HTTPS://example.test/CV.pdf", "https://example.test/CV.pdf"),
        ("Http://example.test/a", "http://example.test/a"),
    ],
)
def test_stored_link_accepted_forms(value, expected):
    assert stored_link_target(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "javascript:alert(1)",
        "JAVASCRIPT:alert(1)",
        "java\nscript:alert(1)",
        "data:text/html,x",
        "DATA:text/html,x",
        "//example.test/x",
        "/\\example.test",
        "https://",
        "ftp://example.test/x",
        "files/resumes/x",
        "/files/",
        "/uploads/resumes/",
        "/other/path",
        "/files/a b",
        "cv.pdf",
    ],
)
def test_stored_link_refused_forms(value):
    assert stored_link_target(value) is None


# ---- stored text that is not a valid address -------------------------------

BROKEN = ["https://[bad/cv.pdf", "http://[::1/cv.pdf", "https://[x]]/a"]


@pytest.mark.parametrize("value", BROKEN)
def test_stored_link_and_typed_receipt_do_not_raise_on_a_broken_address(value):
    from app.services.expense.web_common import (
        ExpenseWebCommonMixin as ExpenseWebCommon,
    )

    assert stored_link_target(value) is None
    assert typed_receipt_ok(value) is False
    assert ExpenseWebCommon._is_remote_receipt(value) is False


def _render_applicant_page(resume_url, answer_url, answers=None):
    from jinja2 import DictLoader

    from app.templates import templates

    env = templates.env.overlay(
        loader=__import__("jinja2").ChoiceLoader(
            [
                DictLoader(
                    {
                        "people/base_people.html": (
                            "{% block page_title %}{% endblock %}"
                            "{% block breadcrumbs %}{% endblock %}"
                            "{% block content %}{% endblock %}"
                        )
                    }
                ),
                templates.env.loader,
            ]
        )
    )

    class Anything:
        def __getattr__(self, name):
            return None

    applicant = Anything()
    applicant.full_name = "Test Person"
    applicant.resume_url = resume_url
    applicant.applicant_id = uuid.uuid4()
    answer = SimpleNamespace(
        field_type_snapshot="FILE",
        field_label_snapshot="CV",
        file_url=answer_url,
        file_name="cv.pdf",
        display_value="shown as text",
    )
    return env.get_template("people/recruit/applicant_detail.html").render(
        request=SimpleNamespace(
            state=SimpleNamespace(csrf_form=""), url=SimpleNamespace(path="/")
        ),
        applicant=applicant,
        dynamic_answers=answers if answers is not None else [answer],
    )


@pytest.mark.parametrize("value", BROKEN)
def test_applicant_page_renders_with_a_broken_stored_address(value):
    html = _render_applicant_page(value, value)
    assert "View Resume" not in html
    assert "shown as text" in html
    assert (
        value not in html.replace("&#34;", '"')
        or "href" not in html.split(value)[0][-10:]
    )


def test_applicant_page_links_the_older_resume_form_at_its_repaired_address():
    html = _render_applicant_page(f"/uploads/resumes/{ORG}/cv.pdf", None)
    assert f'href="/files/resumes/{ORG}/cv.pdf"' in html
    assert "/uploads/resumes/" not in html


# ---- A1: the CV link of an older form address ------------------------------

STAGED = f"/files/form_attachments/{ORG}/staged/{FILE_ID}"
STAGED_2 = f"/files/form_attachments/{ORG}/staged/{LINE_A}"
OLD_FORM_LINK = f"/files/form_attachments/{ORG}/a1b2c3d4e5f6.pdf"


def _answer(url, mapping, label="CV"):
    return SimpleNamespace(
        field_type_snapshot="FILE",
        field_label_snapshot=label,
        file_url=url,
        file_name="cv.pdf",
        display_value="shown as text",
        field=SimpleNamespace(system_mapping=mapping),
    )


def test_old_form_link_with_one_resume_answer_links_the_staged_address():
    from app.services.file_access import applicant_cv_link

    answers = [_answer(STAGED, "resume")]
    assert applicant_cv_link(OLD_FORM_LINK, answers) == STAGED
    html = _render_applicant_page(OLD_FORM_LINK, None, answers)
    assert f'href="{STAGED}"' in html
    assert "View Resume" in html


@pytest.mark.parametrize(
    "answers",
    [
        [_answer(STAGED, "other")],
        [_answer(STAGED, None)],
        [],
        [_answer(STAGED, "resume"), _answer(STAGED_2, "resume", "CV 2")],
        [_answer(f"/files/form_attachments/{ORG}/other.pdf", "resume")],
    ],
    ids=["other-mapping", "no-mapping", "none", "two-different", "not-staged"],
)
def test_old_form_link_without_exactly_one_resume_answer_shows_no_link(answers):
    from app.services.file_access import applicant_cv_link

    assert applicant_cv_link(OLD_FORM_LINK, answers) is None
    html = _render_applicant_page(OLD_FORM_LINK, None, answers)
    assert "View Resume" not in html
    assert OLD_FORM_LINK not in html
    # the answers section still lists the files
    if answers:
        assert "cv.pdf" in html


def test_two_answers_with_the_same_resume_address_are_one_match():
    from app.services.file_access import applicant_cv_link

    answers = [_answer(STAGED, "resume"), _answer(STAGED, "resume", "CV copy")]
    assert applicant_cv_link(OLD_FORM_LINK, answers) == STAGED


@pytest.mark.parametrize(
    "value",
    [
        "/files/resumes/abc",
        STAGED,
        "https://example.test/cv.pdf",
        f"/uploads/resumes/{ORG}/cv.pdf",
        "javascript:alert(1)",
        "//example.test/x",
        "https://[bad/cv.pdf",
        None,
    ],
)
def test_other_resume_links_behave_like_stored_link_target(value):
    from app.services.file_access import applicant_cv_link

    answers = [_answer(STAGED_2, "resume")]
    assert applicant_cv_link(value, answers) == stored_link_target(value)
