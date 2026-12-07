"""Caller safety profile: users.safety_profile.

Revision ID: 0007_safety_profile
Revises: 0006_face_login
"""

import sqlalchemy as sa
from alembic import op

revision = "0007_safety_profile"
down_revision = "0006_face_login"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 0001_initial creates the current models, so a fresh database already has this.
    if "safety_profile" in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("users")}:
        return
    with op.batch_alter_table("users") as batch:
        batch.add_column(sa.Column("safety_profile", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.drop_column("safety_profile")
