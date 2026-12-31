"""persistent trusted budget + ledger amount constraints (Batch 01R.3 CP2)"""
from alembic import op
import sqlalchemy as sa
revision = "0004_persistent_budget"
down_revision = "0003_ledger_reservation"
branch_labels = None
depends_on = None

def upgrade():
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
    with op.batch_alter_table("ledger_entries") as b:
        b.create_check_constraint(
            "ck_ledger_amount_by_kind",
            "(kind = 'adjustment' AND amount_cents != 0) OR "
            "(kind IN ('reserved','released_reservation','refunded') AND amount_cents > 0) OR "
            "(kind IN ('actual','estimated','unavailable','subscription','local_resource') AND amount_cents >= 0)")

def downgrade():
    # Lossy by design: dropping budget_config discards trusted budget state;
    # ledger amounts themselves are preserved.
    with op.batch_alter_table("ledger_entries") as b:
        b.drop_constraint("ck_ledger_amount_by_kind", type_="check")
    op.drop_table("budget_config")
