"""Add REVERSED to payment_intent_status.

The application model already names REVERSED; the database enum did not carry
it, so a returned transfer could not be stored.

Only the enum label is added. No rows are touched. The label cannot be used in
the same transaction that adds it, and nothing in this revision uses it.

Revision ID: 20261220_pi_reversed
Revises: 20261214_secdef_pgtemp
Create Date: 2026-12-20
"""

from __future__ import annotations

from alembic import op

revision = "20261220_pi_reversed"
down_revision = "20261214_secdef_pgtemp"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        'ALTER TYPE "payments"."payment_intent_status" '
        "ADD VALUE IF NOT EXISTS 'REVERSED'"
    )


def downgrade() -> None:
    # PostgreSQL cannot remove an enum value, and rows may already hold it.
    # Left in place, as for INDETERMINATE (20260825_pi_indeterminate).
    pass
