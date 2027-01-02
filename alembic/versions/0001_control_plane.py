"""Control Plane foundation (Batch 02)."""
from alembic import op
import sqlalchemy as sa
revision = "0001_control_plane"
down_revision = None

def upgrade():
    op.create_table("company", sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False))
    op.create_table("projects", sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("description", sa.String(2000), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table("tasks", sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("project_id", sa.String(36), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("description", sa.String(5000), nullable=False),
        sa.Column("category", sa.String(50), nullable=False),
        sa.Column("priority", sa.String(10), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("assignee", sa.String(100), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False))
    op.create_table("approvals", sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("action", sa.String(200), nullable=False),
        sa.Column("target_type", sa.String(50), nullable=False),
        sa.Column("target_id", sa.String(36), nullable=False),
        sa.Column("requested_by", sa.String(100), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("decided_by", sa.String(100), nullable=True),
        sa.Column("reason", sa.String(1000), nullable=False),
        sa.Column("idempotency_key", sa.String(100), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("idempotency_key", name="uq_approvals_idempotency_key"))
    op.create_table("audit_records", sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("event_type", sa.String(80), nullable=False),
        sa.Column("entity_type", sa.String(50), nullable=False),
        sa.Column("entity_id", sa.String(36), nullable=False),
        sa.Column("actor", sa.String(100), nullable=False),
        sa.Column("detail", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    # Indexes matching the models' index=True columns (parity with
    # create_all); 0005 repairs databases migrated before these existed.
    for name, table, cols in (
        ("ix_projects_name", "projects", ["name"]),
        ("ix_projects_status", "projects", ["status"]),
        ("ix_tasks_project_id", "tasks", ["project_id"]),
        ("ix_tasks_status", "tasks", ["status"]),
        ("ix_approvals_target_id", "approvals", ["target_id"]),
        ("ix_approvals_status", "approvals", ["status"]),
        ("ix_audit_records_event_type", "audit_records", ["event_type"]),
        ("ix_audit_records_entity_id", "audit_records", ["entity_id"]),
        ("ix_audit_records_created_at", "audit_records", ["created_at"]),
    ):
        op.create_index(name, table, cols)

def downgrade():
    for t in ("audit_records", "approvals", "tasks", "projects", "company"):
        op.drop_table(t)
