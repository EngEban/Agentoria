from sqlalchemy import CheckConstraint, Float, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Job(Base):
    __tablename__ = "jobs"
    id: Mapped[str] = mapped_column(String, primary_key=True)
    status: Mapped[str] = mapped_column(String, default="queued")
    fencing_token: Mapped[int] = mapped_column(Integer, default=0)
    lease_owner: Mapped[str | None] = mapped_column(String, nullable=True)
    lease_expires: Mapped[float | None] = mapped_column(Float, nullable=True)
    result: Mapped[str | None] = mapped_column(String, nullable=True)


class Attempt(Base):
    __tablename__ = "attempts"
    id: Mapped[str] = mapped_column(String, primary_key=True)
    job_id: Mapped[str] = mapped_column(ForeignKey("jobs.id"))
    worker: Mapped[str] = mapped_column(String)
    fencing_token: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String, default="running")


class Event(Base):
    __tablename__ = "events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(String)
    kind: Mapped[str] = mapped_column(String)
    detail: Mapped[str] = mapped_column(String, default="")


class ToolResult(Base):
    # Idempotency keys are scoped per job: the same tool key in two jobs is
    # two different operations and must never return each other's result.
    __tablename__ = "tool_results"
    __table_args__ = (UniqueConstraint("job_id", "tool_key", name="uq_tool_result_job_key"),)
    id: Mapped[str] = mapped_column(String, primary_key=True)  # f"{job_id}:{tool_key}"
    job_id: Mapped[str] = mapped_column(String)
    tool_key: Mapped[str] = mapped_column(String, default="")
    payload_hash: Mapped[str] = mapped_column(String, default="")
    status: Mapped[str] = mapped_column(String)
    output: Mapped[str] = mapped_column(String, default="")
    # Unknown-result reconciliation (01R.7 M6): the original recording is
    # never overwritten. A resolution is stored alongside it, so the
    # at-most-once record and the evidence that resolved it both survive.
    resolved_status: Mapped[str | None] = mapped_column(String, nullable=True)
    resolved_output: Mapped[str | None] = mapped_column(String, nullable=True)
    resolution_evidence: Mapped[str | None] = mapped_column(String, nullable=True)
    resolved_at: Mapped[float | None] = mapped_column(Float, nullable=True)


class LedgerEntry(Base):
    __tablename__ = "ledger_entries"
    __table_args__ = (
        CheckConstraint(
            "(kind = 'adjustment' AND amount_cents != 0) OR "
            "(kind IN ('reserved','released_reservation','refunded') AND amount_cents > 0) OR "
            "(kind IN ('actual','estimated','unavailable','subscription','local_resource') AND amount_cents >= 0)",
            name="ck_ledger_amount_by_kind",
        ),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String)
    amount_cents: Mapped[int] = mapped_column(Integer)
    job_id: Mapped[str | None] = mapped_column(String, nullable=True)
    attempt_id: Mapped[str | None] = mapped_column(String, nullable=True)
    note: Mapped[str] = mapped_column(String, default="")
    # Financial lifecycle identity: every reserved/released/actual/refunded/
    # adjustment entry for one reservation shares reservation_id, so the
    # hold->settle->refund lifecycle is auditable per reservation, not just
    # as global kind totals. idempotency_key makes reservation creation
    # safely replayable under concurrent duplicate requests.
    reservation_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    idempotency_key: Mapped[str | None] = mapped_column(String, nullable=True, unique=True)
    # Legacy entries whose reservation grouping cannot be reconstructed
    # are marked for explicit owner reconciliation (Batch 01R.3 CP4).
    reconciliation_required: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Migration-owned marker (01R.4): ungrouped legacy entries are immutable
    # accounting history; acknowledgement never enables lifecycle mutation.
    legacy_ungrouped: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Separate explicit legacy-entry identity (01R.5): distinct column =
    # distinct namespace, so a migration-generated identity can never
    # collide with, join, or be addressed as a reservation_id.
    legacy_entry_id: Mapped[str | None] = mapped_column(String, nullable=True, unique=True)
    # Budget scope this entry counts against (01R.7 L2): previously scope
    # was configurable but never enforced because entries carried none.
    # Legacy/ungrouped history belongs to 'global' by construction.
    scope: Mapped[str] = mapped_column(String, default="global", server_default="global")
    # Reservation TTL (01R.7 M6): set only on the 'reserved' row; the
    # sweeper releases an expired open hold exactly once.
    expires_at: Mapped[float | None] = mapped_column(Float, nullable=True)


class LedgerQuarantine(Base):
    """Rows migration 0004 could not admit under the amount constraint
    (01R.7 M3). Amounts and original ids are preserved verbatim for owner
    review; quarantined rows do NOT count toward committed totals until
    the owner re-admits them through a corrected entry. Downgrading 0004
    restores them to ledger_entries."""

    __tablename__ = "ledger_quarantine"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)  # original ledger id
    kind: Mapped[str | None] = mapped_column(String, nullable=True)
    amount_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    job_id: Mapped[str | None] = mapped_column(String, nullable=True)
    attempt_id: Mapped[str | None] = mapped_column(String, nullable=True)
    note: Mapped[str | None] = mapped_column(String, nullable=True)
    reservation_id: Mapped[str | None] = mapped_column(String, nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String, nullable=True)
    reason: Mapped[str] = mapped_column(String, default="")
    quarantined_at: Mapped[float] = mapped_column(Float, default=0.0)


class BudgetConfig(Base):
    """Trusted persistent budget (Batch 01R.3 CP2).

    Exactly one row per scope. Currency is ISO-4217 alpha-3; amounts are
    integer minor units (cents). Lifecycle: created by owner configuration,
    changed only through Store.change_budget (never below committed),
    closed budgets reject new reservations. Callers of financial
    operations cannot supply or inflate the authoritative budget."""

    __tablename__ = "budget_config"
    __table_args__ = (
        CheckConstraint("amount_cents > 0", name="ck_budget_positive"),
        CheckConstraint("status IN ('active','closed')", name="ck_budget_status"),
        CheckConstraint("length(currency) = 3", name="ck_budget_currency"),
    )
    scope: Mapped[str] = mapped_column(String, primary_key=True)
    currency: Mapped[str] = mapped_column(String, default="USD")
    amount_cents: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String, default="active")
    updated_at: Mapped[float] = mapped_column(Float, default=0.0)
