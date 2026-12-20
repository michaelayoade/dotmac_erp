"""The returned-transfer status exists in the database enum."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import text

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]


def _labels(engine) -> list[str]:
    with engine.connect() as conn:
        return [
            row[0]
            for row in conn.execute(
                text(
                    "SELECT e.enumlabel FROM pg_enum e "
                    "JOIN pg_type t ON t.oid = e.enumtypid "
                    "JOIN pg_namespace n ON n.oid = t.typnamespace "
                    "WHERE t.typname = 'payment_intent_status' "
                    "AND n.nspname = 'payments' ORDER BY e.enumsortorder"
                )
            )
        ]


def test_the_label_exists_and_can_be_cast(engine):
    assert "REVERSED" in _labels(engine)
    with engine.connect() as conn:
        assert (
            conn.scalar(text("SELECT 'REVERSED'::payments.payment_intent_status"))
            == "REVERSED"
        )


def test_adding_the_label_again_changes_nothing(engine):
    before = _labels(engine)
    with engine.begin() as conn:
        conn.execute(
            text(
                'ALTER TYPE "payments"."payment_intent_status" '
                "ADD VALUE IF NOT EXISTS 'REVERSED'"
            )
        )
    assert _labels(engine) == before


def test_the_revision_can_be_produced_offline():
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "alembic",
            "upgrade",
            "20261214_secdef_pgtemp:20261220_pi_reversed",
            "--sql",
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-800:]
    assert "ADD VALUE IF NOT EXISTS 'REVERSED'" in result.stdout


def test_stepping_down_and_up_again_keeps_the_label_and_rows_insertable(engine):
    import importlib.util

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    path = next(
        (ROOT / "alembic" / "versions").glob("20261220_payment_intent_reversed.py")
    )
    spec = importlib.util.spec_from_file_location("_pi_reversed_revision", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()  # a no-op: enum labels are not removed
            module.upgrade()  # again, over a head that already has it
        conn.commit()
    assert "REVERSED" in _labels(engine)

    # A row can be written with the label through the model.
    import uuid

    from sqlalchemy import delete
    from sqlalchemy.orm import sessionmaker

    from app.models.finance.core_org.organization import Organization
    from app.models.finance.payments.payment_intent import (
        PaymentIntent,
        PaymentIntentStatus,
    )
    from tests.integration.test_expense_payout_single_pg import _fill

    org_id = uuid.uuid4()
    with sessionmaker(bind=engine)() as db:
        db.execute(text("SET LOCAL app.bypass_rls = 'true'"))
        db.execute(text("SET LOCAL session_replication_role = 'replica'"))
        try:
            db.add(
                Organization(
                    organization_id=org_id,
                    organization_code=f"REV-{uuid.uuid4().hex[:8].upper()}",
                    legal_name="Label Canary",
                    functional_currency_code="NGN",
                    presentation_currency_code="NGN",
                    fiscal_year_end_month=12,
                    fiscal_year_end_day=31,
                    is_active=True,
                )
            )
            db.flush()
            db.add(
                _fill(
                    PaymentIntent,
                    organization_id=org_id,
                    status=PaymentIntentStatus.REVERSED,
                    paystack_reference=f"REV-{uuid.uuid4().hex[:8]}",
                )
            )
            db.flush()
            stored = db.scalar(
                text(
                    "SELECT status::text FROM payments.payment_intent "
                    "WHERE organization_id = :o"
                ),
                {"o": org_id},
            )
            assert stored == "REVERSED"
        finally:
            db.rollback()
            db.execute(
                delete(PaymentIntent).where(PaymentIntent.organization_id == org_id)
            )
