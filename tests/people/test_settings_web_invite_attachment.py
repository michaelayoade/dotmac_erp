from __future__ import annotations

from io import BytesIO
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import select
from starlette.datastructures import UploadFile

from app.models.domain_settings import DomainSetting, SettingDomain, SettingValueType
from app.services.people import (
    PEOPLE_SETTINGS_DOMAIN,
    REQUIRE_DOB_FOR_CHECKIN_SETTING,
)
from app.services.people.hr.invite_attachment import (
    set_default_invite_attachment_metadata,
)
from app.services.people.settings_web import people_settings_web_service
from app.services.settings_spec import get_spec
from app.web.deps import WebAuthContext
from app.web.people.settings import download_default_invite_attachment


def test_dob_check_in_requirement_spec_defaults_off() -> None:
    spec = get_spec(PEOPLE_SETTINGS_DOMAIN, REQUIRE_DOB_FOR_CHECKIN_SETTING)

    assert spec is not None
    assert spec.value_type == SettingValueType.boolean
    assert spec.default is False
    assert spec.label == "Require Date of Birth for ERP Check-In"


def test_dob_check_in_requirement_persists_per_organization(db_session, person):
    db_session.info["organization_id"] = person.organization_id

    initial = people_settings_web_service.get_check_in_requirements_context(
        db_session, person.organization_id
    )
    assert initial["require_dob_for_erp_checkin"] is False

    people_settings_web_service.update_check_in_requirements(
        db_session,
        person.organization_id,
        require_dob_for_erp_checkin=True,
        changed_by_id=person.id,
    )

    stored = db_session.scalar(
        select(DomainSetting).where(
            DomainSetting.domain == PEOPLE_SETTINGS_DOMAIN,
            DomainSetting.key == REQUIRE_DOB_FOR_CHECKIN_SETTING,
            DomainSetting.organization_id == person.organization_id,
        )
    )
    assert stored is not None
    assert stored.value_type == SettingValueType.boolean
    assert stored.value_text == "true"
    assert (
        people_settings_web_service.get_check_in_requirements_context(
            db_session, person.organization_id
        )["require_dob_for_erp_checkin"]
        is True
    )

    people_settings_web_service.update_check_in_requirements(
        db_session,
        person.organization_id,
        require_dob_for_erp_checkin=False,
        changed_by_id=person.id,
    )
    assert (
        people_settings_web_service.get_check_in_requirements_context(
            db_session, person.organization_id
        )["require_dob_for_erp_checkin"]
        is False
    )


def test_employee_invite_email_context_matches_invite_flow(db_session, person):
    preview = people_settings_web_service.get_employee_invite_email_context(
        db_session,
        person.organization_id,
    )

    assert preview["subject"] == "Reset your password"
    assert "Hi {name}" in preview["body_html"]
    assert "Reset password" in preview["body_html"]
    assert preview["next_url"] == "/people/self/tax-info"
    assert preview["link_pattern"] == (
        "{app_url}/reset-password?token=<secure-token>&next=/people/self/tax-info"
    )
    assert "Work email first" in preview["recipients"]
    assert preview["email_module"] == "ADMIN"
    assert "welcome pack" in preview["attachment"]


def test_update_employee_invite_email_template_stores_org_setting(db_session, person):
    success, error = people_settings_web_service.update_employee_invite_email_template(
        db_session,
        person.organization_id,
        {
            "employee_invite_subject": "Welcome to Dotmac",
            "employee_invite_body_html": "<p>Hello {name}</p><p>{reset_link}</p>",
            "employee_invite_body_text": "Hello {name}: {reset_link}",
        },
    )

    assert success is True
    assert error is None

    preview = people_settings_web_service.get_employee_invite_email_context(
        db_session,
        person.organization_id,
    )
    assert preview["subject"] == "Welcome to Dotmac"
    assert preview["body_html"] == "<p>Hello {name}</p><p>{reset_link}</p>"
    assert preview["body_text"] == "Hello {name}: {reset_link}"


@pytest.mark.asyncio
async def test_update_default_invite_attachment_stores_org_setting(
    db_session, person, monkeypatch
):
    staged: dict[str, bytes] = {}

    def _stage(db, org_id, *, file_data, content_type, original_filename):
        prepared = MagicMock()
        prepared.id = uuid4()
        prepared.storage_key = f"tenants/{org_id}/files/{prepared.id}"
        prepared.size_bytes = len(file_data)
        staged[prepared.storage_key] = file_data
        return prepared

    monkeypatch.setattr(
        "app.services.people.settings_web.stage_default_invite_attachment", _stage
    )

    success, error = await people_settings_web_service.update_default_invite_attachment(
        db_session,
        person.organization_id,
        file=UploadFile(BytesIO(b"%PDF welcome pack"), filename="welcome.pdf"),
    )

    assert success is True
    assert error is None

    setting = db_session.scalar(
        select(DomainSetting).where(
            DomainSetting.domain == SettingDomain.settings,
            DomainSetting.key == "hr_default_employee_invite_attachment",
            DomainSetting.organization_id == person.organization_id,
            DomainSetting.is_active.is_(True),
        )
    )
    assert setting is not None
    assert setting.value_json["filename"] == "welcome.pdf"
    assert setting.value_json["content_type"] == "application/pdf"
    assert staged[setting.value_json["s3_key"]] == b"%PDF welcome pack"


@pytest.mark.asyncio
async def test_update_default_invite_attachment_can_clear_existing(
    db_session, person, monkeypatch
):
    deleted: list[str] = []

    def _stage(db, org_id, *, file_data, content_type, original_filename):
        prepared = MagicMock()
        prepared.id = uuid4()
        prepared.storage_key = f"tenants/{org_id}/files/{prepared.id}"
        prepared.size_bytes = len(file_data)
        return prepared

    monkeypatch.setattr(
        "app.services.people.settings_web.stage_default_invite_attachment", _stage
    )
    monkeypatch.setattr(
        "app.services.people.settings_web.delete_invite_attachment_object",
        lambda db, org_id, metadata: deleted.append(metadata["s3_key"]),
    )

    await people_settings_web_service.update_default_invite_attachment(
        db_session,
        person.organization_id,
        file=UploadFile(BytesIO(b"%PDF welcome pack"), filename="welcome.pdf"),
    )
    deleted.clear()
    setting = db_session.scalar(
        select(DomainSetting).where(
            DomainSetting.domain == SettingDomain.settings,
            DomainSetting.key == "hr_default_employee_invite_attachment",
            DomainSetting.organization_id == person.organization_id,
        )
    )
    s3_key = setting.value_json["s3_key"]

    success, error = await people_settings_web_service.update_default_invite_attachment(
        db_session,
        person.organization_id,
        file=None,
        remove_existing=True,
    )

    assert success is True
    assert error is None
    assert setting.is_active is False
    assert deleted == [s3_key]


@pytest.mark.asyncio
async def test_download_default_invite_attachment_returns_file(
    db_session, person, monkeypatch
):
    file_id = uuid4()
    readable = MagicMock()
    readable.__enter__.return_value = readable
    readable.__exit__.return_value = False
    readable.read.return_value = b"welcome pack"
    set_default_invite_attachment_metadata(
        db_session,
        person.organization_id,
        {
            "s3_key": f"tenants/{person.organization_id}/files/{file_id}",
            "filename": "welcome.pdf",
            "content_type": "application/pdf",
        },
    )
    db_session.commit()
    monkeypatch.setattr(
        "app.services.storage.get_dotmac_files_provider",
        lambda: MagicMock(),
    )
    monkeypatch.setattr("dotmac_files.download_target", lambda *a, **k: MagicMock())
    monkeypatch.setattr("dotmac_files.open_object", lambda *a, **k: readable)

    auth = WebAuthContext(
        is_authenticated=True,
        person_id=person.id,
        organization_id=person.organization_id,
        roles=["hr_manager"],
        scopes=["hr:access"],
    )

    response = await download_default_invite_attachment(auth=auth, db=db_session)

    assert response.body == b"welcome pack"
    assert response.media_type == "application/pdf"
    assert response.headers["Content-Disposition"] == (
        "attachment; filename=\"welcome.pdf\"; filename*=UTF-8''welcome.pdf"
    )
