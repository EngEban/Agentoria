"""Batch 03 execution plane tables.

Foreign keys, indexes, and unique constraints match the models in
app/execution.py; 0005 repairs databases migrated by the earlier
revision of this file, which omitted them."""

import sqlalchemy as sa

from alembic import op

revision = "0003_execution_plane"
down_revision = "0002_approval_expiry"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "execution_authorizations",
        sa.Column("id", sa.String(36), primary_key=True, nullable=False),
        sa.Column("approval_id", sa.String(36), sa.ForeignKey("approvals.id"), nullable=False),
        sa.Column("task_id", sa.String(36), sa.ForeignKey("tasks.id"), nullable=False),
        sa.Column("operation", sa.String(50), nullable=False),
        sa.Column("input_text", sa.String(2000), nullable=False),
        sa.Column("input_hash", sa.String(64), nullable=False),
        sa.Column("timeout_seconds", sa.Integer(), nullable=False),
        sa.Column("request_fingerprint", sa.String(64), nullable=False),
        sa.Column("consumed_execution_id", sa.String(36), nullable=True, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "executions",
        sa.Column("id", sa.String(36), primary_key=True, nullable=False),
        sa.Column("task_id", sa.String(36), sa.ForeignKey("tasks.id"), nullable=False),
        sa.Column("operation", sa.String(50), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("requested_by", sa.String(100), nullable=False),
        sa.Column("approval_id", sa.String(36), nullable=True),
        sa.Column("correlation_id", sa.String(36), nullable=False),
        sa.Column("idempotency_key", sa.String(100), nullable=True, unique=True),
        sa.Column("input_text", sa.String(2000), nullable=False),
        sa.Column("input_hash", sa.String(64), nullable=False),
        sa.Column("timeout_seconds", sa.Integer(), nullable=False),
        sa.Column("request_fingerprint", sa.String(64), nullable=True),
        sa.Column("max_attempts", sa.Integer(), nullable=False),
        sa.Column("current_attempt_id", sa.String(36), nullable=True),
        sa.Column("cancel_requested", sa.Integer(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "execution_attempts",
        sa.Column("id", sa.String(36), primary_key=True, nullable=False),
        sa.Column("execution_id", sa.String(36), sa.ForeignKey("executions.id"), nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("runner_id", sa.String(36), nullable=True),
        sa.Column("fencing_token", sa.Integer(), nullable=False),
        sa.Column("workspace", sa.String(500), nullable=False),
        sa.Column("exit_code", sa.Integer(), nullable=True),
        sa.Column("error_class", sa.String(50), nullable=False),
        sa.Column("output", sa.String(16384), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("execution_id", "attempt_number"),
    )
    op.create_table(
        "runner_instances",
        sa.Column("id", sa.String(36), primary_key=True, nullable=False),
        sa.Column("name", sa.String(100), nullable=False, unique=True),
        sa.Column("token_hash", sa.String(64), nullable=True),
        sa.Column("version", sa.String(50), nullable=False),
        sa.Column("capabilities", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "execution_leases",
        sa.Column("id", sa.String(36), primary_key=True, nullable=False),
        sa.Column(
            "attempt_id", sa.String(36), sa.ForeignKey("execution_attempts.id"), nullable=False
        ),
        sa.Column("owner", sa.String(36), nullable=False),
        sa.Column("fencing_token", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("renewed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
    )
    op.create_table(
        "execution_artifacts",
        sa.Column("id", sa.String(36), primary_key=True, nullable=False),
        sa.Column(
            "attempt_id", sa.String(36), sa.ForeignKey("execution_attempts.id"), nullable=False
        ),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("content_type", sa.String(100), nullable=False),
        sa.Column("path", sa.String(500), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("attempt_id", "sha256"),
        sa.UniqueConstraint("attempt_id", "name"),
    )
    op.create_table(
        "execution_cost_records",
        sa.Column("id", sa.String(36), primary_key=True, nullable=False),
        sa.Column("execution_id", sa.String(36), sa.ForeignKey("executions.id"), nullable=False),
        sa.Column("attempt_id", sa.String(36), nullable=True),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("amount", sa.Float(), nullable=True),
        sa.Column("unit", sa.String(20), nullable=False),
        sa.Column("detail", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("attempt_id", "kind"),
    )
    op.create_index(
        "ix_execution_authorizations_approval_id",
        "execution_authorizations",
        ["approval_id"],
        unique=True,
    )
    op.create_index(
        "ix_execution_authorizations_task_id", "execution_authorizations", ["task_id"], unique=False
    )
    op.create_index("ix_executions_correlation_id", "executions", ["correlation_id"], unique=False)
    op.create_index("ix_executions_status", "executions", ["status"], unique=False)
    op.create_index("ix_executions_task_id", "executions", ["task_id"], unique=False)
    op.create_index(
        "ix_execution_attempts_execution_id", "execution_attempts", ["execution_id"], unique=False
    )
    op.create_index("ix_execution_attempts_status", "execution_attempts", ["status"], unique=False)
    op.create_index(
        "ix_execution_leases_attempt_id", "execution_leases", ["attempt_id"], unique=True
    )
    op.create_index("ix_execution_leases_state", "execution_leases", ["state"], unique=False)
    op.create_index(
        "ix_execution_artifacts_attempt_id", "execution_artifacts", ["attempt_id"], unique=False
    )
    op.create_index(
        "ix_execution_cost_records_execution_id",
        "execution_cost_records",
        ["execution_id"],
        unique=False,
    )
    op.create_index(
        "ix_execution_cost_records_kind", "execution_cost_records", ["kind"], unique=False
    )


def downgrade():
    op.drop_table("execution_cost_records")
    op.drop_table("execution_artifacts")
    op.drop_table("execution_leases")
    op.drop_table("runner_instances")
    op.drop_table("execution_attempts")
    op.drop_table("executions")
    op.drop_table("execution_authorizations")
