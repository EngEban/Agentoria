"""Agentoria Control Plane (Batch 02): deterministic company state.

Authoritative domains: Company, Projects, Tasks (lifecycle), Approvals,
Audit records + domain events. SQLite + SQLAlchemy; state change and its
audit record commit in one transaction. No LLM is a source of truth.

Concurrency model: every versioned mutation is a single conditional
UPDATE (``WHERE id=? AND version=?`` / ``WHERE status='pending'``), so a
stale writer loses atomically instead of overwriting a newer state.
Approval decisions additionally require a distinct owner credential
(separation of duties) and apply their declared effect in the same
transaction as the decision.

Sensitive effects (project archive/restore, task complete/cancel) have
exactly two legitimate paths, with no service-credential shortcut:
the owner performs them directly, or the service requests an approval
and the owner approves it. The schema is owned by Alembic migrations;
startup migrates (stamping a recognised pre-Alembic database first)
instead of ``create_all``, so a deployed database and the models can
never silently drift apart.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import threading
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import (
    JSON,
    URL,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    create_engine,
    event,
    exists,
    inspect,
    make_url,
    select,
    text,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker
from sqlalchemy.pool import StaticPool

MAX_BODY_BYTES = 65536
ALLOWED_ORIGINS = {"tauri://localhost", "http://tauri.localhost", "https://tauri.localhost"}
HOST_RE = re.compile(r"^(127\.0\.0\.1|localhost|\[::1\])(:\d{1,5})?$")
ORIGIN_RE = re.compile(r"^http://(127\.0\.0\.1|localhost)(:\d{1,5})?$")


def now() -> datetime:
    return datetime.now(UTC)


def uid() -> str:
    return str(uuid.uuid4())


class Base(DeclarativeBase):
    pass


class Company(Base):
    """Singleton row: ``singleton`` is unique and pinned to 1 by a check
    constraint, so concurrent first-boot seeding cannot create two
    companies — the loser gets an IntegrityError and re-reads."""

    __tablename__ = "company"
    __table_args__ = (
        UniqueConstraint("singleton", name="uq_company_singleton"),
        CheckConstraint("singleton = 1", name="ck_company_singleton"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    singleton: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    name: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class Project(Base):
    __tablename__ = "projects"
    __table_args__ = (
        CheckConstraint("status IN ('active', 'archived')", name="ck_projects_status"),
        CheckConstraint("version >= 1", name="ck_projects_version"),
        CheckConstraint("length(trim(name)) > 0", name="ck_projects_name"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    name: Mapped[str] = mapped_column(String(200), index=True)
    description: Mapped[str] = mapped_column(String(2000), default="")
    status: Mapped[str] = mapped_column(String(20), default="active", index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


TASK_TRANSITIONS = {
    "draft": {"pending", "cancelled"},
    "pending": {"ready", "blocked", "cancelled"},
    "ready": {"in_progress", "blocked", "cancelled"},
    "in_progress": {"blocked", "completed", "failed", "cancelled"},
    "blocked": {"pending", "ready", "cancelled"},
    "failed": {"pending", "cancelled"},
    "completed": set(),
    "cancelled": set(),
}

# Approval actions are a closed set; each maps to the only target type it
# may act on, and approving applies the effect atomically (see decide()).
APPROVAL_ACTIONS = {
    "project.archive": "project",
    "project.restore": "project",
    "task.complete": "task",
    "task.cancel": "task",
    "execution.run": "task",
}


class Task(Base):
    __tablename__ = "tasks"
    __table_args__ = (
        CheckConstraint(
            "status IN ('draft', 'pending', 'ready', 'in_progress', 'blocked',"
            " 'failed', 'completed', 'cancelled')",
            name="ck_tasks_status",
        ),
        CheckConstraint(
            "priority IN ('low', 'normal', 'high', 'urgent')", name="ck_tasks_priority"
        ),
        CheckConstraint("version >= 1", name="ck_tasks_version"),
        CheckConstraint("length(trim(title)) > 0", name="ck_tasks_title"),
        CheckConstraint("length(trim(category)) > 0", name="ck_tasks_category"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    title: Mapped[str] = mapped_column(String(300))
    description: Mapped[str] = mapped_column(String(5000), default="")
    category: Mapped[str] = mapped_column(String(50), default="general")
    priority: Mapped[str] = mapped_column(String(10), default="normal")
    status: Mapped[str] = mapped_column(String(20), default="draft", index=True)
    assignee: Mapped[str | None] = mapped_column(String(100), nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class Approval(Base):
    __tablename__ = "approvals"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_approvals_idempotency_key"),
        CheckConstraint(
            "(action IN ('project.archive', 'project.restore') AND target_type = 'project')"
            " OR (action IN ('task.complete', 'task.cancel', 'execution.run') AND target_type = 'task')",
            name="ck_approvals_action_target",
        ),
        CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'cancelled', 'expired')",
            name="ck_approvals_status",
        ),
        CheckConstraint("version >= 1", name="ck_approvals_version"),
        CheckConstraint("length(trim(requested_by)) > 0", name="ck_approvals_requested_by"),
        # Snapshot is both-or-neither, and when present it must be a
        # state from which the action was actually possible.
        CheckConstraint(
            "(target_version IS NULL AND target_status IS NULL)"
            " OR (target_version >= 1 AND ("
            "(action = 'project.archive' AND target_status = 'active')"
            " OR (action = 'project.restore' AND target_status = 'archived')"
            " OR (action = 'task.complete' AND target_status = 'in_progress')"
            " OR (action = 'task.cancel' AND target_status IN"
            " ('draft', 'pending', 'ready', 'in_progress', 'blocked', 'failed'))"
            " OR (action = 'execution.run' AND target_status IN"
            " ('draft', 'pending', 'ready', 'in_progress', 'blocked', 'failed',"
            " 'completed', 'cancelled'))))",
            name="ck_approvals_target_snapshot",
        ),
        # A pending control-plane approval must be bound to its target
        # snapshot; execution.run is bound by its authorization row.
        CheckConstraint(
            "status <> 'pending' OR action = 'execution.run'"
            " OR (target_version IS NOT NULL AND target_status IS NOT NULL)",
            name="ck_approvals_pending_snapshot",
        ),
        # At most one pending approval per (action, target): duplicates
        # are a database invariant, not a check-then-insert race.
        # execution.run is excluded — distinct operations/inputs for
        # one task legitimately pend in parallel.
        Index(
            "uq_approvals_pending_action_target",
            "action",
            "target_type",
            "target_id",
            unique=True,
            sqlite_where=text(
                "status = 'pending' AND action IN"
                " ('project.archive', 'project.restore', 'task.complete', 'task.cancel')"
            ),
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    action: Mapped[str] = mapped_column(String(200))
    target_type: Mapped[str] = mapped_column(String(50))
    target_id: Mapped[str] = mapped_column(String(36), index=True)
    requested_by: Mapped[str] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    decided_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    reason: Mapped[str] = mapped_column(String(1000), default="")
    idempotency_key: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # Hash of the full idempotent request (actor, action, target, TTL);
    # a replay with the same key but a different payload is a conflict,
    # not a silent replay of a different request. NULL on pre-0005 rows.
    request_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Target version/status captured at request time. Approving is a
    # conditional UPDATE on exactly this snapshot, so an approval
    # whose target moved on (even back to the same status at a newer
    # version) is stale and can never resurrect its effect.
    target_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    target_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Audit(Base):
    """``seq`` is the ordering authority: an AUTOINCREMENT primary key
    assigned by SQLite at insert time, strictly monotonic even when
    many events share one timestamp (``created_at`` + random UUID id
    cannot order same-tick events)."""

    __tablename__ = "audit_records"
    __table_args__ = (
        UniqueConstraint("id", name="uq_audit_records_id"),
        CheckConstraint("seq > 0", name="ck_audit_records_seq"),
        CheckConstraint("length(trim(event_type)) > 0", name="ck_audit_records_event_type"),
    )
    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    id: Mapped[str] = mapped_column(String(36), default=uid)
    event_type: Mapped[str] = mapped_column(String(80), index=True)
    entity_type: Mapped[str] = mapped_column(String(50))
    entity_id: Mapped[str] = mapped_column(String(36), index=True)
    actor: Mapped[str] = mapped_column(String(100))
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)


def _is_memory_url(url: URL) -> bool:
    return url.database in (None, "", ":memory:") or url.query.get("mode") == "memory"


def make_engine(url: str | URL):
    parsed = make_url(url) if isinstance(url, str) else url
    if parsed.get_dialect().name != "sqlite":
        raise ValueError("only sqlite database URLs are supported")
    kwargs: dict = {"connect_args": {"check_same_thread": False, "timeout": 30}}
    if _is_memory_url(parsed):
        # One shared connection: without StaticPool every pooled
        # connection would see its own empty in-memory database.
        kwargs["poolclass"] = StaticPool
    eng = create_engine(parsed, **kwargs)

    @event.listens_for(eng, "connect")
    def _pragmas(dbapi_conn, _rec):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=30000")
        cur.execute("PRAGMA journal_mode=WAL")
        # FULL (not the WAL default NORMAL): a committed transaction
        # must survive an OS crash / power loss, not only a process crash.
        cur.execute("PRAGMA synchronous=FULL")
        cur.close()

    return eng


def _validate_secret(name: str, value: str, *, required: bool) -> None:
    """Fail at startup, not per-request: a short/absent secret must
    never produce a running-but-unusable (or worse, guessable) service."""
    if not value:
        if required:
            raise ValueError(f"{name} is required (at least 16 characters)")
        return
    if len(value) < 16:
        raise ValueError(f"{name} must be at least 16 characters")
    if len(value) > 512:
        raise ValueError(f"{name} must be at most 512 characters")
    if value != value.strip() or any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
        raise ValueError(f"{name} must not contain whitespace padding or control characters")


# Serialises migrate+seed for one database inside this process; across
# processes the BEGIN IMMEDIATE in _migrate plus the company singleton
# unique constraint provide the same guarantee.
_startup_locks: dict[str, threading.Lock] = {}
_startup_locks_guard = threading.Lock()


def _startup_lock(key: str) -> threading.Lock:
    with _startup_locks_guard:
        return _startup_locks.setdefault(key, threading.Lock())


_ALEMBIC_HEAD = "0009_step_number_normalization"
_CORE_TABLES = {"company", "projects", "tasks", "approvals", "audit_records"}
_EXECUTION_TABLES = {
    "execution_authorizations",
    "executions",
    "execution_attempts",
    "runner_instances",
    "execution_leases",
    "execution_artifacts",
    "execution_cost_records",
}
# execution_authorizations arrived after 0003; a legacy database
# without it is still recognisable and 0005 creates it.
_LEGACY_EXECUTION_TABLES = _EXECUTION_TABLES - {"execution_authorizations"}
_AGENT_TABLES = {
    "agent_profiles",
    "model_providers",
    "agent_runs",
    "agent_steps",
    "execution_slots",
}
# execution_slots arrived in 0007; a legacy database without it is
# still recognisable and 0007 creates it.
_LEGACY_AGENT_TABLES = _AGENT_TABLES - {"execution_slots"}


def _legacy_stamp_revision(insp, tables: set[str]) -> str | None:
    """Revision matching a pre-Alembic (create_all-era) database, or
    None for a fresh database. A partial recognised schema is corrupt,
    not something to guess a stamp for."""
    known = _CORE_TABLES | _EXECUTION_TABLES | _AGENT_TABLES
    if not tables & known:
        return None
    if not _CORE_TABLES <= tables:
        raise RuntimeError(f"partial legacy schema, missing {_CORE_TABLES - tables}")
    approval_cols = {c["name"] for c in insp.get_columns("approvals")}
    audit_cols = {c["name"] for c in insp.get_columns("audit_records")}
    company_cols = {c["name"] for c in insp.get_columns("company")}
    if (
        {"seq"} <= audit_cols
        and "singleton" in company_cols
        and ("request_fingerprint" in approval_cols)
    ):
        if not (_EXECUTION_TABLES | _LEGACY_AGENT_TABLES) <= tables:
            raise RuntimeError("partial legacy schema at head shape")
        approval_indexes = {ix["name"] for ix in insp.get_indexes("approvals")}
        if {"target_version", "target_status"} <= approval_cols and (
            "uq_approvals_pending_action_target" in approval_indexes
        ):
            # 0006 shape without slots: let 0007 finish the job. With
            # slots the shape is 0007; stamp that (not head) so 0008
            # still runs and widens the agent status checks.
            return (
                "0007_agent_invariants_slots"
                if "execution_slots" in tables
                else "0006_approval_snapshot_binding"
            )
        # 0005 shape (or a partially-applied 0006): let the 0006
        # migration finish the job instead of stamping head.
        return "0005_batch02_audit_fixes"
    if tables & _LEGACY_AGENT_TABLES:
        if not (_LEGACY_EXECUTION_TABLES | _LEGACY_AGENT_TABLES) <= tables:
            raise RuntimeError("partial legacy agent-runtime schema")
        return "0004_agent_runtime"
    if tables & _EXECUTION_TABLES:
        if not _LEGACY_EXECUTION_TABLES <= tables:
            raise RuntimeError("partial legacy execution schema")
        return "0003_execution_plane"
    if {"expires_at", "version"} <= approval_cols:
        return "0002_approval_expiry"
    if not ({"expires_at", "version"} & approval_cols):
        return "0001_control_plane"
    raise RuntimeError("partial legacy approvals schema")


def _migrate(eng, url: URL) -> None:
    """Bring the database to Alembic head in one write transaction.

    BEGIN IMMEDIATE takes the SQLite write lock before inspecting, so
    the stamp decision and the migration cannot race another process
    doing the same; Alembic sees the external transaction and leaves
    commit/rollback to us.
    """
    from alembic.config import Config

    # Register Batch 03/04 tables on Base before any metadata use.
    import app.agent_runtime  # noqa: F401
    import app.execution  # noqa: F401
    from alembic import command

    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "alembic"))
    # ConfigParser interpolation: a literal % in the path must be doubled.
    cfg.set_main_option(
        "sqlalchemy.url", url.render_as_string(hide_password=False).replace("%", "%%")
    )
    with eng.connect() as conn:
        # SQLite table-rebuild procedure for batch migrations; restored
        # before the connection returns to the pool (application
        # connections must always run with foreign_keys ON).
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        conn.exec_driver_sql("PRAGMA legacy_alter_table=ON")
        try:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            insp = inspect(conn)
            tables = set(insp.get_table_names())
            cfg.attributes["connection"] = conn
            if "alembic_version" not in tables:
                stamp = _legacy_stamp_revision(insp, tables)
                if stamp is not None:
                    command.stamp(cfg, stamp)
            command.upgrade(cfg, "head")
            insp = inspect(conn)
            tables = set(insp.get_table_names())
            missing = (_CORE_TABLES | _EXECUTION_TABLES | _AGENT_TABLES) - tables
            version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
            if missing or version != _ALEMBIC_HEAD:
                raise RuntimeError(
                    f"schema incomplete after migration: missing={missing} version={version}"
                )
            # Schema parity (audit 3): a legacy stamp is marker-based;
            # a database whose tables exist but whose columns drifted
            # from the models must fail loudly here, not at first query
            # with a confusing OperationalError.
            drift = []
            for table in Base.metadata.sorted_tables:
                if table.name not in tables:
                    continue
                actual = {c["name"] for c in insp.get_columns(table.name)}
                expected = {c.name for c in table.columns}
                if actual != expected:
                    drift.append(
                        f"{table.name}: missing={sorted(expected - actual)} "
                        f"extra={sorted(actual - expected)}"
                    )
            if drift:
                raise RuntimeError(f"schema drift after migration: {drift}")
            violations = conn.execute(text("PRAGMA foreign_key_check")).fetchall()
            if violations:
                raise RuntimeError(f"foreign key violations: {violations!r}")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.exec_driver_sql("PRAGMA legacy_alter_table=OFF")
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")


def audit(
    db: Session,
    event_type: str,
    entity_type: str,
    entity_id: str,
    actor: str,
    detail: dict | None = None,
) -> None:
    # Central audit-value sanitization (L3): every audit detail value
    # is credential-redacted here, at the single write sink, so a
    # free-text value (a decision reason, a project name) carrying
    # ``api_key=...`` cannot persist a secret into audit_records --
    # callers no longer each have to remember to redact. The import
    # is lazy because agent_runtime imports this module; by the time
    # any audit row is written both modules are loaded, and redaction
    # is idempotent for callers that already redacted.
    from app.agent_runtime import redact

    safe = {
        k: re.sub(r"[\x00-\x1f\x7f]", " ", redact(str(v)))[:500]
        for k, v in (detail or {}).items()
        if not re.search(
            r"secret|token|password|passwd|passcode|credential|api[_-]?key|private[_-]?key",
            k,
            re.I,
        )
    }
    db.add(
        Audit(
            event_type=event_type,
            entity_type=entity_type,
            entity_id=entity_id,
            actor=re.sub(r"[\x00-\x1f\x7f]", " ", actor)[:100],
            detail=safe,
        )
    )


class GuardMiddleware:
    """Pure-ASGI loopback guard: Host/Origin allowlists, duplicate
    critical headers, and a streaming request-body cap (chunked bodies
    cannot bypass it). DNS-rebinding and cross-origin browser calls are
    rejected before routing; the session secret is still required."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "websocket":
            # No websocket surface exists; reject in the guard itself
            # so the scope can never bypass Host/Origin/auth checks
            # by reaching a future route unguarded.
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        raw = [
            (k.decode("latin-1").lower(), v.decode("latin-1")) for k, v in scope.get("headers", [])
        ]
        if len(raw) > 100 or any(len(k) + len(v) > 8192 for k, v in raw):
            await JSONResponse({"error": "headers_too_large"}, status_code=431)(
                scope, receive, send
            )
            return
        for critical in (
            "host",
            "content-length",
            "origin",
            "transfer-encoding",
            "x-agentoria-session",
            "x-agentoria-owner",
            "content-type",
        ):
            if sum(1 for k, _ in raw if k == critical) > 1:
                await JSONResponse({"error": "duplicate_header"}, status_code=400)(
                    scope, receive, send
                )
                return
        headers = dict(raw)
        if not HOST_RE.match(headers.get("host", "").lower()):
            await JSONResponse({"error": "invalid_host"}, status_code=400)(scope, receive, send)
            return
        origin = headers.get("origin")
        if origin and origin not in ALLOWED_ORIGINS and not ORIGIN_RE.match(origin):
            await JSONResponse({"error": "invalid_origin"}, status_code=403)(scope, receive, send)
            return
        raw_length = headers.get("content-length")
        if raw_length is not None and "transfer-encoding" in headers:
            await JSONResponse({"error": "ambiguous_framing"}, status_code=400)(
                scope, receive, send
            )
            return
        if raw_length is not None:
            if not re.fullmatch(r"0|[1-9][0-9]*", raw_length):
                await JSONResponse({"error": "invalid_content_length"}, status_code=400)(
                    scope, receive, send
                )
                return
            if int(raw_length) > MAX_BODY_BYTES:
                await JSONResponse({"error": "request_too_large"}, status_code=413)(
                    scope, receive, send
                )
                return
        body = b""
        more = True
        deadline = asyncio.get_running_loop().time() + 10
        while more:
            try:
                message = await asyncio.wait_for(
                    receive(),
                    timeout=max(0, deadline - asyncio.get_running_loop().time()),
                )
            except TimeoutError:
                await JSONResponse({"error": "body_timeout"}, status_code=408)(scope, receive, send)
                return
            if message["type"] == "http.disconnect":
                return
            if message["type"] != "http.request":
                continue
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > MAX_BODY_BYTES:
                await JSONResponse({"error": "request_too_large"}, status_code=413)(
                    scope, receive, send
                )
                return
            body += chunk
            more = message.get("more_body", False)
        content_type = headers.get("content-type", "").split(";")[0].strip().lower()
        if body and (content_type == "application/json" or content_type.endswith("+json")):
            # Duplicate keys are ambiguous (parsers disagree on which
            # value wins); reject instead of letting FastAPI pick one.
            def _no_duplicates(pairs):
                obj = {}
                for key, value in pairs:
                    if key in obj:
                        raise ValueError("duplicate_json_key")
                    obj[key] = value
                return obj

            try:
                json.loads(body, object_pairs_hook=_no_duplicates)
            except RecursionError:
                await JSONResponse({"error": "json_too_deep"}, status_code=400)(
                    scope, receive, send
                )
                return
            except ValueError as exc:
                if str(exc) == "duplicate_json_key":
                    await JSONResponse({"error": "duplicate_json_key"}, status_code=400)(
                        scope, receive, send
                    )
                    return
                # Other malformed JSON is FastAPI's 422 to report.
        replayed = False

        async def replay_receive():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay_receive, send)


# ---- schemas ----
# strict=True: no silent coercion ("1" is not an int version, 72.0 is
# not an int TTL, true is not 1). Patterns reject control characters;
# single-line fields reject all of them, prose keeps \n and \t only.
# Single-line fields also reject zero-width/format characters (a name of
# only U+200B is invisible); prose rejects bidi controls so displayed
# descriptions cannot spoof their own rendering.
_LINE = "^[^\x00-\x1f\x7f\u061c\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]+$"
_PROSE = r"^[^\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]*$"
_PRIORITY = "^(low|normal|high|urgent)$"
_TASK_STATUS = "^(draft|pending|ready|in_progress|blocked|failed|completed|cancelled)$"


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ProjectIn(Strict):
    name: str = Field(min_length=1, max_length=200, pattern=_LINE)
    description: str = Field(default="", max_length=2000, pattern=_PROSE)


class ProjectPatch(Strict):
    name: str | None = Field(default=None, min_length=1, max_length=200, pattern=_LINE)
    description: str | None = Field(default=None, max_length=2000, pattern=_PROSE)
    version: int = Field(ge=1, le=2_147_483_647)


class TaskIn(Strict):
    title: str = Field(min_length=1, max_length=300, pattern=_LINE)
    description: str = Field(default="", max_length=5000, pattern=_PROSE)
    category: str = Field(default="general", min_length=1, max_length=50, pattern=_LINE)
    priority: str = Field(default="normal", pattern=_PRIORITY)
    assignee: str | None = Field(default=None, min_length=1, max_length=100, pattern=_LINE)


class TaskPatch(Strict):
    title: str | None = Field(default=None, min_length=1, max_length=300, pattern=_LINE)
    description: str | None = Field(default=None, max_length=5000, pattern=_PROSE)
    category: str | None = Field(default=None, min_length=1, max_length=50, pattern=_LINE)
    priority: str | None = Field(default=None, pattern=_PRIORITY)
    # Explicit null clears the assignee; omission leaves it unchanged.
    # The endpoint distinguishes the two via model_fields_set.
    assignee: str | None = Field(default=None, min_length=1, max_length=100, pattern=_LINE)
    version: int = Field(ge=1, le=2_147_483_647)


class TransitionIn(Strict):
    to_status: str = Field(pattern=_TASK_STATUS)
    version: int = Field(ge=1, le=2_147_483_647)


class ApprovalIn(Strict):
    action: str = Field(
        pattern=r"^(project\.archive|project\.restore|task\.complete|task\.cancel)$"
    )
    target_type: str = Field(pattern="^(project|task)$")
    target_id: str = Field(min_length=1, max_length=36, pattern=r"^\S+$")
    # Empty/blank/padded keys are rejected, never stored: an empty key
    # would otherwise collide on the unique constraint for every caller.
    idempotency_key: str | None = Field(
        default=None, max_length=100, pattern=r"^\S(?:[^\x00-\x1f\x7f]*\S)?$"
    )
    ttl_hours: int = Field(default=72, ge=1, le=720)


class DecisionIn(Strict):
    reason: str = Field(default="", max_length=1000, pattern=_PROSE)


def utc_iso(value: datetime | None) -> str | None:
    """Serialize an instant as UTC with an explicit ``Z`` suffix.
    SQLite returns naive datetimes for DateTime(timezone=True); every
    stored value is UTC by construction (``now()``), so a naive value
    is labelled UTC rather than emitted ambiguous, and an aware value
    is converted — clients never guess the offset."""
    if value is None:
        return None
    aware = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return aware.isoformat().replace("+00:00", "Z")


def project_out(p: Project) -> dict:
    return {
        "id": p.id,
        "name": p.name,
        "description": p.description,
        "status": p.status,
        "version": p.version,
        "created_at": utc_iso(p.created_at),
        "updated_at": utc_iso(p.updated_at),
    }


def task_out(t: Task) -> dict:
    return {
        "id": t.id,
        "project_id": t.project_id,
        "title": t.title,
        "description": t.description,
        "category": t.category,
        "priority": t.priority,
        "status": t.status,
        "assignee": t.assignee,
        "version": t.version,
        "created_at": utc_iso(t.created_at),
        "updated_at": utc_iso(t.updated_at),
    }


def approval_out(a: Approval, db: Session | None = None) -> dict:
    """Approval as the deciding owner must see it: what action, on which
    named target, requested by whom, and (for execution.run) the exact
    bound operation/input/timeout. A bare action+UUID is a blind
    approval."""
    target_name = None
    execution = None
    if db is not None:
        if a.target_type == "project":
            row = db.get(Project, a.target_id)
            target_name = row.name if row else None
        elif a.target_type == "task":
            row = db.get(Task, a.target_id)
            target_name = row.title if row else None
        if a.action == "execution.run":
            try:
                bound = db.execute(
                    text(
                        "SELECT operation, input_text, timeout_seconds"
                        " FROM execution_authorizations WHERE approval_id = :id"
                    ),
                    {"id": a.id},
                ).first()
            except Exception:
                db.rollback()
                bound = None
            if bound is not None:
                execution = {
                    "operation": bound[0],
                    "input_text": bound[1],
                    "timeout_seconds": bound[2],
                }
    return {
        "target_name": target_name,
        "execution": execution,
        "id": a.id,
        "action": a.action,
        "target_type": a.target_type,
        "target_id": a.target_id,
        "requested_by": a.requested_by,
        "status": a.status,
        "decided_by": a.decided_by,
        "reason": a.reason,
        "version": a.version,
        "target_version": a.target_version,
        "target_status": a.target_status,
        "expires_at": utc_iso(a.expires_at),
        "created_at": utc_iso(a.created_at),
        "decided_at": utc_iso(a.decided_at),
    }


def create_app(
    db_url: str | URL | None = None,
    session_secret: str | None = None,
    owner_secret: str | None = None,
) -> FastAPI:
    raw_url = (
        db_url
        if db_url is not None
        else os.environ.get("AGENTORIA_DB_URL", "sqlite:///./agentoria.db")
    )
    secret = (
        session_secret
        if session_secret is not None
        else os.environ.get("AGENTORIA_SESSION_SECRET", "")
    )
    owner = (
        owner_secret if owner_secret is not None else os.environ.get("AGENTORIA_OWNER_SECRET", "")
    )
    # Validate before touching the database: bad secrets must not
    # create/migrate a database and then fail per-request.
    _validate_secret("session_secret", secret, required=True)
    _validate_secret("owner_secret", owner, required=False)
    if owner and owner == secret:
        raise ValueError("owner_secret must differ from session_secret")
    url = make_url(raw_url) if isinstance(raw_url, str) else raw_url
    eng = make_engine(url)
    factory = sessionmaker(bind=eng, expire_on_commit=False)
    try:
        with _startup_lock(url.render_as_string(hide_password=False)):
            _migrate(eng, url)
            with factory() as db:
                if not db.scalar(select(Company).order_by(Company.created_at, Company.id)):
                    db.add(Company(name="Agentoria", singleton=1))
                    try:
                        db.flush()
                        company_id = db.scalar(select(Company.id))
                        audit(db, "CompanyCreated", "company", company_id, "system")
                        db.commit()
                    except IntegrityError:
                        # Another process seeded first; the singleton
                        # unique constraint is the arbiter.
                        db.rollback()
    except BaseException:
        eng.dispose()
        raise
    app = FastAPI(title="Agentoria Control Plane", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(GuardMiddleware)

    @app.exception_handler(HTTPException)
    async def _err(_req: Request, exc: HTTPException):
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code)

    from fastapi.exceptions import RequestValidationError
    from starlette.exceptions import HTTPException as StarletteHTTPException

    @app.exception_handler(RequestValidationError)
    async def _validation_err(_req: Request, exc: RequestValidationError):
        # Same {"error": ...} shape as domain errors, without echoing
        # submitted values back to the caller.
        fields = sorted(
            {
                ".".join(str(part) for part in err.get("loc", ()) if part != "body")
                for err in exc.errors()
            }
        )
        return JSONResponse({"error": "validation_error", "fields": fields}, status_code=422)

    @app.exception_handler(StarletteHTTPException)
    async def _starlette_err(_req: Request, exc: StarletteHTTPException):
        detail = exc.detail if isinstance(exc.detail, str) else "request_failed"
        return JSONResponse({"error": detail}, status_code=exc.status_code)

    def _matches(provided: str, expected: str) -> bool:
        if not expected:
            return False
        try:
            provided_bytes = provided.encode("utf-8")
        except UnicodeEncodeError:
            return False
        return secrets.compare_digest(provided_bytes, expected.encode("utf-8"))

    def auth(
        x_agentoria_session: str = Header(default=""),
        x_agentoria_owner: str = Header(default=""),
    ) -> str:
        """Session credential identifies the service/agent caller; the
        distinct owner credential (held only by the native host, added
        only for decision calls) identifies the human owner. A present
        but wrong owner header is an authentication failure (401),
        never a silent downgrade to the service identity."""
        if not _matches(x_agentoria_session, secret):
            raise HTTPException(401, "unauthorized")
        if x_agentoria_owner:
            if not _matches(x_agentoria_owner, owner):
                raise HTTPException(401, "unauthorized")
            return "owner"
        return "service"

    def require_owner(actor: str) -> None:
        if actor != "owner":
            raise HTTPException(403, "owner_action_required")

    def get_db():
        with factory() as db:
            yield db

    def patch_values(body, strip_fields: set[str], clearable: set[str]) -> dict:
        """Explicit-field patch semantics: an empty patch is a client
        error (not a version bump + false audit event), explicit null
        only clears a clearable field, and blank strings never store."""
        fields = body.model_fields_set - {"version"}
        if not fields:
            raise HTTPException(422, "empty_patch")
        values: dict = {}
        for field in fields:
            value = getattr(body, field)
            if value is None:
                if field not in clearable:
                    raise HTTPException(422, f"{field}_null_not_allowed")
            elif field in strip_fields:
                value = value.strip()
                if not value:
                    raise HTTPException(422, f"{field}_blank")
            values[field] = value
        return values

    @app.get("/health")
    def health():
        return {"status": "ok", "service": "agentoria-control-plane"}

    @app.get("/api/status", dependencies=[Depends(auth)])
    def status():
        return {"status": "protected-ok"}

    @app.get("/api/v1/company", dependencies=[Depends(auth)])
    def company(db: Session = Depends(get_db)):
        c = db.scalar(select(Company).order_by(Company.created_at, Company.id))
        if c is None:
            raise HTTPException(500, "company_missing")
        return {"id": c.id, "name": c.name}

    @app.post("/api/v1/projects", status_code=201)
    def create_project(body: ProjectIn, actor: str = Depends(auth), db: Session = Depends(get_db)):
        if not body.name.strip():
            raise HTTPException(422, "name_blank")
        p = Project(name=body.name.strip(), description=body.description)
        db.add(p)
        db.flush()
        audit(db, "ProjectCreated", "project", p.id, actor, {"name": p.name})
        db.commit()
        return project_out(p)

    @app.get("/api/v1/projects", dependencies=[Depends(auth)])
    def list_projects(
        limit: int = Query(50, ge=1, le=100),
        offset: int = Query(0, ge=0, le=1_000_000),
        db: Session = Depends(get_db),
    ):
        rows = db.scalars(
            select(Project).order_by(Project.created_at, Project.id).limit(limit).offset(offset)
        ).all()
        return {"items": [project_out(p) for p in rows], "limit": limit, "offset": offset}

    def get_project(db: Session, pid: str) -> Project:
        p = db.get(Project, pid)
        if not p:
            raise HTTPException(404, "project_not_found")
        return p

    @app.get("/api/v1/projects/{pid}", dependencies=[Depends(auth)])
    def read_project(pid: str, db: Session = Depends(get_db)):
        return project_out(get_project(db, pid))

    @app.patch("/api/v1/projects/{pid}")
    def patch_project(
        pid: str,
        body: ProjectPatch,
        actor: str = Depends(auth),
        db: Session = Depends(get_db),
    ):
        values = patch_values(body, strip_fields={"name"}, clearable=set())
        current = get_project(db, pid)
        if current.version != body.version:
            raise HTTPException(409, "version_conflict")
        if current.status == "archived":
            raise HTTPException(409, "project_archived")
        changed = {f: v for f, v in values.items() if getattr(current, f) != v}
        if not changed:
            # No-op patch: prove the version is still current under the
            # write lock, but bump nothing and audit nothing.
            touched = db.execute(
                update(Project)
                .execution_options(synchronize_session=False)
                .where(Project.id == pid, Project.version == body.version)
                .values(updated_at=Project.updated_at)
            )
            if touched.rowcount == 0:
                db.rollback()
                raise HTTPException(409, "version_conflict")
            db.commit()
            db.expire_all()
            return project_out(get_project(db, pid))
        result = db.execute(
            update(Project)
            .execution_options(synchronize_session=False)
            .where(
                Project.id == pid,
                Project.version == body.version,
                Project.status == "active",
            )
            .values(**changed, version=Project.version + 1, updated_at=now())
        )
        if result.rowcount == 0:
            db.rollback()
            if not db.get(Project, pid):
                raise HTTPException(404, "project_not_found")
            raise HTTPException(409, "version_conflict")
        audit(db, "ProjectUpdated", "project", pid, actor, {"fields": ",".join(sorted(changed))})
        db.commit()
        db.expire_all()
        return project_out(get_project(db, pid))

    def set_project_status(pid, status, actor, db):
        result = db.execute(
            update(Project)
            .execution_options(synchronize_session=False)
            .where(Project.id == pid, Project.status != status)
            .values(
                status=status,
                archived_at=now() if status == "archived" else None,
                version=Project.version + 1,
                updated_at=now(),
            )
        )
        if result.rowcount == 0:
            db.rollback()
            p = db.get(Project, pid)
            if not p:
                raise HTTPException(404, "project_not_found")
            return project_out(p)  # already in target state: idempotent
        audit(
            db,
            "ProjectArchived" if status == "archived" else "ProjectRestored",
            "project",
            pid,
            actor,
        )
        db.commit()
        db.expire_all()
        return project_out(get_project(db, pid))

    # Direct archive/restore is owner-only; the service path is an
    # approval request the owner decides. No approval bypass.
    @app.post("/api/v1/projects/{pid}/archive")
    def archive(pid: str, actor: str = Depends(auth), db: Session = Depends(get_db)):
        require_owner(actor)
        return set_project_status(pid, "archived", actor, db)

    @app.post("/api/v1/projects/{pid}/restore")
    def restore(pid: str, actor: str = Depends(auth), db: Session = Depends(get_db)):
        require_owner(actor)
        return set_project_status(pid, "active", actor, db)

    @app.post("/api/v1/projects/{pid}/tasks", status_code=201)
    def create_task(
        pid: str,
        body: TaskIn,
        actor: str = Depends(auth),
        db: Session = Depends(get_db),
    ):
        if not body.title.strip():
            raise HTTPException(422, "title_blank")
        if not body.category.strip():
            raise HTTPException(422, "category_blank")
        if body.assignee is not None and not body.assignee.strip():
            raise HTTPException(422, "assignee_blank")
        # Conditional touch acquires the SQLite write lock and proves the
        # project is active in the same transaction that inserts the
        # task, so a concurrent archive cannot slip between check/insert.
        touched = db.execute(
            update(Project)
            .execution_options(synchronize_session=False)
            .where(Project.id == pid, Project.status == "active")
            .values(updated_at=Project.updated_at)
        )
        if touched.rowcount == 0:
            db.rollback()
            if not db.get(Project, pid):
                raise HTTPException(404, "project_not_found")
            raise HTTPException(409, "project_archived")
        t = Task(
            project_id=pid,
            title=body.title.strip(),
            description=body.description,
            category=body.category.strip(),
            priority=body.priority,
            assignee=body.assignee.strip() if body.assignee is not None else None,
        )
        db.add(t)
        db.flush()
        audit(db, "TaskCreated", "task", t.id, actor, {"project_id": pid})
        db.commit()
        return task_out(t)

    @app.get("/api/v1/projects/{pid}/tasks", dependencies=[Depends(auth)])
    def list_tasks(
        pid: str,
        status: str | None = Query(None, pattern=_TASK_STATUS),
        limit: int = Query(50, ge=1, le=100),
        offset: int = Query(0, ge=0, le=1_000_000),
        db: Session = Depends(get_db),
    ):
        get_project(db, pid)
        q = select(Task).where(Task.project_id == pid)
        if status:
            q = q.where(Task.status == status)
        rows = db.scalars(q.order_by(Task.created_at, Task.id).limit(limit).offset(offset)).all()
        return {"items": [task_out(t) for t in rows], "limit": limit, "offset": offset}

    def get_task(db: Session, tid: str) -> Task:
        t = db.get(Task, tid)
        if not t:
            raise HTTPException(404, "task_not_found")
        return t

    @app.get("/api/v1/tasks/{tid}", dependencies=[Depends(auth)])
    def read_task(tid: str, db: Session = Depends(get_db)):
        return task_out(get_task(db, tid))

    def _active_project_exists():
        """EXISTS predicate for conditional task UPDATEs: the parent
        project must still be active in the same statement that
        mutates the task, so a concurrent archive (which does not
        bump the task version) cannot slip between a Python-side
        check and the write."""
        return exists(
            select(Project.id).where(Project.id == Task.project_id, Project.status == "active")
        )

    def _task_write_conflict(db: Session, tid: str) -> HTTPException:
        """Classify a conditional task UPDATE that matched no row.
        Call after rollback so reads see the latest committed state."""
        db.expire_all()
        task = db.get(Task, tid)
        if task is None:
            return HTTPException(404, "task_not_found")
        project = db.get(Project, task.project_id)
        if project is not None and project.status == "archived":
            return HTTPException(409, "project_archived")
        if task.status in ("completed", "cancelled"):
            return HTTPException(409, "task_terminal")
        return HTTPException(409, "version_conflict")

    @app.patch("/api/v1/tasks/{tid}")
    def patch_task(
        tid: str,
        body: TaskPatch,
        actor: str = Depends(auth),
        db: Session = Depends(get_db),
    ):
        values = patch_values(
            body, strip_fields={"title", "category", "assignee"}, clearable={"assignee"}
        )
        current = get_task(db, tid)
        if current.version != body.version:
            raise HTTPException(409, "version_conflict")
        if current.status in ("completed", "cancelled"):
            raise HTTPException(409, "task_terminal")
        project = db.get(Project, current.project_id)
        if project is not None and project.status == "archived":
            raise HTTPException(409, "project_archived")
        changed = {f: v for f, v in values.items() if getattr(current, f) != v}
        if not changed:
            touched = db.execute(
                update(Task)
                .execution_options(synchronize_session=False)
                .where(
                    Task.id == tid,
                    Task.version == body.version,
                    Task.status.not_in(("completed", "cancelled")),
                    _active_project_exists(),
                )
                .values(updated_at=Task.updated_at)
            )
            if touched.rowcount == 0:
                db.rollback()
                raise _task_write_conflict(db, tid)
            db.commit()
            db.expire_all()
            return task_out(get_task(db, tid))
        result = db.execute(
            update(Task)
            .execution_options(synchronize_session=False)
            .where(
                Task.id == tid,
                Task.version == body.version,
                Task.status.not_in(("completed", "cancelled")),
                _active_project_exists(),
            )
            .values(**changed, version=Task.version + 1, updated_at=now())
        )
        if result.rowcount == 0:
            db.rollback()
            raise _task_write_conflict(db, tid)
        audit(db, "TaskUpdated", "task", tid, actor, {"fields": ",".join(sorted(changed))})
        db.commit()
        db.expire_all()
        return task_out(get_task(db, tid))

    @app.post("/api/v1/tasks/{tid}/transition")
    def transition(
        tid: str,
        body: TransitionIn,
        actor: str = Depends(auth),
        db: Session = Depends(get_db),
    ):
        # Completing/cancelling directly is owner-only, exactly like
        # archive/restore; the service path is task.complete/task.cancel
        # approval. Other lifecycle moves stay service-accessible.
        if body.to_status in ("completed", "cancelled"):
            require_owner(actor)
        t = get_task(db, tid)
        project = db.get(Project, t.project_id)
        if project is not None and project.status == "archived":
            raise HTTPException(409, "project_archived")
        if body.to_status not in TASK_TRANSITIONS.get(t.status, set()):
            raise HTTPException(422, f"invalid_transition:{t.status}->{body.to_status}")
        result = db.execute(
            update(Task)
            .execution_options(synchronize_session=False)
            .where(
                Task.id == tid,
                Task.version == body.version,
                Task.status == t.status,
                _active_project_exists(),
            )
            .values(status=body.to_status, version=Task.version + 1, updated_at=now())
        )
        if result.rowcount == 0:
            db.rollback()
            raise _task_write_conflict(db, tid)
        audit(
            db,
            "TaskStatusChanged",
            "task",
            tid,
            actor,
            {"from": t.status, "to": body.to_status},
        )
        db.commit()
        db.expire_all()
        return task_out(get_task(db, tid))

    def _fingerprint(actor: str, body: ApprovalIn) -> str:
        canonical = json.dumps(
            [actor, body.action, body.target_type, body.target_id, body.ttl_hours],
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode()).hexdigest()

    def sweep_expired(db: Session, approval_id: str | None = None) -> list[str]:
        """Transition overdue pending approvals to expired, auditing
        exactly the rows this statement transitioned (RETURNING), so
        no ApprovalExpired event is ever recorded for a row that a
        concurrent decision already claimed."""
        stmt = (
            update(Approval)
            .execution_options(synchronize_session=False)
            .where(
                Approval.status == "pending",
                Approval.expires_at.is_not(None),
                Approval.expires_at <= now(),
            )
            .values(status="expired", version=Approval.version + 1)
            .returning(Approval.id)
        )
        if approval_id is not None:
            stmt = stmt.where(Approval.id == approval_id)
        ids = list(db.scalars(stmt).all())
        for expired_id in ids:
            audit(db, "ApprovalExpired", "approval", expired_id, "system")
        if ids:
            db.commit()
            db.expire_all()
        else:
            db.rollback()
        return ids

    def _existing_for_key(db: Session, body: ApprovalIn, actor: str) -> Approval | None:
        if body.idempotency_key is None:
            return None
        existing = db.scalar(
            select(Approval).where(Approval.idempotency_key == body.idempotency_key)
        )
        if existing is None:
            return None
        if existing.request_fingerprint is not None:
            conflict = existing.request_fingerprint != _fingerprint(actor, body)
        else:
            # Pre-fingerprint row: compare every field it recorded.
            conflict = (
                existing.action != body.action
                or existing.target_type != body.target_type
                or existing.target_id != body.target_id
                or existing.requested_by != actor
            )
        if conflict:
            raise HTTPException(409, "idempotency_conflict")
        if existing.status == "pending":
            sweep_expired(db, existing.id)
            db.expire_all()
            existing = db.get(Approval, existing.id)
        return existing

    @app.post("/api/v1/approvals", status_code=201)
    def create_approval(
        body: ApprovalIn, actor: str = Depends(auth), db: Session = Depends(get_db)
    ):
        # Approvals exist so the service can ask the owner; an
        # owner-created approval could never be decided (separation
        # of duties) and the owner can act directly instead.
        if actor == "owner":
            raise HTTPException(403, "owner_cannot_request_approval")
        # Fail closed on any action outside the closed set, even if a
        # future schema change lets one reach this point.
        if APPROVAL_ACTIONS.get(body.action) != body.target_type:
            raise HTTPException(422, "action_target_mismatch")
        existing = _existing_for_key(db, body, actor)
        if existing:
            return approval_out(existing, db)
        # An expired pending approval must not block a fresh request
        # for the same action/target via the duplicate-pending index.
        sweep_expired(db)
        db.expire_all()
        model = Project if body.target_type == "project" else Task
        target = db.get(model, body.target_id)
        if not target:
            raise HTTPException(404, "target_not_found")
        # Impossible approvals are rejected at create, not left
        # pending until they expire: the effect must be possible
        # from the target's current state.
        if body.action == "project.archive":
            possible = target.status == "active"
        elif body.action == "project.restore":
            possible = target.status == "archived"
        else:
            project = db.get(Project, target.project_id)
            possible = (
                project is not None
                and project.status == "active"
                and (
                    target.status == "in_progress"
                    if body.action == "task.complete"
                    else target.status not in ("completed", "cancelled")
                )
            )
        if not possible:
            raise HTTPException(409, "target_state_conflict")
        # Conditional touch on the exact snapshot acquires the write
        # lock and proves the target is still in that state in the
        # transaction that inserts the approval, so the snapshot can
        # never be stale at birth and duplicate creators serialise
        # here (the partial unique index is the backstop).
        touch = (
            update(model)
            .execution_options(synchronize_session=False)
            .where(
                model.id == body.target_id,
                model.version == target.version,
                model.status == target.status,
            )
            .values(updated_at=model.updated_at)
        )
        if body.target_type == "task":
            touch = touch.where(_active_project_exists())
        if db.execute(touch).rowcount == 0:
            db.rollback()
            db.expire_all()
            if not db.get(model, body.target_id):
                raise HTTPException(404, "target_not_found")
            raise HTTPException(409, "target_state_conflict")
        duplicate = db.scalar(
            select(Approval.id).where(
                Approval.action == body.action,
                Approval.target_type == body.target_type,
                Approval.target_id == body.target_id,
                Approval.status == "pending",
            )
        )
        if duplicate is not None:
            db.rollback()
            # A concurrent creator with our idempotency key won the
            # touch lock first: that is a replay, not a duplicate.
            existing = _existing_for_key(db, body, actor)
            if existing:
                return approval_out(existing, db)
            raise HTTPException(409, "duplicate_pending_approval")
        a = Approval(
            action=body.action,
            target_type=body.target_type,
            target_id=body.target_id,
            requested_by=actor,
            idempotency_key=body.idempotency_key,
            request_fingerprint=_fingerprint(actor, body)
            if body.idempotency_key is not None
            else None,
            target_version=target.version,
            target_status=target.status,
            expires_at=now() + timedelta(hours=body.ttl_hours),
        )
        db.add(a)
        try:
            db.flush()
            audit(db, "ApprovalRequested", "approval", a.id, actor, {"action": body.action})
            db.commit()
        except IntegrityError:
            # A concurrent insert won: replay it if it is the same
            # idempotent request, report the duplicate if it is a
            # pending approval for the same action/target, else the
            # idempotency key was reused for a different request.
            db.rollback()
            existing = _existing_for_key(db, body, actor)
            if existing:
                return approval_out(existing, db)
            duplicate = db.scalar(
                select(Approval.id).where(
                    Approval.action == body.action,
                    Approval.target_type == body.target_type,
                    Approval.target_id == body.target_id,
                    Approval.status == "pending",
                )
            )
            if duplicate is not None:
                raise HTTPException(409, "duplicate_pending_approval") from None
            raise HTTPException(409, "idempotency_conflict") from None
        return approval_out(a, db)

    @app.get("/api/v1/approvals", dependencies=[Depends(auth)])
    def list_approvals(
        status: str | None = Query(None, pattern="^(pending|approved|rejected|cancelled|expired)$"),
        limit: int = Query(50, ge=1, le=100),
        offset: int = Query(0, ge=0, le=1_000_000),
        db: Session = Depends(get_db),
    ):
        sweep_expired(db)
        q = select(Approval)
        if status:
            q = q.where(Approval.status == status)
        rows = db.scalars(
            q.order_by(Approval.created_at.desc(), Approval.id.desc()).limit(limit).offset(offset)
        ).all()
        return {"items": [approval_out(a, db) for a in rows], "limit": limit, "offset": offset}

    def apply_effect(db: Session, a: Approval, actor: str) -> None:
        """Apply the approved action only if the target is still in
        the exact version/status snapshot captured at request time.
        Any drift — including cycling back to the same status at a
        newer version — makes the approval stale: raise 409 and let
        decide() resolve it terminally instead of resurrecting an
        effect the intervening state changes superseded."""
        if a.action == "execution.run":
            # No immediate effect: the bound authorization is consumed
            # atomically when the execution is created (Batch 03).
            return
        if a.target_version is None or a.target_status is None:
            # Unbound legacy row: never grantable.
            raise HTTPException(409, "stale_approval")
        if a.action in ("project.archive", "project.restore"):
            want = "archived" if a.action == "project.archive" else "active"
            result = db.execute(
                update(Project)
                .execution_options(synchronize_session=False)
                .where(
                    Project.id == a.target_id,
                    Project.version == a.target_version,
                    Project.status == a.target_status,
                )
                .values(
                    status=want,
                    archived_at=now() if want == "archived" else None,
                    version=Project.version + 1,
                    updated_at=now(),
                )
            )
            if result.rowcount == 0:
                raise HTTPException(409, "stale_approval")
            audit(
                db,
                "ProjectArchived" if want == "archived" else "ProjectRestored",
                "project",
                a.target_id,
                actor,
                {"approval_id": a.id},
            )
        elif a.action in ("task.complete", "task.cancel"):
            want = "completed" if a.action == "task.complete" else "cancelled"
            result = db.execute(
                update(Task)
                .execution_options(synchronize_session=False)
                .where(
                    Task.id == a.target_id,
                    Task.version == a.target_version,
                    Task.status == a.target_status,
                    _active_project_exists(),
                )
                .values(status=want, version=Task.version + 1, updated_at=now())
            )
            if result.rowcount == 0:
                raise HTTPException(409, "stale_approval")
            audit(
                db,
                "TaskStatusChanged",
                "task",
                a.target_id,
                actor,
                {"from": a.target_status, "to": want, "approval_id": a.id},
            )
        else:
            # Unknown action (legacy/tampered row): fail closed.
            raise HTTPException(409, "unknown_approval_action")

    def decide(aid: str, decision: str, body: DecisionIn, actor: str, db: Session):
        a = db.get(Approval, aid)
        if not a:
            raise HTTPException(404, "approval_not_found")
        if decision in ("approved", "rejected"):
            if actor != "owner":
                raise HTTPException(403, "owner_decision_required")
            if a.requested_by == actor:
                raise HTTPException(403, "separation_of_duties")
        elif actor not in ("owner", a.requested_by):
            raise HTTPException(403, "cancel_not_authorized")
        if APPROVAL_ACTIONS.get(a.action) != a.target_type:
            raise HTTPException(409, "unknown_approval_action")
        decided_at = now()
        result = db.execute(
            update(Approval)
            .execution_options(synchronize_session=False)
            .where(
                Approval.id == aid,
                Approval.status == "pending",
                (Approval.expires_at.is_(None)) | (Approval.expires_at > decided_at),
            )
            .values(
                status=decision,
                decided_by=actor,
                reason=body.reason,
                decided_at=decided_at,
                version=Approval.version + 1,
            )
        )
        if result.rowcount == 0:
            db.rollback()
            db.expire_all()
            a = db.get(Approval, aid)
            if a and a.status == "pending":
                # Still pending but past expiry: record expiry atomically.
                expired = db.execute(
                    update(Approval)
                    .execution_options(synchronize_session=False)
                    .where(
                        Approval.id == aid,
                        Approval.status == "pending",
                        Approval.expires_at.is_not(None),
                        Approval.expires_at <= decided_at,
                    )
                    .values(status="expired", version=Approval.version + 1)
                )
                if expired.rowcount:
                    audit(db, "ApprovalExpired", "approval", aid, "system")
                    db.commit()
                else:
                    db.rollback()
                raise HTTPException(409, "approval_expired")
            raise HTTPException(409, "already_decided")
        db.expire_all()
        a = db.get(Approval, aid)
        try:
            if decision == "approved":
                apply_effect(db, a, actor)
        except HTTPException as exc:
            if decision != "approved" or exc.status_code != 409:
                db.rollback()
                raise
            # Terminal conflict: the target state no longer allows
            # this effect, so the approval can never succeed. Resolve
            # it to cancelled in this same transaction (the version
            # was already bumped by the decision UPDATE; no effect
            # was applied) instead of leaving it pending forever,
            # then report the conflict.
            db.execute(
                update(Approval)
                .execution_options(synchronize_session=False)
                .where(Approval.id == aid, Approval.status == "approved")
                .values(status="cancelled", decided_by="system", reason=str(exc.detail))
            )
            audit(
                db,
                "ApprovalCancelled",
                "approval",
                aid,
                "system",
                {"reason": str(exc.detail)},
            )
            db.commit()
            raise
        audit(
            db,
            "ApprovalGranted"
            if decision == "approved"
            else "ApprovalRejected"
            if decision == "rejected"
            else "ApprovalCancelled",
            "approval",
            aid,
            actor,
            {"reason": body.reason},
        )
        db.commit()
        db.expire_all()
        return approval_out(db.get(Approval, aid), db)

    @app.post("/api/v1/approvals/{aid}/approve")
    def approve(
        aid: str,
        body: DecisionIn,
        actor: str = Depends(auth),
        db: Session = Depends(get_db),
    ):
        return decide(aid, "approved", body, actor, db)

    @app.post("/api/v1/approvals/{aid}/reject")
    def reject(
        aid: str,
        body: DecisionIn,
        actor: str = Depends(auth),
        db: Session = Depends(get_db),
    ):
        return decide(aid, "rejected", body, actor, db)

    @app.post("/api/v1/approvals/{aid}/cancel")
    def cancel(
        aid: str,
        body: DecisionIn,
        actor: str = Depends(auth),
        db: Session = Depends(get_db),
    ):
        return decide(aid, "cancelled", body, actor, db)

    @app.get("/api/v1/activity", dependencies=[Depends(auth)])
    def activity(
        entity_type: str | None = Query(None, pattern=r"^[a-z][a-z0-9_]{0,49}$"),
        entity_id: str | None = Query(None, max_length=36),
        limit: int = Query(50, ge=1, le=100),
        offset: int = Query(0, ge=0, le=1_000_000),
        db: Session = Depends(get_db),
    ):
        q = select(Audit)
        if entity_type:
            q = q.where(Audit.entity_type == entity_type)
        if entity_id:
            q = q.where(Audit.entity_id == entity_id)
        # seq, not created_at/id: monotonic insertion order even for
        # events committed inside the same timestamp tick.
        rows = db.scalars(q.order_by(Audit.seq.desc()).limit(limit).offset(offset)).all()
        return {
            "items": [
                {
                    "seq": r.seq,
                    "id": r.id,
                    "event_type": r.event_type,
                    "entity_type": r.entity_type,
                    "entity_id": r.entity_id,
                    "actor": r.actor,
                    "detail": r.detail,
                    "created_at": utc_iso(r.created_at),
                }
                for r in rows
            ],
            "limit": limit,
            "offset": offset,
        }

    # Batch 03 Execution Plane routes (lazy import avoids a cycle;
    # execution models share this module's Base/metadata).
    from app.agent_runtime import register_agents
    from app.execution import register_execution

    # Registration seeds reference rows (agent profiles); serialise it
    # per database so concurrent create_app calls cannot race the seed.
    with _startup_lock(url.render_as_string(hide_password=False)):
        register_execution(
            app,
            factory,
            auth,
            get_db,
            Path(os.environ.get("AGENTORIA_WORKSPACE_ROOT", "./agentoria-workspaces")),
        )
        register_agents(app, factory, auth, get_db)
    app.state.engine = eng
    return app


app = create_app() if os.environ.get("AGENTORIA_CP_AUTOCREATE") else None
