"""Officer duty status and position; merged reports.

Revision ID: 0008_officer_tools
Revises: 0007_safety_profile
"""

import sqlalchemy as sa
from alembic import op

revision = "0008_officer_tools"
down_revision = "0007_safety_profile"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 0001_initial creates the current models, so a fresh database already has this.
    if "duty_status" in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("officers")}:
        return
    with op.batch_alter_table("officers") as batch:
        batch.add_column(
            sa.Column("duty_status", sa.String(16), nullable=False, server_default="on_duty")
        )
        batch.add_column(sa.Column("last_latitude", sa.Float(), nullable=True))
        batch.add_column(sa.Column("last_longitude", sa.Float(), nullable=True))
        batch.add_column(sa.Column("last_location_at", sa.DateTime(timezone=True), nullable=True))
    with op.batch_alter_table("reports") as batch:
        batch.add_column(sa.Column("merged_into_id", sa.Integer(), nullable=True))
        batch.create_index("ix_reports_merged_into_id", ["merged_into_id"])
        batch.create_foreign_key("fk_reports_merged_into", "reports", ["merged_into_id"], ["id"])


def downgrade() -> None:
    with op.batch_alter_table("reports") as batch:
        batch.drop_constraint("fk_reports_merged_into", type_="foreignkey")
        batch.drop_index("ix_reports_merged_into_id")
        batch.drop_column("merged_into_id")
    with op.batch_alter_table("officers") as batch:
        for column in ("last_location_at", "last_longitude", "last_latitude", "duty_status"):
            batch.drop_column(column)
