"""Batch 03 execution plane tables."""

import sqlalchemy as sa

from alembic import op

revision = "0003_execution_plane"
down_revision = "0002_approval_expiry"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "executions",
        sa.Column("id", sa.String(36), primary_key=True, nullable=False, unique=False),
        sa.Column("task_id", sa.String(36), primary_key=False, nullable=False, unique=False),
        sa.Column("operation", sa.String(50), primary_key=False, nullable=False, unique=False),
        sa.Column("status", sa.String(20), primary_key=False, nullable=False, unique=False),
        sa.Column("requested_by", sa.String(100), primary_key=False, nullable=False, unique=False),
        sa.Column("approval_id", sa.String(36), primary_key=False, nullable=True, unique=False),
        sa.Column("correlation_id", sa.String(36), primary_key=False, nullable=False, unique=False),
        sa.Column("idempotency_key", sa.String(100), primary_key=False, nullable=True, unique=True),
        sa.Column(
            "current_attempt_id", sa.String(36), primary_key=False, nullable=True, unique=False
        ),
        sa.Column(
            "cancel_requested", sa.Integer(), primary_key=False, nullable=False, unique=False
        ),
        sa.Column("version", sa.Integer(), primary_key=False, nullable=False, unique=False),
        sa.Column("created_at", sa.DateTime(), primary_key=False, nullable=False, unique=False),
        sa.Column("updated_at", sa.DateTime(), primary_key=False, nullable=False, unique=False),
    )
    op.create_table(
        "execution_attempts",
        sa.Column("id", sa.String(36), primary_key=True, nullable=False, unique=False),
        sa.Column("execution_id", sa.String(36), primary_key=False, nullable=False, unique=False),
        sa.Column("attempt_number", sa.Integer(), primary_key=False, nullable=False, unique=False),
        sa.Column("status", sa.String(20), primary_key=False, nullable=False, unique=False),
        sa.Column("runner_id", sa.String(36), primary_key=False, nullable=True, unique=False),
        sa.Column("fencing_token", sa.Integer(), primary_key=False, nullable=False, unique=False),
        sa.Column("workspace", sa.String(500), primary_key=False, nullable=False, unique=False),
        sa.Column("exit_code", sa.Integer(), primary_key=False, nullable=True, unique=False),
        sa.Column("error_class", sa.String(50), primary_key=False, nullable=False, unique=False),
        sa.Column("output", sa.String(16384), primary_key=False, nullable=False, unique=False),
        sa.Column("started_at", sa.DateTime(), primary_key=False, nullable=True, unique=False),
        sa.Column("ended_at", sa.DateTime(), primary_key=False, nullable=True, unique=False),
        sa.Column("version", sa.Integer(), primary_key=False, nullable=False, unique=False),
        sa.Column("created_at", sa.DateTime(), primary_key=False, nullable=False, unique=False),
    )
    op.create_table(
        "runner_instances",
        sa.Column("id", sa.String(36), primary_key=True, nullable=False, unique=False),
        sa.Column("name", sa.String(100), primary_key=False, nullable=False, unique=True),
        sa.Column("version", sa.String(50), primary_key=False, nullable=False, unique=False),
        sa.Column("capabilities", sa.JSON(), primary_key=False, nullable=False, unique=False),
        sa.Column("status", sa.String(20), primary_key=False, nullable=False, unique=False),
        sa.Column("last_seen_at", sa.DateTime(), primary_key=False, nullable=False, unique=False),
        sa.Column("created_at", sa.DateTime(), primary_key=False, nullable=False, unique=False),
    )
    op.create_table(
        "execution_leases",
        sa.Column("id", sa.String(36), primary_key=True, nullable=False, unique=False),
        sa.Column("attempt_id", sa.String(36), primary_key=False, nullable=False, unique=True),
        sa.Column("owner", sa.String(36), primary_key=False, nullable=False, unique=False),
        sa.Column("fencing_token", sa.Integer(), primary_key=False, nullable=False, unique=False),
        sa.Column("state", sa.String(20), primary_key=False, nullable=False, unique=False),
        sa.Column("expires_at", sa.DateTime(), primary_key=False, nullable=False, unique=False),
        sa.Column("renewed_at", sa.DateTime(), primary_key=False, nullable=False, unique=False),
        sa.Column("version", sa.Integer(), primary_key=False, nullable=False, unique=False),
    )
    op.create_table(
        "execution_artifacts",
        sa.Column("id", sa.String(36), primary_key=True, nullable=False, unique=False),
        sa.Column("attempt_id", sa.String(36), primary_key=False, nullable=False, unique=False),
        sa.Column("name", sa.String(200), primary_key=False, nullable=False, unique=False),
        sa.Column("sha256", sa.String(64), primary_key=False, nullable=False, unique=False),
        sa.Column("size", sa.Integer(), primary_key=False, nullable=False, unique=False),
        sa.Column("content_type", sa.String(100), primary_key=False, nullable=False, unique=False),
        sa.Column("path", sa.String(500), primary_key=False, nullable=False, unique=False),
        sa.Column("created_at", sa.DateTime(), primary_key=False, nullable=False, unique=False),
    )
    op.create_table(
        "execution_cost_records",
        sa.Column("id", sa.String(36), primary_key=True, nullable=False, unique=False),
        sa.Column("execution_id", sa.String(36), primary_key=False, nullable=False, unique=False),
        sa.Column("attempt_id", sa.String(36), primary_key=False, nullable=True, unique=False),
        sa.Column("kind", sa.String(20), primary_key=False, nullable=False, unique=False),
        sa.Column("amount", sa.Float(), primary_key=False, nullable=True, unique=False),
        sa.Column("unit", sa.String(20), primary_key=False, nullable=False, unique=False),
        sa.Column("detail", sa.JSON(), primary_key=False, nullable=False, unique=False),
        sa.Column("created_at", sa.DateTime(), primary_key=False, nullable=False, unique=False),
    )


def downgrade():
    op.drop_table("execution_cost_records")
    op.drop_table("execution_artifacts")
    op.drop_table("execution_leases")
    op.drop_table("runner_instances")
    op.drop_table("execution_attempts")
    op.drop_table("executions")
