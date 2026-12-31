# Batch 01R.2 — Independent Engineering Audit, Root-Cause Remediation & Verified Delivery

## 1. Baseline
- Repository: EngEban/Agentoria; PR #1 open, unmerged; branch `review/batch-01-remediation`.
- Starting remote: `84bf88cc77426396e9afc5f2776f66ea01b465ad` (local equivalent `43cdcec`).
- `main` untouched at `15b467b`. `docs/FOUNDATION.md` SHA-256 unchanged:
  `15ea6c69481a7660dd8d6f938f5cbe98e15ca3a102b387d7423571d72822a687`.
- Unrelated untracked files (`tsconfig.tsbuildinfo`, `bundle-stage/`) preserved, not included.
- Historical reports/evidence preserved unmodified; this report supersedes their
  guarantee claims where they conflict.

## 2. Scope
All 25 files changed in PR #1 vs main: runner isolation, reliability service,
models, Alembic migrations, model gateway, Python sidecars, local API security,
Linux packaging, validation scripts, evidence/reports. Engineering Excellence
Standard applied; prior "Proven" claims were re-derived, not trusted.

## 3. Audit methodology
Full-diff review plus three independent adversarial audit passes
(isolation/API, reliability/migrations, gateway/packaging), with executable
probes confirming each Critical/High finding before fixing it. Fixes target
root causes; tests assert invariants, including negative/concurrent/retry cases.

## 4. Findings, severity, root cause, fixes

### Critical
1. **Hardlink write destroyed outside files** (`isolation.py`): `_safe_write_bytes`
   opened with `O_TRUNC` *before* the multi-link check, so writing a hardlinked
   workspace file truncated the outside original, then raised. Probe confirmed
   outside content erased. Fix: open without truncation, verify regular file and
   `st_nlink == 1` via `fstat`, only then `ftruncate`. Also `O_NONBLOCK` so
   FIFOs cannot hang reads/writes; 16 MiB per-file / 64 MiB seed caps.

### High
2. **Tool-result identity collision across jobs** (`service.py`): scoped id
   `f"{job}:{key}"` collides (`a:b`+`c` == `a`+`b:c`), replaying another job's
   result. Fix: SHA-256 over JSON length-delimited identity; payload hash over
   canonical JSON; unknown job rejected; size caps.
3. **Refund/adjust retries double-applied**: no idempotency on refund/adjust, so
   a retry after an uncertain outcome refunded/adjusted twice. Fix:
   `idempotency_key` on both, replay returns without re-applying, parameter
   mismatch conflicts. Reserve replay of a settled/released reservation now
   conflicts instead of masquerading as an active hold.
4. **Migration 0002 failed on populated databases**: existing rows got
   `tool_key=''` then the unique constraint collided for any job with >1 tool
   result. Probe confirmed `IntegrityError`. Fix: backfill `tool_key = id`
   (pre-0002 primary key was the tool key) before creating the constraint.
   Populated upgrade + downgrade now tested.
5. **Stale-artifact false PASS in packaging/integration gates**: bundle and
   packaged-backend tests rebuilt only if artifacts were *missing*; frontend
   `dist` was reused. Fix: gates always rebuild from current source
   (`npm ci` + build + PyInstaller); bundle carries `SHA256SUMS`, verified in
   the test with extra/missing/tampered member rejection; second restart is
   health-checked (previously `sleep(1)` only).
6. **Gateway deadline was per-attempt**: primary consumed the full timeout,
   fallback received a fresh one (double latency, potential double charge,
   unknown primary cost lost). Fix: one end-to-end monotonic deadline; fallback
   receives only remaining time; exhausted deadline raises `timeout`.

### Medium
7. **Attempt creation was not atomic**: token incremented and previous attempt
   superseded *before* seeding; a seed failure invalidated a working attempt
   and orphaned the workspace. Fix: seed first, supersede only on success,
   clean up on failure, lock around creation. Excluded symlinks (e.g. `.env`)
   are now skipped by policy instead of aborting seeding. Root/original/
   promotion overlap all rejected. `diff()` now validates the attempt (stale
   attempts could diff). Promotion snapshots content and re-checks the diff,
   so unreviewed changes cannot slip in between diff and promotion.
   `spawn_writer` delay validated (was string-interpolated into code).
8. **Ledger/lease input validation**: `bool` amounts accepted (`True` = 1 cent),
   budget unvalidated, lease TTL/owner/capacity unvalidated, heartbeat with a
   wrong owner destroyed the lease. All fixed with explicit validation;
   wrong-owner heartbeat is rejected without destroying the lease.
9. **Recovery race**: `recover_expired` read-then-wrote via ORM, so a concurrent
   renew could be overwritten. Fix: compare-and-swap on the exact observed
   (token, lease_expires) lease.
10. **Gateway contract hardening**: NaN/inf timeouts, unbounded prompt, context
    limit unenforced, duplicate adapters silently overwriting, unknown provider
    raw `KeyError`, self-fallback, `live=True` mock, prompt echo in structured
    output, usage keyed by provider name, negative/undated prices producing
    "estimated" cost, dead assertion in tests. All fixed; responses validated
    at the gateway boundary (identity, structured type, usage, cost schema);
    estimated cost requires validated prices + currency + price date + source.
11. **Local API hardening**: duplicate critical headers (last-wins), ambiguous
    framing (`Content-Length` + `Transfer-Encoding`), `int()` accepting
    `5_0`/`+5`, no body-read deadline (slow-loris), exposed `/docs`+OpenAPI,
    unbounded task title/extra fields, weak/short session secret and invalid
    port accepted. All fixed; strict content-length grammar, header caps,
    10 s body deadline, docs disabled, secret ≥16 chars, port range checked.
12. **Packaging/reproducibility**: platform/arch/Python version now checked
    before building Linux x86_64 artifacts; symlinked bundle-stage deletion and
    symlinked frontend dist refused; bundle prints SHA-256; `.gitignore` covers
    bundle-stage/tsbuildinfo/`.env.*`/keys/databases; `pydantic` declared;
    `run_all.py` validates its group argument. Transitive dependencies are
    still not hash-locked — documented honestly in requirements, so full
    environment reproducibility is Partially Proven, not Proven.

### Low
13. Evidence logs lacked provenance; new evidence
    (`evidence-remediation-01r2/full-gates.log`) records date, base SHA,
    environment versions, exact commands and results.

## 5. Tests added
- Isolation: hardlink write does not truncate outside file; stale attempt
  cannot diff; failed seed preserves previous attempt; excluded symlink skipped.
- Reliability: ledger retry/type adversarial suite (bool/budget, refund/adjust
  idempotent retry, settled-reserve replay conflict, over-refund), cross-job
  tool-result identity, populated-DB migration upgrade/downgrade, resource
  lease validation/ownership.
- Gateway: adversarial inputs (NaN/inf/bool timeout, unknown provider,
  self-fallback, over-context, duplicate adapters, negative price), end-to-end
  deadline semantics, dead assertion repaired.
- Backend: ambiguous content-length, docs/OpenAPI not exposed.
- Packaging: always-rebuild, SHA256SUMS verification, restart health check.

## 6. Verification evidence
From `validation/batch-01` with the validation venv (Python 3.12.3, Node 24.22.1):
- `python scripts/run_all.py unit` → **59 passed** (was 48).
- `python scripts/run_all.py integration` → **4 passed** (binaries rebuilt).
- `python scripts/run_all.py packaging` → **1 passed** (bundle rebuilt:
  `npm ci`, frontend build, PyInstaller; integrity manifest verified).
- `npm run build` → passed, JS 224.82 kB / gzip 69.94 kB.
- Secret scan of the diff: clean. No binaries/archives committed.
- Full log: `evidence-remediation-01r2/full-gates.log`.

## 7. Guarantee classification
| Guarantee | Classification |
|---|---|
| Linux/POSIX filesystem API operations (dir_fd + O_NOFOLLOW, hardlink-safe) | Proven (within this API) |
| Filesystem isolation vs child processes receiving pathnames | Partially Proven |
| Windows filesystem operations | Unverified |
| OS-level isolation / untrusted code execution | **Blocked** |
| Resource enforcement (OS limits) | **Blocked** (admission accounting Proven) |
| Budget invariants (SQLite, transactional) | Proven |
| Lease ownership / stale-worker rejection (SQLite) | Proven |
| Concurrent idempotency — at-most-once *recording* | Proven |
| At-most-once / exactly-once external execution | **Blocked** / not claimed |
| SQLite | Proven |
| PostgreSQL | Unverified |
| Model gateway contract (mocks only) | Partially Proven; live providers Unverified |
| Local API security (packaged backend) | Proven within spike scope |
| Linux packaging from source | Partially Proven (transitive deps not hash-locked; bundle not bit-reproducible) |
| Windows native packaging | **Blocked** |
| Foundation Validation | **Blocked** pending Windows/native proof |

## 8. Remaining limitations
- No OS sandbox: a child process with user privileges can still access files
  outside its workspace. Pathname-based child execution remains the boundary.
- PostgreSQL locking/migration behavior untested; ledger atomicity is proven
  on SQLite (`BEGIN IMMEDIATE`) only.
- Gateway adapters are mocks; retry/backoff/Retry-After and unknown-cost
  attempt recording are contract requirements for any live adapter, not
  implemented here.
- Bundle is integrity-manifested but not bit-for-bit reproducible
  (PyInstaller/tar metadata); transitive Python deps not hash-locked.

## 9. Final delivery details
One organized commit for all Batch 01R.2 fixes, pushed to
`review/batch-01-remediation`; PR #1 updated, still open and unmerged;
`main` unchanged. No Critical or High finding in scope remains unresolved.

## Addendum — late audit findings (same batch, second commit)
Independent audit passes that completed after the first 01R.2 commit found
additional High defects, fixed and pushed as a second organized commit:
- `reservation_id=None` sentinel collision corrupted global ledger totals
  (release/refund/settle of `None` acted on all reservations). All lifecycle
  ops now require a non-empty string rid.
- Caller could inflate its own budget; a configured store budget now caps
  reserve/settle/adjust regardless of the caller-supplied value.
- Refund/adjust now *require* an idempotency key; empty/non-string keys are
  rejected everywhere (previously raw `IntegrityError`/aliasing).
- Non-SQLite URLs are rejected explicitly: PostgreSQL ledger locking is
  BLOCKED, not silently racy.
- `claim(now=nan)` could steal a live lease; `now` is validated finite and
  the claim CAS checks status eligibility (queued, or running+expired).
- `save_tool_result`: status domain enforced, `request_hash` required,
  optional attempt fencing validated before recording.
- Resource leases: finite-`now` validation; heartbeat never shortens a lease.
- Root ancestor swap (symlinked parent of attempts/promotion/original) escaped
  the fd chain; root identities (dev+inode) are now pinned at construction
  and verified on every operation.
- Secret denylist bypasses (`.envrc`, `.npmrc`, `.git-credentials`,
  `id_ecdsa`, `kubeconfig`, `.kube/`, `.docker/`, `.pypirc`) now excluded;
  exclusion remains defense-in-depth, not a guarantee.
- Backend secret comparison is byte-based (non-ASCII no longer 500s);
  stdin config capped at 64 KiB; secret type validated.
Remaining known limitations (documented, not claimed): reservations have no
TTL/sweeper yet; resource leases are per-process admission accounting;
DB-level check constraints/FKs and reservation ownership fencing are future
hardening; `unknown` tool results have no reconciliation transition yet.
