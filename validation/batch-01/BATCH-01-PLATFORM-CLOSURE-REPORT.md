# Batch 01R.10 — Platform & Security Foundation Closure Report

## Recommendation: NOT READY — REMEDIATION REQUIRED

Windows/native Tauri runtime, AppContainer OS isolation, and CI evidence
remain BLOCKED by an exact platform/permission blocker (below). No merge.

## Identities
- main: 15b467b67be4f2fc628d63e12a1d56d1b282a51f (unchanged, ancestor of PR)
- PR #1 head at start: 69edc1c36e8d3a94bf2476b68232dd1cf518e1f9, tree 01b7f8a8629940dae5d17f46625c9c635652a850
- closure branch remote: a638ffaeb77081616f90e1cf83dba6661bb8fbce (same tree)
- continuation branch: review/batch-01r10-platform-closure (from PR head)
- CP-A remote a339585, CP-D remote 8b0fc6d, CP-E/F remote 73fa956, CP-G remote 5441dc1
  (snapshot-push content-equivalent commits; local SHAs differ, content verified)

## Checkpoint A — Provenance: PROVEN
Exact PR HEAD retested in fresh venv: unit 132, integration 4, packaging 1,
frontend build ok. Tree identity across PR/closure/local verified.

## Checkpoint B — Windows/Tauri: BLOCKED
Exact blocker: landing .github/workflows/validation.yml via the GitHub
connector fails 403 "Resource not accessible by integration" (no workflows
permission); no direct git push credentials; generic subagent cannot use
the live browser. Workflow file prepared locally (Linux + windows-latest
jobs: hash-locked install, unit, native PyInstaller sidecars, frontend,
cargo tauri build) pending browser-route upload by parent agent. Tauri
shell remains placeholder (no sidecar spawn in Rust) — native runtime,
WebView2, NSIS, process-tree cleanup UNVERIFIED.

## Checkpoint C — OS isolation: BLOCKED
No AppContainer/restricted-token implementation or Windows adversarial
evidence. Filesystem checks are application-level only. Linux untrusted
execution must fail closed (os_isolation.py reports BLOCKED).

## Checkpoint D — Cross-process: PARTIALLY PROVEN
SharedResourceManager (SQLite BEGIN IMMEDIATE capacity leases, monotonic
generation fencing) + multiprocess barrier tests: claim race (1 winner/4),
budget (3/10 at cap), capacity (2/6), tool-result recorded once (1/6),
stale rejection after reclaim. Runner promotion cross-process claim and
attempt state remain in-memory — PARTIALLY PROVEN.

## Checkpoint E — Secret ingestion: PARTIALLY PROVEN
Added wallet/oauth/npmrc/shadow/totp/age/archive classes, NFKC, content
scanners (age/PuTTY/SSH2/token/JWT, case-insensitive), setuid stripping,
spawn workspace-identity check, close() cancels children. No exhaustive
secret-detection claim; config.json deliberately allowed (false-positive
tradeoff, content layer still applies).

## Checkpoint F — Financial/migration: PARTIALLY PROVEN
Intent-first unknown state (begin_tool_operation), clock-skew bound,
tool-result lookup by (job,key) only. Legacy multi-row/quarantine/schema
fingerprint findings from independent audit remain open (see tracking).

## Checkpoint G — Reproducibility/CI: PARTIALLY PROVEN
requirements-lock.txt hash-locked (pip-compile --allow-unsafe
--generate-hashes), clean --require-hashes install verified; Node/npm
pinned. CI workflow cannot land via connector (403) — CI evidence BLOCKED.
Cargo.lock absent (no Rust toolchain here) — UNVERIFIED.

## Checkpoint H — Capability honesty
PostgreSQL refused explicitly; live providers UNVERIFIED (mocks only);
exactly-once not claimed; unknown state explicit; unsupported platforms
fail closed for untrusted execution.

## Checkpoint I — Regression: PROVEN (Linux scope)
Fresh lock venv, exact continuation source: unit 138 passed, integration
4 passed, packaging 1 passed, frontend build ok. Windows/CI not run.

## Checkpoint J — Independent audit
Fresh adversarial audit found 20 findings (cross-process, unknown-intent,
secret classes, spawn/close, setuid, legacy, schema, trusted-caller,
claim races, gateway honesty, sidecar lifecycle, Tauri integration,
locking, caps). High items D/E/F partially fixed above; remaining open
items recorded in REMEDIATION-TRACKING-FINAL.md addendum.

## Guarantee classification
PROVEN: provenance, Linux regression, SQLite budget/idempotency recording,
cross-process capacity/claim/budget (tested scope).
PARTIALLY PROVEN: filesystem isolation, secret ingestion, financial
invariants, reproducibility, gateway contract.
UNVERIFIED: Windows runtime, PostgreSQL, live providers, Cargo.lock.
BLOCKED: OS isolation, untrusted execution, Windows packaging, CI
evidence, Foundation Validation.

## Checkpoint N/O addendum (01R.10 continuation)
N: persistent cross-process Runner fencing (SQLite ownership,
monotonic generation, CAS claim/renew/expire) + immutable staging /
transactional publication pointer, spawn-tested. O: conservative
legacy multi-row/quarantine budget policy, read-only whole-schema
fingerprint verification, gateway metadata deep immutability, and
explicit secret-ingestion policy table/tests. Detail and limits in
REMEDIATION-TRACKING-FINAL.md (Checkpoint N/O evidence).
Recommendation unchanged: NOT READY — Windows/Tauri runtime,
AppContainer OS isolation and CI evidence remain BLOCKED. No merge.
