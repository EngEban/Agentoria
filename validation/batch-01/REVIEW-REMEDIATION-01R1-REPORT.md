# Batch 01R.1 — Recovery Report (reconstructed, NOT the original brief)

The original Batch 01R.1 prompt text was not available in the working
context. This report does **not** claim to reproduce it. It separates:

- **Confirmed requirements** (from the Engineering Excellence Standard and
  the owner's follow-up message): first-principles reassessment, root-cause
  fixes over patches, no OS-isolation claim from filesystem checks, no
  exactly-once claim, budget reservations as financial invariants, resource
  accounting reflecting lifecycle/ownership, idempotency correct under
  genuine concurrency, TOCTOU/symlink-aware filesystem security, explicit
  Proven / Partially Proven / Unverified / Blocked classification.
- **Assumptions** (recovered checkpoint themes, inferred from those
  requirements + PR #1 code inspection; ordering is ours):
  1. Filesystem TOCTOU/symlink hardening.
  2. Budget reservation financial lifecycle.
  3. Resource accounting lifecycle/ownership.
  4. Concurrent idempotency.
  5. OS-isolation honesty / BLOCKED design.

Base: branch `review/batch-01-remediation` @ remote
`bdfa8fdffe9d63fb1556d9ca0503820bce6deb9e` (PR #1, open, unmerged; `main`
untouched at `15b467b`). `docs/FOUNDATION.md` unchanged (SHA-256
`15ea6c69481a7660dd8d6f938f5cbe98e15ca3a102b387d7423571d72822a687`).
Historical reports/evidence unmodified. Owner approved ONE commit+push for all checkpoints on 2026-12-31; gates rerun before commit (see Evidence).

## Checkpoint 1 — Filesystem TOCTOU/symlink (root cause: check-then-use)
01R validated resolved pathnames, then wrote/copied by pathname: a component
swapped for a symlink between check and use would be followed.
Alternatives: (a) re-validate before use — still racy, rejected; (b)
dir_fd-relative opens with O_NOFOLLOW per component — chosen (POSIX);
(c) OS sandbox — correct end state, BLOCKED here (checkpoint 5).
Implemented: fd-relative read/write/unlink/walk for seeding, write, read,
diff, artifact, promotion; multi-link (hardlink) source/destination files
rejected; unsafe components raise IsolationError. Tests: final-symlink
write, hardlinked source, promotion destination symlink component.
Classification: **Proven on POSIX/Linux** for API-mediated file operations;
**Partially Proven** overall (child processes receiving pathnames are not
constrained); **Blocked/Unverified on Windows** (no dir_fd/O_NOFOLLOW path).

## Checkpoint 2 — Budget financial invariants
Root cause: reservations were anonymous kind-totals; no identity, no
settle/release/refund lifecycle, unrestricted `ledger_add` could forge
actual/released entries, negative amounts accepted, refunded kind ignored
by the committed formula. Alternatives: (a) more counters — rejected;
(b) append-only entries with reservation identity + lifecycle API +
transactional invariant — chosen. Implemented: `reservation_id` +
unique `idempotency_key` (migration 0003), reserve/settle/release/refund/
adjust with budget invariant `committed = open holds + actual - refunded +
adjustment <= budget`, informational kinds (estimated/unavailable/
subscription/local_resource) gated and budget-exempt, unavailable amount
must be 0. Tests: lifecycle, idempotent replay/conflict, settle-above-hold
budget, refund bounds, kind gating. Classification: **Proven on SQLite**
(single-writer BEGIN IMMEDIATE); **Unverified on PostgreSQL**.

## Checkpoint 3 — Resource accounting lifecycle/ownership
Root cause: `ResourceManager.active` was a counter no API incremented, so
capacity accounting reflected nothing and could leak/never bind.
Implemented owned expiring leases: acquire/heartbeat/release/context
manager, expiry reclaim, stale-owner heartbeat rejection, capacity
invariant under lock. Tests: expiry/reclaim/ownership/heartbeat extension.
Classification: **Proven** as admission accounting; **Blocked** as OS
resource enforcement (cgroup/Job Object limits not implemented).

## Checkpoint 4 — Concurrent idempotency
Root cause: check-then-insert race in `save_tool_result`; payload hash
ignored the request, so same key + same output for a different request
silently replayed. Implemented insert-first against the unique constraint,
loser re-reads and replays only on identical request+result hash, else
IdempotencyConflict. Test: 8 concurrent writers -> exactly 1 recorded,
7 replayed; different request_hash conflicts. Classification: **Proven**
for at-most-once recording on SQLite; exactly-once external execution
explicitly **not claimed** (crash-after-side-effect remains unknown-state).

## Checkpoint 5 — OS isolation honesty
Added `spikes/runner-isolation/os_isolation.py`: capability report returns
BLOCKED for OS-level isolation and safe untrusted-code execution, with the
required Windows (restricted token/AppContainer, Job Object, ACL workspace,
junction tests) and Linux (namespaces/Landlock+seccomp, cgroup v2, escape
tests) designs. Test asserts BLOCKED, never PASS. Classification:
**Blocked** pending platform implementation + integration tests.
Foundation Validation likewise remains **BLOCKED** pending Windows/native
proof. Live providers NOT RUN; gateway remains mocks.

## Evidence
- `python scripts/run_all.py unit` -> **48 passed** (was 40 unit in 01R;
  +4 isolation, +4 reliability). Log: `evidence-remediation/01r1-unit-tests.log`.
- Pre-commit gates rerun 2026-12-31: `run_all.py all` -> unit 48 +
  integration 4 + packaging 1 passed, exit 0; frontend `npm run build`
  passed (JS 224.82 kB / gzip 69.94 kB). Log:
  `evidence-remediation/01r1-full-gates.log`.
- Changed (uncommitted): isolation.py, test_isolation.py, os_isolation.py
  (new), reliability service.py/models.py/test_reliability.py, migration
  0003 (new), this report, 01r1 unit log. Pre-existing untracked
  `tsconfig.tsbuildinfo` and `bundle-stage/` preserved untouched.
- No secrets, binaries, live/paid provider calls, MVP, or Batch 01B work.

## Approval
Owner approved one commit+push to `review/batch-01-remediation`.
PR #1 must not be merged without owner approval.
