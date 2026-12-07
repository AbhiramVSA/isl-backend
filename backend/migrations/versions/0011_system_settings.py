"""Settings changed from the console at runtime (voice detection thresholds).

Revision ID: 0011_system_settings
Revises: 0010_device_tokens
"""

import sqlalchemy as sa
from alembic import op

revision = "0011_system_settings"
down_revision = "0010_device_tokens"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 0001_initial creates the current models, so a fresh database already has this.
    if "system_settings" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "system_settings",
        sa.Column("key", sa.String(80), primary_key=True),
        sa.Column("value", sa.JSON(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_by", sa.Integer(), sa.ForeignKey("accounts.id"), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("system_settings")
