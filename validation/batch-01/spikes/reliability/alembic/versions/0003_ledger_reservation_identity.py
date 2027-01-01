"""ledger reservation identity + idempotency key (Batch 01R.1 recovery)

Downgrade loss (documented, 01R.7 L7): dropping reservation_id and
idempotency_key destroys reservation grouping and idempotency history.
Amounts/kinds survive, but after a downgrade the lifecycle of a
reservation can no longer be reconstructed and replay protection is
gone; re-upgrade treats the rows as ungrouped legacy history (0005).
Only downgrade with a backup if identity history matters.
"""

import sqlalchemy as sa
from alembic import op

revision = "0003_ledger_reservation"
down_revision = "0002_tool_result_scope"
branch_labels = None
depends_on = None


def upgrade():
    # Resumable (01R.8 N3): skip what a partial run already added.
    bind = op.get_bind()
    cols = {c["name"] for c in sa.inspect(bind).get_columns("ledger_entries")}
    uniques = {
        tuple(u["column_names"]) for u in sa.inspect(bind).get_unique_constraints("ledger_entries")
    }
    indexes = {i["name"] for i in sa.inspect(bind).get_indexes("ledger_entries")}
    with op.batch_alter_table("ledger_entries") as b:
        if "reservation_id" not in cols:
            b.add_column(sa.Column("reservation_id", sa.String(), nullable=True))
        if "idempotency_key" not in cols:
            b.add_column(sa.Column("idempotency_key", sa.String(), nullable=True))
        if ("idempotency_key",) not in uniques:
            b.create_unique_constraint("uq_ledger_idempotency_key", ["idempotency_key"])
    if "ix_ledger_entries_reservation_id" not in indexes:
        op.create_index("ix_ledger_entries_reservation_id", "ledger_entries", ["reservation_id"])


def downgrade():
    op.drop_index("ix_ledger_entries_reservation_id", table_name="ledger_entries")
    with op.batch_alter_table("ledger_entries") as b:
        b.drop_constraint("uq_ledger_idempotency_key", type_="unique")
        b.drop_column("idempotency_key")
        b.drop_column("reservation_id")
