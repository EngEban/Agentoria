# Batch 03 — Execution Architecture

Owner authorized starting Batch 03 on 2027-01-01 while Batch 01 closure CI
verification is deferred until his laptop is available; Batch 02
(`feature/batch-02-control-plane`, remote `b4cff66`) is the actual base.

## Boundary
Control Plane (FastAPI/SQLite, Batch 02) owns execution authorization, task
association, attempt identity, approval checks, execution state, lease
ownership, result acceptance, cost accounting and audit. The Local Agent
Runner is a separate process (`app/runner_main.py`) that receives one
authorized, bounded execution envelope on stdin, runs a closed-set operation
in a per-attempt workspace, and reports a bounded structured result on
stdout. The Runner holds no database handle, no session/owner secret, and no
network listener; it cannot become a second source of truth. Direct Runner
invocation without a Control-Plane-issued envelope identity is rejected by
envelope validation (operation allowlist, bounded fields, workspace inside
the configured root).

## Domain (separate entities, never one status field)
- `Execution`: logical request (task, operation, status, requester,
  approval ref, correlation id, idempotency key, current attempt).
- `ExecutionAttempt`: one concrete try (number, status, runner, fencing
  token, workspace, exit/error, bounded output, timestamps).
- `RunnerInstance`: registered local runner (identity, version,
  capabilities, health, last seen, shutdown state).
- `Lease`: temporary ownership of an attempt (owner, expiry, renewal,
  monotonic fencing token, state).
- `Artifact`: immutable published output (hash, size, type, safe path).
- `CostRecord`: estimated/reserved/actual/adjusted/refunded/unavailable are
  distinct kinds; no provider cost is invented.

## State machines (centralized, conditional UPDATE, audit in same tx)
Execution: queued -> authorized -> running -> awaiting_review ->
succeeded|failed; queued/authorized/running -> cancelled; running ->
interrupted|unknown; interrupted/unknown -> queued (explicit retry only).
Attempt: created -> preparing -> starting -> running ->
succeeded|failed|cancelled|timed_out|interrupted|unknown; cancelling ->
cancelled|unknown. Invalid transitions are rejected (422); stale writers
lose atomically (409). A process exit code never completes the task;
execution success moves to `awaiting_review`, task completion still needs
the Batch 02 approval path.

## Lease & fencing
Acquisition/renewal/release/expiry are conditional updates. Every
authoritative Runner write (heartbeat, result publication) must present the
current fencing token and owner and an unexpired lease; stale owners are
rejected. A new owner always receives a strictly larger token. Fencing
protects authoritative state only; it does not claim exactly-once external
execution — unknown outcomes stay `unknown` and are never auto-retried.

## Workspace, process, cancellation
One workspace per attempt under a configured root; path traversal and
symlink components are rejected; no writes to the application repository.
Git worktrees may be supported later and are not an OS sandbox; untrusted
code requires the Batch 01 AppContainer mechanism and fails closed without
it (Windows runtime proof still pending CI). Operations are a closed set
(`noop`, `echo`, `sleep`, `fail`) with bounded input/output/time; no
arbitrary shell, no frontend command execution, environment allowlist only.
Cancellation persists intent first, then graceful terminate, bounded wait,
process-tree kill, verification; unverifiable termination stays `unknown`.

## Recovery, observability, cost
Startup reconciliation expires dead leases, marks running attempts
interrupted/unknown, preserves history, never auto-duplicates execution.
Timeline = audit records for the execution/attempt entities; logs bounded
and control-character sanitized; secrets never logged. Duration is measured;
CPU/memory recorded only where measurable, otherwise `unavailable`.
