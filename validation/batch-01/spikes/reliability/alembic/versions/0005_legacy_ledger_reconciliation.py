"""legacy ledger reconciliation marks (Batch 01R.3 CP4, hardened 01R.4)

Legacy financial entries (pre-0003) have no reservation_id and their
grouping into reservations cannot be reconstructed safely. Strategy
(01R.4 design): preserve every amount exactly, give each legacy
financial entry a deterministic per-entry identity 'legacy:<id>', and
mark it with the explicit migration-owned marker legacy_ungrouped=1
plus reconciliation_required=1. Ungrouped legacy entries are IMMUTABLE
accounting history: acknowledgement (reconcile_reservation) records
owner review but never enables settle/release/refund/adjust on them,
because their historical lifecycle partners remain independently
identified and any mutation could duplicate a release/settlement.
No fabricated grouping is invented; committed totals are unchanged.

Amended before merge (PR #1 unmerged, spike scope): databases that ran
the pre-01R.4 form of this revision lack legacy_ungrouped and must be
recreated; there is no production deployment of this schema.

Downgrade is amount-lossless: it clears reservation_id ONLY on rows
carrying the migration-owned marker (never by 'legacy:' prefix, so a
legitimate pre-existing reservation id starting with 'legacy:' keeps
its identity), then drops both marker columns. The marks themselves
are intentionally irreversible metadata.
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
        b.add_column(sa.Column("legacy_ungrouped", sa.Integer(),
                               nullable=False, server_default="0"))
    op.execute(
        f"UPDATE ledger_entries SET reservation_id = 'legacy:' || id, "
        f"reconciliation_required = 1, legacy_ungrouped = 1 "
        f"WHERE reservation_id IS NULL AND kind IN {FINANCIAL}")

def downgrade():
    op.execute(
        "UPDATE ledger_entries SET reservation_id = NULL "
        "WHERE legacy_ungrouped = 1")
    with op.batch_alter_table("ledger_entries") as b:
        b.drop_column("legacy_ungrouped")
        b.drop_column("reconciliation_required")
