"""budget scope on entries, reservation TTL, unknown-result resolution (01R.7 M6/L2)

- ledger_entries.scope: entries now carry the budget scope they count
  against (existing rows are 'global', which is where legacy history and
  all pre-0006 reservations were enforced).
- ledger_entries.expires_at: reservation TTL deadline on the 'reserved'
  row (NULL = no expiry, the pre-0006 behaviour).
- tool_results resolution columns: an 'unknown' result can be resolved
  with evidence without overwriting the original recording.

Downgrade loss (documented, L7): dropping these columns loses scope
attribution (all entries revert to implicit global), pending TTL
deadlines (holds stop expiring), and resolution records (a resolved
unknown reads as unknown again). Amounts and original recordings are
preserved.
"""
from alembic import op
import sqlalchemy as sa
revision = "0006_scope_ttl_resolution"
down_revision = "0005_legacy_recon"
branch_labels = None
depends_on = None

def upgrade():
    with op.batch_alter_table("ledger_entries") as b:
        b.add_column(sa.Column("scope", sa.String(), nullable=False,
                               server_default="global"))
        b.add_column(sa.Column("expires_at", sa.Float(), nullable=True))
    with op.batch_alter_table("tool_results") as b:
        b.add_column(sa.Column("resolved_status", sa.String(), nullable=True))
        b.add_column(sa.Column("resolved_output", sa.String(), nullable=True))
        b.add_column(sa.Column("resolution_evidence", sa.String(), nullable=True))
        b.add_column(sa.Column("resolved_at", sa.Float(), nullable=True))

def downgrade():
    with op.batch_alter_table("tool_results") as b:
        b.drop_column("resolved_at")
        b.drop_column("resolution_evidence")
        b.drop_column("resolved_output")
        b.drop_column("resolved_status")
    with op.batch_alter_table("ledger_entries") as b:
        b.drop_column("expires_at")
        b.drop_column("scope")
