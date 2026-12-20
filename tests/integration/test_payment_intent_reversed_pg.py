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
