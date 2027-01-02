"""Pending cancellation + dispatched attempt state (Checkpoint A).

A run cancelled while a provider request may already have been sent
cannot honestly become terminal ``cancelled`` until that attempt is
proven undispatched or settled, so ``agent_runs.status`` gains
``cancelling``. A model attempt gains ``dispatched``: the atomic
``reserved -> dispatched`` claim taken immediately before sending,
which is the gate that proves whether dispatch happened.

Only the two status check constraints change; no columns are added and
no rows are rewritten on upgrade. Downgrade first moves rows that use
the new states to ``interrupted`` (never ``cancelled``/settled, since
their outcome is by definition unproven) and marks their cost unknown
with the reservation retained, then restores the 0007 constraints.
"""

import sqlalchemy as sa

from alembic import op

revision = "0008_cancelling_dispatch"
down_revision = "0007_agent_invariants_slots"
branch_labels = None
depends_on = None

RUN_STATUS_NEW = (
    "status IN ('queued', 'running', 'awaiting_approval', 'cancelling',"
    " 'succeeded', 'failed', 'cancelled', 'interrupted')"
)
RUN_STATUS_OLD = (
    "status IN ('queued', 'running', 'awaiting_approval',"
    " 'succeeded', 'failed', 'cancelled', 'interrupted')"
)
STEP_STATUS_NEW = (
    "status IN ('reserved', 'dispatched', 'completed', 'failed',"
    " 'awaiting_approval', 'approved_approval', 'rejected_approval',"
    " 'consumed_approval', 'cancelled_approval', 'cancelled',"
    " 'interrupted')"
)
STEP_STATUS_OLD = (
    "status IN ('reserved', 'completed', 'failed',"
    " 'awaiting_approval', 'approved_approval', 'rejected_approval',"
    " 'consumed_approval', 'cancelled_approval', 'cancelled',"
    " 'interrupted')"
)


def _swap_check(table: str, name: str, sql: str) -> None:
    existing = {c["name"] for c in sa.inspect(op.get_bind()).get_check_constraints(table)}
    with op.batch_alter_table(table, recreate="always") as batch:
        if name in existing:
            batch.drop_constraint(name, type_="check")
        batch.create_check_constraint(name, sql)


def upgrade():
    _swap_check("agent_runs", "ck_agent_runs_status", RUN_STATUS_NEW)
    _swap_check("agent_steps", "ck_agent_steps_status", STEP_STATUS_NEW)
    violations = op.get_bind().execute(sa.text("PRAGMA foreign_key_check")).fetchall()
    if violations:
        raise RuntimeError(f"foreign key violations after migration: {violations!r}")


def downgrade():
    bind = op.get_bind()
    # Rows using the new states have unproven dispatch/outcome; record
    # them honestly as interrupted/unknown instead of claiming they
    # were cancelled or settled.
    bind.execute(
        sa.text("UPDATE agent_steps SET status = 'interrupted' WHERE status = 'dispatched'")
    )
    bind.execute(
        sa.text(
            "UPDATE agent_runs SET status = 'interrupted', cost_actual = NULL"
            " WHERE status = 'cancelling'"
        )
    )
    _swap_check("agent_steps", "ck_agent_steps_status", STEP_STATUS_OLD)
    _swap_check("agent_runs", "ck_agent_runs_status", RUN_STATUS_OLD)
    violations = bind.execute(sa.text("PRAGMA foreign_key_check")).fetchall()
    if violations:
        raise RuntimeError(f"foreign key violations after migration: {violations!r}")
