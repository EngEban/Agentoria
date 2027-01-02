"""Agent-table invariants + atomic execution slots (audit 3).

Batch 02/03 tables carry database check constraints; the Batch 04
agent tables did not, so tampered rows could route a ``secret``
classification externally, inflate budget headroom with negative
costs, or grant extra model steps. This revision sanitizes invalid
values to the safe side (classification -> private, negatives -> 0,
invalid status -> failed, invalid enabled -> 0), normalizes step
numbers (see ``_normalize_step_numbers``), then adds check constraints
and a unique ``(run_id, step_number)`` invariant.

Step-number normalization (Checkpoint D redesign): the original
revision renumbered duplicate pairs first and only then mapped
``step_number < 1`` to 1, so a run holding both 0 and 1 collided at
unique-constraint creation and the upgrade failed. A run is now
affected when any of its step numbers is NULL, non-integer, < 1, or
duplicated within the run; every step of an affected run is
renumbered densely 1..N in the deterministic order (original
step_number with NULLs first, then numeric values ascending, then
non-numeric values as text, then created_at, then id) BEFORE any
check/unique constraint is created, so invalid values, duplicates,
and normalization collisions are resolved in one pass. Unaffected
runs keep their numbers exactly. Only ``step_number`` changes: step
ids (the approval identity) and every foreign key are preserved.
Revision 0009 repeats this normalization as a forward repair for
databases that already passed this revision.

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

# Every NOT IN below also names IS NULL (L4): in SQLite ``NULL NOT IN
# (...)`` is NULL, not true, and a NULL passes a CHECK constraint, so
# without the explicit IS NULL a tampered NULL status/classification/
# enabled would survive sanitization and the new checks alike.
SANITIZE = [
    "UPDATE agent_profiles SET max_steps = 1 WHERE max_steps IS NULL OR max_steps < 1",
    "UPDATE agent_profiles SET max_steps = 20 WHERE max_steps > 20",
    "UPDATE agent_profiles SET budget_units = 0 WHERE budget_units IS NULL OR budget_units < 0",
    "UPDATE agent_profiles SET enabled = 0 WHERE enabled IS NULL OR enabled NOT IN (0, 1)",
    "UPDATE model_providers SET enabled = 0 WHERE enabled IS NULL OR enabled NOT IN (0, 1)",
    "UPDATE model_providers SET external = 1 WHERE external IS NULL OR external NOT IN (0, 1)",
    "UPDATE model_providers SET cost_per_1k = NULL WHERE cost_per_1k < 0",
    "UPDATE agent_runs SET status = 'failed' WHERE status IS NULL OR status NOT IN"
    " ('queued', 'running', 'awaiting_approval', 'succeeded', 'failed',"
    " 'cancelled', 'interrupted')",
    "UPDATE agent_runs SET classification = 'private'"
    " WHERE classification IS NULL OR classification NOT IN ('public', 'internal', 'private')",
    "UPDATE agent_runs SET steps_used = 0 WHERE steps_used IS NULL OR steps_used < 0",
    "UPDATE agent_runs SET cost_reserved = 0 WHERE cost_reserved IS NULL OR cost_reserved < 0",
    "UPDATE agent_runs SET cost_actual = NULL WHERE cost_actual < 0",
    "UPDATE agent_runs SET version = 1 WHERE version IS NULL OR version < 1",
    "UPDATE agent_steps SET kind = 'system'"
    " WHERE kind IS NULL OR kind NOT IN ('model', 'tool', 'system')",
    "UPDATE agent_steps SET status = 'failed' WHERE status IS NULL OR status NOT IN"
    " ('reserved', 'completed', 'failed', 'awaiting_approval',"
    " 'approved_approval', 'rejected_approval', 'consumed_approval',"
    " 'cancelled_approval', 'cancelled', 'interrupted')",
]


def _normalize_step_numbers(bind):
    """Renumber every affected run's steps densely 1..N, deterministically.

    Affected = the run holds a NULL, non-integer, or < 1 step number,
    or a duplicated (run_id, step_number) pair. Order within the run:
    original step_number (NULLs first, numeric ascending, non-numeric
    as text last), then created_at, then id (the primary key, so the
    order is total). Unaffected runs are untouched.

    Two phases through temporary numbers above N that no step of the
    run currently holds, so the rewrite cannot transiently violate a
    check/unique constraint that a partially-applied or legacy-stamped
    database may already carry. Temporary values stay <= 3N, so no
    overflow however large a tampered original number is.
    """
    affected = [
        row[0]
        for row in bind.execute(
            sa.text(
                "SELECT DISTINCT run_id FROM agent_steps"
                " WHERE step_number IS NULL"
                " OR typeof(step_number) <> 'integer' OR step_number < 1"
                " UNION SELECT run_id FROM agent_steps"
                " GROUP BY run_id, step_number HAVING COUNT(*) > 1"
            )
        ).fetchall()
    ]
    # A step with a NULL run_id (or NULL id) has no run to renumber
    # within and no identity to update by (L4): fail with a clear,
    # actionable error instead of a TypeError from sorted() mixing
    # None with run ids, or a silent no-op UPDATE ... WHERE id = NULL
    # surfacing later as an opaque "normalization incomplete".
    orphans = bind.execute(
        sa.text("SELECT COUNT(*) FROM agent_steps WHERE run_id IS NULL OR id IS NULL")
    ).scalar()
    if orphans:
        raise RuntimeError(
            f"agent_steps contains {orphans} row(s) with NULL run_id or id; "
            "step-number normalization cannot assign them to a run -- "
            "repair or remove those rows and re-run the migration"
        )
    for run_id in sorted(affected):
        rows = bind.execute(
            sa.text(
                "SELECT id, step_number FROM agent_steps WHERE run_id = :run_id"
                " ORDER BY CASE WHEN step_number IS NULL THEN 0"
                " WHEN typeof(step_number) IN ('integer', 'real') THEN 1"
                " ELSE 2 END,"
                " CASE WHEN typeof(step_number) IN ('integer', 'real')"
                " THEN step_number END,"
                " CASE WHEN typeof(step_number) NOT IN ('integer', 'real')"
                " THEN CAST(step_number AS TEXT) END,"
                " created_at, id"
            ),
            {"run_id": run_id},
        ).fetchall()
        count = len(rows)
        held = {
            int(number)
            for _step_id, number in rows
            if isinstance(number, int) or (isinstance(number, float) and number.is_integer())
        }
        temporaries = []
        candidate = count
        while len(temporaries) < count:
            candidate += 1
            if candidate not in held:
                temporaries.append(candidate)
        for (step_id, _number), temporary in zip(rows, temporaries, strict=True):
            bind.execute(
                sa.text("UPDATE agent_steps SET step_number = :n WHERE id = :id"),
                {"n": temporary, "id": step_id},
            )
        for rank, (step_id, _number) in enumerate(rows, start=1):
            bind.execute(
                sa.text("UPDATE agent_steps SET step_number = :n WHERE id = :id"),
                {"n": rank, "id": step_id},
            )
    remaining = bind.execute(
        sa.text(
            "SELECT COUNT(*) FROM agent_steps WHERE step_number IS NULL"
            " OR typeof(step_number) <> 'integer' OR step_number < 1"
        )
    ).scalar()
    duplicates = bind.execute(
        sa.text(
            "SELECT COUNT(*) FROM (SELECT 1 FROM agent_steps"
            " GROUP BY run_id, step_number HAVING COUNT(*) > 1)"
        )
    ).scalar()
    if remaining or duplicates:
        raise RuntimeError(
            f"step-number normalization incomplete: invalid={remaining}"
            f" duplicate_groups={duplicates}"
        )


def _insp():
    return sa.inspect(op.get_bind())


def upgrade():
    bind = op.get_bind()
    tables = set(_insp().get_table_names())
    for statement in SANITIZE:
        bind.execute(sa.text(statement))

    # Normalize invalid/duplicate step numbers in one deterministic
    # pass before the check/unique invariants land; approval identity
    # is the step id, not its number, and ids never change here.
    _normalize_step_numbers(bind)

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
