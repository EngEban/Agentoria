import sqlalchemy as sa
from alembic import op

revision = "0002_tool_result_scope"
down_revision = "0001_initial"


def upgrade():
    # Resumable (01R.8 N3): skip columns/constraints a partial run added.
    bind = op.get_bind()
    cols = {c["name"] for c in sa.inspect(bind).get_columns("tool_results")}
    if "tool_key" not in cols:
        op.add_column("tool_results", sa.Column("tool_key", sa.String, server_default=""))
    if "payload_hash" not in cols:
        op.add_column("tool_results", sa.Column("payload_hash", sa.String, server_default=""))
    # Backfill before the unique constraint: pre-0002 rows used the tool key
    # as the primary key, and a populated DB would otherwise collide on ''.
    op.execute("UPDATE tool_results SET tool_key = id WHERE tool_key = ''")
    uniques = {
        tuple(u["column_names"]) for u in sa.inspect(bind).get_unique_constraints("tool_results")
    }
    if ("job_id", "tool_key") not in uniques:
        with op.batch_alter_table("tool_results") as batch:
            batch.create_unique_constraint("uq_tool_result_job_key", ["job_id", "tool_key"])


def downgrade():
    with op.batch_alter_table("tool_results") as batch:
        batch.drop_constraint("uq_tool_result_job_key", type_="unique")
    op.drop_column("tool_results", "payload_hash")
    op.drop_column("tool_results", "tool_key")
