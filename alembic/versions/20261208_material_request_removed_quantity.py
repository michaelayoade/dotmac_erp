"""Record out-of-stock material request quantities removed from fulfillment."""

import sqlalchemy as sa
from alembic import op

revision = "20261208_mr_removed_qty"
down_revision = "20261125_att_exception_review"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "material_request_item",
        sa.Column(
            "removed_qty",
            sa.Numeric(20, 6),
            nullable=False,
            server_default="0",
        ),
        schema="inv",
    )
    op.add_column(
        "material_request_item",
        sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True),
        schema="inv",
    )
    op.add_column(
        "material_request_item",
        sa.Column("removed_by_id", sa.UUID(), nullable=True),
        schema="inv",
    )
    op.create_check_constraint(
        "ck_mri_removed_qty_range",
        "material_request_item",
        "removed_qty >= 0 AND (removed_qty = 0 OR removed_qty + ordered_qty <= requested_qty)",
        schema="inv",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_mri_removed_qty_range", "material_request_item", schema="inv"
    )
    op.drop_column("material_request_item", "removed_by_id", schema="inv")
    op.drop_column("material_request_item", "removed_at", schema="inv")
    op.drop_column("material_request_item", "removed_qty", schema="inv")
