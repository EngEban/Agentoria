"""ledger reservation identity + idempotency key (Batch 01R.1 recovery)

Downgrade loss (documented, 01R.7 L7): dropping reservation_id and
idempotency_key destroys reservation grouping and idempotency history.
Amounts/kinds survive, but after a downgrade the lifecycle of a
reservation can no longer be reconstructed and replay protection is
gone; re-upgrade treats the rows as ungrouped legacy history (0005).
Only downgrade with a backup if identity history matters.
"""
from alembic import op
import sqlalchemy as sa
revision = "0003_ledger_reservation"
down_revision = "0002_tool_result_scope"
branch_labels = None
depends_on = None
def upgrade():
    with op.batch_alter_table("ledger_entries") as b:
        b.add_column(sa.Column("reservation_id", sa.String(), nullable=True))
        b.add_column(sa.Column("idempotency_key", sa.String(), nullable=True))
        b.create_unique_constraint("uq_ledger_idempotency_key", ["idempotency_key"])
    op.create_index("ix_ledger_entries_reservation_id", "ledger_entries", ["reservation_id"])
def downgrade():
    op.drop_index("ix_ledger_entries_reservation_id", table_name="ledger_entries")
    with op.batch_alter_table("ledger_entries") as b:
        b.drop_constraint("uq_ledger_idempotency_key", type_="unique")
        b.drop_column("idempotency_key")
        b.drop_column("reservation_id")
