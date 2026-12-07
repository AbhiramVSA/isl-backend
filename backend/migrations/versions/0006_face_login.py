"""Face sign-in: accounts.face_id.

Revision ID: 0006_face_login
Revises: 0005_roles
"""

import sqlalchemy as sa
from alembic import op

revision = "0006_face_login"
down_revision = "0005_roles"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 0001_initial creates the current models, so a fresh database already has this.
    if "face_id" in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("accounts")}:
        return
    with op.batch_alter_table("accounts") as batch:
        batch.add_column(sa.Column("face_id", sa.String(length=64), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("accounts") as batch:
        batch.drop_column("face_id")
