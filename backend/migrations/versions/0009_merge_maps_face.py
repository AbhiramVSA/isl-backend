"""Join the maps branch (0006_maps_location_fields) and the face/officer branch (0006_face_login..0008).

Both branched from 0005_roles. A merge keeps either kind of existing database upgradable:
one already at 0008 picks up the maps columns, one at the maps revision picks up 0006..0008.
"""

revision = "0009_merge_maps_face"
down_revision = ("0008_officer_tools", "0006_maps_location_fields")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
