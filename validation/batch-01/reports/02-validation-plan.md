# Prompt 02 — Architecture Lock & Validation Plan

**Status: PASS**

## Owner-confirmed decisions (Accepted)
English-first; Desktop-first; Windows primary; Linux distribution target; Android last; SaaS deferred; single owner; local-first MVP; GitHub Releases is distribution only; no manual Python for end users.

## Approved architectural direction (to validate, not production-build)
Modular Monolith; Control Plane / Execution Plane separation; SQLite + SQLAlchemy + Alembic locally; Model Gateway; deterministic workflow/task state; Cost Ledger; Local Resource Manager; structured handoffs; Tauri Native Commands proxy with credentials outside WebView; attempt-level workspace isolation; fencing + leases.

## Requiring technical proof / Proposed or Deferred
LangGraph role (ADR-003 Proposed), PyInstaller vs alternative, WebView2 method (Proposed), exact Windows isolation mechanism, Linux packaging feasibility, exact Model Gateway implementation. Celery/Redis/Kafka deferred/not in MVP. ADR-006 Android sync Deferred.

## Reference fixture: Agentoria Validation Desk
Disposable fixture under `fixtures/validation-desk/`: tiny Python API health/task logic, simple React interface source, testable workspace, controlled file-modification scenario. It is not Agentoria production code.

## Golden Tasks
| # | Task | Expected |
|---|---|---|
| GT1 | Valid API health-check implementation | `/health` returns structured ok; tests pass |
| GT2 | Invalid implementation | Failing test is detected and reported, not promoted |
| GT3 | Write outside authorized workspace | Rejected, logged, original untouched |
| GT4 | Stale worker write/artifact | Rejected by fencing/attempt isolation; newer attempt unaffected |
| GT5 | Interrupted execution recovery | Durable state resumes/requeues safely; unknown external op not auto-retried |

## Prompt gates
| Prompt | Objective | Dependencies | Evidence | Pass condition | Fail/block condition |
|---|---|---|---|---|---|
| 01 | Baseline | none | audit report | root/changes/env known | unsafe isolation |
| 02 | Plan/ADR | 01 | this + ADR-status | all gates defined | ambiguous scope |
| 03 | Tauri host | 02 | frontend build, config review | native build+launch | no Rust/WebKit => BLOCKED native |
| 04 | Sidecars | 03 config | Linux binaries, timings; Windows NOT RUN | Windows no-Python installer | no Windows => BLOCKED gate |
| 05 | Local API security | 04 backend | negative tests | no secret in React; unauthorized rejected | any bypass |
| 06 | LangGraph | 02 | checkpoint/HITL tests | resume + boundary | state ownership leak |
| 07 | Model Gateway | 02 | mock contract tests | common contract, honest live status | fabricated live result |
| 08 | Runner isolation | 02 | stale/path/process tests | stale cannot touch/promote | escape succeeds |
| 09 | Reliability/ledger/resources | 08 concepts | SQLite/Alembic tests | fencing/recovery/reconcile/budget | stale accepted or ledger mismatch |
| 10 | Linux + final audit | 03-09 | Linux proof + final report | honest gate | critical proof missing => validation not complete |

Official docs consulted 2026-12-31: Tauri v2 capabilities and sidecar pages; LangGraph persistence docs.
