# Agentoria Post-Audit Remediation — Final Report (Batches 01–04)

Date: 2027-01-02. Program: Post-Audit Remediation of Batches 01–04, executed
sequentially (provenance investigation, Checkpoints A–E, three independent
reviews, Security/Testing re-reviews, and a final comprehensive adversarial
enemy-of-the-project review) under the Engineering Excellence Standard.
Root-cause fixes only; every confirmed defect got regression tests.

## 1. Verdict

**BLOCKED — not READY FOR OWNER REVIEW.**

All local gates are green on the final local head and no unresolved
CRITICAL/HIGH finding is known, but the verdict cannot be READY because:

1. The final local head is **not pushed**: the push of `1588b4a` timed out on
   an owner approval card and was not retried without the owner; four code
   commits (plus this report commit) exist only locally.
2. The updated CI workflow exists only as an **untracked local file**
   (`.github/workflows/validation.yml`); it must be uploaded by the owner
   from his signed-in browser to the remediation branch.
3. **CI (Linux + Windows) has not run on the final head.** Clippy, Rust test
   execution, the Windows Job Object termination path, K1/K2/K3 and the NSIS
   installer lifecycle are therefore UNVERIFIED on this head.

READY requires, in order: owner approves the push, owner uploads the
workflow, and full CI goes green on the exact final SHA. Nothing was merged;
`main` and the original batch branches were never touched.

## 2. Branch, base and final SHAs

- Branch: `remediation/batches-01-04-post-audit` (dedicated; never `main`,
  never force, never merge).
- Base (local, Batch 04 head after Audit 3):
  `7793c1d6b37ff2b8ec46fbb0bbf9cfadd6ebc480`.
- Final local code head:
  `a9a41f30f73f37e8ac4d42c5362c9a873f16684a` (this report is committed on top
  of it as a docs-only commit; its SHA is recorded in the coordinator log /
  handoff, since a commit cannot contain its own SHA).
- Local commit chain `7793c1d..a9a41f3` (10 commits):

  | SHA | Subject |
  |---|---|
  | `a03a41c` | fix(agent-runtime): pending cancellation with exact in-flight settlement (A) |
  | `323d418` | fix(desktop): exact native owner confirmation for agent tool approvals (B) |
  | `b1f11cc` | fix(execution): verify termination of whole process containment (C) |
  | `5669208` | fix(alembic): deterministic step-number normalization + 0009 forward repair (D) |
  | `1704e7c` | docs(remediation-e): correct CI status, classifications, A-D provenance (E) |
  | `7fea3fe` | fix(security): linear redaction, exact owner-action confirmation, CAS expiry (H-01/H-02/M-04/M-09) |
  | `1588b4a` | test(security): regression-cover native owner confirmation path (HIGH-1) |
  | `ca07db3` | fix(security): unbounded linear redaction for long labels, single-scan PEM (MEDIUM-1/LOW-1) |
  | `254b472` | fix(security): shared transport/step deadlines, plural redaction, audit sanitization (M1–M3, L1, L3, L4) |
  | `a9a41f3` | fix(desktop): route-specific proxy timeout for synchronous agent runs (M4) |

## 3. Remote verification and pending-push state

Remote refs verified 2027-01-02 via the GitHub connector before work began;
no divergence from the brief baseline:

- `main`: `15b467b67be4f2fc628d63e12a1d56d1b282a51f` (untouched throughout).
- `feature/batch-03-execution-plane`:
  `03ede7a1e625f63042cbbcbf069fdf4dee124e1c`.
- `feature/batch-04-agent-runtime`:
  `40f52dcae02d3abc5f899df0fcfde8caeff742de`.
- `remediation/batches-01-04-post-audit`: absent remotely at start (404);
  created by the Checkpoint A snapshot push.

Checkpoints A–E and the H-01/H-02 fix were pushed as snapshot commits on the
remediation branch, each after an owner-approved card:

| Checkpoint | Local | Remote snapshot |
|---|---|---|
| A | `a03a41c` | `864ced1d74f0713b144408f18b3393b932b50d27` |
| B | `323d418` | `901a806b9264f6eaa3f8b880fb61e0f06655d66f` |
| C | `b1f11cc` | `c6e58db48e242ce05e9d9f0c1cd9d5d0db96ea4a` |
| D | `5669208` | `8acada8ee69fef4c88fbeb86d3feb832337acd39` |
| E | `1704e7c` | `a753f9fa9c2fd013baaf173f9d0857e335ff27bb` |
| H-01/H-02 fix | `7fea3fe` | `91b6611ee77ef3fba247d3cdfe89089d9ab1a982` |

**Current remote head of the remediation branch:
`91b6611ee77ef3fba247d3cdfe89089d9ab1a982`.** The push of `1588b4a` timed out
on an approval card; per instruction it was not retried without the owner.
Local-only (unpushed) commits: `1588b4a`, `ca07db3`, `254b472`, `a9a41f3`,
plus this report commit. The updated workflow
(`.github/workflows/validation.yml`: Cargo.lock header, full `tests/` tree,
`npm test`, exact Rust count 53 passed / 1 filtered) is **untracked locally**
and awaits owner browser upload to the remediation branch; it was preserved
untouched by every checkpoint. **CI on the final head has not run.**

## 4. Provenance investigation (Batch 03 vs Batch 04)

Question: does Batch 04 miss Batch 03 work, given the remote histories
diverge (Batch 03: 37 commits; Batch 04: 52; ahead 17, behind 2)?

Finding: **no functionality is missing; the divergence is a snapshot-SHA
artifact.** The two Batch-03-only remote commits are snapshot commits
(`b4cff66` Batch 02 foundation, `03ede7a` Batch 03 execution plane). Their
local equivalents (Batch 02 chain `f029771..59828d7`; Batch 03 `5934b32` +
`2b3551b`) are both ancestors of the local Batch 04 head `7793c1d`
(`git merge-base --is-ancestor` verified); locally Batch 03 is a direct
ancestor of Batch 04 (0 commits in local 03 not in 04; 9 in 04 not in 03).
Files introduced by the local Batch 02/03 ranges (control plane, execution,
runner, Alembic 0001–0003, tests, reports, desktop control-plane UI) are all
present at head, subsequently superseded/hardened by Audits 1–3. No transfer
was needed. Caveat recorded for completeness: a file-level remote comparison
of key files at `03ede7a` vs `40f52dc` was not separately performed; the
local-ancestry and file-presence evidence is what this conclusion rests on.

## 5. Checkpoint A — Agent Runtime cancellation / financial accounting

Defect: cancelling a run whose provider attempt may already have been
dispatched marked it terminal `cancelled` while settlement then failed
against the cancelled state — money could be neither settled nor retained
exactly.

Root cause: no durable pending-cancellation state and no atomic
reserved→dispatched claim gate distinguishing "provably undispatched" from
"possibly dispatched".

Fix (`a03a41c`): cancellation is a durable pending state (`cancelling`) until
the attempt proves undispatched via the atomic claim gate or settles exactly
once — known usage settles to the exact cost; dispatched failure / unknown
outcome retains the reservation with `cost_actual=None`,
`cost_complete=False`. Retry/fallback only for provably undispatched
failures. Migration `0008` adds the `cancelling` run status and `dispatched`
step status without touching `0007`.

Tests: 15 new checkpoint-A tests; agent-runtime suite 148 passed at the
checkpoint; full `tests/` green at final gates (§13).

## 6. Checkpoint B — Native owner confirmation, exact action

Defect: the native confirmation dialog showed generic run metadata, not the
exact persisted approval action the owner was authorizing.

Fix (`323d418`): owner-only
`GET /api/v1/agent-runs/{rid}/approvals/{aid}` returns the authoritative
approval step (ids, agent role, requesting actor, tool, exact normalized
input, input hash, statuses, classification, target/task, provider/model,
expiry, reserved/actual/unknown cost, plain-language effect), revalidating
the binding exactly as decide/resume do. Redaction made idempotent so
sensitive inputs keep their hash binding across re-normalization. The native
`approval_detail` module independently revalidates identity, awaiting status,
expected step status, known tool, exact normalized input shape, SHA-256
canonical input hash, action binding, classification, target, expiry (native
clock) and cost consistency; renders input secret-redacted and JSON-escaped.
Approve/reject/resume fetch+validate before the dialog and re-fetch requiring
identical detail plus the same backend instance after it; any
missing/stale/expired/consumed/rejected/cancelled/mismatched detail fails
closed with no decision sent. The detail route is native-only (not on the
WebView allowlist); the owner credential attaches only for that exact native
GET and for dialog-confirmed decisions. Frontend `decideAndResume` /
single-flight extracted to `approval-flow.ts`; a failed decision never
resumes; double-submits blocked synchronously.

Tests: 13 `approval_detail` + 2 `main.rs` Rust tests, 5 frontend logic tests
(`node --test`), 5 Python approval-detail tests.

## 7. Checkpoint C — Process-tree termination verification

Defect: `_terminate_tree` / `_verified_termination` verified only the leader.
On POSIX a leader that exited at once while a descendant ignored SIGTERM was
reported terminated while the descendant kept working (reproduced on Linux).

Fix (`b1f11cc`): supervised spawns capture containment identity before work
is dispatched. POSIX: process group (`start_new_session`) with leader
start-time and spawn-floor guards against signalling a reused/foreign pgid,
`/proc` member enumeration (zombies excluded, hidepid cross-checked by
signal-0 probe), graceful SIGTERM then SIGKILL to the group even after leader
exit, verified only when no working member remains and the leader is reaped.
Windows: dedicated Job Object (`KILL_ON_JOB_CLOSE`, no breakaway) assigned
before the stdin envelope is written; graceful leader termination, then
`TerminateJobObject`, verified by `ActiveProcesses` reaching zero. Without a
job, `taskkill` is best-effort and termination returns `False`. Unverifiable
termination quarantines as `unknown` instead of publishing
cancelled/timed_out/success, including leader-exits-leaving-descendant
(`descendant_left_running`).

Limit (documented in code): a process group is not an OS sandbox; a
descendant that deliberately leaves its group escapes this guarantee.

Tests: 11 new adversarial real-subprocess tests (leader-exits/child-ignores-
SIGTERM, no child, already exited, both ignore graceful, exit race, repeated
termination, unrelated process preserved, permission-error unverified,
reused/foreign group never signalled, API-level descendant cases for
success/timeout/cancel); execution suite 41 passed at the checkpoint.
**Windows Job Object path is UNVERIFIED locally — CI must prove it.**

## 8. Checkpoint D — Alembic 0007 normalization + 0009 forward repair

Defect: `0007` renumbered duplicates before mapping `step_number < 1` to 1,
so a run holding both 0 and 1 collided at unique-constraint creation;
databases already at 0007/0008 were left unrepaired.

Fix (`5669208`): affected runs (NULL / non-integer / <1 / duplicate numbers)
are renumbered densely 1..N in a documented deterministic order before any
constraint lands; step ids and approval references are preserved; unaffected
runs untouched. New `0009` repeats the normalization idempotently and
re-asserts check/unique/NOT NULL invariants so databases already at 0007/0008
are repaired forward.

Tests: 10 migration tests using real Alembic upgrades (0+1, negatives,
duplicates, multiple/mixed runs, approval identity, fresh/already-current,
0007/0008 databases, constraint-less 0008 repair, repeated startup); full
`tests/` 249 passed at the checkpoint.

## 9. Checkpoint E — Documentation / CI provenance

Fix (`1704e7c`): README, Audit-3 report and batch final reports corrected —
combined CI run `53289260066` at `40f52dc` passed 2027-01-02 (Linux +
Windows, K3/K2/K1, NSIS artifact) and is no longer claimed pending. Dated
addenda preserve historical sections, distinguish Audit-3 findings from
post-audit A–D, keep "K1 = Agentoria Validation 0.1.0 Spike" explicit, and
classify PROVEN / PARTIALLY PROVEN / UNVERIFIED / BLOCKED / NOT IMPLEMENTED
without production AppContainer / exactly-once / live-provider claims.
Workflow corrections are local-only (untracked file, owner browser upload),
documented in Audit-3 Addendum 2. `docs/FOUNDATION.md` was not touched.

## 10. Independent reviews 01–03 and re-reviews

### Review 01 — Architecture
No CRITICAL/HIGH. 6 MEDIUM (resume/proxy timeout mismatch, dual accounting
source, AgentStep roles, no agent reconciler, planes logical not composed,
giant closures), 5 LOW — mostly pre-existing design debt. Acceptance gate (no
CRITICAL/HIGH) met; MEDIUMs recorded, not silently dropped. The proxy/resume
timeout MEDIUM was later confirmed and fixed as enemy-review M4 (§12).

### Review 02 — Security
No CRITICAL; **2 HIGH**, 10 MEDIUM, 10 LOW. HIGHs and two MEDIUMs fixed in
`7fea3fe` (pushed, remote `91b6611`):

- **H-01 redact ReDoS:** separator-dense input made redaction super-linear
  (8000 hyphen chars took 37.6 s). Fix: bounded sensitive-label detection
  (segment count/length, label-start anchor, possessive value runs, bounded
  email/URL scheme) so redaction is linear — 8000 hyphens now 0.010 s.
  Strong labels redact multi-word phrase values; `BEGIN PRIVATE KEY` without
  END and otp/pin labels covered; redaction idempotent.
- **H-02 native confirmation not bound to the exact body:** `review.decision`
  was unbound and dialog truncation hid the tail of fields. Fix: native
  confirmation parses the exact request body (review decision, retry
  `confirm_unknown_risk`, decision reason, resume `approval_id`) and refuses
  any other shape; the dialog shows full untruncated fields across sequential
  pages; the prompt is re-rendered after the dialog and must be identical
  before sending.
- **M-04:** approval expiry evaluated inside the final decide/resume CAS in
  SQL (no check-then-act window).
- **M-09:** single-flight owner-dialog guard held until `cp_forward`
  completes.

Agent tests 173 at that point; expected Rust count 36 passed / 1 filtered.

### Review 03 — Testing
No CRITICAL; **HIGH-1: native confirmation glue untested**
(`owner_prompt`/paging/fresh-prompt paths). 269 tests passed isolated; one
unexplained intermittent failure, hypothesized basetemp collision (not
reproduced; recorded, not claimed fixed). MEDIUM: exact-count CI gap.
Fix (`1588b4a`, local-only): prompt building, dialog paging, post-dialog
revalidation and single-flight extracted from `main.rs` into pure
`approval_detail` functions with injected fetcher/clock/answer/confirm
closures, behavior unchanged; `main.rs` keeps only `MessageBoxW`, real
backend fetches and holding the guard across the send. 16 new Rust tests
cover every `owner_prompt` branch (approvals, executions review/retry, agent
approve/reject, resume execute vs terminate, cancel, recover), exact
decision/reason/risk-flag rendering, full-text paging with any-No cancel,
declined / backend-restart / fresh-prompt-change / agent-detail-change
refusal with short-circuit order, and duplicate single-flight refusal;
mutation-verified. Expected Rust count rose to 52/1; local workflow count
updated accordingly (later 53/1 after M4's test).

### Security re-review (on `1588b4a`)
No CRITICAL/HIGH. **MEDIUM-1: redaction coverage regression** — the H-01
bounds (≤4 prefix/suffix segments of ≤64 chars) leaked a sensitive core
inside longer labels (e.g. `prod_eu_west_1_service_api_key`, 65-char
segments) on assignment, quoted, `is`, query-param and `redact_value` dict
surfaces. **LOW-1:** lazy `BEGIN.*?END` private-key regexes quadratic on
repeated BEGIN headers.
Fix (`ca07db3`, local-only): linear Python segment scan — each maximal
separated token is split into separator/camelCase segments once and a
sensitive core counts at any depth or segment length, with password-EOL,
strong-phrase, header whole-line, single-token and query-value shapes,
idempotent on `[redacted]`; benign substring compounds (`monkey`,
`tokenizer`, `reserve_tokens`) have no sensitive segment and are preserved;
`_contains_sensitive` gains the same segment floor; PEM handling replaced
with a single forward scan. Agent tests 190 at that point.

## 11. Consistency audit (post-gates, pre-reviews)

No HIGH/CRITICAL. MEDIUM/LOW execution-DB constraints plus 3 LOW and INFO
items classified separately; the DB-constraint items were addressed through
Checkpoint D / enemy-review L4 (§12) where in scope.

## 12. Final comprehensive adversarial review (enemy-of-the-project)

Owner directive 2027-01-02: after the full remediation program, a mandatory
final adversarial, enemy-of-the-project, comprehensive engineering/code
review of the remediation and surrounding Batches 01–04; root-fix every
confirmed in-scope defect with regression tests; rerun affected gates/reviews
and full CI on the new exact final SHA before any verdict. (CI rerun is the
one part that cannot execute until the owner push + workflow upload — see
§1/§3; the review and fixes are complete.)

Scope: the full remediation diff (`7793c1d..ca07db3` at review start) plus
surrounding Batch 01–04 code it interacts with (agent runtime, control plane,
execution, migrations, native desktop shell, frontend approval flow).

Findings: **no new CRITICAL/HIGH.** 5 MEDIUM, 9 LOW.

Fixed (`254b472` + `a9a41f3`, local-only):

- **M1 slow-drip timeout:** per-read timeouts let a slow-drip provider
  response hold a transport call open indefinitely. Fix: one shared
  transport deadline bounds connect/DNS/TLS-handshake/headers/body across
  every pinned address (raw-socket reader, HTTP and HTTPS to pinned IP);
  a drip-cut run settles as unknown, never zero-cost.
- **M2 fallback deadline multiplication:** each fallback attempt restarted
  its own deadline, multiplying worst-case run time; DNS was uncharged.
  Fix: gateway/step/run deadlines shared across attempts, DNS charged
  against the step deadline, run deadline caps the step and settles
  undispatched attempts; slot heartbeat keeps a live run's execution slot
  and `recover` spares live runs.
- **M3 redaction plural/escape gaps:** plural/bare credential forms
  (`tokens`, `keys`, passcode/pass) and escaped quotes inside quoted values
  leaked tails. Fix: plural/bare forms classified, escape-aware quoted-value
  close; benign count compounds and dict keys preserved; new forms stay
  linear; `tokens` input classifies the run private.
- **M4 proxy 30 s vs resume 300 s:** agent-run create/resume execute
  synchronously in the backend for up to `MAX_RUN_SECONDS` (300 s), but the
  native proxy deadline was 30 s — it fired mid-run while the owner-confirmed
  run kept executing and spending. Fix: route-exact proxy timeout — only
  `POST /api/v1/agent-runs` and `POST /api/v1/agent-runs/{id}/resume` get
  330 s (300 s run bound + 30 s settlement margin); every other route keeps
  the tight 30 s bound. Coupling to `MAX_RUN_SECONDS` documented in code.
- **L1:** execution-approval creation lacked separation-of-duties mirroring
  and the idempotent-request fingerprint did not bind actor/TTL. Fixed both.
- **L3:** audit detail values were not centrally credential-redacted. Fix:
  redaction at the single audit write sink (idempotent for callers that
  already redact), widened sensitive-key filter.
- **L4:** SQLite `NULL NOT IN` semantics and NULL step rows in 0007/0009
  normalization. Fix: every `NOT IN` also names `IS NULL`; NULL values
  sanitized by 0007; a NULL `run_id` step fails with a clear error instead
  of corrupting identity.

Tests added in `254b472` include `test_m1_slow_drip_transport_cut_at_deadline`,
`test_m1_slow_drip_run_settles_unknown_not_zero`,
`test_m1_real_https_connection_constructs_and_handshake_drip_is_bounded`,
`test_m2_gateway_deadline_shared_across_fallback_attempts`,
`test_m2_dns_charged_against_step_deadline`,
`test_m2_run_deadline_caps_step_and_settles_undispatched`,
`test_m2_slot_heartbeat_keeps_live_slot_and_recover_spares_live_run`,
`test_m3_plural_passcode_pass_and_escaped_quote_redaction`,
`test_m3_benign_count_compounds_and_dict_keys_preserved`,
`test_m3_new_forms_stay_linear`, `test_m3_tokens_input_classifies_private_run`,
`test_l3_audit_values_redacted_centrally`,
`test_l1_owner_cannot_create_execution_approval_and_fingerprint_binds_actor_ttl`,
`test_l4_null_values_sanitized_by_0007`,
`test_l4_null_run_id_step_fails_with_clear_error`; M4 adds the Rust test
`proxy_timeout_is_long_only_for_synchronous_agent_runs`. Full `tests/` rose
to 329; expected Rust count 53 passed / 1 filtered.

Rejected / not fixed, with reasons:

- **M5 desktop provider keys / workspace cwd — OUT OF SCOPE** for this
  remediation program (product/architecture decision for a later batch);
  recorded here so it is not lost, not silently dropped.
- Remaining LOWs beyond L1/L3/L4 and Review-01 architecture MEDIUMs
  (dual accounting source, AgentStep roles, no agent reconciler, planes
  logical not composed, giant closures): pre-existing design debt, no
  CRITICAL/HIGH; fixing them is feature/refactor work outside a remediation
  brief and would widen the diff against the no-wide-refactoring rule.
- Review-03's single unexplained intermittent failure (hypothesized
  basetemp collision): not reproduced in any later full run, including the
  final gates; recorded as unconfirmed, not claimed fixed.

## 13. Final local gates (exact commands and results, 2027-01-02)

Environment: Linux, Python 3.12.3 (venv with pytest 9.2.0, ruff 0.17.8),
Node v24.22.1, npm 10.9.4, cargo/rustc from `~/.cargo/bin`, installed targets
`x86_64-unknown-linux-gnu` + `x86_64-pc-windows-msvc`. Head under test:
`a9a41f3`. Working tree clean except untracked `.github/` (preserved).

| Gate | Command | Result |
|---|---|---|
| App tests (Batches 02–04 + migration) | `python -m pytest -q -rs tests/` | **329 passed** in 130.22 s, exit 0 |
| Batch 01 unit | `python scripts/run_all.py unit` (in `validation/batch-01`) | **171 passed** in 56.54 s, exit 0 |
| Batch 01 integration | `python scripts/run_all.py integration` | **4 passed** in 63.25 s, exit 0 |
| Batch 01 packaging | `python scripts/run_all.py packaging` | **1 passed** in 74.63 s, exit 0 |
| Ruff check (root) | `ruff check app tests alembic` | All checks passed, exit 0 |
| Ruff format (root) | `ruff format --check app tests alembic` | 20 files already formatted, exit 0 |
| Ruff check (validation) | `ruff check .` (in `validation/batch-01`) | All checks passed, exit 0 |
| Ruff format (validation) | `ruff format --check .` | 59 files already formatted, exit 0 |
| Dependency consistency | `python -m pip check` | No broken requirements found, exit 0 |
| Frontend tests | `npm test` (`node --test "tests/*.test.mjs"`) | **5 pass / 0 fail**, exit 0 |
| Frontend build | `npm run build` (`tsc -b && vite build`) | Built OK, 31 modules, exit 0 |
| Rust format | `cargo fmt --manifest-path …/src-tauri/Cargo.toml -- --check` | exit 0 |
| Rust check (Windows target) | `cargo check --all-targets --locked --target x86_64-pc-windows-msvc` | Finished OK, exit 0 (build-script warning: GNU compiler not supported for this target) |
| Rust test count (source) | count of `#[test]` in `src-tauri/src/*.rs` | **54 total** (`approval_detail.rs` 32, `main.rs` 14, `isolation.rs` 8); 1 is `#[cfg(windows)]`-only → expected CI **53 passed / 1 filtered**, matching the workflow's exact-count assertion |

UNVERIFIED locally (await CI on the final head — not claimed as passed):

- `cargo clippy` execution and Rust unit-test **execution** (53/1 is a
  source count + workflow expectation, not a local run).
- Windows Job Object termination path (Checkpoint C), K1 installer
  lifecycle, K2 WebView2 presence, K3 AppContainer matrix, NSIS artifact.
- Any live-provider, production AppContainer, or exactly-once behavior.

## 14. Historical CI evidence (not final-head evidence)

Combined Batches 01–04 CI run **53289260066** at `40f52dc` went fully green
on 2027-01-02 (Linux and Windows: app tests, PyInstaller sidecars, frontend,
Rust fmt/check/clippy/exact-count, NSIS, K3, K2, K1, installer artifact).
That proves the pre-remediation Batch 04 head; it is **historical evidence
only** and says nothing about the remediation head `a9a41f3`, on which CI has
never run. Earlier checkpoint pushes likewise have no CI verdict on their
snapshot SHAs recorded here.

## 15. Migration / native / process evidence summary

- Migration: real-Alembic upgrade tests cover fresh, already-current,
  0007/0008 and constraint-less-0008 databases, deterministic dense
  renumbering, approval-reference identity preservation, idempotent 0009
  re-run and repeated startup (§8, §12 L4). All inside the 329-test suite.
- Native: exact-action detail route + independent native revalidation +
  exact-body binding + full paged dialog + post-dialog identical-prompt
  revalidation + single-flight guard (§6, §10 H-02/M-09, HIGH-1 coverage).
  Rust execution UNVERIFIED locally (§13).
- Process: POSIX containment verified by real-subprocess adversarial tests
  locally (§7); Windows Job Object path UNVERIFIED until CI.

## 16. Changed files (`git diff --stat 7793c1d..HEAD`, code head `a9a41f3`)

24 files changed, 7659 insertions(+), 637 deletions(-) — before this report
file. Per-file:

```
 README.md                                          |   55 +-
 alembic/versions/0007_agent_invariants_slots.py    |  163 +-
 alembic/versions/0008_cancelling_dispatch.py       |   82 +
 alembic/versions/0009_step_number_normalization.py |  176 ++
 app/agent_runtime.py                               | 1833 +++++++++++++++---
 app/control_plane.py                               |   28 +-
 app/execution.py                                   |  669 ++++++-
 tests/test_agent_runtime.py                        | 1564 ++++++++++++++-
 tests/test_control_plane.py                        |   42 +-
 tests/test_execution.py                            |  446 +++++
 tests/test_migration_step_normalization.py         |  430 ++++
 validation/ADVERSARIAL-AUDIT-3-BATCH01-04.md       |   77 +
 .../BATCH-01-FINAL-ENGINEERING-CLOSURE-REPORT.md   |   32 +
 .../batch-01/spikes/desktop-shell/package.json     |    3 +-
 .../spikes/desktop-shell/src-tauri/Cargo.lock      |    1 +
 .../spikes/desktop-shell/src-tauri/Cargo.toml      |    4 +
 .../desktop-shell/src-tauri/src/approval_detail.rs | 2043 ++++++++++++++++++++
 .../spikes/desktop-shell/src-tauri/src/main.rs     |  451 ++---
 .../spikes/desktop-shell/src/approval-flow.ts      |   49 +
 .../spikes/desktop-shell/src/control-plane.tsx     |   37 +-
 .../desktop-shell/tests/approval-flow.test.mjs     |   57 +
 validation/batch-02/BATCH-02-FINAL-REPORT.md       |   19 +
 validation/batch-03/BATCH-03-FINAL-REPORT.md       |   17 +
 validation/batch-04/BATCH-04-FINAL-REPORT.md       |   18 +
```

Not changed: `main`, the original batch branches, `docs/FOUNDATION.md`.
`.github/` remains untracked locally by design (owner browser upload).

## 17. Limitations and unverified items

- CI (Linux + Windows) has not run on the final head; clippy, Rust test
  execution, Windows Job Object, K1/K2/K3, NSIS: UNVERIFIED (§13).
- Four code commits + this report exist only locally; remote remediation
  head is `91b6611` (§3).
- M5 (desktop provider keys / workspace cwd) out of scope, still open (§12).
- Review-01 architecture MEDIUMs remain as recorded design debt (§10).
- POSIX process-group containment does not stop a descendant that
  deliberately leaves its group (§7).
- One unreproduced intermittent test failure (Review 03) remains
  unexplained (§10).
- No live-provider, production AppContainer, exactly-once, deployment or
  Batch 05 claims are made anywhere in this program. Batch 01 closure/merge
  still needs explicit owner approval; nothing was merged.

## 18. Skills used

Stored custom skills searched/read and applied across the program:
`autonomous_repo_programs`, `security_code_audit`, `code_review_verification`,
`fastapi_sqlalchemy_backend`, `alembic_postgres_migrations`, `python_testing`,
`tauri_desktop_apps`, `react_best_practices`, `github_actions_engineering`,
`windows_sandbox_installer_audit`, `systematic_debugging`,
`static_analysis_tools`, `supply_chain_security`. Final-gates/report step
re-searched and applied `code_review_verification`, `python_testing`,
`github_actions_engineering`, `tauri_desktop_apps` /
`windows_sandbox_installer_audit` conventions (fresh evidence before any
completion claim; exact-count Rust gate; UNVERIFIED labeling).

## 19. What the owner must do next (exact)

1. Approve the push approval card when presented, so local commits
   `1588b4a`, `ca07db3`, `254b472`, `a9a41f3` and this report commit reach
   `remediation/batches-01-04-post-audit` (remote currently `91b6611`).
2. Upload the updated `.github/workflows/validation.yml` from his signed-in
   laptop browser to the remediation branch (it is untracked locally and
   cannot be pushed by the agent).
3. Let full CI (Linux + Windows) run on the exact final SHA; only a green
   run there — including clippy, Rust 53/1 exact count, K3/K2/K1 and the
   Windows Job Object tests — can lift this verdict from BLOCKED to
   READY FOR OWNER REVIEW. Merge remains a separate explicit owner decision.

## 20. Appendix (2027-01-02): first remediation CI run failed on Windows; root fix

History above is preserved as written; this appendix records what
happened after it. The push and workflow upload in §19 were completed:
remote remediation head became `21829d6` (snapshot of local `b605c95`),
the workflow was uploaded through the owner's browser as `734cf64`,
and Draft PR #4 was opened for CI only (no merge).

CI run `53318842183` on that head: Linux passed completely (329 app
tests). Windows failed: App tests 3 failed / 324 passed / 2 skipped --
`test_terminate_leader_exits_child_ignores_sigterm`,
`test_terminate_parent_and_child_ignore_graceful` and
`test_terminate_preserves_unrelated_process`, each at
`assert not _pid_working(child_pid)` after `terminate_tree` had
returned True. The Checkpoint C Windows termination therefore claimed
verified success while the descendant kept working: the Job Object
reported `ActiveProcesses == 0` without the descendant being killed.
PyInstaller/Frontend/Rust/NSIS steps were skipped as a dependency
chain and K3/K1 failed for missing binaries; those were not
independent defects, but the workflow did hide independent gates
behind the app-test failure, so Integration, Packaging, PyInstaller,
Frontend, Rust fmt/check/clippy, Rust unit tests and the pinned
tauri-cli install now run with `if: !cancelled()` (NSIS/K1 remain
dependent on the sidecars/frontend they truly need). The updated
workflow again needs owner-browser upload; it is not snapshot-pushed.

Root fix in `app/execution.py` (no test weakened or skipped):
assignment membership and limits are read back after
`AssignProcessToJobObject` and fail closed; termination captures
descendant identities first, then in the force phase terminates the
union of job-list PIDs, parent-PID tree descendants (orphans still
point at the dead leader on Windows) and previously observed
identities, each through a handle whose creation time is verified
against the captured identity (PID-reuse guard) and waited on until
signalled, repeated until verified empty. Verification now requires
the job empty AND no live member of that union; `containment_empty`
uses the same union, so a leader-exit result can no longer publish
while a descendant works. Without a verified job the tree is killed
best-effort but termination still returns False (unknown quarantine).
A new real-subprocess test covers an orphaned grandchild whose leader
and intermediate both exited before termination.

Verdict remains BLOCKED until a full Linux + Windows CI run passes on
the exact new head (including the Windows termination tests, clippy,
Rust exact count, K3/K2/K1). Nothing was merged; `main` untouched.

### Second CI run (2027-01-02): termination fix proven; clippy failure

CI run `53324467720` on remote head `bf65687` (snapshot of the
termination fix): Linux passed completely (330 app tests). On Windows
the App tests passed (328 passed / 2 skipped), proving the Checkpoint C
Windows process-tree termination fix on a real Windows runner;
PyInstaller sidecars, Frontend/npm and K3/K2 also passed. The sole
first failure was Rust `clippy -D warnings`: a redundant closure at
`src/main.rs:1674` (`|text, decision| confirm_owner_action(text,
decision)`), which skipped Rust unit tests and NSIS and failed
K1/installer upload for the missing bundle -- a dependency chain, not
independent defects.

Root fix: pass the function item `confirm_owner_action` directly to
`verify_owner_confirmation` (its `FnOnce(&str, &str) -> bool` bound is
satisfied by the function item on both cfg branches; no behavior
change, no lint allowance added). Verified locally before push:
`cargo fmt --check` clean; `cargo clippy --locked --target
x86_64-pc-windows-msvc --all-targets -- -D warnings` clean (all
targets, so no latent clippy warning waits behind the first);
`cargo check --locked --target x86_64-pc-windows-msvc --all-targets`
clean. Rust test count from source unchanged: 54 `#[test]` fns
(14 main + 32 approval_detail + 8 isolation, incl. the cfg(windows)
adversarial matrix) minus the 1 skipped adversarial test = the CI
exact-count expectation of 53 passed / 1 filtered remains correct.

Verdict remains BLOCKED until a full Linux + Windows CI run passes on
the exact new head (including clippy, Rust exact count, NSIS, K1).
Nothing was merged; `main` untouched.

## 21. Final appendix (2027-01-02): full CI green — READY FOR OWNER REVIEW

History above is preserved as written, including the two failed CI runs
and their root fixes (§20). This appendix records the final evidence.

### Final CI evidence

CI run `53328453035` (validation #32) on Draft PR #4 (CI only, base
`main`, head `remediation/batches-01-04-post-audit`), code head
`e9a28f7abaf05375eb0af6342b5358a95e1942f0`: **Success in 23m 5s, no
failed step.**

- Linux-validation, success in 4m 1s: App tests 330 passed;
  Batch 01 unit, integration and packaging tests passed; Frontend
  install/build/test passed with `npm test` 5/5.
- Windows-validation, success in 23m 1s: App tests 328 passed /
  2 skipped (POSIX-only); PyInstaller sidecars built and smoked;
  Frontend install/build/test passed with `npm test` 5/5; Rust
  fmt/check/clippy (`-D warnings`) passed; Rust unit tests exact
  count 53 passed / 1 filtered; Tauri NSIS bundle built; K3
  AppContainer adversarial matrix passed; K2 WebView2 presence
  passed; K1 installer lifecycle passed; installer artifact uploaded
  (31.8 MB) together with the Linux and Windows log artifacts.

### Failure chain that led here (both root-fixed, no gate weakened)

1. Run `53318842183`: Windows process-tree termination claimed
   verified success while a descendant kept working (Job Object
   `ActiveProcesses == 0` was not proof). Root fix: verified union
   termination and containment (§20), proven by run `53324467720`
   Windows App tests 328 passed / 2 skipped.
2. Run `53324467720`: Rust clippy `-D warnings` rejected a redundant
   closure in the native owner-confirmation path. Root fix: pass the
   function item directly, verified locally with clippy on all targets
   (§20), proven by the green run above.

### Verdict

**READY FOR OWNER REVIEW.** No CRITICAL or HIGH finding remains open:
the three independent reviews and the comprehensive adversarial
enemy-of-the-project review are closed (§10–§12), local gates passed
(§13), and full Linux + Windows CI is now green on the code head
`e9a28f7` as recorded above.

### Honesty boundaries that remain (unchanged by the green CI)

- AppContainer is proven only as the K3 spike on Windows CI; it is
  **not** integrated into the production execution path, and no
  production OS-sandbox claim is made.
- Live providers (real credentials/connectivity), real tool-calling,
  WebView2 missing-runtime behavior on a clean machine,
  `artifact_write` as an actual write (still proposal/record only),
  and exactly-once external execution remain **UNVERIFIED /
  unclaimed**.
- M5 (desktop provider keys / workspace cwd) remains out of
  remediation scope and open for an explicit owner decision (§12).
- The local workflow variant that makes independent gates run with
  `if: !cancelled()` (§20) has not been uploaded; uploading it later
  is optional hardening of failure visibility, not a condition of
  this verdict, because the current uploaded workflow just produced a
  complete green run with every gate executed.
- Nothing was merged; `main` is unchanged
  (`15b467b67be4f2fc628d63e12a1d56d1b282a51f`); Draft PR #4 remains a
  draft for CI only. Batch 05 is not authorized and has not started.

### Head relationship

The commit that adds this appendix changes the branch head after the
green CI run. That is a documentation-only change: CI run
`53328453035` proves the code head `e9a28f7`; this report commit does
not alter code, tests, or the workflow, and no claim is made that CI
ran on the report commit itself. Any future code change needs its own
CI run on its exact head.

### Owner decisions remaining

1. Accept or reject this remediation (READY FOR OWNER REVIEW is a
   recommendation, not acceptance).
2. Separately: whether to approve an organized merge/closure of the
   batch and remediation branches, or keep them unmerged.
3. Separately: whether to commission Batch 05, decide M5, or upload
   the optional independent-gates workflow variant.
