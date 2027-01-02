"""Agentoria Execution Plane (Batch 03).

Control Plane remains authoritative: this module owns execution/attempt/
runner/lease/artifact/cost state in the same SQLite database.

Authorization is real, not decorative: an execution may only be created
from an owner-approved ``execution.run`` approval whose binding row pins
(task, operation, input hash, timeout) and which is consumed exactly
once, atomically, by that creation.  Input/timeout are stored on the
execution at creation; ``run``/``claim`` use the stored values only and
re-check task/project state at claim time.  Review is owner-only.

Every state change is a conditional UPDATE whose rowcount is checked,
so cancel/publish/retry/recover races have exactly one winner.  Runner
identity is an unpredictable token (only its hash is stored, it is
returned once at registration and never listed); fencing tokens are
unpredictable and never exposed in read models.  No arbitrary shell,
no provider calls, no exactly-once claim.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, timedelta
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
    exists,
    func,
    or_,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.control_plane import Approval, Base, Project, Strict, Task, audit, now, uid

OPERATIONS = {"noop", "echo", "sleep", "fail"}
MAX_OUTPUT = 16384
MAX_ARTIFACT = 1048576
MAX_INPUT = 2000
MAX_ATTEMPTS = 3
MAX_CONCURRENT_RUNS = 2
MAX_LEASE_SECONDS = 300
LEASE_GRACE_SECONDS = 60
RUNNER_STALE_SECONDS = 3600
EXECUTABLE_TASK_STATUSES = ("ready", "in_progress")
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
    "created": {"preparing", "cancelled", "interrupted", "unknown"},
    "preparing": {"starting", "failed", "cancelled", "interrupted", "unknown"},
    "starting": {"running", "failed", "cancelled", "interrupted", "unknown"},
    "running": {"succeeded", "failed", "cancelling", "timed_out", "interrupted", "unknown"},
    "cancelling": {"cancelled", "unknown", "interrupted"},
    "succeeded": set(),
    "failed": set(),
    "cancelled": set(),
    "timed_out": set(),
    "interrupted": set(),
    "unknown": set(),
}
TERMINAL_ATTEMPT = {"succeeded", "failed", "cancelled", "timed_out", "interrupted", "unknown"}
TERMINAL_EXECUTION = {"succeeded", "failed", "cancelled"}


class ExecutionAuthorization(Base):
    """Binding between an ``execution.run`` approval and the exact work
    the owner approved.  ``consumed_execution_id`` is set by a single
    conditional UPDATE, so one approval authorizes one execution."""

    __tablename__ = "execution_authorizations"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    approval_id: Mapped[str] = mapped_column(ForeignKey("approvals.id"), unique=True, index=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id"), index=True)
    operation: Mapped[str] = mapped_column(String(50))
    input_text: Mapped[str] = mapped_column(String(MAX_INPUT), default="")
    input_hash: Mapped[str] = mapped_column(String(64))
    timeout_seconds: Mapped[int] = mapped_column(Integer, default=30)
    request_fingerprint: Mapped[str] = mapped_column(String(64))
    consumed_execution_id: Mapped[str | None] = mapped_column(
        String(36), unique=True, nullable=True
    )
    created_at: Mapped[object] = mapped_column(DateTime(timezone=True), default=now)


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
    # Stored at creation from the approved binding; run/claim never take
    # operation/input/timeout from the caller again.
    input_text: Mapped[str] = mapped_column(String(MAX_INPUT), default="")
    input_hash: Mapped[str] = mapped_column(String(64), default="")
    timeout_seconds: Mapped[int] = mapped_column(Integer, default=30)
    request_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    max_attempts: Mapped[int] = mapped_column(Integer, default=MAX_ATTEMPTS)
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
    # Only the SHA-256 of the unpredictable runner token is stored; the
    # token itself is returned once at (re-)registration, never listed.
    token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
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
    __table_args__ = (
        UniqueConstraint("attempt_id", "name"),
        UniqueConstraint("attempt_id", "sha256"),
    )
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
    # One estimate and one actual per attempt, enforced by the database
    # (NULL attempt_id rows are execution-level and exempt in SQLite).
    __table_args__ = (UniqueConstraint("attempt_id", "kind"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    execution_id: Mapped[str] = mapped_column(ForeignKey("executions.id"), index=True)
    attempt_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    kind: Mapped[str] = mapped_column(String(20), index=True)  # estimated/actual
    amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    unit: Mapped[str] = mapped_column(String(20), default="seconds")
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[object] = mapped_column(DateTime(timezone=True), default=now)


def sanitize(text: str) -> str:
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", text)[:MAX_OUTPUT]


def _aware(value):
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _attempt_deadline(execution, attempt):
    """Hard reporting deadline: stored timeout plus a bounded grace.

    Claim leases, heartbeats, start and result publication all share
    this one deadline, so no path can keep an attempt authoritative
    past it by choosing a longer lease.
    """
    if attempt is None or attempt.started_at is None:
        return None
    return _aware(attempt.started_at) + timedelta(
        seconds=execution.timeout_seconds + LEASE_GRACE_SECONDS
    )


def input_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def request_fingerprint(
    task_id: str,
    operation: str,
    text: str,
    timeout: int,
    approval_id,
    actor: str | None = None,
    ttl_hours: int | None = None,
) -> str:
    # Actor and TTL are part of the idempotent request identity (L1):
    # replaying a key with a different requester or a different
    # approval lifetime is a conflict, never a silent replay of the
    # original approval/execution. (Fingerprints stored before this
    # change simply conflict on replay -- the safe side.)
    canonical = json.dumps(
        {
            "task_id": task_id,
            "operation": operation,
            "input_hash": input_hash(text),
            "timeout_seconds": timeout,
            "approval_id": approval_id,
            "actor": actor,
            "ttl_hours": ttl_hours,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def execution_out(e: Execution) -> dict:
    return {
        "id": e.id,
        "task_id": e.task_id,
        "operation": e.operation,
        "status": e.status,
        "requested_by": e.requested_by,
        "approval_id": e.approval_id,
        "correlation_id": e.correlation_id,
        "input_hash": e.input_hash,
        "timeout_seconds": e.timeout_seconds,
        "max_attempts": e.max_attempts,
        "current_attempt_id": e.current_attempt_id,
        "cancel_requested": bool(e.cancel_requested),
        "version": e.version,
        "created_at": e.created_at.isoformat(),
        "updated_at": e.updated_at.isoformat(),
    }


def attempt_out(a: ExecutionAttempt) -> dict:
    # Fencing token and workspace path are capabilities/implementation
    # detail: returned only to the claiming runner, never in read models.
    return {
        "id": a.id,
        "execution_id": a.execution_id,
        "attempt_number": a.attempt_number,
        "status": a.status,
        "runner_id": a.runner_id,
        "exit_code": a.exit_code,
        "error_class": a.error_class,
        "output": a.output,
        "started_at": a.started_at.isoformat() if a.started_at else None,
        "ended_at": a.ended_at.isoformat() if a.ended_at else None,
        "version": a.version,
    }


class ExecutionApprovalIn(Strict):
    operation: str = Field(pattern="^(noop|echo|sleep|fail)$")
    input_text: str = Field(default="", max_length=MAX_INPUT)
    timeout_seconds: int = Field(default=30, ge=1, le=600)
    idempotency_key: str | None = Field(
        default=None, min_length=1, max_length=100, pattern=r"^\S+$"
    )
    ttl_hours: int = Field(default=72, ge=1, le=720)


class ExecutionIn(Strict):
    operation: str = Field(pattern="^(noop|echo|sleep|fail)$")
    approval_id: str = Field(min_length=1, max_length=36)
    idempotency_key: str | None = Field(
        default=None, min_length=1, max_length=100, pattern=r"^\S+$"
    )
    input_text: str = Field(default="", max_length=MAX_INPUT)
    timeout_seconds: int = Field(default=30, ge=1, le=600)


class RunIn(Strict):
    # Optional echoes of the stored parameters; a mismatch is rejected
    # rather than silently running something other than what was approved.
    operation: str | None = Field(default=None, pattern="^(noop|echo|sleep|fail)$")
    input_text: str | None = Field(default=None, max_length=MAX_INPUT)
    timeout_seconds: int | None = Field(default=None, ge=1, le=600)


class RunnerIn(Strict):
    name: str = Field(min_length=1, max_length=100)
    version: str = Field(default="batch03", max_length=50)
    runner_token: str | None = Field(default=None, max_length=200)


class ClaimIn(Strict):
    runner_id: str
    runner_token: str = Field(min_length=1, max_length=200)
    lease_seconds: int = Field(default=60, ge=5, le=MAX_LEASE_SECONDS)


class FencedIn(Strict):
    runner_id: str
    runner_token: str = Field(min_length=1, max_length=200)
    fencing_token: int
    lease_seconds: int = Field(default=60, ge=5, le=MAX_LEASE_SECONDS)


class ResultIn(Strict):
    runner_id: str
    runner_token: str = Field(min_length=1, max_length=200)
    fencing_token: int
    outcome: str = Field(pattern="^(succeeded|failed|timed_out)$")
    exit_code: int | None = Field(default=None, ge=-2_147_483_648, le=2_147_483_647)
    output: str = Field(default="", max_length=MAX_OUTPUT)
    error_class: str = Field(default="", max_length=50, pattern=r"^[a-z0-9_]*$")


class ReviewIn(Strict):
    decision: str = Field(pattern="^(succeeded|failed)$")


class RetryIn(Strict):
    confirm_unknown_risk: bool = False


def _drain_bounded(stream, limit: int, sink: dict) -> None:
    """Read a pipe to EOF retaining only the last ``limit`` bytes.

    A runner flooding stdout/stderr cannot grow this process's memory:
    excess is counted and discarded as it arrives (streaming, bounded).
    """
    kept = bytearray()
    total = 0
    try:
        while True:
            chunk = stream.read1(8192) if hasattr(stream, "read1") else stream.read(8192)
            if not chunk:
                break
            if isinstance(chunk, str):
                chunk = chunk.encode()
            total += len(chunk)
            kept.extend(chunk)
            if len(kept) > limit:
                del kept[: len(kept) - limit]
    except (OSError, ValueError):
        pass
    sink["data"] = bytes(kept)
    sink["total"] = total
    sink["truncated"] = total > limit


def _fsync_dir(path: Path) -> None:
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _publish_artifact_file(workspace: Path, attempt_id: str, text_value: str) -> dict:
    """Atomically publish an artifact inside the attempt workspace.

    Containment is checked on every component (a symlinked ``artifacts``
    dir is rejected, not followed), the temp file is randomly named in
    the destination directory, fsynced before an atomic rename, the
    directory is fsynced after, and the final name is unique per attempt
    so a pre-existing file is verified, never silently overwritten.
    """
    data = text_value.encode()
    if len(data) > MAX_ARTIFACT:
        raise ValueError("artifact_too_large")
    digest = hashlib.sha256(data).hexdigest()
    ws = Path(workspace)
    if ws.is_symlink() or not ws.is_dir():
        raise ValueError("workspace_invalid")
    ws_resolved = ws.resolve()
    artifacts = ws / "artifacts"
    if artifacts.is_symlink():
        raise ValueError("artifact_escape")
    artifacts.mkdir(exist_ok=True)
    if artifacts.is_symlink() or artifacts.resolve().parent != ws_resolved:
        raise ValueError("artifact_escape")
    dest = artifacts / f"{attempt_id}-{digest}.txt"
    if dest.is_symlink():
        raise ValueError("artifact_escape")
    if dest.exists():
        if dest.stat().st_size != len(data) or (
            hashlib.sha256(dest.read_bytes()).hexdigest() != digest
        ):
            raise ValueError("artifact_conflict")
        return {"path": str(dest.resolve()), "sha256": digest, "size": len(data)}
    fd, tmp_name = tempfile.mkstemp(dir=artifacts, prefix=".tmp-", suffix=".part")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, dest)
        _fsync_dir(artifacts)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    if dest.resolve().parent != artifacts.resolve():
        raise ValueError("artifact_escape")
    return {"path": str(dest.resolve()), "sha256": digest, "size": len(data)}


TERMINATE_GRACE_SECONDS = 2.0
TERMINATE_VERIFY_SECONDS = 5.0


def _proc_stat(pid: int) -> tuple[str, int, int] | None:
    """(state, pgrp, start_ticks) from /proc, or None if unavailable.

    A vanished pid and an unreadable stat both yield None; callers that
    need proof must treat that as unknown, never as death.
    """
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            raw = fh.read()
    except OSError:
        return None
    # comm may contain spaces/parens; fields after the last ')' are
    # state(3) ppid(4) pgrp(5) ... starttime(22).
    try:
        fields = raw.rsplit(b")", 1)[1].split()
        return fields[0].decode(), int(fields[2]), int(fields[19])
    except (IndexError, ValueError):
        return None


_HIDEPID: bool | None = None


def _hidepid_enabled() -> bool:
    global _HIDEPID
    if _HIDEPID is None:
        _HIDEPID = False
        try:
            with open("/proc/mounts") as fh:
                for line in fh:
                    parts = line.split()
                    if len(parts) >= 4 and parts[2] == "proc" and "hidepid=" in parts[3]:
                        _HIDEPID = not parts[3].split("hidepid=")[1].startswith("0")
        except OSError:
            pass
    return _HIDEPID


def _posix_group_members(pgid: int) -> list[tuple[int, str, int]] | None:
    """Live (non-zombie) members of a process group.

    Returns a list of (pid, state, start_ticks), ``[]`` when the group
    provably has no working member, or None when membership cannot be
    enumerated reliably (permission/hidepid discrepancy, probe-only
    platform with a live group).  Zombies are not working processes
    and do not block verification.  Without /proc, existence is probed
    with signal 0 and a live group is reported as a sentinel member
    with pid -1 (identity checks are then impossible, so the caller
    relies on the pgid captured at spawn).
    """
    if os.path.isdir("/proc"):
        members: list[tuple[int, str, int]] = []
        saw_any = False
        try:
            entries = os.listdir("/proc")
        except OSError:
            return None
        for name in entries:
            if not name.isdigit():
                continue
            stat = _proc_stat(int(name))
            if stat is None:
                continue  # vanished mid-scan: that process is gone
            state, pgrp, start = stat
            if pgrp != pgid:
                continue
            saw_any = True
            if state not in ("Z", "X", "x"):
                members.append((int(name), state, start))
        if not members and (not saw_any or _hidepid_enabled()):
            # Enumeration says empty; cross-check with a signal-0
            # probe so a hidepid blind spot (a setuid descendant
            # invisible in /proc) cannot fake proof.  A probe that
            # still sees the group means unknown, not empty: it may
            # be an unreaped zombie or a hidden working member.
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                return []
            except PermissionError:
                return None
            return None  # probe sees a group enumeration cannot prove empty
        return members
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return []
    except PermissionError:
        return None
    return [(-1, "?", 0)]


class _SupervisedProcess:
    """A spawned process plus the containment identity captured at spawn.

    Termination is verified against the whole containment, never the
    leader alone: a leader that exits quickly while a descendant
    ignores the graceful signal must not produce a false "terminated".

    POSIX: the child is a session/group leader (``start_new_session``),
    so its pgid is captured at spawn and remains addressable after the
    leader exits.  The leader's /proc start-time (and a spawn-time
    floor) guard against signalling a reused pgid: a group whose
    leader pid now has a different start-time, or which contains a
    member older than this execution, is treated as compromised and
    is never signalled.  LIMIT: a process group is not an OS sandbox.
    A descendant that deliberately leaves the group (``setsid`` /
    ``setpgid``) escapes this guarantee entirely; only a real sandbox
    (cgroup/namespace/AppContainer) could contain it, and none is
    claimed here.

    Windows: the child is assigned to a dedicated Job Object with
    ``KILL_ON_JOB_CLOSE`` and without breakaway permission before any
    work is dispatched to it (the runner blocks on its stdin envelope,
    which is only written after assignment), so descendants stay in
    the job even after the leader exits, and supervisor death closes
    the handle and kills the job.  Membership and limits are read back
    after assignment.  Termination does not trust the job alone:
    Windows CI run 53318842183 proved a descendant can still be
    working while the job reports ``ActiveProcesses == 0`` (the
    leader was counted, the descendant was not killed), so the force
    phase terminates the union of (a) every PID in the job's process
    list, (b) every descendant found by parent-PID tree enumeration
    (which still finds orphans whose leader already exited), and
    (c) every descendant identity observed earlier, each killed
    through a handle whose creation time is verified against the
    captured identity (PID-reuse guard) and waited on until signalled.
    Verification requires the job empty AND no live member of that
    union.  If the job cannot be created/assigned/verified,
    termination still kills the enumerated tree best-effort but
    returns False: without the job, an orphan whose parent chain
    already broke cannot be proven absent, so the caller must
    quarantine as unknown rather than publish a successful cancel.

    ``terminate_tree`` returns True only when the containment is
    verified empty of working processes and the leader is reaped.
    """

    __slots__ = (
        "_floor_ticks",
        "_job_handle",
        "_leader_creation_win",
        "_leader_start",
        "_lock",
        "_pgid",
        "_seen_win",
        "_verified_empty",
        "proc",
    )

    def __init__(self, proc: subprocess.Popen, *, trusted_group: bool = False) -> None:
        self.proc = proc
        self._lock = threading.Lock()
        self._verified_empty = False
        self._job_handle: int | None = None
        self._leader_creation_win: int | None = None
        # pid -> creation FILETIME for every Windows descendant/job
        # member ever observed, so an orphan whose parent chain later
        # breaks is still tracked by identity, not by lineage alone.
        self._seen_win: dict[int, int] = {}
        self._pgid: int | None = None
        self._leader_start: int | None = None
        self._floor_ticks: int | None = None
        if os.name == "nt":
            self._attach_job()
        else:
            if trusted_group:
                # Spawned with start_new_session: pgid == pid by
                # construction, even if the leader already exited.
                self._pgid = proc.pid
            else:
                try:
                    if os.getpgid(proc.pid) == proc.pid:
                        self._pgid = proc.pid
                except (ProcessLookupError, PermissionError):
                    self._pgid = None
            stat = _proc_stat(proc.pid)
            if stat is not None:
                self._leader_start = stat[2]
            try:
                with open("/proc/uptime") as fh:
                    uptime = float(fh.read().split()[0])
                ticks = os.sysconf("SC_CLK_TCK")
                # Members of this execution cannot predate spawn; allow
                # a small epsilon for wrap-up delay after Popen.
                self._floor_ticks = int(uptime * ticks) - 2 * ticks
            except (OSError, ValueError, IndexError):
                self._floor_ticks = None

    # -- delegation to the wrapped Popen --
    @property
    def pid(self) -> int:
        return self.proc.pid

    @property
    def returncode(self) -> int | None:
        return self.proc.returncode

    @property
    def stdin(self):
        return self.proc.stdin

    @property
    def stdout(self):
        return self.proc.stdout

    @property
    def stderr(self):
        return self.proc.stderr

    def poll(self) -> int | None:
        return self.proc.poll()

    def wait(self, timeout: float | None = None) -> int:
        return self.proc.wait(timeout=timeout)

    # -- Windows Job Object --
    def _attach_job(self) -> None:
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

            class _BasicLimit(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_longlong),
                    ("PerJobUserTimeLimit", ctypes.c_longlong),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class _IoCounters(ctypes.Structure):
                _fields_ = [
                    (name, ctypes.c_ulonglong)
                    for name in (
                        "ReadOperationCount",
                        "WriteOperationCount",
                        "OtherOperationCount",
                        "ReadTransferCount",
                        "WriteTransferCount",
                        "OtherTransferCount",
                    )
                ]

            class _ExtendedLimit(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _BasicLimit),
                    ("IoInfo", _IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            kernel32.CreateJobObjectW.restype = wintypes.HANDLE
            kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
            kernel32.SetInformationJobObject.argtypes = [
                wintypes.HANDLE,
                ctypes.c_int,
                ctypes.c_void_p,
                wintypes.DWORD,
            ]
            kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            job = kernel32.CreateJobObjectW(None, None)
            if not job:
                return
            info = _ExtendedLimit()
            # KILL_ON_JOB_CLOSE; deliberately no BREAKAWAY_OK, so a
            # descendant cannot leave the job by request.
            info.BasicLimitInformation.LimitFlags = 0x00002000
            ok = kernel32.SetInformationJobObject(
                job,
                9,
                ctypes.byref(info),
                ctypes.sizeof(info),  # ExtendedLimitInformation
            )
            # Popen._handle is the process HANDLE on Windows.
            if ok:
                ok = kernel32.AssignProcessToJobObject(job, int(self.proc._handle))  # noqa: SLF001
            if ok:
                # Read membership and limits back: an assignment that
                # reports success but does not actually contain the
                # leader (nested-job hierarchy rules) must fail
                # closed, not become a false containment claim.
                kernel32.IsProcessInJob.argtypes = [
                    wintypes.HANDLE,
                    wintypes.HANDLE,
                    ctypes.POINTER(wintypes.BOOL),
                ]
                in_job = wintypes.BOOL(0)
                ok = kernel32.IsProcessInJob(
                    int(self.proc._handle),
                    job,
                    ctypes.byref(in_job),  # noqa: SLF001
                ) and bool(in_job.value)
            if ok:
                kernel32.QueryInformationJobObject.argtypes = [
                    wintypes.HANDLE,
                    ctypes.c_int,
                    ctypes.c_void_p,
                    wintypes.DWORD,
                    ctypes.POINTER(wintypes.DWORD),
                ]
                readback = _ExtendedLimit()
                ok = kernel32.QueryInformationJobObject(
                    job, 9, ctypes.byref(readback), ctypes.sizeof(readback), None
                )
                flags = readback.BasicLimitInformation.LimitFlags if ok else 0
                # KILL_ON_JOB_CLOSE present; neither breakaway flavour.
                ok = bool(flags & 0x00002000) and not (flags & 0x00001800)
            if not ok:
                kernel32.CloseHandle(job)
                return
            self._job_handle = int(job)
            self._leader_creation_win = self._win_creation_time(self.proc.pid)
        except Exception:
            self._job_handle = None

    # -- Windows process identity / enumeration --
    @staticmethod
    def _win_kernel32():
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        return kernel32

    @classmethod
    def _win_creation_time(cls, pid: int) -> int | None:
        """Process creation FILETIME, or None if it cannot be read."""
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = cls._win_kernel32()

            class _FileTime(ctypes.Structure):
                _fields_ = [("low", wintypes.DWORD), ("high", wintypes.DWORD)]

            kernel32.GetProcessTimes.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(_FileTime),
                ctypes.POINTER(_FileTime),
                ctypes.POINTER(_FileTime),
                ctypes.POINTER(_FileTime),
            ]
            # PROCESS_QUERY_LIMITED_INFORMATION
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return None
            try:
                creation, exit_t, kernel_t, user_t = (_FileTime() for _ in range(4))
                if not kernel32.GetProcessTimes(
                    handle,
                    ctypes.byref(creation),
                    ctypes.byref(exit_t),
                    ctypes.byref(kernel_t),
                    ctypes.byref(user_t),
                ):
                    return None
                return (int(creation.high) << 32) | int(creation.low)
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return None

    @classmethod
    def _win_alive(cls, pid: int, creation: int | None) -> bool | None:
        """True: that exact process identity is running.  False: it is
        gone (or the pid now belongs to a different process).  None:
        cannot tell (access denied / API failure) -- never guess."""
        try:
            import ctypes

            kernel32 = cls._win_kernel32()
            # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
            handle = kernel32.OpenProcess(0x00101000, False, pid)
            if not handle:
                # ERROR_INVALID_PARAMETER: no such pid.  Anything else
                # (e.g. access denied) is unknown, not proof of death.
                return False if ctypes.get_last_error() == 87 else None
            try:
                if creation is not None:
                    actual = cls._win_creation_time(pid)
                    if actual is not None and actual != creation:
                        return False  # pid reused; our process is gone
                result = kernel32.WaitForSingleObject(handle, 0)
                if result == 0:  # WAIT_OBJECT_0: exited
                    return False
                if result == 258:  # WAIT_TIMEOUT: still running
                    return True
                return None
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return None

    def _win_tree_descendants(self) -> dict[int, int | None] | None:
        """pid -> creation FILETIME for every descendant of the leader
        by parent-PID lineage, or None if enumeration failed.

        Windows does not reparent orphans, so a descendant whose
        leader already exited still points at the leader's pid and is
        found here.  A member created before the leader cannot be its
        descendant (parent-pid coincidence after pid reuse) and is
        excluded when both creation times are known.
        """
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = self._win_kernel32()

            class _ProcessEntry(ctypes.Structure):
                _fields_ = [
                    ("dwSize", wintypes.DWORD),
                    ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", wintypes.LONG),
                    ("dwFlags", wintypes.DWORD),
                    ("szExeFile", wintypes.WCHAR * 260),
                ]

            kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
            kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
            kernel32.Process32FirstW.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(_ProcessEntry),
            ]
            kernel32.Process32NextW.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(_ProcessEntry),
            ]
            snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)  # SNAPPROCESS
            if not snapshot or int(snapshot) == -1:
                return None
            children: dict[int, list[int]] = {}
            try:
                entry = _ProcessEntry()
                entry.dwSize = ctypes.sizeof(entry)
                if not kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
                    return None
                while True:
                    children.setdefault(int(entry.th32ParentProcessID), []).append(
                        int(entry.th32ProcessID)
                    )
                    entry.dwSize = ctypes.sizeof(entry)
                    if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                        break
            finally:
                kernel32.CloseHandle(snapshot)
            descendants: dict[int, int | None] = {}
            queue = list(children.get(self.proc.pid, []))
            while queue:
                pid = queue.pop()
                if pid == self.proc.pid or pid in descendants:
                    continue
                creation = self._win_creation_time(pid)
                if (
                    creation is not None
                    and self._leader_creation_win is not None
                    # 1s of FILETIME slack for clock granularity.
                    and creation < self._leader_creation_win - 10_000_000
                ):
                    continue  # predates the leader: not its descendant
                descendants[pid] = creation
                queue.extend(children.get(pid, []))
            return descendants
        except Exception:
            return None

    def _win_job_pids(self) -> list[int] | None:
        """PIDs currently assigned to the job, or None on failure."""
        if self._job_handle is None:
            return None
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = self._win_kernel32()
            kernel32.QueryInformationJobObject.argtypes = [
                wintypes.HANDLE,
                ctypes.c_int,
                ctypes.c_void_p,
                wintypes.DWORD,
                ctypes.POINTER(wintypes.DWORD),
            ]
            capacity = 256
            for _ in range(6):
                # JOBOBJECT_BASIC_PROCESS_ID_LIST: two DWORDs, then
                # ULONG_PTR ProcessIdList[capacity].
                buffer = ctypes.create_string_buffer(8 + capacity * ctypes.sizeof(ctypes.c_size_t))
                ok = kernel32.QueryInformationJobObject(
                    self._job_handle,
                    3,  # JobObjectBasicProcessIdList
                    buffer,
                    ctypes.sizeof(buffer),
                    None,
                )
                if not ok:
                    return None
                assigned = int.from_bytes(buffer.raw[0:4], "little")
                in_list = int.from_bytes(buffer.raw[4:8], "little")
                if assigned > capacity:
                    capacity = assigned + 64
                    continue
                pids = []
                offset = 8
                for _i in range(min(in_list, capacity)):
                    value = ctypes.c_size_t.from_buffer_copy(
                        buffer.raw[offset : offset + ctypes.sizeof(ctypes.c_size_t)]
                    ).value
                    pids.append(int(value))
                    offset += ctypes.sizeof(ctypes.c_size_t)
                return pids
            return None
        except Exception:
            return None

    def _win_live_members(self) -> dict[int, int | None] | None:
        """Union of live job members, tree descendants and previously
        observed identities (leader excluded; it is reaped via Popen).
        None when any enumeration fails: emptiness is then unproven."""
        job_pids = self._win_job_pids() if self._job_handle is not None else []
        tree = self._win_tree_descendants()
        if job_pids is None or tree is None:
            return None
        candidates: dict[int, int | None] = dict(tree)
        for pid in job_pids:
            if pid != self.proc.pid and pid not in candidates:
                candidates[pid] = self._win_creation_time(pid)
        for pid, creation in self._seen_win.items():
            candidates.setdefault(pid, creation)
        live: dict[int, int | None] = {}
        for pid, creation in candidates.items():
            if creation is not None:
                self._seen_win[pid] = creation
            alive = self._win_alive(pid, creation)
            if alive is None:
                return None
            if alive:
                live[pid] = creation
        return live

    @classmethod
    def _win_kill_identity(cls, pid: int, creation: int | None) -> bool:
        """Terminate one exact process identity through its handle and
        wait until signalled.  The handle pins the process object, and
        the creation-time check on that same handle refuses to kill a
        stranger that reused the pid.  True only when that identity is
        verified dead."""
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = cls._win_kernel32()
            kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
            # PROCESS_TERMINATE | SYNCHRONIZE | QUERY_LIMITED
            handle = kernel32.OpenProcess(0x00101001, False, pid)
            if not handle:
                return ctypes.get_last_error() == 87
            try:
                if creation is not None:
                    actual = cls._win_creation_time(pid)
                    if actual is not None and actual != creation:
                        return True  # our identity is already gone
                if kernel32.WaitForSingleObject(handle, 0) == 0:
                    return True
                if not kernel32.TerminateProcess(handle, 1):
                    return kernel32.WaitForSingleObject(handle, 0) == 0
                return kernel32.WaitForSingleObject(handle, 5000) == 0
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False

    def _job_active_processes(self) -> int | None:
        if self._job_handle is None:
            return None
        try:
            import ctypes
            from ctypes import wintypes

            class _BasicAccounting(ctypes.Structure):
                _fields_ = [
                    ("TotalUserTime", ctypes.c_longlong),
                    ("TotalKernelTime", ctypes.c_longlong),
                    ("ThisPeriodTotalUserTime", ctypes.c_longlong),
                    ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
                    ("TotalPageFaultCount", wintypes.DWORD),
                    ("TotalProcesses", wintypes.DWORD),
                    ("ActiveProcesses", wintypes.DWORD),
                    ("TotalTerminatedProcesses", wintypes.DWORD),
                ]

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.QueryInformationJobObject.argtypes = [
                wintypes.HANDLE,
                ctypes.c_int,
                ctypes.c_void_p,
                wintypes.DWORD,
                ctypes.POINTER(wintypes.DWORD),
            ]
            info = _BasicAccounting()
            ok = kernel32.QueryInformationJobObject(
                self._job_handle, 1, ctypes.byref(info), ctypes.sizeof(info), None
            )
            return int(info.ActiveProcesses) if ok else None
        except Exception:
            return None

    def _close_job(self) -> None:
        if self._job_handle is not None:
            handle, self._job_handle = self._job_handle, None
            try:
                self._win_kernel32().CloseHandle(handle)
            except Exception:
                pass

    def close(self) -> None:
        """Release containment.  On Windows closing the job handle
        kills any still-active member (KILL_ON_JOB_CLOSE), which is
        the safe abandonment path; it does not retroactively verify
        termination, so a prior False stays False."""
        with self._lock:
            self._close_job()

    # -- containment state --
    def containment_empty(self) -> bool | None:
        """True: provably no working descendant/leader.  False: some
        working member remains.  None: cannot prove either way."""
        if self._verified_empty:
            return True
        if os.name == "nt":
            if self._job_handle is None:
                return None
            active = self._job_active_processes()
            if active is None:
                return None
            # The job count alone is not proof (CI run 53318842183:
            # ActiveProcesses reached 0 while a descendant still
            # worked).  Emptiness also requires no live job member,
            # tree descendant or previously observed identity.
            live = self._win_live_members()
            if live is None:
                return None
            return active == 0 and not live
        if self._pgid is None:
            return None
        members = _posix_group_members(self._pgid)
        if members is None:
            return None
        return not members

    def _identity_compromised(self, members: list[tuple[int, str, int]]) -> bool:
        for pid, _state, start in members:
            if pid == -1:
                continue  # probe-only platform: no identity evidence
            if pid == self._pgid and self._leader_start is not None:
                if start != self._leader_start:
                    return True  # pgid reused by a new leader
            elif self._floor_ticks is not None and start < self._floor_ticks:
                return True  # member predates this execution
        return False

    def terminate_tree(
        self,
        grace_seconds: float = TERMINATE_GRACE_SECONDS,
        verify_seconds: float = TERMINATE_VERIFY_SECONDS,
    ) -> bool:
        """Graceful first, then force; True only on verified emptiness
        of the whole containment (leader reaped, no working member)."""
        with self._lock:
            if self._verified_empty and self.proc.poll() is not None:
                return True
            verified = (
                self._terminate_windows(grace_seconds, verify_seconds)
                if os.name == "nt"
                else self._terminate_posix(grace_seconds, verify_seconds)
            )
            if verified:
                self._verified_empty = True
                self._close_job()
            return verified

    def _reap_leader(self, timeout: float = 1.0) -> bool:
        try:
            self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            pass
        return self.proc.poll() is not None

    def _empty_containment_verdict(self) -> bool:
        """Containment is empty; verified only if the leader is also
        dead.  A live leader outside an empty containment escaped it
        (deliberate setsid / job breakaway): kill it best-effort and
        refuse verification, since its descendants are unaccounted."""
        if self._reap_leader():
            return True
        try:
            self.proc.kill()
        except (ProcessLookupError, PermissionError, OSError):
            pass
        self._reap_leader()
        return False

    def _terminate_posix(self, grace_seconds: float, verify_seconds: float) -> bool:
        if self._pgid is None:
            # No trustworthy group identity (not a group leader, or
            # already gone before capture): signalling by pid could
            # hit an unrelated group.  Kill only our direct child and
            # refuse to claim descendant verification.
            try:
                self.proc.kill()
            except (ProcessLookupError, PermissionError):
                pass
            self._reap_leader()
            return False
        pgid = self._pgid
        for sig, budget in ((signal.SIGTERM, grace_seconds), (signal.SIGKILL, verify_seconds)):
            members = _posix_group_members(pgid)
            if members is not None and not members:
                return self._empty_containment_verdict()
            if members is not None and self._identity_compromised(members):
                return False  # never signal a group that is not ours
            permission_denied = False
            try:
                os.killpg(pgid, sig)
            except ProcessLookupError:
                members = _posix_group_members(pgid)
                if members is not None and not members:
                    return self._empty_containment_verdict()
                if members is not None and self._identity_compromised(members):
                    return False
            except PermissionError:
                # Some member cannot be signalled by us (e.g. setuid
                # descendant).  Others may still exit; keep polling,
                # but emptiness must be proven, not assumed.
                permission_denied = True
            deadline = time.monotonic() + budget
            next_force = time.monotonic() + 0.5
            while time.monotonic() < deadline:
                members = _posix_group_members(pgid)
                if members is not None and not members:
                    return self._empty_containment_verdict()
                if members is not None and self._identity_compromised(members):
                    return False
                if sig == signal.SIGKILL and time.monotonic() >= next_force:
                    # A member may have forked between signals; the
                    # group signal reaches newcomers still in-group.
                    next_force = time.monotonic() + 0.5
                    try:
                        os.killpg(pgid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        permission_denied = True
                time.sleep(0.02)
            if permission_denied:
                members = _posix_group_members(pgid)
                if members is None or members:
                    # Cannot signal and cannot prove emptiness.
                    if sig == signal.SIGKILL:
                        self._reap_leader(timeout=0.2)
                        return False
        members = _posix_group_members(pgid)
        if members is not None and not members:
            return self._empty_containment_verdict()
        self._reap_leader(timeout=0.2)
        return False

    def _windows_verified_empty(self) -> bool:
        """Job empty AND no live member of the job/tree/seen union,
        with the leader reaped.  Any enumeration failure is unproven."""
        if self._job_active_processes() != 0:
            return False
        live = self._win_live_members()
        if live is None or live:
            return False
        return self._empty_containment_verdict()

    def _terminate_windows(self, grace_seconds: float, verify_seconds: float) -> bool:
        # Capture descendant identities before anything dies, so an
        # orphan whose parent chain breaks during termination stays
        # tracked by (pid, creation time), not lineage alone.
        self._win_live_members()
        if self._job_handle is None:
            # No verified job: kill the enumerated tree best-effort,
            # but never claim verification -- an orphan whose parent
            # chain already broke is unfindable without the job.
            live = self._win_live_members() or {}
            for pid, creation in live.items():
                self._win_kill_identity(pid, creation)
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(self.proc.pid), "/T", "/F"],
                    capture_output=True,
                    timeout=10,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
            try:
                self.proc.kill()
            except (ProcessLookupError, PermissionError, OSError):
                pass
            self._reap_leader()
            return False
        if self._windows_verified_empty():
            return True
        # Graceful phase: end the leader and give descendants the
        # grace window to exit on their own (pipe EOF / leader exit).
        if self.proc.poll() is None:
            try:
                self.proc.terminate()
            except (ProcessLookupError, PermissionError, OSError):
                pass
        deadline = time.monotonic() + grace_seconds
        while time.monotonic() < deadline:
            if self._windows_verified_empty():
                return True
            time.sleep(0.02)
        # Force phase: TerminateJobObject plus an identity-verified
        # kill of every live member of the union, repeated because a
        # member may spawn between enumerations.  CI run 53318842183
        # proved the job alone can report empty while a descendant
        # still works, so neither mechanism is trusted by itself and
        # leader death alone proves nothing.
        deadline = time.monotonic() + verify_seconds
        while True:
            try:
                from ctypes import wintypes

                kernel32 = self._win_kernel32()
                kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
                kernel32.TerminateJobObject(self._job_handle, 1)
            except Exception:
                pass
            live = self._win_live_members()
            if live:
                for pid, creation in live.items():
                    self._win_kill_identity(pid, creation)
            if self.proc.poll() is None:
                try:
                    self.proc.kill()
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            if self._windows_verified_empty():
                return True
            if time.monotonic() >= deadline:
                self._reap_leader(timeout=0.2)
                return self._windows_verified_empty()
            time.sleep(0.05)


def _spawn_supervised(argv: list[str], **kwargs) -> _SupervisedProcess:
    """Spawn with containment identity captured before work is sent.

    POSIX forces a new session (pgid == pid).  Windows assigns the
    Job Object inside the wrapper constructor; callers must not
    dispatch work (the stdin envelope) until this returns.
    """
    if os.name != "nt":
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(argv, **kwargs)
    return _SupervisedProcess(proc, trusted_group=True)


def _terminate_tree(proc) -> bool:
    """Terminate the whole containment; True only when verified empty.

    A raw Popen not spawned via _spawn_supervised has no captured
    containment identity: on POSIX it is only trusted if it is still
    a group leader, and on Windows it has no Job Object, so
    verification will refuse (False) rather than guess.
    """
    if isinstance(proc, _SupervisedProcess):
        return proc.terminate_tree()
    return _SupervisedProcess(proc).terminate_tree()


def _conditional(db, model, conditions, values) -> int:
    """One conditional UPDATE; returns rowcount (callers must check it)."""
    return db.execute(
        update(model)
        .execution_options(synchronize_session=False)
        .where(*conditions)
        .values(**values)
    ).rowcount


def _attempt_transition(db, attempt: ExecutionAttempt, dst: str, **extra) -> bool:
    """Validate against ATTEMPT_TRANSITIONS then conditionally move.

    Returns False (no write) if the row is no longer in the source state.
    """
    src = attempt.status
    if dst not in ATTEMPT_TRANSITIONS.get(src, set()):
        raise HTTPException(422, f"invalid_transition:{src}->{dst}")
    values = {"status": dst, "version": ExecutionAttempt.version + 1, **extra}
    return (
        _conditional(
            db,
            ExecutionAttempt,
            (ExecutionAttempt.id == attempt.id, ExecutionAttempt.status == src),
            values,
        )
        == 1
    )


def _add_actual_cost(db, execution_id: str, attempt, ending: str) -> None:
    """Actual cost for every ending, exactly once per attempt."""
    if attempt is not None:
        existing = db.scalar(
            select(CostRecord).where(
                CostRecord.attempt_id == attempt.id, CostRecord.kind == "actual"
            )
        )
        if existing:
            return
        duration = None
        if attempt.started_at:
            duration = max(0.0, (now() - _aware(attempt.started_at)).total_seconds())
        db.add(
            CostRecord(
                execution_id=execution_id,
                attempt_id=attempt.id,
                kind="actual",
                amount=duration,
                unit="seconds",
                detail={"ending": ending, "cpu_memory": "unavailable"},
            )
        )
    else:
        db.add(
            CostRecord(
                execution_id=execution_id,
                attempt_id=None,
                kind="actual",
                amount=0.0,
                unit="seconds",
                detail={"ending": ending, "no_attempt": True},
            )
        )


def register_execution(app, factory, auth, get_db, workspace_root: Path) -> None:
    workspace_root.mkdir(parents=True, exist_ok=True)
    root_resolved = workspace_root.resolve()

    class _LocalRun:
        """Placeholder for a supervised local run, registered *before*
        claim/spawn.  Cancel can therefore distinguish 'local run has
        not spawned yet / spawn in flight' (wait for ``resolved``, then
        terminate the proc if one appeared) from 'external runner, no
        local proc exists' (termination unverifiable).  Identity of the
        entry is the ownership token for registry removal: a finishing
        run only ever removes its own entry, never a successor's."""

        __slots__ = ("attempt_id", "proc", "resolved")

        def __init__(self) -> None:
            self.attempt_id: str | None = None
            self.proc: _SupervisedProcess | None = None
            self.resolved = threading.Event()

    running: dict[str, set[_LocalRun]] = {}
    lock = threading.Lock()
    run_semaphore = threading.BoundedSemaphore(MAX_CONCURRENT_RUNS)

    def _register_local(eid: str) -> _LocalRun:
        entry = _LocalRun()
        with lock:
            running.setdefault(eid, set()).add(entry)
        return entry

    def _pop_local(eid: str, entry: _LocalRun) -> None:
        # Only our own entry: a successor run for the same execution
        # may already have registered its placeholder/proc, and popping
        # by execution id alone would orphan it from cancellation.
        with lock:
            entries = running.get(eid)
            if entries is not None and entry in entries:
                entries.discard(entry)
                if not entries:
                    running.pop(eid, None)
        entry.resolved.set()

    def _local_entries(eid: str) -> list[_LocalRun]:
        with lock:
            return list(running.get(eid, ()))

    def get_execution(db, eid):
        e = db.get(Execution, eid)
        if not e:
            raise HTTPException(404, "execution_not_found")
        return e

    def check_task_project(db, task_id: str) -> Task:
        task = db.get(Task, task_id)
        if not task:
            raise HTTPException(404, "task_not_found")
        if task.status not in EXECUTABLE_TASK_STATUSES:
            raise HTTPException(422, f"task_not_executable:{task.status}")
        project = db.get(Project, task.project_id)
        if not project or project.status != "active":
            raise HTTPException(409, "project_archived")
        return task

    def verify_runner(db, runner_id: str, token: str) -> RunnerInstance:
        runner = db.get(RunnerInstance, runner_id)
        if not runner or runner.status != "online":
            raise HTTPException(422, "runner_unavailable")
        if not runner.token_hash or not secrets.compare_digest(
            _token_hash(token), runner.token_hash
        ):
            raise HTTPException(403, "runner_identity_invalid")
        return runner

    def check_execution_approval(db, e: Execution):
        """Re-validate the consumed approval binding for *every*
        attempt, not just the first: retry and each claim must still
        be inside the owner's approved window and exact parameters."""
        approval = db.get(Approval, e.approval_id) if e.approval_id else None
        binding = (
            db.scalar(
                select(ExecutionAuthorization).where(
                    ExecutionAuthorization.approval_id == e.approval_id
                )
            )
            if e.approval_id
            else None
        )
        if (
            not approval
            or approval.action != "execution.run"
            or approval.status != "approved"
            or approval.target_type != "task"
            or approval.target_id != e.task_id
            or not binding
            or binding.task_id != e.task_id
            or binding.consumed_execution_id != e.id
            or binding.input_hash != e.input_hash
            or binding.timeout_seconds != e.timeout_seconds
            or binding.operation != e.operation
        ):
            raise HTTPException(403, "approval_invalid")
        if approval.expires_at is not None and _aware(approval.expires_at) <= now():
            raise HTTPException(403, "approval_expired")
        return approval, binding

    # ---- runners: unpredictable identity token, returned once ----
    @app.post("/api/v1/runners", status_code=201)
    def register_runner(body: RunnerIn, actor: str = Depends(auth), db: Session = Depends(get_db)):
        existing = db.scalar(select(RunnerInstance).where(RunnerInstance.name == body.name))
        token = secrets.token_urlsafe(32)
        if existing:
            # Re-registering a known name requires proving possession of
            # its current token; the token then rotates.  A name alone
            # never yields another runner's identity.
            if (
                not body.runner_token
                or not existing.token_hash
                or not secrets.compare_digest(_token_hash(body.runner_token), existing.token_hash)
            ):
                raise HTTPException(409, "runner_name_taken")
            won = _conditional(
                db,
                RunnerInstance,
                (
                    RunnerInstance.id == existing.id,
                    RunnerInstance.token_hash == existing.token_hash,
                ),
                {
                    "status": "online",
                    "last_seen_at": now(),
                    "version": body.version,
                    "token_hash": _token_hash(token),
                    "capabilities": {"operations": sorted(OPERATIONS)},
                },
            )
            if won == 0:
                db.rollback()
                raise HTTPException(409, "runner_registration_conflict")
            audit(db, "RunnerRegistered", "runner", existing.id, actor, {"name": body.name})
            db.commit()
            return {
                "id": existing.id,
                "name": body.name,
                "status": "online",
                "version": body.version,
                "runner_token": token,
            }
        r = RunnerInstance(
            name=body.name,
            version=body.version,
            token_hash=_token_hash(token),
            capabilities={"operations": sorted(OPERATIONS)},
        )
        db.add(r)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            raise HTTPException(409, "runner_name_taken") from None
        audit(db, "RunnerRegistered", "runner", r.id, actor, {"name": body.name})
        db.commit()
        return {
            "id": r.id,
            "name": r.name,
            "status": r.status,
            "version": r.version,
            "runner_token": token,
        }

    @app.get("/api/v1/runners", dependencies=[Depends(auth)])
    def list_runners(
        limit: int = Query(50, ge=1, le=100),
        offset: int = Query(0, ge=0, le=1_000_000),
        db: Session = Depends(get_db),
    ):
        total = db.scalar(select(func.count()).select_from(RunnerInstance)) or 0
        rows = db.scalars(
            select(RunnerInstance)
            .order_by(RunnerInstance.created_at, RunnerInstance.id)
            .limit(limit)
            .offset(offset)
        ).all()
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
            ],
            "total": total,
            "limit": limit,
            "offset": offset,
            "next_offset": offset + limit if offset + limit < total else None,
        }

    # ---- authorization: request an execution.run approval ----
    @app.post("/api/v1/tasks/{tid}/execution-approvals", status_code=201)
    def request_execution_approval(
        tid: str,
        body: ExecutionApprovalIn,
        actor: str = Depends(auth),
        db: Session = Depends(get_db),
    ):
        # Separation of duties at creation (L1), mirroring general
        # approvals: execution approvals exist so the service can ask
        # the owner; an owner-created one could never be decided by
        # its own creator and would only sit pending until expiry.
        if actor == "owner":
            raise HTTPException(403, "owner_cannot_request_approval")
        check_task_project(db, tid)
        fingerprint = request_fingerprint(
            tid,
            body.operation,
            body.input_text,
            body.timeout_seconds,
            None,
            actor=actor,
            ttl_hours=body.ttl_hours,
        )
        if body.idempotency_key:
            existing = db.scalar(
                select(Approval).where(Approval.idempotency_key == body.idempotency_key)
            )
            if existing:
                binding = db.scalar(
                    select(ExecutionAuthorization).where(
                        ExecutionAuthorization.approval_id == existing.id
                    )
                )
                if not binding or binding.request_fingerprint != fingerprint:
                    raise HTTPException(409, "idempotency_conflict")
                return _approval_out(existing, binding)
        approval = Approval(
            action="execution.run",
            target_type="task",
            target_id=tid,
            requested_by=actor,
            idempotency_key=body.idempotency_key,
            expires_at=now() + timedelta(hours=body.ttl_hours),
        )
        db.add(approval)
        try:
            db.flush()
            binding = ExecutionAuthorization(
                approval_id=approval.id,
                task_id=tid,
                operation=body.operation,
                input_text=body.input_text,
                input_hash=input_hash(body.input_text),
                timeout_seconds=body.timeout_seconds,
                request_fingerprint=fingerprint,
            )
            db.add(binding)
            db.flush()
        except IntegrityError:
            db.rollback()
            raise HTTPException(409, "idempotency_conflict") from None
        audit(
            db,
            "ExecutionApprovalRequested",
            "approval",
            approval.id,
            actor,
            {"operation": body.operation, "timeout_seconds": body.timeout_seconds},
        )
        db.commit()
        return _approval_out(approval, binding)

    def _approval_out(approval: Approval, binding: ExecutionAuthorization) -> dict:
        return {
            "id": approval.id,
            "action": approval.action,
            "target_type": approval.target_type,
            "target_id": approval.target_id,
            "status": approval.status,
            "operation": binding.operation,
            "input_hash": binding.input_hash,
            "timeout_seconds": binding.timeout_seconds,
            "consumed": binding.consumed_execution_id is not None,
            "expires_at": approval.expires_at.isoformat() if approval.expires_at else None,
        }

    @app.post("/api/v1/tasks/{tid}/executions", status_code=201)
    def create_execution(
        tid: str, body: ExecutionIn, actor: str = Depends(auth), db: Session = Depends(get_db)
    ):
        fingerprint = request_fingerprint(
            tid,
            body.operation,
            body.input_text,
            body.timeout_seconds,
            body.approval_id,
            actor=actor,
        )
        if body.idempotency_key:
            existing = db.scalar(
                select(Execution).where(Execution.idempotency_key == body.idempotency_key)
            )
            if existing:
                if existing.request_fingerprint != fingerprint:
                    raise HTTPException(409, "idempotency_conflict")
                return execution_out(existing)
        check_task_project(db, tid)
        approval = db.get(Approval, body.approval_id)
        binding = db.scalar(
            select(ExecutionAuthorization).where(
                ExecutionAuthorization.approval_id == body.approval_id
            )
        )
        if (
            not approval
            or approval.action != "execution.run"
            or approval.status != "approved"
            or approval.target_type != "task"
            or approval.target_id != tid
            or (approval.expires_at is not None and _aware(approval.expires_at) <= now())
            or not binding
            or binding.task_id != tid
            or binding.operation != body.operation
            or binding.input_hash != input_hash(body.input_text)
            or binding.timeout_seconds != body.timeout_seconds
        ):
            raise HTTPException(403, "approval_invalid")
        execution_id = uid()
        e = Execution(
            id=execution_id,
            task_id=tid,
            operation=body.operation,
            status="authorized",
            requested_by=actor,
            approval_id=body.approval_id,
            idempotency_key=body.idempotency_key,
            input_text=binding.input_text,
            input_hash=binding.input_hash,
            timeout_seconds=binding.timeout_seconds,
            request_fingerprint=fingerprint,
            max_attempts=MAX_ATTEMPTS,
        )
        db.add(e)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            existing = (
                db.scalar(
                    select(Execution).where(Execution.idempotency_key == body.idempotency_key)
                )
                if body.idempotency_key
                else None
            )
            if existing and existing.request_fingerprint == fingerprint:
                return execution_out(existing)
            raise HTTPException(409, "idempotency_conflict") from None
        # Consume the approval exactly once, in the same transaction.
        consumed = _conditional(
            db,
            ExecutionAuthorization,
            (
                ExecutionAuthorization.id == binding.id,
                ExecutionAuthorization.consumed_execution_id.is_(None),
            ),
            {"consumed_execution_id": execution_id},
        )
        if consumed == 0:
            db.rollback()
            raise HTTPException(409, "approval_consumed")
        audit(
            db,
            "ExecutionAuthorized",
            "execution",
            e.id,
            actor,
            {"operation": body.operation, "approval_id": body.approval_id},
        )
        db.commit()
        return execution_out(e)

    @app.get("/api/v1/executions", dependencies=[Depends(auth)])
    def list_executions(
        status: str | None = None,
        limit: int = Query(50, ge=1, le=100),
        offset: int = Query(0, ge=0),
        db: Session = Depends(get_db),
    ):
        q = select(Execution)
        count_q = select(func.count()).select_from(Execution)
        if status:
            q = q.where(Execution.status == status)
            count_q = count_q.where(Execution.status == status)
        total = db.scalar(count_q) or 0
        rows = db.scalars(
            q.order_by(Execution.created_at.desc(), Execution.id.desc()).limit(limit).offset(offset)
        ).all()
        return {
            "items": [execution_out(e) for e in rows],
            "total": total,
            "limit": limit,
            "offset": offset,
            "next_offset": offset + limit if offset + limit < total else None,
        }

    @app.get("/api/v1/executions/{eid}", dependencies=[Depends(auth)])
    def read_execution(eid: str, db: Session = Depends(get_db)):
        e = get_execution(db, eid)
        attempts = db.scalars(
            select(ExecutionAttempt)
            .where(ExecutionAttempt.execution_id == eid)
            .order_by(ExecutionAttempt.attempt_number)
        ).all()
        costs = db.scalars(
            select(CostRecord)
            .where(CostRecord.execution_id == eid)
            .order_by(CostRecord.created_at, CostRecord.id)
        ).all()
        return {
            **execution_out(e),
            "attempts": [attempt_out(a) for a in attempts],
            "cost_records": [
                {
                    "kind": c.kind,
                    "attempt_id": c.attempt_id,
                    "amount": c.amount,
                    "unit": c.unit,
                    "detail": c.detail,
                }
                for c in costs
            ],
        }

    # ---- claim / start / heartbeat / publish ----
    def _claim_core(
        eid: str,
        actor: str,
        db: Session,
        *,
        runner_id: str | None = None,
        runner_token: str | None = None,
        lease_seconds: int = 60,
        mint_local: bool = False,
    ) -> dict:
        """Atomically move authorized->running and create attempt+lease.

        Re-checks runner identity/freshness (external claim), task and
        project state, the approval binding (every attempt) and the
        attempt budget before the conditional execution update that
        exactly one claimant wins.  A supervised local run mints its
        runner row only *after* winning that update, inside the same
        transaction, so a failed claim never leaves an orphan runner.
        """
        if not mint_local:
            runner = verify_runner(db, runner_id, runner_token)
            if _aware(runner.last_seen_at) < now() - timedelta(seconds=RUNNER_STALE_SECONDS):
                raise HTTPException(422, "runner_stale")
        e = get_execution(db, eid)
        check_task_project(db, e.task_id)
        attempt_count = (
            db.scalar(
                select(func.count())
                .select_from(ExecutionAttempt)
                .where(ExecutionAttempt.execution_id == eid)
            )
            or 0
        )
        if attempt_count >= (e.max_attempts or MAX_ATTEMPTS):
            raise HTTPException(409, "max_attempts_exceeded")
        approval, binding = check_execution_approval(db, e)
        # A pre-planted symlink at the execution directory must not be
        # followed into another execution's (or outside) workspace.
        exec_dir = workspace_root / eid
        if exec_dir.is_symlink():
            raise HTTPException(422, "workspace_escape")
        # Task/project state and the global running cap are pinned
        # inside the winning UPDATE, not only read beforehand: an
        # archive/complete that commits between the read check and
        # this write makes the claim lose instead of running work in
        # an archived project.
        task_ok = exists(
            select(Task.id)
            .join(Project, Project.id == Task.project_id)
            .where(
                Task.id == Execution.task_id,
                Task.status.in_(EXECUTABLE_TASK_STATUSES),
                Project.status == "active",
            )
        )
        running_count = (
            select(func.count())
            .select_from(Execution)
            .where(Execution.status == "running")
            .scalar_subquery()
        )
        won = _conditional(
            db,
            Execution,
            (
                Execution.id == eid,
                Execution.status == "authorized",
                Execution.cancel_requested == 0,
                Execution.current_attempt_id.is_(None),
                task_ok,
                running_count < MAX_CONCURRENT_RUNS * 4,
            ),
            {"status": "running", "version": Execution.version + 1, "updated_at": now()},
        )
        if won == 0:
            db.rollback()
            raise HTTPException(409, "execution_not_claimable")
        # Approval gate pinned inside the winning transaction: a
        # revocation/expiry that committed before this point makes a
        # rowcount 0 and rolls the claim back; one that arrives after
        # must wait for this transaction, so the claim legitimately
        # won inside the approved window.  Values are no-ops.
        approval_ok = _conditional(
            db,
            Approval,
            (
                Approval.id == approval.id,
                Approval.action == "execution.run",
                Approval.status == "approved",
                Approval.target_type == "task",
                Approval.target_id == e.task_id,
                or_(Approval.expires_at.is_(None), Approval.expires_at > now()),
            ),
            {"version": Approval.version},
        )
        binding_ok = _conditional(
            db,
            ExecutionAuthorization,
            (
                ExecutionAuthorization.id == binding.id,
                ExecutionAuthorization.task_id == e.task_id,
                ExecutionAuthorization.operation == e.operation,
                ExecutionAuthorization.input_hash == e.input_hash,
                ExecutionAuthorization.timeout_seconds == e.timeout_seconds,
                ExecutionAuthorization.consumed_execution_id == eid,
            ),
            {"consumed_execution_id": eid},
        )
        if approval_ok == 0 or binding_ok == 0:
            db.rollback()
            raise HTTPException(403, "approval_invalid")
        if mint_local:
            runner_token = secrets.token_urlsafe(32)
            local_runner = RunnerInstance(
                name=f"local-{secrets.token_hex(8)}",
                token_hash=_token_hash(runner_token),
                capabilities={"operations": sorted(OPERATIONS)},
            )
            db.add(local_runner)
            try:
                db.flush()
            except IntegrityError:
                db.rollback()
                raise HTTPException(409, "runner_registration_conflict") from None
            runner_id = local_runner.id
            audit(
                db,
                "RunnerRegistered",
                "runner",
                local_runner.id,
                actor,
                {"name": local_runner.name},
            )
        claim_now = now()
        number = attempt_count + 1
        token = secrets.randbits(62) + 1  # unpredictable fencing token
        attempt = ExecutionAttempt(
            execution_id=eid,
            attempt_number=number,
            status="preparing",
            runner_id=runner_id,
            fencing_token=token,
            started_at=claim_now,
        )
        db.add(attempt)
        db.flush()
        try:
            exec_dir.mkdir(exist_ok=True)
            if exec_dir.is_symlink() or exec_dir.resolve().parent != root_resolved:
                raise ValueError("workspace_escape")
            ws = exec_dir / attempt.id
            ws.mkdir(exist_ok=False)  # exclusive: never reuse a planted dir
            if ws.is_symlink() or ws.resolve().parent != exec_dir.resolve():
                raise ValueError("workspace_escape")
            if os.name != "nt":
                os.chmod(ws, 0o700)
        except (OSError, ValueError):
            db.rollback()
            raise HTTPException(422, "workspace_escape") from None
        attempt.workspace = str(ws.resolve())
        # Initial lease is capped at the attempt deadline too: a
        # 300s lease on a 1s timeout must not authorize publishing
        # minutes after the work should have timed out.
        lease_expires = min(
            claim_now + timedelta(seconds=lease_seconds),
            claim_now + timedelta(seconds=e.timeout_seconds + LEASE_GRACE_SECONDS),
        )
        db.add(
            Lease(
                attempt_id=attempt.id,
                owner=runner_id,
                fencing_token=token,
                expires_at=lease_expires,
            )
        )
        # Estimate is per attempt, recorded when the attempt is created.
        db.add(
            CostRecord(
                execution_id=eid,
                attempt_id=attempt.id,
                kind="estimated",
                amount=float(e.timeout_seconds),
                unit="seconds",
                detail={"basis": "timeout_ceiling", "attempt_number": number},
            )
        )
        pinned = _conditional(
            db,
            Execution,
            (
                Execution.id == eid,
                Execution.status == "running",
                Execution.cancel_requested == 0,
                Execution.current_attempt_id.is_(None),
            ),
            {"current_attempt_id": attempt.id},
        )
        if pinned == 0:
            db.rollback()
            raise HTTPException(409, "execution_not_claimable")
        audit(
            db,
            "ExecutionClaimed",
            "execution",
            eid,
            actor,
            {"attempt": attempt.id, "runner": runner_id},
        )
        db.commit()
        return {
            "execution_id": eid,
            "attempt_id": attempt.id,
            "attempt_number": number,
            "fencing_token": token,
            "workspace": attempt.workspace,
            "operation": e.operation,
            "input_text": e.input_text,
            "timeout_seconds": e.timeout_seconds,
            "lease_expires_at": lease_expires.isoformat(),
            "runner_id": runner_id,
            "runner_token": runner_token,
        }

    @app.post("/api/v1/executions/{eid}/claim", status_code=201)
    def claim(eid: str, body: ClaimIn, actor: str = Depends(auth), db: Session = Depends(get_db)):
        claimed = _claim_core(
            eid,
            actor,
            db,
            runner_id=body.runner_id,
            runner_token=body.runner_token,
            lease_seconds=body.lease_seconds,
        )
        # Runner credentials are internal to the supervised run path;
        # the external claim response shape is unchanged.
        claimed.pop("runner_id", None)
        claimed.pop("runner_token", None)
        return claimed

    def _fenced_lease(db, attempt_id, runner_id, token):
        lease = db.scalar(select(Lease).where(Lease.attempt_id == attempt_id))
        if (
            not lease
            or lease.state != "active"
            or lease.owner != runner_id
            or not secrets.compare_digest(str(lease.fencing_token), str(token))
        ):
            raise HTTPException(409, "stale_fencing_token")
        if _aware(lease.expires_at) <= now():
            raise HTTPException(409, "lease_expired")
        return lease

    def _fenced_attempt(db, aid, runner_id, runner_token, fencing_token):
        attempt = db.get(ExecutionAttempt, aid)
        if not attempt:
            raise HTTPException(404, "attempt_not_found")
        verify_runner(db, runner_id, runner_token)
        if attempt.runner_id != runner_id:
            raise HTTPException(403, "runner_identity_invalid")
        lease = _fenced_lease(db, aid, runner_id, fencing_token)
        return attempt, lease

    @app.post("/api/v1/attempts/{aid}/start")
    def start_attempt(
        aid: str, body: FencedIn, actor: str = Depends(auth), db: Session = Depends(get_db)
    ):
        db.expire_all()  # conditional UPDATEs bypass the identity map
        attempt, _lease = _fenced_attempt(
            db, aid, body.runner_id, body.runner_token, body.fencing_token
        )
        e = get_execution(db, attempt.execution_id)
        if e.status != "running" or e.cancel_requested or e.current_attempt_id != aid:
            raise HTTPException(409, "execution_not_running")
        deadline = _attempt_deadline(e, attempt)
        if deadline is None or now() >= deadline:
            raise HTTPException(409, "lease_deadline_exceeded")
        if attempt.status == "running":
            return attempt_out(attempt)
        # preparing -> starting -> running: the state machine is walked,
        # not skipped, and each hop is conditional.
        if attempt.status == "preparing":
            if not _attempt_transition(db, attempt, "starting"):
                db.rollback()
                raise HTTPException(409, "state_conflict")
            db.expire_all()
            attempt = db.get(ExecutionAttempt, aid)
        if not _attempt_transition(db, attempt, "running"):
            db.rollback()
            raise HTTPException(409, "state_conflict")
        audit(db, "AttemptStarted", "attempt", aid, actor, {})
        db.commit()
        db.expire_all()
        return attempt_out(db.get(ExecutionAttempt, aid))

    @app.post("/api/v1/attempts/{aid}/heartbeat")
    def heartbeat(
        aid: str, body: FencedIn, actor: str = Depends(auth), db: Session = Depends(get_db)
    ):
        # Retry a lost renewal race internally: a concurrent heartbeat
        # that renewed first is not a failure of this one.  Each pass
        # re-reads fencing/lease/execution state from scratch.
        for _ in range(3):
            db.expire_all()  # conditional UPDATEs bypass the identity map
            attempt, lease = _fenced_attempt(
                db, aid, body.runner_id, body.runner_token, body.fencing_token
            )
            e = get_execution(db, attempt.execution_id)
            if (
                attempt.status in TERMINAL_ATTEMPT
                or attempt.status == "cancelling"
                or e.status != "running"
                or e.cancel_requested
                or e.current_attempt_id != aid
            ):
                raise HTTPException(409, "attempt_not_active")
            # A heartbeat may not extend the lease past the attempt
            # deadline (stored timeout + grace), however often called,
            # and it may never *shorten* the existing lease: asking for
            # a small lease_seconds is a floor request, not a cut.
            deadline = _attempt_deadline(e, attempt)
            if deadline is None:
                raise HTTPException(409, "attempt_not_active")
            if now() >= deadline:
                raise HTTPException(409, "lease_deadline_exceeded")
            current_expiry = _aware(lease.expires_at)
            new_expiry = min(
                deadline,
                max(current_expiry, now() + timedelta(seconds=body.lease_seconds)),
            )
            renewed = _conditional(
                db,
                Lease,
                (
                    Lease.id == lease.id,
                    Lease.state == "active",
                    Lease.fencing_token == body.fencing_token,
                    Lease.owner == body.runner_id,
                    Lease.version == lease.version,
                    Lease.expires_at > now(),
                ),
                {"expires_at": new_expiry, "renewed_at": now(), "version": Lease.version + 1},
            )
            if renewed == 0:
                db.rollback()
                continue
            _conditional(
                db,
                RunnerInstance,
                (RunnerInstance.id == body.runner_id,),
                {"last_seen_at": now(), "status": "online"},
            )
            db.commit()
            return {"attempt_id": aid, "renewed": True, "expires_at": new_expiry.isoformat()}
        raise HTTPException(409, "lease_renewal_conflict")

    def publish_result(aid, body: ResultIn, actor, db, artifact=None):
        db.expire_all()  # conditional UPDATEs bypass the identity map
        attempt, _lease = _fenced_attempt(
            db, aid, body.runner_id, body.runner_token, body.fencing_token
        )
        if attempt.status in TERMINAL_ATTEMPT:
            raise HTTPException(409, "attempt_terminal")
        if body.outcome not in ATTEMPT_TRANSITIONS.get(attempt.status, set()):
            raise HTTPException(422, f"invalid_transition:{attempt.status}->{body.outcome}")
        # Outcome/exit consistency: a contradictory report is rejected
        # before it can consume the execution gate.  exit_code=None is
        # "unknown" (spawn/artifact failure) and contradicts nothing.
        if (body.outcome == "succeeded" and body.exit_code not in (None, 0)) or (
            body.outcome in ("failed", "timed_out") and body.exit_code == 0
        ):
            raise HTTPException(422, "outcome_exit_inconsistent")
        if body.outcome == "succeeded" and body.error_class:
            raise HTTPException(422, "outcome_error_inconsistent")
        if body.outcome == "timed_out" and body.error_class not in ("", "timed_out"):
            raise HTTPException(422, "outcome_error_inconsistent")
        e = get_execution(db, attempt.execution_id)
        deadline = _attempt_deadline(e, attempt)
        if deadline is None or now() >= deadline:
            # Past timeout+grace the result is no longer authoritative,
            # however long a lease row claims to live; recovery decides
            # interrupted vs unknown from there.
            raise HTTPException(409, "result_deadline_exceeded")
        target = "awaiting_review" if body.outcome == "succeeded" else "failed"
        # Execution gate first: status=running AND no cancel intent AND
        # this attempt is current.  A cancel that persisted its intent
        # first makes this rowcount 0; a publish that wins makes the
        # cancel's conditional intent/finalize rowcount 0.  One winner.
        gated = _conditional(
            db,
            Execution,
            (
                Execution.id == attempt.execution_id,
                Execution.status == "running",
                Execution.cancel_requested == 0,
                Execution.current_attempt_id == aid,
            ),
            {"status": target, "version": Execution.version + 1, "updated_at": now()},
        )
        if gated == 0:
            db.rollback()
            raise HTTPException(409, "execution_not_running")
        moved = _attempt_transition(
            db,
            attempt,
            body.outcome,
            exit_code=body.exit_code,
            error_class=body.error_class or ("timed_out" if body.outcome == "timed_out" else ""),
            output=sanitize(body.output),
            ended_at=now(),
        )
        if not moved:
            db.rollback()
            raise HTTPException(409, "result_conflict")
        released = _conditional(
            db,
            Lease,
            (Lease.attempt_id == aid, Lease.state == "active"),
            {"state": "released", "version": Lease.version + 1},
        )
        if released == 0:
            db.rollback()
            raise HTTPException(409, "result_conflict")
        if artifact is not None:
            db.add(
                Artifact(
                    attempt_id=aid,
                    name="result.txt",
                    sha256=artifact["sha256"],
                    size=artifact["size"],
                    path=artifact["path"],
                )
            )
        _add_actual_cost(db, attempt.execution_id, attempt, body.outcome)
        audit(
            db,
            "AttemptResultPublished",
            "attempt",
            aid,
            actor,
            {"outcome": body.outcome, "exit_code": body.exit_code},
        )
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(409, "result_conflict") from None
        db.expire_all()
        return attempt_out(db.get(ExecutionAttempt, aid))

    @app.post("/api/v1/attempts/{aid}/result")
    def publish_result_route(
        aid: str, body: ResultIn, actor: str = Depends(auth), db: Session = Depends(get_db)
    ):
        return publish_result(aid, body, actor, db)

    # ---- cancel: pinned intent, redrive, conditional finalize ----
    def _verified_termination(eid: str, expected_attempt: str | None) -> bool:
        """True only if no local process for this attempt can still run.

        A placeholder entry means a supervised run is between claim and
        spawn: wait for its spawn decision, then terminate the proc if
        one appeared (spawn-after-cancel cannot slip past), or accept
        the verified no-spawn abort.  No matching entry on a running
        attempt means an external runner: termination is unverifiable.
        """
        wait_deadline = time.monotonic() + 15
        while True:
            entries = _local_entries(eid)
            candidate = next(
                (entry for entry in entries if entry.attempt_id == expected_attempt),
                None,
            )
            if candidate is not None:
                remaining = wait_deadline - time.monotonic()
                if remaining <= 0 or not candidate.resolved.wait(remaining):
                    return False
                proc = candidate.proc
                if proc is None:
                    return True  # spawn aborted/failed: nothing ran
                # Verified against the whole containment (process
                # group / Job Object), not the leader alone: a leader
                # that exited while a descendant ignores the graceful
                # signal is not a verified termination.
                return _terminate_tree(proc)
            pending = [
                entry
                for entry in entries
                if entry.attempt_id is None and not entry.resolved.is_set()
            ]
            if pending and time.monotonic() < wait_deadline:
                # A local run is still claiming; it either becomes the
                # owner of this attempt (then we terminate it above) or
                # its claim fails and it resolves, proving this attempt
                # is external.
                pending[0].resolved.wait(0.05)
                continue
            return False

    @app.post("/api/v1/executions/{eid}/cancel")
    def cancel(eid: str, actor: str = Depends(auth), db: Session = Depends(get_db)):
        # Redrive loop: every conditional write is pinned to the exact
        # (status, current_attempt, cancel_requested) observed.  Losing
        # a race (claim/publish/recover won meanwhile) re-reads fresh
        # state and acts on *that*, instead of returning a stuck
        # running execution with cancel intent persisted.
        for _ in range(10):
            db.expire_all()  # conditional UPDATEs bypass the identity map
            e = get_execution(db, eid)
            if e.status in TERMINAL_EXECUTION or e.status in ("awaiting_review", "unknown"):
                return execution_out(e)  # no false cancel of a settled/quarantined run
            if e.status not in ("queued", "authorized", "running", "interrupted"):
                return execution_out(e)
            observed_status = e.status
            expected_attempt = e.current_attempt_id
            if not e.cancel_requested:
                intended = _conditional(
                    db,
                    Execution,
                    (
                        Execution.id == eid,
                        Execution.status == observed_status,
                        Execution.cancel_requested == 0,
                        Execution.current_attempt_id.is_(None)
                        if expected_attempt is None
                        else Execution.current_attempt_id == expected_attempt,
                    ),
                    {"cancel_requested": 1, "version": Execution.version + 1, "updated_at": now()},
                )
                if intended == 0:
                    db.rollback()
                    continue  # claim/publish/recover won; redrive fresh
                audit(db, "ExecutionCancelRequested", "execution", eid, actor)
                db.commit()
            else:
                db.rollback()  # end the read snapshot before waiting
            verified = (
                _verified_termination(eid, expected_attempt)
                if observed_status == "running"
                else True
            )
            db.expire_all()
            e = get_execution(db, eid)
            if e.status in TERMINAL_EXECUTION or e.status in ("awaiting_review", "unknown"):
                out = execution_out(e)
                db.rollback()
                return out
            if (
                e.status != observed_status
                or e.current_attempt_id != expected_attempt
                or not e.cancel_requested
            ):
                db.rollback()
                continue  # state moved under us; redrive on fresh state
            attempt = db.get(ExecutionAttempt, expected_attempt) if expected_attempt else None
            if observed_status != "running" or attempt is None:
                final = "cancelled"
            elif attempt.status in TERMINAL_ATTEMPT:
                final = "cancelled" if attempt.status == "cancelled" else "unknown"
            else:
                final = "cancelled" if verified else "unknown"
            gated = _conditional(
                db,
                Execution,
                (
                    Execution.id == eid,
                    Execution.status == observed_status,
                    Execution.cancel_requested == 1,
                    Execution.current_attempt_id.is_(None)
                    if expected_attempt is None
                    else Execution.current_attempt_id == expected_attempt,
                ),
                {"status": final, "version": Execution.version + 1, "updated_at": now()},
            )
            if gated == 0:
                db.rollback()
                continue
            if attempt is not None and attempt.status not in TERMINAL_ATTEMPT:
                if attempt.status == "running":
                    if not _attempt_transition(db, attempt, "cancelling"):
                        db.rollback()
                        continue
                    db.expire_all()
                    attempt = db.get(ExecutionAttempt, expected_attempt)
                if not _attempt_transition(
                    db,
                    attempt,
                    final,
                    ended_at=now(),
                    error_class="" if final == "cancelled" else "termination_unverified",
                ):
                    db.rollback()
                    continue
            if attempt is not None:
                _conditional(
                    db,
                    Lease,
                    (Lease.attempt_id == attempt.id, Lease.state == "active"),
                    {"state": "released", "version": Lease.version + 1},
                )
            _add_actual_cost(db, eid, attempt, final)
            audit(
                db,
                "ExecutionCancelled" if final == "cancelled" else "ExecutionUnknown",
                "execution",
                eid,
                actor,
            )
            db.commit()
            db.expire_all()
            return execution_out(get_execution(db, eid))
        raise HTTPException(409, "state_conflict")

    # ---- supervised local run: semaphore + bounded streaming ----
    @app.post("/api/v1/executions/{eid}/run")
    def run_execution(
        eid: str,
        body: RunIn | None = None,
        actor: str = Depends(auth),
        db: Session = Depends(get_db),
    ):
        e = get_execution(db, eid)
        if body is not None and (
            (body.operation is not None and body.operation != e.operation)
            or (body.input_text is not None and body.input_text != e.input_text)
            or (body.timeout_seconds is not None and body.timeout_seconds != e.timeout_seconds)
        ):
            raise HTTPException(422, "run_parameters_mismatch")
        if not run_semaphore.acquire(blocking=False):
            raise HTTPException(429, "execution_concurrency_limit")
        started = time.monotonic()
        # Placeholder first: from here on, a cancel can always tell a
        # supervised local run (not yet spawned / spawn in flight) from
        # an external runner, and wait for the spawn decision.
        entry = _register_local(eid)
        try:
            claimed = _claim_core(
                eid,
                actor,
                db,
                lease_seconds=min(MAX_LEASE_SECONDS, e.timeout_seconds + LEASE_GRACE_SECONDS),
                mint_local=True,
            )
            entry.attempt_id = claimed["attempt_id"]
            fenced = FencedIn(
                runner_id=claimed["runner_id"],
                runner_token=claimed["runner_token"],
                fencing_token=claimed["fencing_token"],
                lease_seconds=min(MAX_LEASE_SECONDS, e.timeout_seconds + LEASE_GRACE_SECONDS),
            )
            start_attempt(claimed["attempt_id"], fenced, actor, db)
            envelope = {
                "execution_id": eid,
                "attempt_id": claimed["attempt_id"],
                "operation": e.operation,
                "input_text": e.input_text,
                "workspace": claimed["workspace"],
                "timeout_seconds": e.timeout_seconds,
            }
            env = {
                k: os.environ[k]
                for k in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP")
                if k in os.environ
            }
            env["AGENTORIA_RUNNER"] = "1"
            env["AGENTORIA_WORKSPACE_ROOT"] = str(root_resolved)
            env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
            outcome, exit_code, output, error_class = "failed", None, "", ""
            artifact = None
            # Recheck immediately before spawn: a cancel that landed
            # after claim/start must not be followed by a process.
            db.expire_all()
            current = get_execution(db, eid)
            if (
                current.status != "running"
                or current.cancel_requested
                or current.current_attempt_id != claimed["attempt_id"]
            ):
                entry.resolved.set()  # verified no-spawn for the canceller
                raise HTTPException(409, "execution_not_running")
            db.rollback()  # do not hold a read snapshot across spawn
            try:
                # Containment identity (POSIX process group / Windows
                # Job Object) is captured inside _spawn_supervised,
                # before the envelope below dispatches any work.
                proc = _spawn_supervised(
                    [sys.executable, "-s", "-m", "app.runner_main"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=env,
                    cwd=str(Path(__file__).resolve().parent.parent),
                )
            except OSError:
                # Spawn failure is a published failure, never a stuck run.
                outcome, error_class = "failed", "spawn_failed"
                proc = None
                entry.resolved.set()
            if proc is not None:
                with lock:
                    entry.proc = proc
                entry.resolved.set()
                stdout_sink: dict = {}
                stderr_sink: dict = {}
                readers = [
                    threading.Thread(
                        target=_drain_bounded,
                        args=(proc.stdout, MAX_OUTPUT, stdout_sink),
                        daemon=True,
                    ),
                    threading.Thread(
                        target=_drain_bounded,
                        args=(proc.stderr, MAX_OUTPUT, stderr_sink),
                        daemon=True,
                    ),
                ]
                for reader in readers:
                    reader.start()
                # Keep the lease alive for runs longer than the lease
                # cap.  A transient heartbeat failure (lock contention,
                # a lost renewal race) retries with backoff instead of
                # silently letting the lease expire under a live run;
                # only a definitively inactive attempt stops it.
                stop_heartbeat = threading.Event()

                def _renew_lease():
                    delay = 5.0
                    while not stop_heartbeat.wait(delay):
                        try:
                            with factory() as hb_db:
                                heartbeat(claimed["attempt_id"], fenced, actor, hb_db)
                            delay = 5.0
                        except HTTPException as exc:
                            if exc.detail in (
                                "attempt_not_active",
                                "lease_deadline_exceeded",
                                "lease_expired",
                                "stale_fencing_token",
                            ):
                                return
                            delay = min(delay * 2, 5.0) if delay < 5.0 else 1.0
                        except Exception:
                            delay = 1.0

                heartbeat_thread = threading.Thread(target=_renew_lease, daemon=True)
                heartbeat_thread.start()

                def _cancel_landed() -> bool:
                    try:
                        db.expire_all()
                        fresh = get_execution(db, eid)
                        landed = bool(
                            fresh.cancel_requested
                            or fresh.status != "running"
                            or fresh.current_attempt_id != claimed["attempt_id"]
                        )
                        db.rollback()
                        return landed
                    except Exception:
                        db.rollback()
                        return False

                # A cancel that landed while Popen was in flight gets
                # the process terminated before the envelope (the work
                # itself) is ever dispatched to it.
                cancelled = _cancel_landed()
                termination_verified = True
                descendant_left_running = False
                if cancelled:
                    termination_verified = _terminate_tree(proc)
                else:
                    try:
                        proc.stdin.write(json.dumps(envelope).encode())
                        proc.stdin.close()
                    except (BrokenPipeError, OSError):
                        pass
                deadline = time.monotonic() + e.timeout_seconds
                timed_out = False
                next_cancel_check = time.monotonic() + 0.25
                while proc.poll() is None:
                    if time.monotonic() >= deadline:
                        timed_out = True
                        termination_verified = _terminate_tree(proc)
                        break
                    if time.monotonic() >= next_cancel_check:
                        next_cancel_check = time.monotonic() + 0.25
                        if _cancel_landed():
                            # Backup termination if the canceller could
                            # not verify/kill (e.g. placeholder wait
                            # timed out): the supervisor still stops it.
                            cancelled = True
                            termination_verified = _terminate_tree(proc)
                            break
                    time.sleep(0.02)
                # However the leader ended -- timeout, cancel, or its
                # own exit -- no terminal result may publish while a
                # descendant is still working.  A leader that exits
                # leaving a descendant behind gets the same graceful-
                # then-force termination, and that anomaly is recorded
                # instead of a clean success.
                if proc.containment_empty() is not True:
                    left_running = not timed_out and not cancelled
                    termination_verified = _terminate_tree(proc)
                    descendant_left_running = left_running and termination_verified
                exit_code = proc.returncode
                if not termination_verified or proc.poll() is None:
                    # Termination could not be verified for the whole
                    # containment: work may still be live even if the
                    # leader is dead. Quarantine as unknown instead of
                    # publishing a terminal timed_out/cancelled/failed
                    # that invites a retry alongside it.
                    stop_heartbeat.set()
                    heartbeat_thread.join(timeout=5)
                    db.expire_all()
                    gated = _conditional(
                        db,
                        Execution,
                        (
                            Execution.id == eid,
                            Execution.status == "running",
                            Execution.current_attempt_id == claimed["attempt_id"],
                        ),
                        {
                            "status": "unknown",
                            "version": Execution.version + 1,
                            "updated_at": now(),
                        },
                    )
                    if gated:
                        attempt_row = db.get(ExecutionAttempt, claimed["attempt_id"])
                        if attempt_row is not None and attempt_row.status not in TERMINAL_ATTEMPT:
                            if attempt_row.status == "running":
                                _attempt_transition(db, attempt_row, "cancelling")
                                db.expire_all()
                                attempt_row = db.get(ExecutionAttempt, claimed["attempt_id"])
                            _attempt_transition(
                                db,
                                attempt_row,
                                "unknown",
                                ended_at=now(),
                                error_class="termination_unverified",
                            )
                        audit(db, "ExecutionUnknown", "execution", eid, actor)
                        db.commit()
                    else:
                        db.rollback()
                    db.expire_all()
                    return {
                        **execution_out(get_execution(db, eid)),
                        "duration_seconds": time.monotonic() - started,
                    }
                stop_heartbeat.set()
                heartbeat_thread.join(timeout=5)
                for reader in readers:
                    reader.join(timeout=5)
                # Entry stays registered until publish/cancel settles:
                # a cancel in that window still finds the (ended) proc
                # and verifies termination instead of going unknown.
                if timed_out:
                    outcome, error_class = "timed_out", "timed_out"
                    if exit_code == 0:
                        exit_code = None  # killed at deadline; 0 contradicts
                    output = sanitize(stderr_sink.get("data", b"").decode("utf-8", "replace"))
                else:
                    raw = stdout_sink.get("data", b"").decode("utf-8", "replace")
                    try:
                        result = json.loads(raw) if raw.strip() else {}
                    except json.JSONDecodeError:
                        result = {}
                    if not isinstance(result, dict):
                        result = {}
                    stderr_text = stderr_sink.get("data", b"").decode("utf-8", "replace")
                    output = sanitize(str(result.get("output", "")) or stderr_text)
                    ok = result.get("ok") is True and exit_code == 0
                    outcome = "succeeded" if ok else "failed"
                    raw_error = str(result.get("error_class", "runner_failed"))
                    error_class = (
                        ""
                        if ok
                        else raw_error
                        if re.fullmatch(r"[a-z0-9_]{1,50}", raw_error)
                        else "runner_failed"
                    )
                    if not ok and not error_class:
                        error_class = "runner_failed"
                    if outcome == "failed" and exit_code == 0:
                        # Process claimed success by exit but failure by
                        # result (or artifact failure below): the exit
                        # code no longer describes the attempt outcome.
                        exit_code = None
                    if descendant_left_running and outcome == "succeeded":
                        # Leader claimed success but left a descendant
                        # running that had to be terminated: not a
                        # clean success, and no artifact publishes.
                        outcome, error_class, exit_code = (
                            "failed",
                            "descendant_left_running",
                            None,
                        )
                    artifact_text = result.get("artifact_text")
                    if ok and outcome == "succeeded" and isinstance(artifact_text, str):
                        try:
                            artifact = _publish_artifact_file(
                                Path(claimed["workspace"]),
                                claimed["attempt_id"],
                                artifact_text,
                            )
                        except (OSError, ValueError):
                            # Artifact failure publishes a failure; the
                            # attempt never hangs in running.
                            outcome, error_class, artifact = (
                                "failed",
                                "artifact_failed",
                                None,
                            )
                            exit_code = None
            db.expire_all()
            current = get_execution(db, eid)
            if current.cancel_requested or current.status in (
                "cancelled",
                "unknown",
            ):
                # Cancel owns finalization; wait briefly for it to land.
                for _ in range(100):
                    if current.status != "running":
                        break
                    time.sleep(0.05)
                    db.expire_all()
                    current = get_execution(db, eid)
                return {
                    **execution_out(current),
                    "duration_seconds": time.monotonic() - started,
                }
            try:
                published = publish_result(
                    claimed["attempt_id"],
                    ResultIn(
                        runner_id=claimed["runner_id"],
                        runner_token=claimed["runner_token"],
                        fencing_token=claimed["fencing_token"],
                        outcome=outcome,
                        exit_code=exit_code,
                        output=output,
                        error_class=error_class,
                    ),
                    actor,
                    db,
                    artifact=artifact,
                )
            except HTTPException as exc:
                if exc.status_code != 409:
                    raise
                db.expire_all()
                settled = get_execution(db, eid)
                if settled.status in TERMINAL_EXECUTION or settled.status in (
                    "awaiting_review",
                    "unknown",
                ):
                    # A race legitimately settled it (cancel/publish).
                    return {
                        **execution_out(settled),
                        "duration_seconds": time.monotonic() - started,
                    }
                # Publish failed and nothing settled the execution
                # (lease/deadline/state conflict): surface the 409
                # instead of masking it as a successful running result.
                raise
            db.expire_all()
            return {
                **execution_out(get_execution(db, eid)),
                "attempt": published,
                "duration_seconds": time.monotonic() - started,
            }
        finally:
            if entry.proc is not None:
                entry.proc.close()
            _pop_local(eid, entry)  # only our own entry, never a successor's
            run_semaphore.release()

    @app.get("/api/v1/attempts/{aid}/artifacts", dependencies=[Depends(auth)])
    def list_artifacts(
        aid: str,
        limit: int = Query(50, ge=1, le=100),
        offset: int = Query(0, ge=0),
        db: Session = Depends(get_db),
    ):
        attempt = db.get(ExecutionAttempt, aid)
        if not attempt:
            raise HTTPException(404, "attempt_not_found")
        total = (
            db.scalar(select(func.count()).select_from(Artifact).where(Artifact.attempt_id == aid))
            or 0
        )
        rows = db.scalars(
            select(Artifact)
            .where(Artifact.attempt_id == aid)
            .order_by(Artifact.created_at, Artifact.id)
            .limit(limit)
            .offset(offset)
        ).all()
        workspace = Path(attempt.workspace).resolve() if attempt.workspace else None
        out = []
        for a in rows:
            p = Path(a.path)
            integrity = False
            # Re-verify containment before reading: a swapped symlink or
            # an oversized file is an integrity failure, not a read.
            if (
                workspace is not None
                and not p.is_symlink()
                and p.resolve().parent.parent == workspace
                and p.is_file()
                and p.stat().st_size <= MAX_ARTIFACT
            ):
                integrity = hashlib.sha256(p.read_bytes()).hexdigest() == a.sha256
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
        return {
            "items": out,
            "total": total,
            "limit": limit,
            "offset": offset,
            "next_offset": offset + limit if offset + limit < total else None,
        }

    @app.post("/api/v1/executions/{eid}/review")
    def review(eid: str, body: ReviewIn, actor: str = Depends(auth), db: Session = Depends(get_db)):
        if actor != "owner":
            raise HTTPException(403, "owner_review_required")
        e = get_execution(db, eid)
        if body.decision not in EXEC_TRANSITIONS.get(e.status, set()):
            raise HTTPException(422, f"invalid_transition:{e.status}->{body.decision}")
        moved = _conditional(
            db,
            Execution,
            (Execution.id == eid, Execution.status == e.status),
            {"status": body.decision, "version": Execution.version + 1, "updated_at": now()},
        )
        if moved == 0:
            db.rollback()
            raise HTTPException(409, "state_conflict")
        audit(
            db,
            "ExecutionReviewed",
            "execution",
            eid,
            actor,
            {"from": e.status, "to": body.decision},
        )
        db.commit()
        db.expire_all()
        return execution_out(get_execution(db, eid))

    @app.post("/api/v1/executions/{eid}/retry")
    def retry(
        eid: str,
        body: RetryIn | None = None,
        actor: str = Depends(auth),
        db: Session = Depends(get_db),
    ):
        e = get_execution(db, eid)
        if "queued" not in EXEC_TRANSITIONS.get(e.status, set()):
            raise HTTPException(422, f"invalid_transition:{e.status}->queued")
        if e.status == "unknown":
            # Quarantine: an unknown outcome may have taken effect, so
            # retrying needs the owner explicitly accepting that risk.
            if actor != "owner":
                raise HTTPException(403, "unknown_retry_owner_required")
            if not body or not body.confirm_unknown_risk:
                raise HTTPException(422, "unknown_retry_confirmation_required")
        attempt_count = (
            db.scalar(
                select(func.count())
                .select_from(ExecutionAttempt)
                .where(ExecutionAttempt.execution_id == eid)
            )
            or 0
        )
        if attempt_count >= (e.max_attempts or MAX_ATTEMPTS):
            raise HTTPException(409, "max_attempts_exceeded")
        if e.cancel_requested and e.status != "unknown":
            # A persisted cancel intent is not silently cleared by a
            # retry.  Unknown is the exception: the owner's explicit
            # risk confirmation above is the deliberate override.
            raise HTTPException(409, "cancel_requested")
        check_task_project(db, e.task_id)
        # Approval window is re-checked at retry as well as at every
        # claim: an expired/revoked approval authorizes no new attempt.
        check_execution_approval(db, e)
        observed_status = e.status
        observed_cancel = e.cancel_requested
        # failed/interrupted/unknown -> queued -> authorized as one
        # conditional update pinned to the observed source state.
        moved = _conditional(
            db,
            Execution,
            (
                Execution.id == eid,
                Execution.status == observed_status,
                Execution.cancel_requested == observed_cancel,
            ),
            {
                "status": "authorized",
                "cancel_requested": 0,
                "current_attempt_id": None,
                "version": Execution.version + 1,
                "updated_at": now(),
            },
        )
        if moved == 0:
            db.rollback()
            raise HTTPException(409, "state_conflict")
        audit(
            db,
            "ExecutionRetried",
            "execution",
            eid,
            actor,
            {"from": observed_status, "attempts_used": attempt_count},
        )
        db.commit()
        db.expire_all()
        return execution_out(get_execution(db, eid))

    @app.post("/api/v1/executions/recover")
    def recover(actor: str = Depends(auth), db: Session = Depends(get_db)):
        return _recover_expired(db, actor)

    def _recover_expired(db: Session, actor: str) -> dict:
        """Deterministic reconciliation of expired active leases (and
        lease-less non-terminal attempts).  Never auto-retried, history
        preserved, every hop conditional with rowcount checked, and a
        lost race redrives on fresh state.

        An attempt that never started (created/preparing/starting)
        with no cancel intent is ``interrupted``: its runner cannot
        pass the start gate on an expired lease.  Anything possibly
        live -- a running/cancelling attempt, a live local proc, or a
        persisted cancel intent whose termination was never verified
        -- is ``unknown``, quarantined behind owner-confirmed retry,
        never silently retryable as interrupted.
        """
        leases = db.scalars(
            select(Lease).where(Lease.state == "active", Lease.expires_at <= now())
        ).all()
        orphan_attempts = db.scalars(
            select(ExecutionAttempt)
            .outerjoin(Lease, Lease.attempt_id == ExecutionAttempt.id)
            .where(
                ExecutionAttempt.status.not_in(tuple(TERMINAL_ATTEMPT)),
                Lease.id.is_(None),
            )
        ).all()
        work: list[tuple[str, str | None]] = []
        seen: set[str] = set()
        for lease in leases:
            if lease.attempt_id not in seen:
                seen.add(lease.attempt_id)
                work.append((lease.attempt_id, lease.id))
        for attempt in orphan_attempts:
            if attempt.id not in seen:
                seen.add(attempt.id)
                work.append((attempt.id, None))
        db.rollback()  # snapshot only; each item re-reads fresh below
        recovered = []
        for attempt_id, lease_id in work:
            for _ in range(3):
                db.expire_all()
                attempt = db.get(ExecutionAttempt, attempt_id)
                if attempt is None:
                    db.rollback()
                    break
                lease = db.get(Lease, lease_id) if lease_id else None
                if lease is None:
                    lease = db.scalar(select(Lease).where(Lease.attempt_id == attempt_id))
                if attempt.status in TERMINAL_ATTEMPT:
                    # Only the stale lease row is reconciled; a settled
                    # attempt/execution is never rewritten by recovery.
                    if lease is not None and lease.state == "active":
                        _conditional(
                            db,
                            Lease,
                            (
                                Lease.id == lease.id,
                                Lease.state == "active",
                                Lease.expires_at <= now(),
                            ),
                            {"state": "expired", "version": Lease.version + 1},
                        )
                        db.commit()
                    else:
                        db.rollback()
                    break
                e = db.get(Execution, attempt.execution_id)
                if e is None or e.status != "running" or e.current_attempt_id != attempt.id:
                    db.rollback()
                    break  # settled/superseded: not recovery's to rewrite
                if lease is not None and (
                    lease.state != "active" or _aware(lease.expires_at) > now()
                ):
                    db.rollback()
                    break  # renewed/released meanwhile: still authoritative
                local_live = any(
                    entry.attempt_id == attempt.id
                    and (
                        not entry.resolved.is_set()
                        or (entry.proc is not None and entry.proc.poll() is None)
                    )
                    for entry in _local_entries(e.id)
                )
                # An external runner in preparing/starting may already
                # have done the work without calling start; only a
                # local entry proves it never spawned. Created (never
                # claimed into preparation) is safely interrupted.
                external_unproven = attempt.status in ("preparing", "starting") and not any(
                    entry.attempt_id == attempt.id for entry in _local_entries(e.id)
                )
                possibly_live = (
                    attempt.status in ("running", "cancelling") or local_live or external_unproven
                )
                if e.cancel_requested:
                    final, reason = "unknown", "cancel_intent_unverified"
                elif possibly_live:
                    final, reason = "unknown", "possibly_live"
                else:
                    final, reason = "interrupted", "lease_expired_not_started"
                observed_cancel = e.cancel_requested
                execution_id = e.id
                retry = False
                with db.begin_nested() as savepoint:
                    moved = _conditional(
                        db,
                        Execution,
                        (
                            Execution.id == execution_id,
                            Execution.status == "running",
                            Execution.current_attempt_id == attempt.id,
                            Execution.cancel_requested == observed_cancel,
                        ),
                        {
                            "status": final,
                            "version": Execution.version + 1,
                            "updated_at": now(),
                        },
                    )
                    if moved == 0:
                        retry = True
                    elif not _attempt_transition(
                        db,
                        attempt,
                        final,
                        ended_at=now(),
                        error_class=(
                            "lease_expired" if final == "interrupted" else "termination_unverified"
                        ),
                    ):
                        retry = True
                    elif (
                        lease is not None
                        and _conditional(
                            db,
                            Lease,
                            (
                                Lease.id == lease.id,
                                Lease.state == "active",
                                Lease.expires_at <= now(),
                            ),
                            {"state": "expired", "version": Lease.version + 1},
                        )
                        == 0
                    ):
                        # Lease was renewed under us: the runner is
                        # still authoritative, undo everything.
                        retry = True
                    else:
                        _add_actual_cost(db, execution_id, attempt, final)
                        audit(
                            db,
                            "ExecutionRecovered",
                            "execution",
                            execution_id,
                            actor,
                            {
                                "attempt": attempt.id,
                                "decision": f"{final}_no_auto_retry",
                                "reason": reason,
                            },
                        )
                    if retry:
                        savepoint.rollback()
                if retry:
                    db.rollback()  # end snapshot; redrive on fresh state
                    continue
                db.commit()
                recovered.append(execution_id)
                break
        return {"recovered": recovered}

    @app.get("/api/v1/executions/{eid}/timeline", dependencies=[Depends(auth)])
    def timeline(
        eid: str,
        limit: int = Query(50, ge=1, le=100),
        offset: int = Query(0, ge=0, le=1_000_000),
        db: Session = Depends(get_db),
    ):
        from app.control_plane import Audit

        get_execution(db, eid)
        attempt_ids = [
            a.id
            for a in db.scalars(
                select(ExecutionAttempt).where(ExecutionAttempt.execution_id == eid)
            ).all()
        ]
        condition = (Audit.entity_id == eid) | (Audit.entity_id.in_(attempt_ids or ["-"]))
        total = db.scalar(select(func.count()).select_from(Audit).where(condition)) or 0
        rows = db.scalars(
            select(Audit)
            .where(condition)
            # seq is the ordering authority: created_at ties and
            # random UUID ids cannot order same-tick events.
            .order_by(Audit.seq)
            .limit(limit)
            .offset(offset)
        ).all()
        return {
            "items": [
                {
                    "seq": r.seq,
                    "event_type": r.event_type,
                    "entity_type": r.entity_type,
                    "entity_id": r.entity_id,
                    "actor": r.actor,
                    "detail": r.detail,
                    "created_at": r.created_at.isoformat(),
                }
                for r in rows
            ],
            "total": total,
            "limit": limit,
            "offset": offset,
            "next_offset": offset + limit if offset + limit < total else None,
        }

    # Startup reconciliation: expired-lease executions left by a crashed
    # sidecar are settled deterministically at boot, not left running
    # until someone discovers the recover endpoint.
    with factory() as _startup_db:
        _recover_expired(_startup_db, "system")
