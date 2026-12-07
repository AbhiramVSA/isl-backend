"""FCM device tokens for push notifications.

Revision ID: 0010_device_tokens
Revises: 0009_merge_maps_face
"""

import sqlalchemy as sa
from alembic import op

revision = "0010_device_tokens"
down_revision = "0009_merge_maps_face"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 0001_initial creates the current models, so a fresh database already has this.
    if "device_tokens" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "device_tokens",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("account_id", sa.Integer(), sa.ForeignKey("accounts.id"), nullable=False),
        sa.Column("token", sa.String(512), nullable=False),
        sa.Column("platform", sa.String(20), nullable=False, server_default="android"),
        sa.Column("device_name", sa.String(120), nullable=True),
        sa.Column("app_version", sa.String(40), nullable=True),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_device_tokens_account_id", "device_tokens", ["account_id"])
    op.create_index("ix_device_tokens_token", "device_tokens", ["token"], unique=True)
    op.create_index("ix_device_tokens_active", "device_tokens", ["active"])


def downgrade() -> None:
    op.drop_table("device_tokens")
