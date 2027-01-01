# Agentoria

Local-first desktop application: a virtual software company of
specialized AI agents, built in batches. Desktop-first, English-primary,
local-first; Android last, SaaS only a possible future.

## Layout

- `app/` — Control Plane (Batch 02), Execution Plane (Batch 03),
  Agent Runtime / model gateway (Batch 04). FastAPI + SQLAlchemy +
  SQLite; deterministic state, no LLM decides state.
- `tests/` — Batch 02-04 app tests.
- `validation/batch-01/` — Batch 01 foundation validation spikes
  (Tauri desktop shell, sidecars, runner isolation/AppContainer,
  reliability/fencing, model gateway) with their tests and reports.
- `docs/roadmap/` — per-batch architecture and implementation plans.
- `.github/workflows/validation.yml` — validation workflow (Linux +
  Windows): Batch 01 unit/integration/packaging, Batch 02-04 app
  tests, Ruff on `app/` and `validation/batch-01`, frontend build,
  rustfmt/clippy (`-D warnings`), Tauri NSIS build, exact K3
  AppContainer adversarial test, installer lifecycle.

## Security posture (honest limits)

- Backend binds loopback only; session/owner secrets are delivered to
  the sidecar over stdin, never reach the WebView, argv, or logs.
- Approval decisions require explicit native owner confirmation
  outside the WebView before the owner secret is attached (Windows;
  fail-closed on platforms without a native dialog yet).
- Untrusted workloads require the Windows AppContainer boundary
  (per-workload profile/SID, ACL grants revoked and profile deleted
  on completion, zero capabilities, job limits, enforced timeout)
  and are refused elsewhere. Windows runtime proof is pending CI on
  the owner's laptop; compilation alone is not claimed as proof.
- No exactly-once external execution claim: tool intent is recorded
  before side effects (`unknown`), completion/reconciliation after.

## Status

Batches 01-04 are implemented on feature branches, unmerged; Batch 01
closure/Windows CI is deferred until the owner's laptop is available.
See `validation/batch-0*/BATCH-*-FINAL-REPORT.md` (including audit
correction notes) for proven / partially proven / unverified items.
