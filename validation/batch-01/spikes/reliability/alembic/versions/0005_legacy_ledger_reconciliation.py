"""legacy ledger reconciliation marks (Batch 01R.3 CP4)

Legacy financial entries (pre-0003) have no reservation_id and their
grouping into reservations cannot be reconstructed safely from kind
totals alone. Strategy: preserve every amount exactly, give each legacy
financial entry a deterministic per-entry identity 'legacy:<id>', and
mark it reconciliation_required=1 so lifecycle operations refuse it
until an owner explicitly reconciles it. No fabricated reservation
grouping is invented; global committed totals are unchanged.

Downgrade is amount-lossless but intentionally irreversible for the
reconciliation marks/identities: it clears legacy identities and drops
the mark column.
"""
from alembic import op
import sqlalchemy as sa
revision = "0005_legacy_recon"
down_revision = "0004_persistent_budget"
branch_labels = None
depends_on = None

FINANCIAL = "('reserved','released_reservation','actual','refunded','adjustment')"

def upgrade():
    with op.batch_alter_table("ledger_entries") as b:
        b.add_column(sa.Column("reconciliation_required", sa.Integer(),
                               nullable=False, server_default="0"))
    op.execute(
        f"UPDATE ledger_entries SET reservation_id = 'legacy:' || id, "
        f"reconciliation_required = 1 "
        f"WHERE reservation_id IS NULL AND kind IN {FINANCIAL}")

def downgrade():
    op.execute(
        "UPDATE ledger_entries SET reservation_id = NULL "
        "WHERE reservation_id LIKE 'legacy:%'")
    with op.batch_alter_table("ledger_entries") as b:
        b.drop_column("reconciliation_required")
