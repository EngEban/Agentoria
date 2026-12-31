"""legacy ledger reconciliation marks (01R.3 CP4, 01R.4, identity fix 01R.5)

Legacy financial entries (pre-0003) have no reservation_id and their
grouping into reservations cannot be reconstructed safely. Strategy:
preserve every amount exactly, keep reservation_id NULL (ungrouped
history is NOT a reservation), and give each entry a SEPARATE explicit
legacy-entry identity in its own column, legacy_entry_id, with a
UNIQUE constraint, plus migration-owned markers legacy_ungrouped=1 and
reconciliation_required=1.

Why a separate column (01R.5): the previous form assigned
reservation_id='legacy:'||id, which can collide with a legitimate
pre-existing reservation of exactly that id, making the legitimate
reservation look immutable and letting acknowledgement touch it.
A distinct column is a distinct identity namespace: no value in
legacy_entry_id can ever equal, join, or be addressed as a
reservation_id, so collision is impossible by construction rather
than by prefix convention. The deterministic value
'legacy-entry:<id>' is unique because id is the primary key, and the
UNIQUE constraint enforces it at the database level. Reconciliation
targets legacy_entry_id AND legacy_ungrouped=1 only.

Ungrouped legacy entries are IMMUTABLE accounting history:
acknowledgement records owner review but never enables
settle/release/refund/adjust, because historical lifecycle partners
remain independently identified and any mutation could duplicate a
release/settlement. No fabricated grouping; totals unchanged.

Amended before merge (PR #1 unmerged, spike scope): databases that ran
an earlier form of this revision must be recreated; there is no
production deployment of this schema.

Downgrade is amount- and identity-lossless: it never writes
reservation_id at all (legitimate ids, including 'legacy:...', are
untouched by construction) and drops only the migration-owned
columns. The marks/legacy identities are intentionally irreversible
metadata; every amount and legitimate identity is preserved.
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
        b.add_column(sa.Column("legacy_entry_id", sa.String(), nullable=True))
        b.create_unique_constraint("uq_ledger_legacy_entry_id", ["legacy_entry_id"])
    op.execute(
        f"UPDATE ledger_entries SET legacy_entry_id = 'legacy-entry:' || id, "
        f"reconciliation_required = 1, legacy_ungrouped = 1 "
        f"WHERE reservation_id IS NULL AND kind IN {FINANCIAL}")

def downgrade():
    with op.batch_alter_table("ledger_entries") as b:
        b.drop_constraint("uq_ledger_legacy_entry_id", type_="unique")
        b.drop_column("legacy_entry_id")
        b.drop_column("legacy_ungrouped")
        b.drop_column("reconciliation_required")
