"""Receipt backfill against real PostgreSQL: a line changed during the run.

Two independent connections with committed rows: the tool's session and a
"staff" session. Storage is faked (``stage_receipt``, ``_locate``, ``_read``);
the select, the conditional UPDATE, the rollback and the commit are real.
Requires the integration lane (PostgreSQL).
"""

from __future__ import annotations

import json
import uuid
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.orm import Session

from app.models.expense.expense_claim import (
    ExpenseCategory,
    ExpenseClaim,
    ExpenseClaimItem,
    ExpenseClaimStatus,
)
from app.models.finance.core_org.organization import Organization
from app.models.people.hr.employee import Employee, EmployeeStatus
from app.models.person import Person
from scripts import backfill_expense_receipt_files as tool

pytestmark = pytest.mark.integration

WEB = "https://cdn.example.com/receipts/r-001.pdf"


def _bypass(connection, value: str) -> None:
    connection.execute(
        text("SELECT set_config('app.bypass_rls', :v, false)"), {"v": value}
    )
    connection.commit()


@pytest.fixture
def line(engine):
    """One committed draft claim line holding a legacy receipt key."""
    setup = engine.connect()
    _bypass(setup, "true")
    db = Session(bind=setup)
    org = Organization(
        organization_code=f"BF-{uuid.uuid4().hex[:8].upper()}",
        legal_name="Backfill Test Organization",
        functional_currency_code="USD",
        presentation_currency_code="USD",
        fiscal_year_end_month=12,
        fiscal_year_end_day=31,
        is_active=True,
    )
    db.add(org)
    db.flush()
    person = Person(
        organization_id=org.organization_id,
        first_name="Synthetic",
        last_name="Employee",
        email=f"{uuid.uuid4()}@example.test",
    )
    employee = Employee(
        organization_id=org.organization_id,
        person=person,
        employee_code=uuid.uuid4().hex[:20],
        date_of_joining=date(2026, 1, 1),
        status=EmployeeStatus.ACTIVE,
    )
    category = ExpenseCategory(
        category_id=uuid.uuid4(),
        organization_id=org.organization_id,
        category_code="FUEL",
        category_name="Fuel",
        requires_receipt=False,
        is_active=True,
    )
    db.add_all([person, employee, category])
    db.flush()
    claim = ExpenseClaim(
        organization_id=org.organization_id,
        employee_id=employee.employee_id,
        claim_number=f"BF-{uuid.uuid4().hex[:10]}",
        claim_date=date(2026, 2, 17),
        purpose="Backfill race test",
        currency_code="USD",
        status=ExpenseClaimStatus.DRAFT,
        total_claimed_amount=Decimal("10.00"),
        advance_adjusted=Decimal("0"),
    )
    db.add(claim)
    db.flush()
    old = f"expense_receipts/{org.organization_id}/a.pdf"
    item = ExpenseClaimItem(
        organization_id=org.organization_id,
        claim_id=claim.claim_id,
        expense_date=date(2026, 2, 17),
        category_id=category.category_id,
        description="Fuel",
        claimed_amount=Decimal("10.00"),
        receipt_url=old,
        sequence=1,
    )
    db.add(item)
    db.commit()
    ids = SimpleNamespace(
        org_id=org.organization_id,
        item_id=item.item_id,
        claim_id=claim.claim_id,
        old=old,
    )
    try:
        yield ids
    finally:
        db.rollback()
        db.execute(
            delete(ExpenseClaimItem).where(ExpenseClaimItem.claim_id == ids.claim_id)
        )
        db.execute(delete(ExpenseClaim).where(ExpenseClaim.claim_id == ids.claim_id))
        db.execute(
            delete(ExpenseCategory).where(
                ExpenseCategory.category_id == category.category_id
            )
        )
        db.execute(delete(Employee).where(Employee.employee_id == employee.employee_id))
        db.execute(delete(Person).where(Person.id == person.id))
        db.execute(
            delete(Organization).where(Organization.organization_id == ids.org_id)
        )
        db.commit()
        db.close()
        _bypass(setup, "")
        setup.close()


def _value(engine, ids):
    with engine.connect() as connection:
        _bypass(connection, "true")
        try:
            return connection.scalar(
                select(ExpenseClaimItem.receipt_url).where(
                    ExpenseClaimItem.item_id == ids.item_id
                )
            )
        finally:
            _bypass(connection, "")


def _staff(engine, statement) -> None:
    """Staff change committed on its own connection, mid-run."""
    with engine.connect() as connection:
        _bypass(connection, "true")
        try:
            connection.execute(statement)
            connection.commit()
        finally:
            _bypass(connection, "")


def _run(engine, ids, monkeypatch, tmp_path, *, before_stage=None):
    monkeypatch.setattr(tool, "_locate", lambda entry, org_id: ("key", entry))
    monkeypatch.setattr(tool, "_read", lambda kind, target: b"%PDF-1.4")

    def stage(db, org_id, **_):
        if before_stage:
            before_stage()
        return SimpleNamespace(id=uuid.uuid4())

    monkeypatch.setattr(tool, "stage_receipt", stage)
    path = tmp_path / "undo.jsonl"
    undo = tool._open_undo_file(str(path))
    connection = engine.connect()
    _bypass(connection, "true")
    try:
        with Session(bind=connection) as db:
            summary = tool.backfill(db, dry_run=False, undo=undo)
    finally:
        undo.close()
        _bypass(connection, "")
        connection.close()
    return summary, path


def test_line_edited_during_run_keeps_the_staff_change(
    engine, line, monkeypatch, tmp_path
):
    staff_value = json.dumps([line.old, WEB])

    def staff_edit():
        _staff(
            engine,
            update(ExpenseClaimItem)
            .where(ExpenseClaimItem.item_id == line.item_id)
            .values(receipt_url=staff_value),
        )

    summary, path = _run(engine, line, monkeypatch, tmp_path, before_stage=staff_edit)

    assert summary["changed_during_run"] == 1
    assert summary["backfilled"] == 0
    assert _value(engine, line) == staff_value
    assert path.read_text() == ""


def test_line_deleted_during_run_is_counted(engine, line, monkeypatch, tmp_path):
    def staff_delete():
        _staff(
            engine,
            delete(ExpenseClaimItem).where(ExpenseClaimItem.item_id == line.item_id),
        )

    summary, path = _run(engine, line, monkeypatch, tmp_path, before_stage=staff_delete)

    assert summary["line_gone"] == 1
    assert summary["backfilled"] == 0
    assert path.read_text() == ""


def test_untouched_line_is_converted_and_recorded(engine, line, monkeypatch, tmp_path):
    summary, path = _run(engine, line, monkeypatch, tmp_path)

    assert summary["backfilled"] == 1
    converted = _value(engine, line)
    uuid.UUID(converted)
    record = json.loads(path.read_text().strip())
    assert record["old"] == line.old
    assert record["new"] == converted


def test_line_held_by_an_open_transaction_is_skipped_not_waited_for(
    engine, line, monkeypatch, tmp_path
):
    monkeypatch.setattr(tool, "LOCK_TIMEOUT_MS", 300)
    holder = engine.connect()
    _bypass(holder, "true")
    try:
        # A staff member's open transaction holds the row for the whole attempt.
        holder.execute(
            select(ExpenseClaimItem.item_id)
            .where(ExpenseClaimItem.item_id == line.item_id)
            .with_for_update()
        )
        summary, path = _run(engine, line, monkeypatch, tmp_path)
    finally:
        holder.rollback()
        _bypass(holder, "")
        holder.close()

    assert summary["locked"] == 1
    assert summary["backfilled"] == 0
    assert summary["failures"] == []
    assert _value(engine, line) == line.old
    assert path.read_text() == ""

    # Released: the next run picks the line up.
    (tmp_path / "second").mkdir()
    again, _ = _run(engine, line, monkeypatch, tmp_path / "second")
    assert again["backfilled"] == 1


def test_database_error_while_saving_one_line_does_not_spoil_the_next(
    engine, line, monkeypatch, tmp_path
):
    bad_old = f"expense_receipts/{line.org_id}/bad.pdf"
    with engine.connect() as connection:
        _bypass(connection, "true")
        try:
            with Session(bind=connection) as db:
                category_id = db.scalar(
                    select(ExpenseClaimItem.category_id).where(
                        ExpenseClaimItem.item_id == line.item_id
                    )
                )
                bad_item = ExpenseClaimItem(
                    organization_id=line.org_id,
                    claim_id=line.claim_id,
                    expense_date=date(2026, 2, 17),
                    category_id=category_id,
                    description="Bad",
                    claimed_amount=Decimal("5.00"),
                    receipt_url=bad_old,
                    sequence=2,
                )
                db.add(bad_item)
                db.commit()
                bad_id = bad_item.item_id
        finally:
            _bypass(connection, "")

    monkeypatch.setattr(tool, "_locate", lambda entry, org_id: ("key", entry))
    monkeypatch.setattr(tool, "_read", lambda kind, target: b"%PDF-1.4")

    def stage(db, org_id, *, original_filename, **_):
        if original_filename == "bad.pdf":
            # A real database error: PostgreSQL then refuses every later
            # statement in this transaction until it is rolled back.
            db.execute(text("SELECT 1/0"))
        return SimpleNamespace(id=uuid.uuid4())

    monkeypatch.setattr(tool, "stage_receipt", stage)
    undo = tool._open_undo_file(str(tmp_path / "undo.jsonl"))
    connection = engine.connect()
    _bypass(connection, "true")
    try:
        with Session(bind=connection) as db:
            summary = tool.backfill(db, dry_run=False, undo=undo)
    finally:
        undo.close()
        _bypass(connection, "")
        connection.close()

    assert summary["backfilled"] == 1  # the good line converted
    assert len(summary["failures"]) == 1
    assert summary["failures"][0]["item_id"] == str(bad_id)
    assert summary["failures"][0]["reason"].startswith("error:")
    assert "stopped" not in summary
    assert _value(engine, line) != line.old  # the good line changed
    uuid.UUID(_value(engine, line))
    with engine.connect() as connection:
        _bypass(connection, "true")
        try:
            assert (
                connection.scalar(
                    select(ExpenseClaimItem.receipt_url).where(
                        ExpenseClaimItem.item_id == bad_id
                    )
                )
                == bad_old
            )
        finally:
            _bypass(connection, "")
