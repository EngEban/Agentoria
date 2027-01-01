"""Batch 04 agent runtime tables.

Foreign keys, indexes, and unique constraints match the models in
app/agent_runtime.py; 0005 repairs databases migrated by the earlier
revision of this file, which omitted them."""

import sqlalchemy as sa

from alembic import op

revision = "0004_agent_runtime"
down_revision = "0003_execution_plane"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "agent_profiles",
        sa.Column("id", sa.String(36), primary_key=True, nullable=False),
        sa.Column("role", sa.String(50), nullable=False),
        sa.Column("system_prompt", sa.String(2000), nullable=False),
        sa.Column("allowed_tools", sa.JSON(), nullable=False),
        sa.Column("max_steps", sa.Integer(), nullable=False),
        sa.Column("budget_units", sa.Float(), nullable=False),
        sa.Column("enabled", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "model_providers",
        sa.Column("id", sa.String(36), primary_key=True, nullable=False),
        sa.Column("name", sa.String(100), nullable=False, unique=True),
        sa.Column("kind", sa.String(30), nullable=False),
        sa.Column("model", sa.String(100), nullable=False),
        sa.Column("base_url", sa.String(300), nullable=False),
        sa.Column("api_key_env", sa.String(100), nullable=False),
        sa.Column("external", sa.Integer(), nullable=False),
        sa.Column("cost_per_1k", sa.Float(), nullable=True),
        sa.Column("enabled", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "agent_runs",
        sa.Column("id", sa.String(36), primary_key=True, nullable=False),
        sa.Column("agent_id", sa.String(36), sa.ForeignKey("agent_profiles.id"), nullable=False),
        sa.Column("task_id", sa.String(36), nullable=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("classification", sa.String(20), nullable=False),
        sa.Column("provider_name", sa.String(100), nullable=False),
        sa.Column("model", sa.String(100), nullable=False),
        sa.Column("input_text", sa.String(4000), nullable=False),
        sa.Column("output_text", sa.String(8000), nullable=False),
        sa.Column("steps_used", sa.Integer(), nullable=False),
        sa.Column("cost_reserved", sa.Float(), nullable=False),
        sa.Column("cost_actual", sa.Float(), nullable=True),
        sa.Column("error_class", sa.String(50), nullable=False),
        sa.Column("idempotency_key", sa.String(100), nullable=True, unique=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_table(
        "agent_steps",
        sa.Column("id", sa.String(36), primary_key=True, nullable=False),
        sa.Column("run_id", sa.String(36), sa.ForeignKey("agent_runs.id"), nullable=False),
        sa.Column("step_number", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("detail", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_agent_profiles_role", "agent_profiles", ["role"], unique=True)
    op.create_index("ix_agent_runs_agent_id", "agent_runs", ["agent_id"], unique=False)
    op.create_index("ix_agent_runs_status", "agent_runs", ["status"], unique=False)
    op.create_index("ix_agent_runs_task_id", "agent_runs", ["task_id"], unique=False)
    op.create_index("ix_agent_steps_run_id", "agent_steps", ["run_id"], unique=False)


def downgrade():
    op.drop_table("agent_steps")
    op.drop_table("agent_runs")
    op.drop_table("model_providers")
    op.drop_table("agent_profiles")
