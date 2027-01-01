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

Old-form databases (01R.7 M4): an earlier form of this revision wrote
reservation_id='legacy:'||id on ungrouped rows. Such rows are now
detected and converted into the legacy namespace instead of being left
looking like live reservations (which allowed a second release of an
already-released legacy hold): a singleton financial row whose
reservation_id is exactly 'legacy:<its own id>' is converted
(reservation_id=NULL, legacy_entry_id='legacy-entry:<id>',
legacy_ungrouped=1, reconciliation_required=1, amount preserved).
A legitimate reservation merely named 'legacy:<other>' -- including the
01R.5 collision ids -- is not touched. A legitimate singleton
coincidentally named 'legacy:<own row id>' is indistinguishable from
old-form output and is converted fail-safe (amount preserved, owner
acknowledgement path applies); this is documented, not silent.
Databases that already ran the old form and will not re-run this
migration are additionally guarded in service._reservation_state.

Downgrade loss (documented, L7): amount- and legitimate-identity-
lossless -- it never writes reservation_id (legitimate ids, including
'legacy:...', untouched) and drops only migration-owned columns. What
IS lost: legacy marks, legacy_entry_id identities, reconciliation
acknowledgement state, and the old-form conversion (converted rows stay
reservation_id=NULL, i.e. ungrouped, rather than regaining their
old-form 'legacy:<id>' value). Re-upgrade re-derives marks/identities
deterministically; acknowledgement must be redone.
"""

import sqlalchemy as sa
from alembic import op

revision = "0005_legacy_recon"
down_revision = "0004_persistent_budget"
branch_labels = None
depends_on = None

FINANCIAL = "('reserved','released_reservation','actual','refunded','adjustment')"


def upgrade():
    bind = op.get_bind()
    cols = {c["name"] for c in sa.inspect(bind).get_columns("ledger_entries")}
    uniques = {c["name"] for c in sa.inspect(bind).get_unique_constraints("ledger_entries")}
    with op.batch_alter_table("ledger_entries") as b:
        if "reconciliation_required" not in cols:
            b.add_column(
                sa.Column(
                    "reconciliation_required", sa.Integer(), nullable=False, server_default="0"
                )
            )
        if "legacy_ungrouped" not in cols:
            b.add_column(
                sa.Column("legacy_ungrouped", sa.Integer(), nullable=False, server_default="0")
            )
        if "legacy_entry_id" not in cols:
            b.add_column(sa.Column("legacy_entry_id", sa.String(), nullable=True))
        if "uq_ledger_legacy_entry_id" not in uniques:
            b.create_unique_constraint("uq_ledger_legacy_entry_id", ["legacy_entry_id"])
    # M4: convert old-form rows (singleton, reservation_id='legacy:<own id>')
    # into the legacy namespace before marking NULL-reservation rows.
    op.execute(
        f"UPDATE ledger_entries SET reservation_id = NULL, "
        f"legacy_entry_id = 'legacy-entry:' || id, "
        f"reconciliation_required = 1, legacy_ungrouped = 1 "
        f"WHERE reservation_id = 'legacy:' || id AND kind IN {FINANCIAL} "
        f"AND NOT EXISTS (SELECT 1 FROM ledger_entries x "
        f"WHERE x.reservation_id = ledger_entries.reservation_id "
        f"AND x.id <> ledger_entries.id)"
    )
    op.execute(
        f"UPDATE ledger_entries SET legacy_entry_id = 'legacy-entry:' || id, "
        f"reconciliation_required = 1, legacy_ungrouped = 1 "
        f"WHERE reservation_id IS NULL AND kind IN {FINANCIAL}"
    )


def downgrade():
    with op.batch_alter_table("ledger_entries") as b:
        b.drop_constraint("uq_ledger_legacy_entry_id", type_="unique")
        b.drop_column("legacy_entry_id")
        b.drop_column("legacy_ungrouped")
        b.drop_column("reconciliation_required")
