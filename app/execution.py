"""Agentoria Execution Plane (Batch 03).

Control Plane remains authoritative: this module owns execution/attempt/
runner/lease/artifact/cost state in the same SQLite database, enforces
authorization from Batch 02 tasks/approvals, durable leases with monotonic
fencing tokens, per-attempt workspaces, closed-set operations executed by a
separate Runner process, bounded output, cancellation, and recovery.
No arbitrary shell, no provider calls, no exactly-once claim.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import timedelta
from pathlib import Path

from fastapi import Depends, HTTPException, Query
from pydantic import Field
from sqlalchemy import (
    JSON,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.control_plane import Approval, Base, Strict, Task, audit, now, uid

OPERATIONS = {"noop", "echo", "sleep", "fail"}
MAX_OUTPUT = 16384
MAX_ARTIFACT = 1048576
EXEC_TRANSITIONS = {
    "queued": {"authorized", "cancelled"},
    "authorized": {"running", "cancelled"},
    "running": {"awaiting_review", "failed", "cancelled", "interrupted", "unknown"},
    "awaiting_review": {"succeeded", "failed"},
    "interrupted": {"queued", "cancelled"},
    "unknown": {"queued", "cancelled"},
    "succeeded": set(),
    "failed": {"queued"},
    "cancelled": set(),
}
ATTEMPT_TRANSITIONS = {
    "created": {"preparing", "cancelled"},
    "preparing": {"starting", "failed", "cancelled"},
    "starting": {"running", "failed", "cancelled", "unknown"},
    "running": {"succeeded", "failed", "cancelling", "timed_out", "interrupted", "unknown"},
    "cancelling": {"cancelled", "unknown"},
    "succeeded": set(),
    "failed": set(),
    "cancelled": set(),
    "timed_out": set(),
    "interrupted": set(),
    "unknown": set(),
}
TERMINAL_ATTEMPT = {"succeeded", "failed", "cancelled", "timed_out", "interrupted", "unknown"}


class Execution(Base):
    __tablename__ = "executions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id"), index=True)
    operation: Mapped[str] = mapped_column(String(50))
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    requested_by: Mapped[str] = mapped_column(String(100))
    approval_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    correlation_id: Mapped[str] = mapped_column(String(36), default=uid, index=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(100), unique=True, nullable=True)
    current_attempt_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    cancel_requested: Mapped[int] = mapped_column(Integer, default=0)
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[object] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[object] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class ExecutionAttempt(Base):
    __tablename__ = "execution_attempts"
    __table_args__ = (UniqueConstraint("execution_id", "attempt_number"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    execution_id: Mapped[str] = mapped_column(ForeignKey("executions.id"), index=True)
    attempt_number: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), default="created", index=True)
    runner_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    fencing_token: Mapped[int] = mapped_column(Integer, default=0)
    workspace: Mapped[str] = mapped_column(String(500), default="")
    exit_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_class: Mapped[str] = mapped_column(String(50), default="")
    output: Mapped[str] = mapped_column(String(MAX_OUTPUT), default="")
    started_at: Mapped[object | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_at: Mapped[object | None] = mapped_column(DateTime(timezone=True), nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[object] = mapped_column(DateTime(timezone=True), default=now)


class RunnerInstance(Base):
    __tablename__ = "runner_instances"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    version: Mapped[str] = mapped_column(String(50), default="batch03")
    capabilities: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(20), default="online")
    last_seen_at: Mapped[object] = mapped_column(DateTime(timezone=True), default=now)
    created_at: Mapped[object] = mapped_column(DateTime(timezone=True), default=now)


class Lease(Base):
    __tablename__ = "execution_leases"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    attempt_id: Mapped[str] = mapped_column(
        ForeignKey("execution_attempts.id"), unique=True, index=True
    )
    owner: Mapped[str] = mapped_column(String(36))
    fencing_token: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(20), default="active", index=True)
    expires_at: Mapped[object] = mapped_column(DateTime(timezone=True))
    renewed_at: Mapped[object] = mapped_column(DateTime(timezone=True), default=now)
    version: Mapped[int] = mapped_column(Integer, default=1)


class Artifact(Base):
    __tablename__ = "execution_artifacts"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    attempt_id: Mapped[str] = mapped_column(ForeignKey("execution_attempts.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    sha256: Mapped[str] = mapped_column(String(64))
    size: Mapped[int] = mapped_column(Integer)
    content_type: Mapped[str] = mapped_column(String(100), default="text/plain")
    path: Mapped[str] = mapped_column(String(500))
    created_at: Mapped[object] = mapped_column(DateTime(timezone=True), default=now)


class CostRecord(Base):
    __tablename__ = "execution_cost_records"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    execution_id: Mapped[str] = mapped_column(ForeignKey("executions.id"), index=True)
    attempt_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    kind: Mapped[str] = mapped_column(String(20), index=True)  # estimated/reserved/actual/...
    amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    unit: Mapped[str] = mapped_column(String(20), default="seconds")
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[object] = mapped_column(DateTime(timezone=True), default=now)


def sanitize(text: str) -> str:
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", text)[:MAX_OUTPUT]


def execution_out(e: Execution) -> dict:
    return {
        "id": e.id,
        "task_id": e.task_id,
        "operation": e.operation,
        "status": e.status,
        "requested_by": e.requested_by,
        "approval_id": e.approval_id,
        "correlation_id": e.correlation_id,
        "current_attempt_id": e.current_attempt_id,
        "cancel_requested": bool(e.cancel_requested),
        "version": e.version,
        "created_at": e.created_at.isoformat(),
        "updated_at": e.updated_at.isoformat(),
    }


def attempt_out(a: ExecutionAttempt) -> dict:
    return {
        "id": a.id,
        "execution_id": a.execution_id,
        "attempt_number": a.attempt_number,
        "status": a.status,
        "runner_id": a.runner_id,
        "fencing_token": a.fencing_token,
        "workspace": a.workspace,
        "exit_code": a.exit_code,
        "error_class": a.error_class,
        "output": a.output,
        "started_at": a.started_at.isoformat() if a.started_at else None,
        "ended_at": a.ended_at.isoformat() if a.ended_at else None,
        "version": a.version,
    }


class ExecutionIn(Strict):
    operation: str = Field(pattern="^(noop|echo|sleep|fail)$")
    approval_id: str | None = None
    idempotency_key: str | None = Field(default=None, max_length=100)
    input_text: str = Field(default="", max_length=2000)
    timeout_seconds: int = Field(default=30, ge=1, le=600)


class RunnerIn(Strict):
    name: str = Field(min_length=1, max_length=100)
    version: str = Field(default="batch03", max_length=50)


class ClaimIn(Strict):
    runner_id: str
    lease_seconds: int = Field(default=60, ge=5, le=3600)


class FencedIn(Strict):
    runner_id: str
    fencing_token: int
    lease_seconds: int = Field(default=60, ge=5, le=3600)


class ResultIn(Strict):
    runner_id: str
    fencing_token: int
    outcome: str = Field(pattern="^(succeeded|failed)$")
    exit_code: int | None = None
    output: str = Field(default="", max_length=MAX_OUTPUT)
    error_class: str = Field(default="", max_length=50)


def _transition(db, model, row_id, src, dst, allowed, actor, entity):
    if dst not in allowed.get(src, set()):
        raise HTTPException(422, f"invalid_transition:{src}->{dst}")
    r = db.execute(
        update(model)
        .execution_options(synchronize_session=False)
        .where(model.id == row_id, model.status == src)
        .values(status=dst, version=model.version + 1)
    )
    if r.rowcount == 0:
        db.rollback()
        raise HTTPException(409, "state_conflict")
    audit(db, f"{entity}StatusChanged", entity.lower(), row_id, actor, {"from": src, "to": dst})


def register_execution(app, factory, auth, get_db, workspace_root: Path) -> None:
    workspace_root.mkdir(parents=True, exist_ok=True)
    running: dict[str, subprocess.Popen] = {}
    lock = threading.Lock()

    def get_execution(db, eid):
        e = db.get(Execution, eid)
        if not e:
            raise HTTPException(404, "execution_not_found")
        return e

    @app.post("/api/v1/runners", status_code=201)
    def register_runner(body: RunnerIn, actor: str = Depends(auth), db: Session = Depends(get_db)):
        r = db.scalar(select(RunnerInstance).where(RunnerInstance.name == body.name))
        if r:
            db.execute(
                update(RunnerInstance)
                .where(RunnerInstance.id == r.id)
                .values(status="online", last_seen_at=now(), version=body.version)
            )
            db.commit()
            db.expire_all()
            r = db.get(RunnerInstance, r.id)
        else:
            r = RunnerInstance(
                name=body.name,
                version=body.version,
                capabilities={"operations": sorted(OPERATIONS)},
            )
            db.add(r)
            try:
                db.flush()
            except IntegrityError:
                db.rollback()
                r = db.scalar(select(RunnerInstance).where(RunnerInstance.name == body.name))
                return {"id": r.id, "name": r.name, "status": r.status, "version": r.version}
            audit(db, "RunnerRegistered", "runner", r.id, actor, {"name": body.name})
            db.commit()
        return {"id": r.id, "name": r.name, "status": r.status, "version": r.version}

    @app.get("/api/v1/runners", dependencies=[Depends(auth)])
    def list_runners(db: Session = Depends(get_db)):
        rows = db.scalars(select(RunnerInstance).order_by(RunnerInstance.created_at)).all()
        return {
            "items": [
                {
                    "id": r.id,
                    "name": r.name,
                    "status": r.status,
                    "version": r.version,
                    "capabilities": r.capabilities,
                    "last_seen_at": r.last_seen_at.isoformat(),
                }
                for r in rows
            ]
        }

    @app.post("/api/v1/tasks/{tid}/executions", status_code=201)
    def create_execution(
        tid: str, body: ExecutionIn, actor: str = Depends(auth), db: Session = Depends(get_db)
    ):
        if body.idempotency_key:
            existing = db.scalar(
                select(Execution).where(Execution.idempotency_key == body.idempotency_key)
            )
            if existing:
                if existing.task_id != tid or existing.operation != body.operation:
                    raise HTTPException(409, "idempotency_conflict")
                return execution_out(existing)
        task = db.get(Task, tid)
        if not task:
            raise HTTPException(404, "task_not_found")
        if task.status not in ("ready", "in_progress"):
            raise HTTPException(422, f"task_not_executable:{task.status}")
        if body.approval_id:
            ap = db.get(Approval, body.approval_id)
            if (
                not ap
                or ap.status != "approved"
                or ap.target_id != tid
                or ap.target_type != "task"
                or (
                    ap.expires_at is not None
                    and (
                        ap.expires_at
                        if ap.expires_at.tzinfo
                        else ap.expires_at.replace(tzinfo=__import__("datetime").UTC)
                    )
                    <= now()
                )
            ):
                raise HTTPException(403, "approval_invalid")
        e = Execution(
            task_id=tid,
            operation=body.operation,
            status="authorized",
            requested_by=actor,
            approval_id=body.approval_id,
            idempotency_key=body.idempotency_key,
        )
        db.add(e)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            existing = db.scalar(
                select(Execution).where(Execution.idempotency_key == body.idempotency_key)
            )
            if existing:
                return execution_out(existing)
            raise HTTPException(409, "idempotency_conflict") from None
        db.add(
            CostRecord(
                execution_id=e.id,
                kind="estimated",
                amount=float(body.timeout_seconds),
                unit="seconds",
                detail={"basis": "timeout_ceiling"},
            )
        )
        audit(db, "ExecutionAuthorized", "execution", e.id, actor, {"operation": body.operation})
        db.commit()
        return execution_out(e)

    @app.get("/api/v1/executions", dependencies=[Depends(auth)])
    def list_executions(
        status: str | None = None,
        limit: int = Query(50),
        db: Session = Depends(get_db),
    ):
        q = select(Execution)
        if status:
            q = q.where(Execution.status == status)
        rows = db.scalars(
            q.order_by(Execution.created_at.desc()).limit(min(max(limit, 1), 100))
        ).all()
        return {"items": [execution_out(e) for e in rows]}

    @app.get("/api/v1/executions/{eid}", dependencies=[Depends(auth)])
    def read_execution(eid: str, db: Session = Depends(get_db)):
        e = get_execution(db, eid)
        attempts = db.scalars(
            select(ExecutionAttempt)
            .where(ExecutionAttempt.execution_id == eid)
            .order_by(ExecutionAttempt.attempt_number)
        ).all()
        costs = db.scalars(select(CostRecord).where(CostRecord.execution_id == eid)).all()
        return {
            **execution_out(e),
            "attempts": [attempt_out(a) for a in attempts],
            "cost_records": [
                {"kind": c.kind, "amount": c.amount, "unit": c.unit, "detail": c.detail}
                for c in costs
            ],
        }

    @app.post("/api/v1/executions/{eid}/claim", status_code=201)
    def claim(eid: str, body: ClaimIn, actor: str = Depends(auth), db: Session = Depends(get_db)):
        """Atomically move authorized->running and create attempt+lease.

        The conditional execution update is the race gate: exactly one
        claimant wins; losers get 409 and create nothing.
        """
        runner = db.get(RunnerInstance, body.runner_id)
        if not runner or runner.status != "online":
            raise HTTPException(422, "runner_unavailable")
        e = get_execution(db, eid)
        won = db.execute(
            update(Execution)
            .execution_options(synchronize_session=False)
            .where(Execution.id == eid, Execution.status == "authorized")
            .values(status="running", version=Execution.version + 1, updated_at=now())
        )
        if won.rowcount == 0:
            db.rollback()
            raise HTTPException(409, "execution_not_claimable")
        number = (
            db.scalar(
                select(ExecutionAttempt.attempt_number)
                .where(ExecutionAttempt.execution_id == eid)
                .order_by(ExecutionAttempt.attempt_number.desc())
            )
            or 0
        ) + 1
        token = number  # strictly increasing per execution across attempts
        attempt = ExecutionAttempt(
            execution_id=eid,
            attempt_number=number,
            status="preparing",
            runner_id=body.runner_id,
            fencing_token=token,
            started_at=now(),
        )
        db.add(attempt)
        db.flush()
        ws = (workspace_root / eid / attempt.id).resolve()
        if workspace_root.resolve() not in ws.parents:
            db.rollback()
            raise HTTPException(422, "workspace_escape")
        ws.mkdir(parents=True, exist_ok=True)
        attempt.workspace = str(ws)
        db.add(
            Lease(
                attempt_id=attempt.id,
                owner=body.runner_id,
                fencing_token=token,
                expires_at=now() + timedelta(seconds=body.lease_seconds),
            )
        )
        db.execute(
            update(Execution).where(Execution.id == eid).values(current_attempt_id=attempt.id)
        )
        audit(
            db,
            "ExecutionClaimed",
            "execution",
            eid,
            actor,
            {"attempt": attempt.id, "runner": body.runner_id},
        )
        db.commit()
        return {
            "execution_id": eid,
            "attempt_id": attempt.id,
            "attempt_number": number,
            "fencing_token": token,
            "workspace": str(ws),
            "operation": e.operation,
        }

    def _fenced_lease(db, attempt_id, runner_id, token):
        lease = db.scalar(select(Lease).where(Lease.attempt_id == attempt_id))
        if (
            not lease
            or lease.state != "active"
            or lease.owner != runner_id
            or lease.fencing_token != token
        ):
            raise HTTPException(409, "stale_fencing_token")
        exp = lease.expires_at
        if exp.tzinfo is None:
            from datetime import UTC

            exp = exp.replace(tzinfo=UTC)
        if exp <= now():
            raise HTTPException(409, "lease_expired")
        return lease

    @app.post("/api/v1/attempts/{aid}/heartbeat")
    def heartbeat(
        aid: str, body: FencedIn, actor: str = Depends(auth), db: Session = Depends(get_db)
    ):
        lease = _fenced_lease(db, aid, body.runner_id, body.fencing_token)
        r = db.execute(
            update(Lease)
            .execution_options(synchronize_session=False)
            .where(
                Lease.id == lease.id,
                Lease.state == "active",
                Lease.fencing_token == body.fencing_token,
                Lease.owner == body.runner_id,
                Lease.expires_at > now(),
            )
            .values(
                expires_at=now() + timedelta(seconds=body.lease_seconds),
                renewed_at=now(),
                version=Lease.version + 1,
            )
        )
        if r.rowcount == 0:
            db.rollback()
            raise HTTPException(409, "lease_renewal_conflict")
        db.commit()
        return {"attempt_id": aid, "renewed": True}

    @app.post("/api/v1/attempts/{aid}/result")
    def publish_result(
        aid: str, body: ResultIn, actor: str = Depends(auth), db: Session = Depends(get_db)
    ):
        attempt = db.get(ExecutionAttempt, aid)
        if not attempt:
            raise HTTPException(404, "attempt_not_found")
        _fenced_lease(db, aid, body.runner_id, body.fencing_token)
        _exec = db.get(Execution, attempt.execution_id)
        if _exec is None or _exec.status != "running" or _exec.cancel_requested:
            raise HTTPException(409, "execution_not_running")
        if attempt.status in TERMINAL_ATTEMPT:
            raise HTTPException(409, "attempt_terminal")
        # Atomic terminal transition pinned to non-terminal status+fencing.
        r = db.execute(
            update(ExecutionAttempt)
            .execution_options(synchronize_session=False)
            .where(
                ExecutionAttempt.id == aid,
                ExecutionAttempt.fencing_token == body.fencing_token,
                ExecutionAttempt.status.not_in(tuple(TERMINAL_ATTEMPT)),
            )
            .values(
                status=body.outcome,
                exit_code=body.exit_code,
                error_class=body.error_class,
                output=sanitize(body.output),
                ended_at=now(),
                version=ExecutionAttempt.version + 1,
            )
        )
        if r.rowcount == 0:
            db.rollback()
            raise HTTPException(409, "result_conflict")
        db.execute(update(Lease).where(Lease.attempt_id == aid).values(state="released"))
        duration = None
        if attempt.started_at:
            started = attempt.started_at
            if started.tzinfo is None:
                from datetime import UTC

                started = started.replace(tzinfo=UTC)
            duration = max(0.0, (now() - started).total_seconds())
        db.add(
            CostRecord(
                execution_id=attempt.execution_id,
                attempt_id=aid,
                kind="actual",
                amount=duration,
                unit="seconds",
                detail={"cpu_memory": "unavailable"},
            )
        )
        # Success -> awaiting_review (never auto-completes the task).
        target = "awaiting_review" if body.outcome == "succeeded" else "failed"
        db.execute(
            update(Execution)
            .where(Execution.id == attempt.execution_id, Execution.status == "running")
            .values(status=target, version=Execution.version + 1, updated_at=now())
        )
        audit(
            db,
            "AttemptResultPublished",
            "attempt",
            aid,
            actor,
            {"outcome": body.outcome, "exit_code": body.exit_code},
        )
        db.commit()
        db.expire_all()
        return attempt_out(db.get(ExecutionAttempt, aid))

    @app.post("/api/v1/executions/{eid}/cancel")
    def cancel(eid: str, actor: str = Depends(auth), db: Session = Depends(get_db)):
        e = get_execution(db, eid)
        if e.status in ("succeeded", "failed", "cancelled", "awaiting_review", "unknown"):
            return execution_out(e)  # terminal/review/unknown: no false cancel
        # Persist intent first.
        db.execute(
            update(Execution)
            .where(Execution.id == eid)
            .values(cancel_requested=1, version=Execution.version + 1)
        )
        audit(db, "ExecutionCancelRequested", "execution", eid, actor)
        db.commit()
        with lock:
            proc = running.get(eid)
        verified = not (e.status == "running" and proc is None)
        if proc is not None and proc.poll() is None:
            _terminate_tree(proc)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                verified = False
        db.expire_all()
        e = get_execution(db, eid)
        if e.status in ("succeeded", "failed", "cancelled"):
            return execution_out(e)
        final = "cancelled" if verified else "unknown"
        if e.current_attempt_id:
            db.execute(
                update(ExecutionAttempt)
                .where(
                    ExecutionAttempt.id == e.current_attempt_id,
                    ExecutionAttempt.status.not_in(tuple(TERMINAL_ATTEMPT)),
                )
                .values(status=final, ended_at=now())
            )
            db.execute(
                update(Lease)
                .where(Lease.attempt_id == e.current_attempt_id)
                .values(state="released")
            )
        db.execute(
            update(Execution)
            .where(Execution.id == eid)
            .values(status=final, version=Execution.version + 1, updated_at=now())
        )
        audit(db, "ExecutionCancelled" if verified else "ExecutionUnknown", "execution", eid, actor)
        db.commit()
        db.expire_all()
        return execution_out(get_execution(db, eid))

    @app.post("/api/v1/executions/{eid}/run")
    def run_execution(
        eid: str,
        body: ExecutionIn | None = None,
        actor: str = Depends(auth),
        db: Session = Depends(get_db),
    ):
        """Supervised local run: register runner, claim, spawn Runner
        process with a bounded envelope, enforce timeout, publish result
        through the fenced path. Synchronous for determinism in tests."""
        e = get_execution(db, eid)
        timeout = body.timeout_seconds if body else 30
        input_text = body.input_text if body else ""
        runner = register_runner(RunnerIn(name="local-runner"), actor, db)
        claimed = claim(
            eid, ClaimIn(runner_id=runner["id"], lease_seconds=min(3600, timeout + 120)), actor, db
        )
        envelope = {
            "execution_id": eid,
            "attempt_id": claimed["attempt_id"],
            "operation": e.operation,
            "input_text": input_text[:2000],
            "workspace": claimed["workspace"],
            "timeout_seconds": timeout,
        }
        env = {
            k: os.environ[k]
            for k in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP")
            if k in os.environ
        }
        env["AGENTORIA_RUNNER"] = "1"
        env["AGENTORIA_WORKSPACE_ROOT"] = str(workspace_root.resolve())
        env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
        started = time.monotonic()
        proc = subprocess.Popen(
            [sys.executable, "-s", "-m", "app.runner_main"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            cwd=str(Path(__file__).resolve().parent.parent),
            start_new_session=(os.name != "nt"),
        )
        with lock:
            running[eid] = proc
        outcome, exit_code, output, error_class = "failed", None, "", ""
        try:
            stdout, stderr = proc.communicate(json.dumps(envelope), timeout=timeout)
            exit_code = proc.returncode
            try:
                result = json.loads(stdout[-MAX_OUTPUT:]) if stdout.strip() else {}
            except json.JSONDecodeError:
                result = {}
            output = sanitize(str(result.get("output", "")) or stderr)
            outcome = "succeeded" if result.get("ok") and exit_code == 0 else "failed"
            error_class = (
                "" if outcome == "succeeded" else str(result.get("error_class", "runner_failed"))
            )
            # Publish artifact atomically if the runner produced one.
            artifact_text = result.get("artifact_text")
            if isinstance(artifact_text, str) and artifact_text:
                _publish_artifact(db, claimed, artifact_text)
        except subprocess.TimeoutExpired:
            _terminate_tree(proc)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            outcome, error_class = "failed", "timed_out"
        finally:
            with lock:
                running.pop(eid, None)
        db.expire_all()
        e2 = get_execution(db, eid)
        if e2.status == "cancelled" or e2.cancel_requested:
            return {**execution_out(e2), "duration_seconds": time.monotonic() - started}
        published = publish_result(
            claimed["attempt_id"],
            ResultIn(
                runner_id=runner["id"],
                fencing_token=claimed["fencing_token"],
                outcome=outcome,
                exit_code=exit_code,
                output=output,
                error_class=error_class,
            ),
            actor,
            db,
        )
        db.expire_all()
        return {
            **execution_out(get_execution(db, eid)),
            "attempt": published,
            "duration_seconds": time.monotonic() - started,
        }

    def _publish_artifact(db, claimed, text_value: str) -> None:
        data = text_value.encode()[:MAX_ARTIFACT]
        digest = hashlib.sha256(data).hexdigest()
        ws = Path(claimed["workspace"]).resolve()
        dest = (ws / "artifacts" / f"{digest}.txt").resolve()
        if ws not in dest.parents:
            raise HTTPException(422, "artifact_escape")
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            tmp = dest.with_suffix(".tmp")
            tmp.write_bytes(data)
            os.replace(tmp, dest)  # atomic publish, no silent overwrite
        db.add(
            Artifact(
                attempt_id=claimed["attempt_id"],
                name="result.txt",
                sha256=digest,
                size=len(data),
                path=str(dest),
            )
        )
        db.commit()

    @app.get("/api/v1/attempts/{aid}/artifacts", dependencies=[Depends(auth)])
    def list_artifacts(aid: str, db: Session = Depends(get_db)):
        rows = db.scalars(select(Artifact).where(Artifact.attempt_id == aid)).all()
        out = []
        for a in rows:
            p = Path(a.path)
            integrity = p.exists() and hashlib.sha256(p.read_bytes()).hexdigest() == a.sha256
            out.append(
                {
                    "id": a.id,
                    "name": a.name,
                    "sha256": a.sha256,
                    "size": a.size,
                    "content_type": a.content_type,
                    "integrity_ok": integrity,
                }
            )
        return {"items": out}

    @app.post("/api/v1/executions/{eid}/review")
    def review(eid: str, body: dict, actor: str = Depends(auth), db: Session = Depends(get_db)):
        decision = body.get("decision")
        if decision not in ("succeeded", "failed"):
            raise HTTPException(422, "invalid_decision")
        e = get_execution(db, eid)
        _transition(db, Execution, eid, e.status, decision, EXEC_TRANSITIONS, actor, "Execution")
        db.commit()
        db.expire_all()
        return execution_out(get_execution(db, eid))

    @app.post("/api/v1/executions/{eid}/retry")
    def retry(eid: str, actor: str = Depends(auth), db: Session = Depends(get_db)):
        e = get_execution(db, eid)
        _transition(db, Execution, eid, e.status, "queued", EXEC_TRANSITIONS, actor, "Execution")
        db.execute(
            update(Execution)
            .where(Execution.id == eid)
            .values(status="authorized", cancel_requested=0)
        )
        audit(db, "ExecutionRetried", "execution", eid, actor)
        db.commit()
        db.expire_all()
        return execution_out(get_execution(db, eid))

    @app.post("/api/v1/executions/recover")
    def recover(actor: str = Depends(auth), db: Session = Depends(get_db)):
        """Deterministic reconciliation: expired active leases on
        non-terminal attempts -> attempt interrupted, execution
        interrupted (never auto-retried, history preserved)."""
        recovered = []
        leases = db.scalars(
            select(Lease).where(Lease.state == "active", Lease.expires_at <= now())
        ).all()
        for lease in leases:
            attempt = db.get(ExecutionAttempt, lease.attempt_id)
            if not attempt or attempt.status in TERMINAL_ATTEMPT:
                continue
            db.execute(update(Lease).where(Lease.id == lease.id).values(state="expired"))
            db.execute(
                update(ExecutionAttempt)
                .where(
                    ExecutionAttempt.id == attempt.id,
                    ExecutionAttempt.status.not_in(tuple(TERMINAL_ATTEMPT)),
                )
                .values(status="interrupted", ended_at=now(), error_class="lease_expired")
            )
            db.execute(
                update(Execution)
                .where(
                    Execution.id == attempt.execution_id,
                    Execution.status == "running",
                )
                .values(status="interrupted", version=Execution.version + 1)
            )
            audit(
                db,
                "ExecutionRecovered",
                "execution",
                attempt.execution_id,
                actor,
                {"attempt": attempt.id, "decision": "interrupted_no_auto_retry"},
            )
            recovered.append(attempt.execution_id)
        db.commit()
        return {"recovered": recovered}

    @app.get("/api/v1/executions/{eid}/timeline", dependencies=[Depends(auth)])
    def timeline(eid: str, db: Session = Depends(get_db)):
        from app.control_plane import Audit

        get_execution(db, eid)
        attempt_ids = [
            a.id
            for a in db.scalars(
                select(ExecutionAttempt).where(ExecutionAttempt.execution_id == eid)
            ).all()
        ]
        rows = db.scalars(
            select(Audit)
            .where((Audit.entity_id == eid) | (Audit.entity_id.in_(attempt_ids or ["-"])))
            .order_by(Audit.created_at, Audit.id)
        ).all()
        return {
            "items": [
                {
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


def _terminate_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                timeout=10,
            )
        else:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, subprocess.TimeoutExpired):
        try:
            proc.kill()
        except ProcessLookupError:
            pass
