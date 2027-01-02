# Adversarial Audit 3 — Batches 01–04 (2027-01-02)

Scope: fresh-eyes line-by-line review of everything built in Batches
01–04 at local HEAD `c78cdb0` (branch `feature/batch-04-agent-runtime`),
after audits 1–2. Four parallel read-only auditors (Batch 01+workflow,
Batch 02, Batch 03, Batch 04); every claim verified by the coordinator
before fixing. Root-cause fixes only; no test weakening (two test
expectations were corrected where the old expectation encoded the
defect, with rationale in the test).

Skills used: `autonomous_repo_programs`, `security_code_audit`,
`code_review_verification`, `github_actions_engineering`,
`windows_sandbox_installer_audit`, plus FastAPI/SQLAlchemy, Alembic,
Python testing, Tauri, React, static-analysis skills matched by search.

## Deterministic next-CI failures found and fixed (workflow, local only)

1. Rust exact-count demanded 17 passed/1 filtered; actual Windows count
   is 18 passed/1 filtered (11 main + 8 isolation − 1 skipped K3).
2. `tests/test_agent_runtime.py` was unformatted at `c78cdb0`; the Linux
   Ruff format step would have failed before any test ran.
3. K3→K2→K1→installer-upload ordering masked gates: a K3 failure
   skipped K2/K1/upload. All four now run `if: !cancelled()` and fail
   the job on their own result.
4. K2 WebView2 absence only warned; now fails the gate (missing-runtime
   clean-machine behavior remains UNVERIFIED).
5. No frozen `-m app.runner_main` envelope smoke existed — the exact
   production spawn shape was untested frozen. Added pwsh envelope
   smoke (echo round-trip, workspace `<root>/<eid>/<attempt>`).
6. Installer selection was first-match; now exactly-one is required in
   both the Tauri build step and K1.
7. K1 selected the first same-name backend process — PyInstaller
   onefile bootloader vs child made this a flake (bootloader has no
   listening socket). K1 now selects by listening socket joined to an
   install-dir process, asserts graceful close (force-kill no longer
   passes), asserts sidecars removed too, and asserts the real
   `agentoria.db` survives uninstall, not only a canary file.

The workflow file remains untracked locally (`.github/workflows/validation.yml`,
including the earlier absolute PyInstaller paths). It cannot be pushed
via the GitHub connector; upload from the owner's laptop browser to
`feature/batch-04-agent-runtime`, then rerun Draft PR #3 CI. CI has NOT
been rerun; combined four-batch green is NOT claimed.

## Batch 04 (Agent Runtime / Model Gateway) — confirmed defects fixed

- Redaction/classification bypass: camelCase/digit-suffixed secret keys
  (`myApiKey=`, `dbPassword=`, `api_key2=`, …) leaked verbatim and kept
  classification internal. Bounded camelCase core matching (benign
  `monkey`/`tokenizer`/`secretary` preserved), plural forms, `#sig=`
  fragment, whole Authorization/Cookie header redaction,
  password-to-end-of-line, bare IBAN with mod-97 validation, encoded-key
  check in `redact_value`. Catastrophic-backtracking guard: bounded
  segments; 3000-char artifact redacts in ~0.58s.
- Dispatched-failure fallback: retryable dispatched 429/5xx fell back
  to the next provider (double-spend risk), contradicting the in-code
  contract. Fallback now only on provably undispatched failures;
  `provider_not_available`/`provider_not_configured` are
  fallback-eligible, policy/budget/state are terminal.
- DNS resolution was unbounded and dispatch could proceed after
  cancel/recover: bounded daemon-thread resolution (10s), pre-dispatch
  recheck seam, run-status recheck immediately before transport.
- Truncated provider responses (`finish_reason=length/content_filter`,
  Ollama `done_reason=length`) were accepted as complete; now
  `provider_truncated`. OpenAI `tool_calls` now `tool_calls_unsupported`
  (real-provider tool-calling remains unimplemented — scope limit).
- Tool/approval on the final step wasted an approval; now records
  `max_steps_exceeded` without creating/consuming an approval.
- `requested_by` was a constant, making separation-of-duties dead code;
  now the truthful run creator; dead check removed with rationale.
- Approved + unknown-cost resume deadlocked (409); now proceeds under
  the retained reservation with `cost_unknown` preserved.
- Resume trusted stored classification; floor is re-derived from
  current task/project/input, upgrade-only via CAS; tampered stored
  classification is treated as private.
- `list_runs` was unbounded and scoped in Python; now SQL-side owner
  scoping, SQL `LIMIT`, validated `limit`, deterministic order.
- Concurrency cap was a cross-process race (in-process semaphore);
  replaced with DB execution slots (migration `0007`): atomic
  primary-key claim, token release, stale reclaim. Migration `0007`
  also sanitizes invalid agent/provider/run/step values safe-side,
  renumbers duplicate step numbers, and adds check/unique constraints
  mirrored in the models (Alembic parity preserved).
- Run deadline (`MAX_RUN_SECONDS=300`), gateway timeout bounded by
  remaining time, fallback provider cap, deterministic provider
  tie-break, guarded numeric parsing in `seed_defaults`.
- Desktop agent approvals were unreachable: Rust owner gate extended to
  agent-run approve/reject/cancel/resume/recover; UI Approve/Reject
  tool + Cancel run buttons; synchronous busy guard against
  double-submit.

Design-verified, not defects: default cost-ordered external dispatch
(requires owner-registered/enabled provider, known cost, owner actor,
classification floor, reservation) — docstring corrected to state the
real contract. Budget reservation is an estimate envelope, not a hard
ceiling: a provider ignoring `max_tokens` can overrun; the run then
fails `budget_exceeded` with the real cost recorded. Per-call exposure
is bounded by `MAX_USAGE_TOKENS`.

## Batch 02 (Control Plane) — confirmed defects fixed

- Blind approval: approval payloads now carry `target_name` and, for
  `execution.run`, the bound operation/input/timeout. UI displays them;
  the Rust native dialog fetches details natively (session secret only)
  and refuses blind confirmation on fetch failure.
- Native proxy was prefix-open (`/api/v1/*` with session secret,
  including runner registration/claim and future routes); now a
  method+route-template allowlist of exactly the UI routes.
- Dialog races: request validated (route + body size) before any
  dialog; single-flight owner dialog; backend connection re-read after
  the dialog — a restart during confirmation refuses the decision.
- Boundary 500s: `offset`/`version` upper bounds; deep-JSON
  `RecursionError` → 400 `json_too_deep`.
- Invisible/bidi characters rejected in names/prose.
- Error shape unified: validation errors return
  `{"error":"validation_error","fields":[...]}` without echoing values.
- Legacy-stamp schema drift: post-migration parity check compares every
  model table's columns against the migrated DB and fails with a drift
  report instead of a later confusing `OperationalError`.
- UI: refresh retries with bounded backoff until the backend is ready,
  truncation notice when lists exceed 100, stale-response sequencing,
  informed approval display, execution review/retry buttons.

## Batch 03 (Execution Plane) — confirmed defects fixed

- Claim atomicity: conditional UPDATE now also requires an executable
  task (`ready`/`in_progress`), active project, and a global
  running-count cap inside the same UPDATE.
- Timeout honesty: process-tree termination returns verified-death;
  if the process survives kill, execution+attempt are quarantined as
  `unknown`/`termination_unverified` instead of publishing `timed_out`.
- Runner containment: workspace must equal lexical
  `<root>/<execution_id>/<attempt_id>` with no symlink components
  (intermediate-symlink bypass closed); stdin strict UTF-8 with
  duplicate-key rejection.
- Recovery: runs at startup (not only via endpoint); external
  `preparing`/`starting` attempts recover as `unknown` (the runner may
  have done the work without calling start — two test expectations
  corrected with rationale); local-live check polls the process.
- Schema bounds: execution idempotency key non-blank/no-whitespace,
  `exit_code` int32 bounds, timeline `offset` bound.

## Batch 01 spikes / Rust host — confirmed defects fixed

- Ledger: begin-after-completion returned `replayed`, inviting
  re-execution of the side effect; now `IdempotencyConflict`
  (one test expectation corrected with rationale). Reservation TTL is
  enforced at settle, not only by explicit sweep.
- Gateway spike: unknown fallback name denied requests the primary
  could serve; now resolved only if invoked (non-string fallback still
  rejected up front).
- `test_reject_non_loopback` was vacuous (backend ignores argv); renamed
  and documented as argv-rejection/no-non-loopback-bind.
- Rust: both session and owner secrets redacted from child output
  (previously session only); env allowlist case-insensitive with
  Windows vars (`Path`, APPDATA, LOCALAPPDATA, WINDIR, PATHEXT,
  COMSPEC); non-UTF8 DB path fails closed instead of lossy conversion.
- README honesty: AppContainer is a proven spike (K3 on Windows CI)
  but NOT integrated into the production spawn path; Batch 01 Windows
  CI passed, combined four-batch CI still pending workflow upload.
- `.gitignore`: `*.db-shm`, `validation/batch-01/evidence/tmp/`.

## Checked, no defect / deferred with rationale

- AppContainer production integration (stdio plumbing, exe-dir ACL,
  ACL race lock): future batch scope; claims downgraded instead.
- Real-provider tool-calling, async agent runs (202+poll), project/task
  create idempotency columns, execution binding task snapshot /
  execution-table DB checks (migration 0008): deferred, documented.
- Clock-skew tolerance (300s) in fencing/reliability is the test seam
  for simulated time passage; production callers pass `now=None`.
  Reducing it would force sleep-based flaky tests; retained knowingly.
- Prior audits 1–2 fixes spot-verified present (approval binding,
  SSRF pinning, redaction floor, slot/check constraints extend them).

## Verification evidence (local, 2027-01-02)

- App tests `tests/`: **208 passed** (185 baseline + 23 audit-3).
- Batch 01 unit: **170 passed** (167 + 3 new). Integration: **4
  passed**. Packaging: **1 passed**.
- Ruff check + format: clean at root (`app tests alembic`) and
  `validation/batch-01`.
- Frontend build: OK (232.36 kB).
- Rust: `cargo fmt --check` OK; `cargo clippy --target
  x86_64-pc-windows-msvc --all-targets --locked -- -D warnings` OK
  (local cross-check; `llvm-rc` shim). Cargo test on Linux blocked
  (missing gdk-3.0) — Rust unit tests run in Windows CI.
- Audit-3 agent tests repeated: 23 passed.

## Unverified / Blocked (honest)

- Combined four-batch CI green: NOT rerun (workflow upload needs the
  owner's laptop browser; laptop unavailable, owner on Android).
- K1 with real backend sidecars, frozen envelope smoke, K2 fail gate,
  exact Rust count 18: implemented in workflow/K1, unproven until CI.
- WebView2 missing-runtime clean Windows 11: UNVERIFIED.
- Live providers (Gemini/Grok/Ollama), real-provider tool-calling:
  UNVERIFIED/unimplemented. PostgreSQL: refused in current scope.
- PR #1 fast-forward sync: BLOCKED (no safe ref-update in connector).
- Nothing merged; `main` untouched. Unified report still withheld
  until combined CI is green, per owner instruction.


## Addendum — combined CI run 53287472980 (2027-01-02)

Linux passed fully; Windows app tests, K3, and K2 passed. The
PyInstaller sidecar step failed after runner health and the frozen
envelope smoke, ending with `invalid stdio config: not JSON` and
exit 1; Frontend/Rust/NSIS steps were skipped, so K1 and the
installer upload failed only from the missing NSIS bundle.

Root cause (proven from code + workflow, reproduced locally):
the malformed-config probe worked as designed — `app/backend_main.py`
rejects `not-json` with exactly that message and exit 1 — but the
probe was the step's last native command. The Actions pwsh wrapper
exits the step with `$LASTEXITCODE`, so the probe's expected 1
failed the step despite the `if ($LASTEXITCODE -eq 0)` guard passing.

Fix (workflow, local file pending browser upload): capture the
probe exit code, assert nonzero AND the exact rejection message,
relax `ErrorActionPreference` only around the probe so its stderr
cannot terminate before capture, then reset `$global:LASTEXITCODE`
to 0. The rejection assertion is stricter than before, not weaker.
Regression test
`test_workflow_malformed_config_probe_resets_lastexitcode`
(`validation/batch-01/scripts/test_run_all.py`) failed before the
workflow fix and passes after; it runs wherever the workflow file
is present, which includes every CI checkout.

Downstream Windows steps reviewed as one system before rerun:
Frontend (same lockfile that passed on Linux), Rust fmt/check/
clippy (fmt + Windows-target clippy re-verified locally, clean),
exact Rust count (19 `#[test]` fns − 1 skipped adversarial = 18/1,
verified by count), pinned tauri-cli, NSIS bundle path and
`externalBin` names, K1 lifecycle script (DB path and app-data
identifier match `main.rs`/`tauri.conf.json`), artifact upload.
No other confirmed defect found; K1/NSIS remain unproven until the
rerun actually reaches them.

Local evidence for this addendum: Batch 01 unit **171 passed**
(170 + 1 regression), Ruff check + format clean in
`validation/batch-01`, workflow YAML parses (16 Linux + 20 Windows
steps), malformed-config rejection reproduced from source
(exit 1, exact message). PowerShell syntax could not be executed
locally (no pwsh in this environment); the probe block is small
and follows the file's existing patterns.
