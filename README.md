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
- The Windows AppContainer boundary (per-workload profile/SID, ACL
  grants revoked and profile deleted on completion, zero
  capabilities, job limits, enforced timeout) is proven as a spike by
  the K3 adversarial matrix on Windows CI, but it is NOT yet
  integrated into the production runner/execution spawn path, which
  currently relies on Job Object containment and the closed operation
  set. Do not read AppContainer proof as production workload
  isolation until that integration lands.
- No exactly-once external execution claim: tool intent is recorded
  before side effects (`unknown`), completion/reconciliation after.

## Status

Batches 01-04 are implemented, unmerged; nothing is merged to `main`.
The combined four-batch CI run **passed** on 2027-01-02: run #29
(id `53289260066`) at head `40f52dcae02d3abc5f899df0fcfde8caeff742de`
— Linux and Windows jobs green, including K3 (AppContainer adversarial
matrix, exact 1 passed), K2 (WebView2 presence gate), K1 (installer
lifecycle) and the NSIS installer artifact upload. (An earlier draft of
this section said the combined run was still pending workflow upload;
that was true when written and is superseded by this paragraph.)

Post-audit remediation (Checkpoints A-D, branch
`remediation/batches-01-04-post-audit`, local commits `a03a41c`,
`323d418`, `b1f11cc`, `5669208`; pushed snapshots `864ced1`, `901a806`,
`c6e58db`, `8acada8`) fixed four specific defects found after Audit 3:
pending-cancellation settlement (A), exact native owner confirmation
for agent tool approvals (B), verified whole-containment termination
including the Windows Job Object path (C), and deterministic Alembic
step-number normalization with forward repair `0009` (D). These fixes
have local test evidence but have **not** yet been proven in CI; the
green run above predates them and does not cover them.

Honest classification (2027-01-02, Checkpoint E):

- **PROVEN**: combined Linux+Windows CI at `40f52dc` (app tests,
  Batch 01 unit/integration/packaging, Ruff, frontend build,
  rustfmt/clippy `-D warnings`, exact Rust count then 18/1, K3, K2,
  K1, NSIS artifact). K1's proven installer is **Agentoria Validation
  0.1.0**, the validation desktop Spike
  (`validation/batch-01/spikes/desktop-shell`) — Windows CI packaging
  success is not a finished production Desktop product.
- **PARTIALLY PROVEN**: Checkpoints A-D (implemented + locally tested;
  Windows Job Object termination in C and the 15 new Rust tests in B
  await CI proof); AppContainer boundary (proven as a spike by K3,
  not integrated into the production spawn path).
- **UNVERIFIED**: live provider behavior (Gemini/Grok/Ollama),
  WebView2 missing-runtime behavior on a clean machine, A-D in CI.
- **BLOCKED**: workflow-file updates reach GitHub only via the owner's
  browser upload (the connector cannot push workflow files); PR #1
  fast-forward sync via connector.
- **NOT IMPLEMENTED**: production AppContainer/OS sandboxing for
  production execution, exactly-once external execution, live-provider
  verification, unrestricted production coding agent, a finished
  commercial product. None of these is claimed.

See `validation/batch-0*/BATCH-*-FINAL-REPORT.md` and
`validation/ADVERSARIAL-AUDIT-3-BATCH01-04.md` (including dated
correction addenda) for the full evidence trail; historical sections
describe the state at their date and are superseded only where an
addendum says so.
