"""Agent-table invariants + atomic execution slots (audit 3).

Batch 02/03 tables carry database check constraints; the Batch 04
agent tables did not, so tampered rows could route a ``secret``
classification externally, inflate budget headroom with negative
costs, or grant extra model steps. This revision sanitizes invalid
values to the safe side (classification -> private, negatives -> 0,
invalid status -> failed, invalid enabled -> 0), renumbers duplicate
step numbers, then adds check constraints and a unique
``(run_id, step_number)`` invariant.

It also adds ``execution_slots``: four slot rows claimed by primary-key
insert, which makes the global agent-run concurrency cap atomic
across processes instead of a check-then-insert race.

Downgrade drops the slots table, the unique index, and the checks;
sanitized values are not restored.
"""

import sqlalchemy as sa

from alembic import op

revision = "0007_agent_invariants_slots"
down_revision = "0006_approval_snapshot_binding"
branch_labels = None
depends_on = None

CHECKS = {
    "agent_profiles": [
        ("ck_agent_profiles_max_steps", "max_steps BETWEEN 1 AND 20"),
        ("ck_agent_profiles_budget", "budget_units >= 0"),
        ("ck_agent_profiles_enabled", "enabled IN (0, 1)"),
    ],
    "model_providers": [
        ("ck_model_providers_enabled", "enabled IN (0, 1)"),
        ("ck_model_providers_external", "external IN (0, 1)"),
        ("ck_model_providers_cost", "cost_per_1k IS NULL OR cost_per_1k >= 0"),
    ],
    "agent_runs": [
        (
            "ck_agent_runs_status",
            "status IN ('queued', 'running', 'awaiting_approval',"
            " 'succeeded', 'failed', 'cancelled', 'interrupted')",
        ),
        (
            "ck_agent_runs_classification",
            "classification IN ('public', 'internal', 'private')",
        ),
        ("ck_agent_runs_steps_used", "steps_used >= 0"),
        ("ck_agent_runs_cost_reserved", "cost_reserved >= 0"),
        ("ck_agent_runs_cost_actual", "cost_actual IS NULL OR cost_actual >= 0"),
        ("ck_agent_runs_version", "version >= 1"),
    ],
    "agent_steps": [
        ("ck_agent_steps_number", "step_number >= 1"),
        ("ck_agent_steps_kind", "kind IN ('model', 'tool', 'system')"),
        (
            "ck_agent_steps_status",
            "status IN ('reserved', 'completed', 'failed',"
            " 'awaiting_approval', 'approved_approval', 'rejected_approval',"
            " 'consumed_approval', 'cancelled_approval', 'cancelled',"
            " 'interrupted')",
        ),
    ],
}

SANITIZE = [
    "UPDATE agent_profiles SET max_steps = 1 WHERE max_steps IS NULL OR max_steps < 1",
    "UPDATE agent_profiles SET max_steps = 20 WHERE max_steps > 20",
    "UPDATE agent_profiles SET budget_units = 0 WHERE budget_units IS NULL OR budget_units < 0",
    "UPDATE agent_profiles SET enabled = 0 WHERE enabled NOT IN (0, 1)",
    "UPDATE model_providers SET enabled = 0 WHERE enabled NOT IN (0, 1)",
    "UPDATE model_providers SET external = 1 WHERE external NOT IN (0, 1)",
    "UPDATE model_providers SET cost_per_1k = NULL WHERE cost_per_1k < 0",
    "UPDATE agent_runs SET status = 'failed' WHERE status NOT IN"
    " ('queued', 'running', 'awaiting_approval', 'succeeded', 'failed',"
    " 'cancelled', 'interrupted')",
    "UPDATE agent_runs SET classification = 'private'"
    " WHERE classification NOT IN ('public', 'internal', 'private')",
    "UPDATE agent_runs SET steps_used = 0 WHERE steps_used IS NULL OR steps_used < 0",
    "UPDATE agent_runs SET cost_reserved = 0 WHERE cost_reserved IS NULL OR cost_reserved < 0",
    "UPDATE agent_runs SET cost_actual = NULL WHERE cost_actual < 0",
    "UPDATE agent_runs SET version = 1 WHERE version IS NULL OR version < 1",
    "UPDATE agent_steps SET kind = 'system' WHERE kind NOT IN ('model', 'tool', 'system')",
    "UPDATE agent_steps SET status = 'failed' WHERE status NOT IN"
    " ('reserved', 'completed', 'failed', 'awaiting_approval',"
    " 'approved_approval', 'rejected_approval', 'consumed_approval',"
    " 'cancelled_approval', 'cancelled', 'interrupted')",
]


def _insp():
    return sa.inspect(op.get_bind())


def upgrade():
    bind = op.get_bind()
    tables = set(_insp().get_table_names())
    for statement in SANITIZE:
        bind.execute(sa.text(statement))

    # Renumber duplicate (run_id, step_number) pairs deterministically
    # before the unique invariant lands; approval identity is the step
    # id, not its number.
    duplicates = bind.execute(
        sa.text(
            "SELECT run_id, step_number, COUNT(*) AS n FROM agent_steps"
            " GROUP BY run_id, step_number HAVING n > 1"
        )
    ).fetchall()
    for run_id, _number, _n in duplicates:
        rows = bind.execute(
            sa.text(
                "SELECT id FROM agent_steps WHERE run_id = :run_id"
                " ORDER BY step_number, created_at, id"
            ),
            {"run_id": run_id},
        ).fetchall()
        for index, (step_id,) in enumerate(rows, start=1):
            bind.execute(
                sa.text("UPDATE agent_steps SET step_number = :n WHERE id = :id"),
                {"n": index, "id": step_id},
            )
    bind.execute(
        sa.text(
            "UPDATE agent_steps SET step_number = 1 WHERE step_number IS NULL OR step_number < 1"
        )
    )

    for table, checks in CHECKS.items():
        existing = {c["name"] for c in _insp().get_check_constraints(table)}
        missing = [(name, sql) for name, sql in checks if name not in existing]
        if missing:
            with op.batch_alter_table(table, recreate="always") as batch:
                for name, sql in missing:
                    batch.create_check_constraint(name, sql)

    unique_names = {uq["name"] for uq in _insp().get_unique_constraints("agent_steps")}
    if "uq_agent_steps_run_number" not in unique_names:
        with op.batch_alter_table("agent_steps", recreate="always") as batch:
            batch.create_unique_constraint("uq_agent_steps_run_number", ["run_id", "step_number"])

    if "execution_slots" not in tables:
        op.create_table(
            "execution_slots",
            sa.Column("slot_id", sa.Integer(), primary_key=True),
            sa.Column("token", sa.String(36), nullable=False, unique=True),
            sa.Column("acquired_at", sa.DateTime(timezone=True), nullable=False),
            sa.CheckConstraint("slot_id BETWEEN 1 AND 4", name="ck_execution_slots_id"),
        )
    violations = bind.execute(sa.text("PRAGMA foreign_key_check")).fetchall()
    if violations:
        raise RuntimeError(f"foreign key violations after migration: {violations!r}")


def downgrade():
    bind = op.get_bind()
    tables = set(_insp().get_table_names())
    if "execution_slots" in tables:
        op.drop_table("execution_slots")
    unique_names = {uq["name"] for uq in _insp().get_unique_constraints("agent_steps")}
    if "uq_agent_steps_run_number" in unique_names:
        with op.batch_alter_table("agent_steps", recreate="always") as batch:
            batch.drop_constraint("uq_agent_steps_run_number", type_="unique")
    for table, checks in CHECKS.items():
        existing = {c["name"] for c in _insp().get_check_constraints(table)}
        present = [name for name, _sql in checks if name in existing]
        if present:
            with op.batch_alter_table(table, recreate="always") as batch:
                for name in present:
                    batch.drop_constraint(name, type_="check")
    violations = bind.execute(sa.text("PRAGMA foreign_key_check")).fetchall()
    if violations:
        raise RuntimeError(f"foreign key violations after migration: {violations!r}")
