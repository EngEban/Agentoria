# Batch 01R — Independent Review Remediation Report

Base: `15b467b67be4f2fc628d63e12a1d56d1b282a51f` on `main`.
Branch: `review/batch-01-remediation`. Original Batch 01 reports/evidence and
`docs/FOUNDATION.md` were preserved unmodified (SHA-256
`15ea6c69481a7660dd8d6f938f5cbe98e15ca3a102b387d7423571d72822a687`, verified).
This batch remediates validation spikes only. It is NOT MVP implementation.

**Foundation Validation remains BLOCKED pending Windows/native proof**
(native Tauri build/launch, Windows sidecars, NSIS install/uninstall without
manually installed Python, WebView2 variants, Windows Job Object/junction
isolation). No live or paid provider calls were made; gateway adapters are
mocks. No secrets or generated binaries were committed (secret-pattern scan
clean; tracked-file scan found no archives/executables/build output).

## Findings and disposition

### Checkpoint 1 — Runner isolation — PASS (11 tests)
Local `85956137c455808e8f7fca87b35e0df6f40d615b`, remote `8f3841d2caa8d245c5a64264d4c2fc2a97360b78`.
- Global fencing token replaced with per-run fencing: a newer attempt
  invalidates older attempts of the same run only; unrelated runs stay valid.
- Promotion restricted to an explicitly configured promotion root; the caller
  supplies only a relative name. Absolute paths, traversal, overlap with the
  original project/attempt workspace, and symlinked components are rejected.
- Explicit copy policy: `.env*`, credentials, private keys, `.git`, `.ssh`,
  etc. are never seeded; excluded files are recorded on the attempt.
- Symlinks in the source workspace are rejected; diff is computed against
  the seeded baseline and includes deletions; promotion applies deletions.
- Documented in-module: filesystem-level validation, NOT an OS sandbox.
- Tests added: independent concurrent runs, secret-file exclusion, symlink
  source rejection, promote-into-original/outside rejection, deleted files.
- Changed: `spikes/runner-isolation/isolation.py`, `test_isolation.py`.

### Checkpoint 2 — Worker lease and cost ledger — PASS (8 tests)
Local `7325ca7fbf862c67d48c0793b72c2e43155b67c9`, remote `98bbc5239ed4aa6895ed9aa44da135ae29f33594`.
- Expired workers cannot renew or register results/artifacts, even before
  recovery runs; attempt status, worker ownership, fencing token, and lease
  expiry are all validated, with atomic compare-and-swap job updates.
- Attempt status is updated consistently (running/completed/expired) on
  completion, reclaim, and recovery.
- Budget reservation is atomic (write transaction, `BEGIN IMMEDIATE` on
  SQLite): 10 concurrent reservations of 30 against a budget of 100 yield
  exactly 3 successes / 90 reserved.
- Tool-result idempotency keys are scoped per job; conflicting reuse raises
  `IdempotencyConflict` instead of returning another job's result. Alembic
  migration `0002_tool_result_scope` added. Guarantee stated precisely:
  at-most-once recording, not exactly-once external execution.
- Tests added: expired worker before recovery, concurrent reservations,
  scoped keys + conflict.
- Changed: `spikes/reliability/service.py`, `models.py`,
  `test_reliability.py`, `alembic/versions/0002_tool_result_scope.py`.

### Checkpoint 3 — Model gateway contract — PASS (9 tests)
Local `c90fa8f5ca6218b2b6245751c3b9a78ba9413ed9`, remote `b80538855282221873d51ff9d7871db60773d6d7`.
- Request timeout honored (deadline enforced, `kind='timeout'`, retryable).
- Fallback only for retryable/rate-limited failures; non-retryable,
  classification, and unsupported-capability errors surface.
- Tool calling is explicitly unsupported by the mocks
  (`UnsupportedCapability`); metadata now truthfully reports
  `tool_calling=False` for all adapters.
- Cost is `unavailable` when no dated price is configured; `estimated` only
  when an amount is actually computed from configured prices.
- Tests added: timeout + fallback, non-retryable no-fallback, unsupported
  tool calling, estimated-cost-only-with-price.
- Changed: `spikes/model-gateway/gateway.py`, `test_gateway.py`.

### Checkpoint 4 — Local API request limits — PASS (8 backend tests; packaged security in checkpoint 5/6)
Local `ba826fbb089b77d8c8f16ad0d46b4ac16bc77e97`, remote `c633cfee870d6195cd52eae6a994e520526cb5ba`.
- Pure-ASGI guard enforces the 16 KiB body cap while streaming, buffering at
  most cap+1 bytes: chunked/streamed bodies without Content-Length cannot
  bypass it; malformed/negative Content-Length returns 400.
- Host, Origin, loopback, and session authentication checks preserved;
  session secret still delivered via stdin config, never argv/logs/frontend.
- Tests added: oversized chunked body (unit + raw-socket packaged),
  small chunked body accepted, malformed Content-Length (unit + packaged).
- Changed: `spikes/python-sidecars/src/backend.py`,
  `spikes/python-sidecars/tests/test_backend.py`,
  `spikes/local-api-security/test_security.py`.

### Checkpoint 5 — Reproducibility and evidence integrity — PASS (unit 40, integration 4, packaging 1)
Local `b6e2b9bba09b350caca4899517d27ba1c8189043`, remote `90e48abacf090956cc20e3a63ff847e5cd8d55b0`.
- `requirements-validation.txt` pins direct validation dependencies.
- `scripts/build_linux_binaries.py` and `scripts/build_linux_bundle.py`
  build Linux binaries/bundle from source; security and Linux packaging
  tests auto-build prerequisites when missing. No binaries/archives committed.
- `scripts/run_all.py` separates unit / integration / packaging groups;
  `REPRODUCIBILITY.md` documents setup and per-group commands.
- Linux persistence test corrected: it now accurately describes and tests
  filesystem presence of a data file across backend restart, explicitly not
  application-state persistence (the validation backend keeps no state).
- Root `.gitignore` added for venv/node_modules/dist/build/archives/secrets.
- Changed: `.gitignore`, `validation/batch-01/requirements-validation.txt`,
  `REPRODUCIBILITY.md`, `scripts/{build_linux_binaries,build_linux_bundle,run_all}.py`,
  `spikes/local-api-security/test_security.py`,
  `spikes/linux-packaging/test_linux_bundle.py`.

### Checkpoint 6 — Final audit — PASS (this commit)
- Full suite: unit 40 passed, integration 4 passed, packaging 1 passed
  (45 total), frontend production build passed
  (`index-*.js 224.82 kB, gzip 69.94 kB`). Exact commands, environment
  versions, and output: `evidence-remediation/final-audit.log`.
- Windows/native Tauri criteria remain BLOCKED, not PASS. No live/paid
  provider calls. Secret scan clean; no generated binaries tracked;
  `docs/FOUNDATION.md` unchanged (hash above).

## Reproducibility

See `REPRODUCIBILITY.md`: create `.venv`, install
`requirements-validation.txt`, then `.venv/bin/python scripts/run_all.py all`
from `validation/batch-01/`; frontend via `npm ci && npm run build` in
`spikes/desktop-shell/`.

## Remaining limitations

- Foundation Validation BLOCKED pending Windows/native proof (above).
- Runner isolation is filesystem-level only, not an OS sandbox.
- Gateway adapters are mocks; live Ollama/Gemini/Grok NOT RUN.
- Ledger atomicity proven on SQLite; PostgreSQL behavior untested.
- Linux bundle is minimal feasibility only, not AppImage/DEB/RPM release.
