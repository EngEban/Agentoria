from sqlalchemy import String, Integer, Float, ForeignKey, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

class Base(DeclarativeBase):
    pass

class Job(Base):
    __tablename__ = 'jobs'
    id: Mapped[str] = mapped_column(String, primary_key=True)
    status: Mapped[str] = mapped_column(String, default='queued')
    fencing_token: Mapped[int] = mapped_column(Integer, default=0)
    lease_owner: Mapped[str | None] = mapped_column(String, nullable=True)
    lease_expires: Mapped[float | None] = mapped_column(Float, nullable=True)
    result: Mapped[str | None] = mapped_column(String, nullable=True)

class Attempt(Base):
    __tablename__ = 'attempts'
    id: Mapped[str] = mapped_column(String, primary_key=True)
    job_id: Mapped[str] = mapped_column(ForeignKey('jobs.id'))
    worker: Mapped[str] = mapped_column(String)
    fencing_token: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String, default='running')

class Event(Base):
    __tablename__ = 'events'
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(String)
    kind: Mapped[str] = mapped_column(String)
    detail: Mapped[str] = mapped_column(String, default='')

class ToolResult(Base):
    # Idempotency keys are scoped per job: the same tool key in two jobs is
    # two different operations and must never return each other's result.
    __tablename__ = 'tool_results'
    __table_args__ = (UniqueConstraint('job_id', 'tool_key', name='uq_tool_result_job_key'),)
    id: Mapped[str] = mapped_column(String, primary_key=True)  # f"{job_id}:{tool_key}"
    job_id: Mapped[str] = mapped_column(String)
    tool_key: Mapped[str] = mapped_column(String, default='')
    payload_hash: Mapped[str] = mapped_column(String, default='')
    status: Mapped[str] = mapped_column(String)
    output: Mapped[str] = mapped_column(String, default='')

class LedgerEntry(Base):
    __tablename__ = 'ledger_entries'
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String)
    amount_cents: Mapped[int] = mapped_column(Integer)
    job_id: Mapped[str | None] = mapped_column(String, nullable=True)
    attempt_id: Mapped[str | None] = mapped_column(String, nullable=True)
    note: Mapped[str] = mapped_column(String, default='')
    # Financial lifecycle identity: every reserved/released/actual/refunded/
    # adjustment entry for one reservation shares reservation_id, so the
    # hold->settle->refund lifecycle is auditable per reservation, not just
    # as global kind totals. idempotency_key makes reservation creation
    # safely replayable under concurrent duplicate requests.
    reservation_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    idempotency_key: Mapped[str | None] = mapped_column(String, nullable=True, unique=True)
