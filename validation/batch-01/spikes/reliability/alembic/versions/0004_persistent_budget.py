"""persistent trusted budget + ledger amount constraints (Batch 01R.3 CP2, quarantine 01R.7 M3)

Dirty legacy data (01R.7 M3): rows that violate the amount-by-kind
constraint (non-positive reserved/released/refunded, negative
actual/informational, zero adjustment, NULL amount, unknown kind) no
longer fail the migration mid-flight with a raw constraint error. They
are moved verbatim -- original id, kind, amount, job/attempt,
reservation and idempotency identity -- into ledger_quarantine with a
per-row reason, for owner review. Quarantined amounts are preserved
exactly but do NOT count toward committed totals until the owner
re-admits them as corrected entries; nothing is silently dropped or
silently altered. The upgrade is resumable: re-running it after a
partial failure finds already-quarantined rows gone from ledger_entries
and does not duplicate them.

Downgrade loss (documented, L7): dropping budget_config discards trusted
budget state (amount/status/currency). Quarantined rows are restored to
ledger_entries before the quarantine table is dropped, so downgrade
is amount-lossless; if SQLite reused a quarantined id for a new
entry meanwhile, that row is restored under a fresh id with a note
(01R.8 N3) instead of being silently dropped.
"""

import time

import sqlalchemy as sa
from alembic import op

revision = "0004_persistent_budget"
down_revision = "0003_ledger_reservation"
branch_labels = None
depends_on = None

_CONSTRAINT = (
    "(kind = 'adjustment' AND amount_cents != 0) OR "
    "(kind IN ('reserved','released_reservation','refunded') AND amount_cents > 0) OR "
    "(kind IN ('actual','estimated','unavailable','subscription','local_resource') AND amount_cents >= 0)"
)
_KNOWN = {
    "reserved",
    "released_reservation",
    "refunded",
    "actual",
    "estimated",
    "unavailable",
    "subscription",
    "local_resource",
    "adjustment",
}


def _violation(kind, amount):
    if kind not in _KNOWN:
        return f"unknown ledger kind {kind!r}"
    if amount is None:
        return "NULL amount_cents"
    if kind == "adjustment" and amount == 0:
        return "adjustment amount must be non-zero"
    if kind in ("reserved", "released_reservation", "refunded") and amount <= 0:
        return f"{kind} amount must be > 0"
    if (
        kind in ("actual", "estimated", "unavailable", "subscription", "local_resource")
        and amount < 0
    ):
        return f"{kind} amount must be >= 0"
    return None


def upgrade():
    bind = op.get_bind()
    tables = sa.inspect(bind).get_table_names()
    if "budget_config" not in tables:
        op.create_table(
            "budget_config",
            sa.Column("scope", sa.String(), primary_key=True),
            sa.Column("currency", sa.String(), nullable=False, server_default="USD"),
            sa.Column("amount_cents", sa.Integer(), nullable=False),
            sa.Column("status", sa.String(), nullable=False, server_default="active"),
            sa.Column("updated_at", sa.Float(), nullable=False, server_default="0"),
            sa.CheckConstraint("amount_cents > 0", name="ck_budget_positive"),
            sa.CheckConstraint("status IN ('active','closed')", name="ck_budget_status"),
            sa.CheckConstraint("length(currency) = 3", name="ck_budget_currency"),
        )
    if "ledger_quarantine" not in tables:
        op.create_table(
            "ledger_quarantine",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("kind", sa.String(), nullable=True),
            sa.Column("amount_cents", sa.Integer(), nullable=True),
            sa.Column("job_id", sa.String(), nullable=True),
            sa.Column("attempt_id", sa.String(), nullable=True),
            sa.Column("note", sa.String(), nullable=True),
            sa.Column("reservation_id", sa.String(), nullable=True),
            sa.Column("idempotency_key", sa.String(), nullable=True),
            sa.Column("reason", sa.String(), nullable=False, server_default=""),
            sa.Column("quarantined_at", sa.Float(), nullable=False, server_default="0"),
        )
    # Pre-flight scan + quarantine BEFORE adding the constraint, so dirty
    # legacy rows are preserved aside instead of aborting the migration.
    rows = bind.execute(
        sa.text(
            "SELECT id, kind, amount_cents, job_id, attempt_id, note, "
            "reservation_id, idempotency_key FROM ledger_entries ORDER BY id"
        )
    ).all()
    now = time.time()
    for row in rows:
        reason = _violation(row[1], row[2])
        if reason is None:
            continue
        existing = bind.execute(
            sa.text(
                "SELECT kind, amount_cents, job_id, attempt_id, note, "
                "reservation_id, idempotency_key FROM ledger_quarantine WHERE id=:id"
            ),
            {"id": row[0]},
        ).first()
        if existing is not None and tuple(existing) == tuple(row[1:]):
            pass  # already quarantined verbatim (resumed upgrade)
        elif existing is None:
            bind.execute(
                sa.text(
                    "INSERT INTO ledger_quarantine "
                    "(id,kind,amount_cents,job_id,attempt_id,note,reservation_id,"
                    "idempotency_key,reason,quarantined_at) "
                    "VALUES (:id,:k,:a,:j,:t,:n,:r,:i,:reason,:now)"
                ),
                {
                    "id": row[0],
                    "k": row[1],
                    "a": row[2],
                    "j": row[3],
                    "t": row[4],
                    "n": row[5],
                    "r": row[6],
                    "i": row[7],
                    "reason": reason,
                    "now": now,
                },
            )
        else:
            # Quarantine id taken by DIFFERENT content (01R.8 N3): the old
            # INSERT OR IGNORE + DELETE silently destroyed this row.
            # Preserve it under a fresh quarantine id instead.
            bind.execute(
                sa.text(
                    "INSERT INTO ledger_quarantine "
                    "(kind,amount_cents,job_id,attempt_id,note,reservation_id,"
                    "idempotency_key,reason,quarantined_at) "
                    "VALUES (:k,:a,:j,:t,:n,:r,:i,:reason,:now)"
                ),
                {
                    "k": row[1],
                    "a": row[2],
                    "j": row[3],
                    "t": row[4],
                    "n": row[5],
                    "r": row[6],
                    "i": row[7],
                    "reason": reason
                    + f" (original id {row[0]} already quarantined with different content)",
                    "now": now,
                },
            )
        bind.execute(sa.text("DELETE FROM ledger_entries WHERE id=:id"), {"id": row[0]})
    checks = {c["name"] for c in sa.inspect(bind).get_check_constraints("ledger_entries")}
    if "ck_ledger_amount_by_kind" not in checks:
        with op.batch_alter_table("ledger_entries") as b:
            b.create_check_constraint("ck_ledger_amount_by_kind", _CONSTRAINT)


def downgrade():
    # Lossy by design: dropping budget_config discards trusted budget
    # state; ledger amounts (incl. quarantined, restored below) preserved.
    bind = op.get_bind()
    with op.batch_alter_table("ledger_entries") as b:
        b.drop_constraint("ck_ledger_amount_by_kind", type_="check")
    if "ledger_quarantine" in sa.inspect(bind).get_table_names():
        # Restore every quarantined row (01R.8 N3). SQLite may have
        # REUSED a quarantined row's id for a new entry after deletion;
        # INSERT OR IGNORE then dropped the quarantined amount when the
        # table was dropped. Rows whose original id is taken are
        # restored under a fresh id -- amount/kind/identity preserved,
        # only the surrogate id changes, and the note records it.
        qrows = bind.execute(
            sa.text(
                "SELECT id,kind,amount_cents,job_id,attempt_id,note,"
                "reservation_id,idempotency_key FROM ledger_quarantine ORDER BY id"
            )
        ).all()
        for row in qrows:
            taken = bind.execute(
                sa.text("SELECT COUNT(*) FROM ledger_entries WHERE id=:id"), {"id": row[0]}
            ).scalar()
            if not taken:
                bind.execute(
                    sa.text(
                        "INSERT INTO ledger_entries "
                        "(id,kind,amount_cents,job_id,attempt_id,note,reservation_id,idempotency_key) "
                        "VALUES (:id,:k,:a,:j,:t,:n,:r,:i)"
                    ),
                    {
                        "id": row[0],
                        "k": row[1],
                        "a": row[2],
                        "j": row[3],
                        "t": row[4],
                        "n": row[5],
                        "r": row[6],
                        "i": row[7],
                    },
                )
            else:
                bind.execute(
                    sa.text(
                        "INSERT INTO ledger_entries "
                        "(kind,amount_cents,job_id,attempt_id,note,reservation_id,idempotency_key) "
                        "VALUES (:k,:a,:j,:t,:n,:r,:i)"
                    ),
                    {
                        "k": row[1],
                        "a": row[2],
                        "j": row[3],
                        "t": row[4],
                        "n": (row[5] or "")
                        + f" [restored from quarantine; original id {row[0]} was reused]",
                        "r": row[6],
                        "i": row[7],
                    },
                )
        op.drop_table("ledger_quarantine")
    op.drop_table("budget_config")
