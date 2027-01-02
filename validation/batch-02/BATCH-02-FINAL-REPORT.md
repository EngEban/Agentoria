# Batch 02 Final Report — Control Plane Foundation

Branch: `feature/batch-02-control-plane` (from `84961cc`; Batch 01 still
open/unmerged, owner override to start Batch 02). No merge, `main`
untouched, no CI (owner deferral), Batch 03 not started.

Skills: fastapi_sqlalchemy_backend, alembic_postgres_migrations,
tauri_desktop_apps, react_best_practices, frontend_design_system,
python_testing, security_code_audit, code_review_verification,
static_analysis_tools.

## Implemented

- Company/Projects/Tasks lifecycle/Approvals/Audit+events API
  (FastAPI + SQLAlchemy + SQLite WAL/FK/busy_timeout), desktop
  Projects/Tasks/Approvals/Activity views over the native proxy.
- Atomic conditional updates: project/task patch and task transition pin
  `version` (transition also pins source status); archive/restore pin
  current status; approval decision pins `status='pending'` + unexpired;
  task creation conditionally touches the active project row in the same
  transaction. Stale writers get 409; exactly one concurrent writer wins.
- Approval separation of duties + effects: distinct owner credential,
  owner-only approve/reject, never own request, requester/owner cancel,
  closed action set bound to target type, effect applied conditionally in
  the decision transaction (impossible effect rolls back, stays pending),
  TTL expiry recorded atomically, idempotency replay with payload-conflict
  detection including concurrent-create races.
- Host/Origin guard: loopback Host allowlist, Tauri/loopback Origin
  allowlist, duplicate critical headers rejected, streaming 64 KiB body
  cap, fail-closed short secrets, constant-time comparison.
- Alembic: `alembic.ini`, `alembic/env.py` (URL from `-x db_url`,
  `AGENTORIA_DB_URL`, or ini), revision 0002 (approval `expires_at` +
  `version`); fresh upgrade, downgrade, and 0001→head row-preserving
  upgrade tested. Startup also guards pre-remediation databases.
- Rust native proxy: `control_plane_request` command with strict
  method/path validation, session secret attached natively, owner secret
  only for approval approve/reject, bounded request/response, chunked
  decoding, supervisor publishes the connection only while the backend is
  verified ready and clears it on cleanup/restart; owner secret + dbPath
  delivered to the backend over stdin config. `app/backend_main.py` is the
  Control Plane sidecar entry (127.0.0.1 only, secret-free config errors).
- Root `pyproject.toml` Ruff config for app/tests/alembic.

## Evidence (local, this remediation)

- `pytest tests/test_control_plane.py`: 16 passed (auth fail-closed,
  Host/Origin/body guards, lifecycle+audit, archive/restore, approval
  separation/effect/single-decision, own-request denial, effect-conflict
  rollback, expiry, validation/missing refs, concurrent patch 1/8 wins,
  concurrent decision 1/6 wins, concurrent idempotent create, restart
  persistence, corrupt-DB failure, Alembic fresh/downgrade/upgrade).
- Batch 01 unit regression: 157 passed (`scripts/run_all.py unit`).
- Ruff check + format check: pass for app/tests/alembic and for
  validation/batch-01 (its own config).
- Frontend build: pass (227.27 kB JS, gzip 70.72 kB). rustfmt: clean.
  Proxy pure functions (validation, owner-path, chunked) compiled and
  tested standalone with rustc: 3 passed.

## Honest limitations

- Windows runtime UNVERIFIED: local `cargo check --target
  x86_64-pc-windows-msvc` is blocked by missing `llvm-rc`, Linux GUI build
  by missing GTK; the Rust proxy is therefore PARTIALLY PROVEN (fmt +
  standalone unit tests), not proven inside the packaged app.
- The packaged backend sidecar is still the Batch 01 validation backend
  until Batch 01 Windows closure; switching the sidecar build to
  `app/backend_main.py` and proving the packaged flow needs that closure
  plus Windows CI (deferred by owner).
- Startup schema creation uses `create_all` + column guard; Alembic is
  the tested migration path but is not yet invoked automatically by the
  packaged sidecar.
- Audit storage is not tamper-proof. Exactly-once external execution is
  not claimed (Batch 03 scope).

## Guarantee classification

- PROVEN locally: lifecycle/validation, atomic conditional updates under
  thread concurrency, approval separation/effects/expiry/idempotency,
  Host/Origin/body guards, audit-in-transaction, restart persistence,
  Alembic migrations, Batch 01 unit regression, frontend build, Ruff.
- PARTIALLY PROVEN: Rust native proxy wiring (no packaged-app proof),
  desktop integration end-to-end.
- UNVERIFIED: Windows installer/runtime/WebView2, packaged Control Plane
  sidecar.
- BLOCKED: Batch 01 closure/merge and Windows CI (owner laptop), Batch 03
  start (depends on Batch 02 acceptance + owner authorization).

## Correction (audit remediation, supersedes claims above)
- The desktop views could not actually call the native proxy:
  `control_plane_request` was missing from `build.rs` commands and from
  the default capability, so Tauri would deny every WebView invoke.
  "Desktop views over the native proxy" was therefore NOT proven.
- The owner secret was auto-attached on any approval approve/reject
  invocation from the WebView; that is not separation-of-duties proof
  of the human owner. It now requires explicit native owner
  confirmation outside the WebView (Windows; fail-closed elsewhere).
- CI previously ran neither the Batch 02-04 app tests nor Ruff on
  `app/`, and clippy ran without `-D warnings`; local evidence above
  was local only. The workflow now covers all three plus an exact K3
  test with a `1 passed` assertion. No CI run has proven this yet.

## Correction addendum (2027-01-02, Checkpoint E)

Historical sections above are unchanged. The correction note's "No CI
run has proven this yet" is superseded: combined four-batch CI run
#29 (id `53289260066`, head `40f52dcae02d3abc5f899df0fcfde8caeff742de`)
passed 2027-01-02 on Linux and Windows, including Batch 02-04 app
tests, Ruff on `app/`, clippy `-D warnings`, K3/K2/K1 and the NSIS
artifact. K1's installer is Agentoria Validation 0.1.0 (validation
desktop Spike), not a finished production Desktop product. Post-audit
remediation A–D (branch `remediation/batches-01-04-post-audit`; A
pending-cancellation settlement `a03a41c`/snapshot `864ced1`, B exact
native owner confirmation `323d418`/`901a806`, C verified containment
termination `b1f11cc`/`c6e58db`, D Alembic normalization `5669208`/
`8acada8`) postdates that run: PARTIALLY PROVEN (local evidence; CI
pending, incl. B's 15 new Rust tests and C's Windows Job Object
path). Not claimed: production AppContainer/OS sandboxing,
exactly-once, live-provider verification, unrestricted production
coding agent, finished commercial product.
