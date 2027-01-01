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
"""

from __future__ import annotations

import asyncio
import os
import re
import secrets
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import (
    JSON,
    DateTime,
    ForeignKey,
    Integer,
    String,
    create_engine,
    event,
    inspect,
    select,
    text,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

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
    __tablename__ = "company"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    name: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class Project(Base):
    __tablename__ = "projects"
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
}


class Task(Base):
    __tablename__ = "tasks"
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
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    action: Mapped[str] = mapped_column(String(200))
    target_type: Mapped[str] = mapped_column(String(50))
    target_id: Mapped[str] = mapped_column(String(36), index=True)
    requested_by: Mapped[str] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    decided_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    reason: Mapped[str] = mapped_column(String(1000), default="")
    idempotency_key: Mapped[str | None] = mapped_column(String(100), unique=True, nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Audit(Base):
    __tablename__ = "audit_records"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    event_type: Mapped[str] = mapped_column(String(80), index=True)
    entity_type: Mapped[str] = mapped_column(String(50))
    entity_id: Mapped[str] = mapped_column(String(36), index=True)
    actor: Mapped[str] = mapped_column(String(100))
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)


def make_engine(url: str):
    eng = create_engine(url, connect_args={"check_same_thread": False, "timeout": 30})

    @event.listens_for(eng, "connect")
    def _fk(dbapi_conn, _rec):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=30000")
        cur.execute("PRAGMA journal_mode=WAL")
        cur.close()

    return eng


def _ensure_columns(eng) -> None:
    """Add Batch-02-remediation columns to a pre-existing database.

    Alembic (alembic/versions/0002) is the migration path of record; this
    guard only keeps a database created by the first Batch 02 build
    bootable instead of crashing on a missing column.
    """
    insp = inspect(eng)
    if "approvals" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("approvals")}
    with eng.begin() as conn:
        if "expires_at" not in cols:
            conn.execute(text("ALTER TABLE approvals ADD COLUMN expires_at DATETIME"))
        if "version" not in cols:
            conn.execute(
                text("ALTER TABLE approvals ADD COLUMN version INTEGER NOT NULL DEFAULT 1")
            )


def audit(
    db: Session,
    event_type: str,
    entity_type: str,
    entity_id: str,
    actor: str,
    detail: dict | None = None,
) -> None:
    safe = {
        k: re.sub(r"[\x00-\x1f\x7f]", " ", str(v))[:500]
        for k, v in (detail or {}).items()
        if not re.search(r"secret|token|password|key", k, re.I)
    }
    db.add(
        Audit(
            event_type=event_type,
            entity_type=entity_type,
            entity_id=entity_id,
            actor=actor[:100],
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
        replayed = False

        async def replay_receive():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay_receive, send)


# ---- schemas ----
class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProjectIn(Strict):
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=2000)


class ProjectPatch(Strict):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    version: int


class TaskIn(Strict):
    title: str = Field(min_length=1, max_length=300)
    description: str = Field(default="", max_length=5000)
    category: str = Field(default="general", max_length=50)
    priority: str = Field(default="normal", pattern="^(low|normal|high|urgent)$")
    assignee: str | None = Field(default=None, max_length=100)


class TaskPatch(Strict):
    title: str | None = Field(default=None, min_length=1, max_length=300)
    description: str | None = Field(default=None, max_length=5000)
    priority: str | None = Field(default=None, pattern="^(low|normal|high|urgent)$")
    assignee: str | None = Field(default=None, max_length=100)
    version: int


class TransitionIn(Strict):
    to_status: str
    version: int


class ApprovalIn(Strict):
    action: str = Field(
        pattern=r"^(project\.archive|project\.restore|task\.complete|task\.cancel)$"
    )
    target_type: str = Field(pattern="^(project|task)$")
    target_id: str
    idempotency_key: str | None = Field(default=None, max_length=100)
    ttl_hours: int = Field(default=72, ge=1, le=720)


class DecisionIn(Strict):
    reason: str = Field(default="", max_length=1000)


def project_out(p: Project) -> dict:
    return {
        "id": p.id,
        "name": p.name,
        "description": p.description,
        "status": p.status,
        "version": p.version,
        "created_at": p.created_at.isoformat(),
        "updated_at": p.updated_at.isoformat(),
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
        "created_at": t.created_at.isoformat(),
        "updated_at": t.updated_at.isoformat(),
    }


def approval_out(a: Approval) -> dict:
    return {
        "id": a.id,
        "action": a.action,
        "target_type": a.target_type,
        "target_id": a.target_id,
        "requested_by": a.requested_by,
        "status": a.status,
        "decided_by": a.decided_by,
        "reason": a.reason,
        "version": a.version,
        "expires_at": a.expires_at.isoformat() if a.expires_at else None,
        "created_at": a.created_at.isoformat(),
        "decided_at": a.decided_at.isoformat() if a.decided_at else None,
    }


def create_app(
    db_url: str | None = None,
    session_secret: str | None = None,
    owner_secret: str | None = None,
) -> FastAPI:
    url = db_url or os.environ.get("AGENTORIA_DB_URL", "sqlite:///./agentoria.db")
    secret = (
        session_secret
        if session_secret is not None
        else os.environ.get("AGENTORIA_SESSION_SECRET", "")
    )
    owner = (
        owner_secret if owner_secret is not None else os.environ.get("AGENTORIA_OWNER_SECRET", "")
    )
    eng = make_engine(url)
    import app.execution  # noqa: F401  (registers Batch 03 tables on Base)

    Base.metadata.create_all(eng)
    _ensure_columns(eng)
    factory = sessionmaker(bind=eng, expire_on_commit=False)
    with factory() as db:
        if not db.scalar(select(Company)):
            db.add(Company(name="Agentoria"))
            db.commit()
    app = FastAPI(title="Agentoria Control Plane", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(GuardMiddleware)

    @app.exception_handler(HTTPException)
    async def _err(_req: Request, exc: HTTPException):
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code)

    def _matches(provided: str, expected: str) -> bool:
        return len(expected) >= 16 and secrets.compare_digest(
            provided.encode("utf-8", "ignore"), expected.encode()
        )

    def auth(
        x_agentoria_session: str = Header(default=""),
        x_agentoria_owner: str = Header(default=""),
    ) -> str:
        """Session credential identifies the service/agent caller; the
        distinct owner credential (held only by the native host, added
        only for decision calls) identifies the human owner."""
        if not _matches(x_agentoria_session, secret):
            raise HTTPException(401, "unauthorized")
        if x_agentoria_owner and _matches(x_agentoria_owner, owner) and owner != secret:
            return "owner"
        return "service"

    def get_db():
        with factory() as db:
            yield db

    def page(limit: int, offset: int):
        return min(max(limit, 1), 100), max(offset, 0)

    @app.get("/health")
    def health():
        return {"status": "ok", "service": "agentoria-control-plane"}

    @app.get("/api/status", dependencies=[Depends(auth)])
    def status():
        return {"status": "protected-ok"}

    @app.get("/api/v1/company", dependencies=[Depends(auth)])
    def company(db: Session = Depends(get_db)):
        c = db.scalar(select(Company))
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
        limit: int = Query(50), offset: int = Query(0), db: Session = Depends(get_db)
    ):
        limit, offset = page(limit, offset)
        rows = db.scalars(
            select(Project).order_by(Project.created_at, Project.id).limit(limit).offset(offset)
        ).all()
        return {"items": [project_out(p) for p in rows]}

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
        if body.name is not None and not body.name.strip():
            raise HTTPException(422, "name_blank")
        values: dict = {"version": Project.version + 1, "updated_at": now()}
        if body.name is not None:
            values["name"] = body.name.strip()
        if body.description is not None:
            values["description"] = body.description
        result = db.execute(
            update(Project)
            .execution_options(synchronize_session=False)
            .where(Project.id == pid, Project.version == body.version)
            .values(**values)
        )
        if result.rowcount == 0:
            db.rollback()
            if not db.get(Project, pid):
                raise HTTPException(404, "project_not_found")
            raise HTTPException(409, "version_conflict")
        audit(db, "ProjectUpdated", "project", pid, actor)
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

    @app.post("/api/v1/projects/{pid}/archive")
    def archive(pid: str, actor: str = Depends(auth), db: Session = Depends(get_db)):
        return set_project_status(pid, "archived", actor, db)

    @app.post("/api/v1/projects/{pid}/restore")
    def restore(pid: str, actor: str = Depends(auth), db: Session = Depends(get_db)):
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
            category=body.category,
            priority=body.priority,
            assignee=body.assignee,
        )
        db.add(t)
        db.flush()
        audit(db, "TaskCreated", "task", t.id, actor, {"project_id": pid})
        db.commit()
        return task_out(t)

    @app.get("/api/v1/projects/{pid}/tasks", dependencies=[Depends(auth)])
    def list_tasks(
        pid: str,
        status: str | None = None,
        limit: int = Query(50),
        offset: int = Query(0),
        db: Session = Depends(get_db),
    ):
        get_project(db, pid)
        limit, offset = page(limit, offset)
        q = select(Task).where(Task.project_id == pid)
        if status:
            q = q.where(Task.status == status)
        rows = db.scalars(q.order_by(Task.created_at, Task.id).limit(limit).offset(offset)).all()
        return {"items": [task_out(t) for t in rows]}

    def get_task(db: Session, tid: str) -> Task:
        t = db.get(Task, tid)
        if not t:
            raise HTTPException(404, "task_not_found")
        return t

    @app.get("/api/v1/tasks/{tid}", dependencies=[Depends(auth)])
    def read_task(tid: str, db: Session = Depends(get_db)):
        return task_out(get_task(db, tid))

    @app.patch("/api/v1/tasks/{tid}")
    def patch_task(
        tid: str,
        body: TaskPatch,
        actor: str = Depends(auth),
        db: Session = Depends(get_db),
    ):
        if body.title is not None and not body.title.strip():
            raise HTTPException(422, "title_blank")
        values: dict = {"version": Task.version + 1, "updated_at": now()}
        for f in ("title", "description", "priority", "assignee"):
            v = getattr(body, f)
            if v is not None:
                values[f] = v.strip() if isinstance(v, str) else v
        result = db.execute(
            update(Task)
            .execution_options(synchronize_session=False)
            .where(Task.id == tid, Task.version == body.version)
            .values(**values)
        )
        if result.rowcount == 0:
            db.rollback()
            if not db.get(Task, tid):
                raise HTTPException(404, "task_not_found")
            raise HTTPException(409, "version_conflict")
        audit(db, "TaskUpdated", "task", tid, actor)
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
        t = get_task(db, tid)
        if body.to_status not in TASK_TRANSITIONS.get(t.status, set()):
            raise HTTPException(422, f"invalid_transition:{t.status}->{body.to_status}")
        result = db.execute(
            update(Task)
            .execution_options(synchronize_session=False)
            .where(
                Task.id == tid,
                Task.version == body.version,
                Task.status == t.status,
            )
            .values(status=body.to_status, version=Task.version + 1, updated_at=now())
        )
        if result.rowcount == 0:
            db.rollback()
            raise HTTPException(409, "version_conflict")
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

    def _existing_for_key(db: Session, body: ApprovalIn) -> Approval | None:
        if not body.idempotency_key:
            return None
        existing = db.scalar(
            select(Approval).where(Approval.idempotency_key == body.idempotency_key)
        )
        if existing and (
            existing.action != body.action
            or existing.target_type != body.target_type
            or existing.target_id != body.target_id
        ):
            raise HTTPException(409, "idempotency_conflict")
        return existing

    @app.post("/api/v1/approvals", status_code=201)
    def create_approval(
        body: ApprovalIn, actor: str = Depends(auth), db: Session = Depends(get_db)
    ):
        if APPROVAL_ACTIONS[body.action] != body.target_type:
            raise HTTPException(422, "action_target_mismatch")
        existing = _existing_for_key(db, body)
        if existing:
            return approval_out(existing)
        target = db.get(Project if body.target_type == "project" else Task, body.target_id)
        if not target:
            raise HTTPException(404, "target_not_found")
        a = Approval(
            action=body.action,
            target_type=body.target_type,
            target_id=body.target_id,
            requested_by=actor,
            idempotency_key=body.idempotency_key,
            expires_at=now() + timedelta(hours=body.ttl_hours),
        )
        db.add(a)
        try:
            db.flush()
            audit(db, "ApprovalRequested", "approval", a.id, actor, {"action": body.action})
            db.commit()
        except IntegrityError:
            # Concurrent insert with the same idempotency key won; replay it.
            db.rollback()
            existing = _existing_for_key(db, body)
            if existing:
                return approval_out(existing)
            raise HTTPException(409, "idempotency_conflict") from None
        return approval_out(a)

    @app.get("/api/v1/approvals", dependencies=[Depends(auth)])
    def list_approvals(status: str | None = None, db: Session = Depends(get_db)):
        q = select(Approval)
        if status:
            q = q.where(Approval.status == status)
        rows = db.scalars(q.order_by(Approval.created_at.desc()).limit(100)).all()
        return {"items": [approval_out(a) for a in rows]}

    def apply_effect(db: Session, a: Approval, actor: str) -> None:
        """Apply the approved action conditionally; raise 409 (rolling
        back the whole decision) if the target state no longer allows it."""
        if a.action in ("project.archive", "project.restore"):
            want = "archived" if a.action == "project.archive" else "active"
            result = db.execute(
                update(Project)
                .execution_options(synchronize_session=False)
                .where(Project.id == a.target_id, Project.status != want)
                .values(
                    status=want,
                    archived_at=now() if want == "archived" else None,
                    version=Project.version + 1,
                    updated_at=now(),
                )
            )
            if result.rowcount == 0 and not db.get(Project, a.target_id):
                raise HTTPException(409, "target_state_conflict")
            audit(
                db,
                "ProjectArchived" if want == "archived" else "ProjectRestored",
                "project",
                a.target_id,
                actor,
                {"approval_id": a.id},
            )
        elif a.action == "task.complete":
            result = db.execute(
                update(Task)
                .execution_options(synchronize_session=False)
                .where(Task.id == a.target_id, Task.status == "in_progress")
                .values(status="completed", version=Task.version + 1, updated_at=now())
            )
            if result.rowcount == 0:
                raise HTTPException(409, "target_state_conflict")
            audit(
                db,
                "TaskStatusChanged",
                "task",
                a.target_id,
                actor,
                {"from": "in_progress", "to": "completed", "approval_id": a.id},
            )
        elif a.action == "task.cancel":
            result = db.execute(
                update(Task)
                .execution_options(synchronize_session=False)
                .where(
                    Task.id == a.target_id,
                    Task.status.not_in(("completed", "cancelled")),
                )
                .values(status="cancelled", version=Task.version + 1, updated_at=now())
            )
            if result.rowcount == 0:
                raise HTTPException(409, "target_state_conflict")
            audit(
                db,
                "TaskStatusChanged",
                "task",
                a.target_id,
                actor,
                {"to": "cancelled", "approval_id": a.id},
            )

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
                    .where(Approval.id == aid, Approval.status == "pending")
                    .values(status="expired", version=Approval.version + 1)
                )
                if expired.rowcount:
                    audit(db, "ApprovalExpired", "approval", aid, actor)
                    db.commit()
                raise HTTPException(409, "approval_expired")
            raise HTTPException(409, "already_decided")
        db.expire_all()
        a = db.get(Approval, aid)
        try:
            if decision == "approved":
                apply_effect(db, a, actor)
        except HTTPException:
            db.rollback()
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
        return approval_out(db.get(Approval, aid))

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
        entity_type: str | None = None,
        entity_id: str | None = None,
        limit: int = Query(50),
        db: Session = Depends(get_db),
    ):
        limit, _ = page(limit, 0)
        q = select(Audit)
        if entity_type:
            q = q.where(Audit.entity_type == entity_type)
        if entity_id:
            q = q.where(Audit.entity_id == entity_id)
        rows = db.scalars(q.order_by(Audit.created_at.desc(), Audit.id).limit(limit)).all()
        return {
            "items": [
                {
                    "id": r.id,
                    "event_type": r.event_type,
                    "entity_type": r.entity_type,
                    "entity_id": r.entity_id,
                    "actor": r.actor,
                    "detail": r.detail,
                    "created_at": r.created_at.isoformat(),
                }
                for r in rows
            ]
        }

    # Batch 03 Execution Plane routes (lazy import avoids a cycle;
    # execution models share this module's Base/metadata).
    from pathlib import Path

    from app.execution import register_execution

    register_execution(
        app,
        factory,
        auth,
        get_db,
        Path(os.environ.get("AGENTORIA_WORKSPACE_ROOT", "./agentoria-workspaces")),
    )
    app.state.engine = eng
    return app


app = create_app() if os.environ.get("AGENTORIA_CP_AUTOCREATE") else None
