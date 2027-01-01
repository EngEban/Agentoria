# Post-Audit Remediation Verification

Skills applied: windows_sandbox_installer_audit, security_code_audit, code_review_verification, tauri_desktop_apps, github_actions_engineering, python_testing.

## Finding #9 — inherited-handle adversarial test (implemented)
- Parent creates inheritable (`bInheritHandle=TRUE`) `CreateFileW(GENERIC_READ)` handle to outside-workspace canary; asserts creation succeeded.
- Positive control: ordinary child via `CreateProcessW(inherit=1)` runs probe `handle <value>`; probe `ReadFile`s canary bytes; test asserts exit 0. This proves the handle value is genuinely usable when inheritance is allowed — the boundary is exercised, not vacuous.
- Boundary: same handle value passed to AppContainer child (`launch_isolated`, `CreateProcessW inherit=0`); probe must fail `ReadFile`; test asserts exit 3. Launch failure yields `None` from run_probe and fails the assertion.
- Locations: `spikes/desktop-shell/src-tauri/src/isolation.rs` (matrix, inherited-handle block), `spikes/desktop-shell/src-tauri/tests/probe.rs` (`handle` mode).
- Local evidence: probe type-checks for `x86_64-pc-windows-msvc` (`rustc --emit=metadata`, exit 0); rustfmt clean. Runtime proof requires Windows CI — not claimed here.

## Disposition table (findings 1–16)
| ID | Defect | Fixed | File:lines | Covering test | Result | Remaining limitation |
|---|---|---|---|---|---|---|
| 1 | Matrix silent pass w/o probe | yes | isolation.rs:404-406 | appcontainer_adversarial_matrix expect | local inspect; CI pending | runtime on CI |
| 2 | Credential canary may not exist | yes | isolation.rs cred-canary block | matrix | CI pending | runtime on CI |
| 3 | Child persistence asserts nothing | yes | isolation.rs spawn-sleep block | matrix PID death poll | CI pending | tasklist poll |
| 4 | Installer no failure cleanup/evidence | yes | windows_installer_lifecycle.ps1 try/catch/finally | lifecycle script | CI pending | runtime on CI |
| 5 | Force-kill not graceful | yes | lifecycle CloseMainWindow then force, recorded | lifecycle script | CI pending | GUI close on runner |
| 6 | Junction unchecked | yes | isolation.rs mklink assert + control read | matrix | CI pending | runtime on CI |
| 7 | Memory assertion ambiguous | yes | isolation.rs alloc Some(nonzero) | matrix | CI pending | exit class coarse |
| 8 | Network external-only | yes | isolation.rs loopback listener + external | matrix | CI pending | runtime on CI |
| 9 | No inherited-handle test | yes (this change) | isolation.rs handle block; probe.rs handle mode | matrix + positive control | type-check pass; CI pending | runtime on CI |
| 10 | Backend matched by name globally | yes | lifecycle path-scoped Get-Process | lifecycle script | CI pending | runtime on CI |
| 11 | No direct authenticated request | partial | lifecycle ready line (host-verified auth) documented | lifecycle script | CI pending | secret stays native by design; no direct script auth call |
| 12 | Uninstall race fixed sleep | yes | lifecycle poll files-gone 30s | lifecycle script | CI pending | runtime on CI |
| 13 | User-data comment only | yes | lifecycle APPDATA canary preserved | lifecycle script | CI pending | policy = preserve |
| 14 | Ruff unhashed in CI | yes | .github/workflows/validation.yml ruff hash pin | workflow | local ruff pass | workflow upload pending laptop |
| 15 | WebView2 absence untested | no | tauri.conf.json downloadBootstrapper | none | UNVERIFIED | needs clean Win11 w/o WebView2 |
| 16 | Workflow header stale | yes | workflow header | inspect | done | upload pending laptop |

## Provenance
- Local HEAD before this change: `68124b6`; remote branch HEAD verified `fa2a58d8c27d54a83b4d936cdc99251289080038` (snapshot of 68124b6 content).
- Uncommitted before this change: only untracked `.github/` (workflow, awaiting browser upload).
- This change committed locally and snapshot-pushed; remote SHA recorded in final report.

## Local validation (logs in evidence-remediation-01r10/post-audit-*.log)
- unit: 157 passed, exit 0 (post-audit-unit.log)
- ruff check + format --check: pass, exit 0 (post-audit-ruff.log)
- rustfmt isolation.rs + probe.rs: clean (post-audit-rustfmt.log)
- probe windows-target type-check: exit 0. Full cargo check windows blocked locally by tauri-winres llvm-rc absence — CI covers it.
- No Windows runtime proof claimed from local inspection.

## Decision: READY FOR WINDOWS CI
Remaining blockers are evidence/environment only: workflow upload via owner's browser (laptop), Windows CI execution of K1/K3, WebView2-absence clean Win11, PR #1 sync connector limit. No known code defect blocks CI.
