"""Forward repair: agent step-number normalization (Checkpoint D).

The original 0007 normalization renumbered duplicate
``(run_id, step_number)`` pairs first and only then mapped
``step_number < 1`` to 1, so a run holding both 0 and 1 collided when
the unique constraint was created and the upgrade failed (the database
stayed at 0006 and the fixed 0007 now handles it). 0007 was never
released -- it exists only on unmerged branches and CI installer
artifacts -- so its algorithm was redesigned in place.

Databases that already passed the original 0007, or 0008 above it,
cannot be left behind by that edit: editing 0007 does not re-run it.
A database that passed the original 0007 successfully necessarily
holds positive unique step numbers, because its check and unique
constraints were created by table-rebuild copies that validate every
row, and those constraints reject invalid/duplicate writes ever
after. This revision makes the guarantee unconditional instead of
relying on that proof alone: it repeats the deterministic
normalization (a no-op on valid data) and re-asserts the
``ck_agent_steps_number`` check and ``uq_agent_steps_run_number``
unique constraint, repairing any database at 0007/0008 whose
constraints are missing (legacy stamp or tamper) and whose numbers
are therefore corrupt. Normalization rule, identical to fixed 0007:
a run holding a NULL, non-integer, < 1, or duplicated step number has
every step renumbered densely 1..N ordered by (original step_number
with NULLs first, numeric ascending, non-numeric as text, then
created_at, then id); unaffected runs and all step ids are untouched.

Downgrade is a documented no-op: renumbering cannot restore the
original corrupt values, and the check/unique constraints belong to
the 0007 schema, so they correctly remain at 0008.
"""

import sqlalchemy as sa

from alembic import op

revision = "0009_step_number_normalization"
down_revision = "0008_cancelling_dispatch"
branch_labels = None
depends_on = None


def _normalize_step_numbers(bind):
    """Renumber every affected run's steps densely 1..N, deterministically.

    Frozen copy of the fixed-0007 algorithm (migrations are
    self-contained): affected = NULL, non-integer, < 1, or duplicated
    step number in the run; order = original step_number (NULLs
    first, numeric ascending, non-numeric as text), created_at, id.
    Two phases through temporary numbers above N that no step of the
    run currently holds, so the rewrite cannot transiently violate
    the check/unique constraints this database may already carry.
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


def upgrade():
    bind = op.get_bind()
    _normalize_step_numbers(bind)
    insp = sa.inspect(bind)
    checks = {c["name"] for c in insp.get_check_constraints("agent_steps")}
    uniques = {uq["name"] for uq in insp.get_unique_constraints("agent_steps")}
    columns = {c["name"]: c for c in insp.get_columns("agent_steps")}
    # A constraint-less table may also have lost NOT NULL on the
    # identity/number columns (that is how NULL numbers got in);
    # restoring the constraints without it would leave schema drift
    # against the ORM metadata.
    nullable = [name for name in ("id", "step_number") if columns[name]["nullable"]]
    if (
        "ck_agent_steps_number" not in checks
        or "uq_agent_steps_run_number" not in uniques
        or nullable
    ):
        with op.batch_alter_table("agent_steps", recreate="always") as batch:
            for name in nullable:
                batch.alter_column(
                    name,
                    existing_type=columns[name]["type"],
                    nullable=False,
                )
            if "ck_agent_steps_number" not in checks:
                batch.create_check_constraint("ck_agent_steps_number", "step_number >= 1")
            if "uq_agent_steps_run_number" not in uniques:
                batch.create_unique_constraint(
                    "uq_agent_steps_run_number", ["run_id", "step_number"]
                )
    violations = bind.execute(sa.text("PRAGMA foreign_key_check")).fetchall()
    if violations:
        raise RuntimeError(f"foreign key violations after migration: {violations!r}")


def downgrade():
    # Documented no-op: see module docstring. Normalized numbers are
    # not restored to their corrupt originals, and the 0007
    # check/unique constraints remain part of the 0008 schema.
    pass
