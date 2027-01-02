# Batch 03 Final Report — Execution Plane

Branch: `feature/batch-03-execution-plane` (from Batch 02 actual state;
owner explicitly overrode Batch 01/02 closure gates; CI deferred to laptop).
No merge, `main` untouched.

## Delivered (Phases 0–14)
Architecture + implementation plan docs; separate Execution/Attempt/Runner/
Lease/Artifact/CostRecord entities + Alembic `0003_execution_plane`;
centralized transition maps with review (`awaiting_review->succeeded/failed`)
and explicit retry endpoints; authorization from ready/in-progress tasks,
approval validation (status/target/type/expiry) when supplied, idempotency;
atomic claim race gate, durable leases, monotonic fencing, heartbeat,
stale-owner rejection; separate Runner process with bounded envelope,
closed operations (`noop/echo/sleep/fail`), env allowlist, workspace-root
containment + `O_NOFOLLOW` write; per-attempt workspaces; supervised run
with timeout, process-tree termination, persisted cancel intent, honest
`unknown` when termination is unverifiable; fenced result publication
(success -> `awaiting_review`, never auto-completes task), atomic artifact
publish with SHA-256 + integrity check; estimated vs actual cost records
(CPU/memory honestly `unavailable`); recovery endpoint expiring dead
leases to `interrupted` with no auto-retry; timeline/observability
endpoints; desktop Executions view (list + cancel) via native proxy.

## Evidence
- `pytest tests/` : 23 passed (16 Batch 02 + 7 Batch 03: authorization/
  idempotency, run+artifact+cost+timeline, claim race 1/4 + fencing,
  fail/timeout, cancel during sleep + repeat, recovery, envelope security).
- Ruff check + format: pass. Frontend build: pass (227.71 kB).

## Three independent reviews + dispositions
Pass 1 correctness/concurrency, Pass 2 security, Pass 3 architecture/
acceptance. Fixed after reviews: lease >= timeout+120 (long-run publish
failure), cancel of external/running-without-process -> `unknown`, cancel
no longer flips `awaiting_review`/`unknown`, publish rejects after cancel
intent/non-running, approval expiry/target-type checks, Runner workspace
root containment + empty-workspace rejection + envelope type validation +
`O_NOFOLLOW`, runner-registration race, review/retry endpoints.
Remaining known limitations (honest): envelope is not HMAC-signed (root
containment mitigates; signing is the next hardening step), approval is
optional for closed-set local operations and not single-use consumed,
fencing token is monotonic but predictable and session-authenticated (not
per-runner credential), Alembic 0003 lacks FK/index parity with models,
recovery is endpoint-triggered not startup-automatic, no concurrency cap,
Windows/AppContainer runtime UNVERIFIED pending CI on owner's laptop.

## Classifications
PROVEN (local): claim race, fencing rejection, authorization/idempotency,
supervised run/timeout/cancel, artifact integrity, recovery, cost kinds.
PARTIALLY PROVEN: envelope/workspace security, cancellation verification.
UNVERIFIED: Windows runtime, AppContainer, packaged sidecar flow.
BLOCKED: Batch 01 CI closure (laptop), exactly-once external execution.

## Correction (audit remediation, supersedes claims above)
- The desktop Executions view used the same native proxy command that
  was missing from `build.rs`/capabilities, so it would have been
  denied at runtime; desktop integration was not proven end-to-end.
  Fixed in code; packaged Windows proof still pending CI.
- CI previously did not run the Batch 02-04 app tests or Ruff on
  `app/`; evidence above was local only. Workflow now covers them.
