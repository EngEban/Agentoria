import sqlalchemy as sa
from alembic import op

revision = "0001_initial"
down_revision = None


def upgrade():
    op.create_table(
        "jobs",
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("status", sa.String),
        sa.Column("fencing_token", sa.Integer),
        sa.Column("lease_owner", sa.String),
        sa.Column("lease_expires", sa.Float),
        sa.Column("result", sa.String),
    )
    op.create_table(
        "attempts",
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("job_id", sa.String, sa.ForeignKey("jobs.id")),
        sa.Column("worker", sa.String),
        sa.Column("fencing_token", sa.Integer),
        sa.Column("status", sa.String),
    )
    op.create_table(
        "events",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("job_id", sa.String),
        sa.Column("kind", sa.String),
        sa.Column("detail", sa.String),
    )
    op.create_table(
        "tool_results",
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("job_id", sa.String),
        sa.Column("status", sa.String),
        sa.Column("output", sa.String),
    )
    op.create_table(
        "ledger_entries",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("kind", sa.String),
        sa.Column("amount_cents", sa.Integer),
        sa.Column("job_id", sa.String),
        sa.Column("attempt_id", sa.String),
        sa.Column("note", sa.String),
    )


def downgrade():
    for t in ["ledger_entries", "tool_results", "events", "attempts", "jobs"]:
        op.drop_table(t)
