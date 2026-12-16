"""Participant paging keeps large event lists bounded and private."""

from __future__ import annotations

from importlib import import_module
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.models.organization_calendar import ParticipantMembershipStatus
from app.services.organization_calendar import (
    CalendarError,
    OrganizationCalendarService,
)
from app.web.deps import get_db_for_org, require_web_auth
from app.web.people import router as people_router


def test_participant_pages_are_bounded_searchable_and_active_only() -> None:
    owner_id = uuid4()
    participants = [
        SimpleNamespace(
            participant_id=uuid4(),
            person_id=owner_id if number == 0 else uuid4(),
            participant_name=f"Person {number:02d}",
            participant_email=f"person{number:02d}@example.test",
            membership_status=ParticipantMembershipStatus.ACTIVE.value,
        )
        for number in range(45)
    ]
    participants.append(
        SimpleNamespace(
            participant_id=uuid4(),
            person_id=uuid4(),
            participant_name="Removed Person",
            participant_email="removed@example.test",
            membership_status=ParticipantMembershipStatus.REMOVED.value,
        )
    )
    event = SimpleNamespace(created_by_id=owner_id, participants=participants[::-1])

    first = OrganizationCalendarService.participant_page(event)
    second = OrganizationCalendarService.participant_page(event, page=2)
    last = OrganizationCalendarService.participant_page(event, page=99)
    found = OrganizationCalendarService.participant_page(event, search="PERSON44@")

    assert (first["page"], first["total"], first["total_pages"]) == (1, 45, 3)
    assert len(first["items"]) == len(second["items"]) == 20
    assert [item["name"] for item in last["items"]] == [
        f"Person {number:02d}" for number in range(40, 45)
    ]
    assert first["items"][0]["is_owner"] is True
    assert found["total"] == 1
    assert found["items"][0]["email"] == "person44@example.test"


@pytest.mark.parametrize(
    ("module_name", "path", "lookup_method"),
    [
        ("app.web.organization_calendar", "/people/calendar/events", "get_event"),
        (
            "app.web.people.self_service_calendar",
            "/people/self/calendar/events",
            "get_visible_event_for_person",
        ),
    ],
)
def test_participant_page_uses_existing_event_visibility(
    module_name: str, path: str, lookup_method: str
) -> None:
    module = import_module(module_name)
    event_id = uuid4()
    auth = SimpleNamespace(
        organization_id=uuid4(),
        person_id=uuid4(),
        has_permission=lambda _permission: True,
        has_any_permission=lambda _permissions: True,
        has_module_access=lambda _module: True,
    )
    app = FastAPI()
    app.include_router(people_router)
    app.dependency_overrides[require_web_auth] = lambda: auth
    db = MagicMock()
    app.dependency_overrides[get_db_for_org] = lambda: db
    expected = {"items": [], "page": 2, "total": 21, "total_pages": 2}

    with patch.object(module, "OrganizationCalendarService") as service_type:
        service_type.return_value.participant_page.return_value = expected
        response = TestClient(app).get(
            f"{path}/{event_id}/participants", params={"page": 2, "q": "Ada"}
        )
        assert response.status_code == 200
        assert response.json() == expected
        lookup = getattr(service_type.return_value, lookup_method)
        if lookup_method == "get_event":
            lookup.assert_called_once_with(event_id)
        else:
            lookup.assert_called_once_with(event_id, auth.person_id)
        service_type.return_value.participant_page.assert_called_once_with(
            lookup.return_value, page=2, search="Ada"
        )

        lookup.side_effect = CalendarError("Calendar event was not found.")
        denied = TestClient(app).get(f"{path}/{event_id}/participants")
        assert denied.status_code == 404
