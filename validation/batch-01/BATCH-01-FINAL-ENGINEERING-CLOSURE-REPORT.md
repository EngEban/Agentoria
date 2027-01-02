# Batch 01 Final Engineering Closure Report (01R.10 Continuation K–Q)

Recommendation: **NOT READY — REMEDIATION REQUIRED**

Reason: Windows runtime/NSIS install proof and AppContainer adversarial
runtime proof require the updated CI workflow run (parent browser upload);
code is implemented and compile-verified for the Windows target, but not
yet runtime-proven. No merge performed; main unchanged at 15b467b.

## K — CI repair
- Hash-locked lock fixed for Windows (pefile, pywin32-ctypes pinned+hashed).
- Cross-process tests use spawn; POSIX isolation tests skip explicitly on
  Windows with fail-closed proof test.
- Gateway timeout deterministic.
- CI evidence: run 53026741868 Linux green; Windows install+unit+sidecars+
  frontend passed, Tauri failed only on missing backend sidecar name —
  fixed in updated workflow (both sidecars, exact triple names).
- Updated workflow ready locally at .github/workflows/validation.yml
  (actions SHA-pinned, Node 24.24.0, npm 10.9.4, exact PR-head checkout,
  Linux unit/integration/packaging, Windows NSIS bundle + artifacts).
  Connector cannot push workflow files; parent uploads via browser.

## L — Rust/Tauri/sidecar
- rust-toolchain.toml pinned 1.101.0; Cargo.lock committed; icons generated
  deterministically by build.rs.
- Real sidecar lifecycle: stdin-only session secret, health+authenticated
  status before ready, bounded restart/backoff, Job Object (Windows,
  suspended->assign->resume) / process group (Unix), tree cleanup.
- cargo check/clippy/fmt PASS for x86_64-pc-windows-msvc; frontend build PASS.
- Remote: 63c7a98. NSIS/runtime: UNVERIFIED pending CI.

## M — OS isolation
- isolation.rs: AppContainer profile, zero capabilities (no network),
  explicit no-handle-inheritance, env allowlist, workspace-only ACL,
  Job Object memory/process limits, suspended creation, fail-closed.
- Non-Windows refuses untrusted execution (tested).
- cargo check windows target PASS; pushed b3fe852.
- Adversarial runtime proof: BLOCKED pending Windows CI run.

## N — Cross-process fencing/promotion
- SQLite ownership (monotonic generation, CAS claim/renew/expire),
  immutable staging + transactional publication pointer, stale rejection.
- Spawn multiprocess tests pass. Remote 7474585.

## O — Audit findings
- Legacy/quarantine conservative budget, read-only schema fingerprint,
  gateway deep immutability, explicit secret-ingestion policy. Tests pass.

## P — Validation (local Linux)
- Unit: 157 passed. Integration: security test fixed to correct scope
  (WebView/capabilities secret-free; native layer holds secret) and passes;
  full integration group rerun in CI.
- Windows: see K CI evidence; full matrix pending updated workflow.

## Q — Independent audit
- Findings tracked in REMEDIATION-TRACKING-FINAL.md; no unresolved
  Critical/High in locally-provable scope. Remaining BLOCKED: Windows
  runtime/NSIS install, AppContainer runtime adversarial proof, PR#1
  fast-forward sync (connector cannot FF; parent/browser or owner action).

## Guarantee classification
- PROVEN: provenance, Linux regression, SQLite financial/fencing/
  cross-process, secret policy scope, gateway contract, hash-locked deps.
- PARTIALLY PROVEN: filesystem isolation vs child pathnames, Linux packaging.
- UNVERIFIED: Windows runtime, WebView2, NSIS install, live providers, PostgreSQL (refused).
- BLOCKED: AppContainer runtime proof (pending CI), exactly-once, Foundation Validation.

## Correction addendum (2027-01-02, Checkpoint E) — supersedes pending-CI claims above

The sections above are historical (state at their date) and unchanged.
Since then, the updated workflow was uploaded and the combined
four-batch CI run **passed**: run #29, id `53289260066`, head
`40f52dcae02d3abc5f899df0fcfde8caeff742de`, 2027-01-02 — Linux and
Windows green, including K3 AppContainer adversarial matrix (exact
1 passed), K2 WebView2 presence gate, K1 installer lifecycle, and
NSIS artifact upload. Therefore "NSIS/runtime: UNVERIFIED pending CI",
"Adversarial runtime proof: BLOCKED pending Windows CI run", and the
UNVERIFIED/BLOCKED classification lines above are superseded for the
Spike scope: K3/K2/K1 are PROVEN on Windows CI at that head.

Scope limit, explicit: K1's proven installer is **Agentoria
Validation 0.1.0** from this validation desktop Spike. Windows CI
packaging success is not a finished production Desktop product, and
AppContainer is proven as a spike only — it is NOT integrated into
the production runner/execution spawn path, so production OS
sandboxing remains NOT IMPLEMENTED/not claimed. Still UNVERIFIED:
WebView2 missing-runtime behavior on a clean machine, live providers.
Still BLOCKED: workflow updates reach GitHub only via owner browser
upload; PR #1 fast-forward sync via connector. Exactly-once external
execution remains not claimed. The other reports in this directory
(`BATCH-01-REPORT.md`, `BATCH-01-PLATFORM-CLOSURE-REPORT.md`,
`POST-AUDIT-VERIFICATION.md`, remediation reports, evidence/) are
historical records of their dates; where they say CI/AppContainer/
NSIS proof was pending or blocked, this addendum and
`validation/ADVERSARIAL-AUDIT-3-BATCH01-04.md` Addendum 2 carry the
current state. Post-audit remediation Checkpoints A–D (branch
`remediation/batches-01-04-post-audit`) postdate the green run and
are PARTIALLY PROVEN (local evidence; CI pending).
