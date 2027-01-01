"""Approval expiry + optimistic version (Batch 02 remediation)."""

import sqlalchemy as sa

from alembic import op

revision = "0002_approval_expiry"
down_revision = "0001_control_plane"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("approvals") as batch:
        batch.add_column(sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("version", sa.Integer(), nullable=False, server_default="1"))


def downgrade():
    with op.batch_alter_table("approvals") as batch:
        batch.drop_column("version")
        batch.drop_column("expires_at")
