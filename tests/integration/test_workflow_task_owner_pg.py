"""Workflow tasks change only for the person they are assigned to (PostgreSQL)."""

from __future__ import annotations

import datetime as dt
import uuid

import pytest
from sqlalchemy import text

from app.models.finance.core_org.organization import Organization
from app.models.workflow_task import WorkflowTask, WorkflowTaskStatus
from app.services.workflow_task_service import WorkflowTaskService

pytestmark = pytest.mark.integration


@pytest.fixture
def setup(db):
    db.execute(text("SET LOCAL session_replication_role = 'replica'"))
    org = Organization(
        organization_code=f"WT-{uuid.uuid4().hex[:8].upper()}",
        legal_name="Org",
        functional_currency_code="USD",
        presentation_currency_code="USD",
        fiscal_year_end_month=12,
        fiscal_year_end_day=31,
        is_active=True,
    )
    db.add(org)
    db.flush()
    me, other = uuid.uuid4(), uuid.uuid4()

    def task(assignee):
        row = WorkflowTask(
            organization_id=org.organization_id,
            source_type="t",
            source_id=uuid.uuid4(),
            module="m",
            title="x",
            assignee_employee_id=assignee,
            status=WorkflowTaskStatus.PENDING,
            due_at=dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc),
        )
        db.add(row)
        db.flush()
        return row

    return org.organization_id, me, other, task(me), task(other)


def test_own_task_changes(db, setup):
    org, me, _other, mine, _theirs = setup
    svc = WorkflowTaskService(db)
    svc.complete_task(org, mine.task_id, assignee_employee_id=me)
    assert mine.status == WorkflowTaskStatus.COMPLETED
    svc.snooze_task(org, mine.task_id, days=2, assignee_employee_id=me)
    svc.update_status(
        org, mine.task_id, WorkflowTaskStatus.IN_PROGRESS, assignee_employee_id=me
    )
    assert mine.status == WorkflowTaskStatus.IN_PROGRESS


@pytest.mark.parametrize("action", ["complete", "snooze", "status"])
def test_someone_elses_task_is_unchanged_and_looks_missing(db, setup, action):
    org, me, _other, _mine, theirs = setup
    svc = WorkflowTaskService(db)
    before = (theirs.status, theirs.due_at)
    calls = {
        "complete": lambda tid: svc.complete_task(org, tid, assignee_employee_id=me),
        "snooze": lambda tid: svc.snooze_task(
            org, tid, days=2, assignee_employee_id=me
        ),
        "status": lambda tid: svc.update_status(
            org, tid, WorkflowTaskStatus.COMPLETED, assignee_employee_id=me
        ),
    }
    with pytest.raises(ValueError) as other_error:
        calls[action](theirs.task_id)
    with pytest.raises(ValueError) as missing_error:
        calls[action](uuid.uuid4())
    assert str(other_error.value) == str(missing_error.value)
    assert (theirs.status, theirs.due_at) == before


def test_a_task_in_another_organisation_looks_missing(db, setup):
    org, me, _other, mine, _theirs = setup
    with pytest.raises(ValueError):
        WorkflowTaskService(db).complete_task(
            uuid.uuid4(), mine.task_id, assignee_employee_id=me
        )
