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
    # Resumable (01R.8 N3): a partially applied upgrade (columns added,
    # version unstamped after a crash) must re-run cleanly instead of
    # failing with a raw duplicate-column error.
    bind = op.get_bind()
    ledger_cols = {c["name"] for c in sa.inspect(bind).get_columns("ledger_entries")}
    tool_cols = {c["name"] for c in sa.inspect(bind).get_columns("tool_results")}
    with op.batch_alter_table("ledger_entries") as b:
        if "scope" not in ledger_cols:
            b.add_column(sa.Column("scope", sa.String(), nullable=False,
                                   server_default="global"))
        if "expires_at" not in ledger_cols:
            b.add_column(sa.Column("expires_at", sa.Float(), nullable=True))
    with op.batch_alter_table("tool_results") as b:
        for col in ("resolved_status", "resolved_output",
                    "resolution_evidence"):
            if col not in tool_cols:
                b.add_column(sa.Column(col, sa.String(), nullable=True))
        if "resolved_at" not in tool_cols:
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
