# Pre-CI Independent Quality Audit — K1–K6

- Audited local HEAD: `70ae6fe` (remote snapshot `62f4450`), branch `review/batch-01r10-platform-closure`
- Method: read-only inspection. No checkpoint is PROVEN by this audit.
- Skills applied: security_code_audit, code_review_verification, tauri_desktop_apps, github_actions_engineering, python_testing, static_analysis_tools; new skill created: windows_sandbox_installer_audit.

## Findings

### HIGH
1. **AppContainer matrix silently passes when probe missing** — `spikes/desktop-shell/src-tauri/src/isolation.rs:405-408`: returns Ok if `AGENTORIA_PROBE_EXE` unset. CI sets it, but any env regression yields green without exercising isolation. Fix: panic/fail when env missing in CI mode.
2. **Credential canary may not exist** — `isolation.rs:434-442`: reads `%USERPROFILE%\.git-credentials`; if absent, denial is for wrong reason (false positive). Fix: create canary in profile temp location, verify readable outside sandbox first.
3. **Child-persistence case asserts nothing** — `isolation.rs:482-494`: launches spawn-sleep, terminates, no PID death assertion; launch failure also passes (`if let Ok`). Fix: assert launch ok, capture child PID, assert dead after terminate.
4. **Installer lifecycle has no failure cleanup / evidence** — `scripts/windows_installer_lifecycle.ps1:12-16,67`: Step throws; JSON evidence written only on full success; app/sidecars/install remain on failure. Fix: try/finally, always write evidence, kill tree, attempt uninstall.
5. **Force-kill instead of graceful close** — `windows_installer_lifecycle.ps1:55`: `Stop-Process -Force` tests Job Object kill, not app shutdown path. Orphan check after force-kill is weaker than claimed. Fix: CloseMainWindow first, wait, then force as fallback and record which path.

### MEDIUM
6. **Junction creation unchecked** — `isolation.rs:458-466`: mklink status ignored; if creation failed, escape test passes vacuously. Fix: assert link exists.
7. **Memory-limit assertion ambiguous** — `isolation.rs:477-481`: `assert_ne!(Some(0))` also passes on launch failure/timeout. Fix: require specific failure class.
8. **Network test depends on external 1.1.1.1:443** — `isolation.rs:451-455`: runner egress policy could deny for unrelated reason; also no loopback listener control. Fix: local listener + external, distinguish.
9. **No inherited-handle test** despite K3 requirement; env/network/fs covered, handles not.
10. **Backend process matched globally by name** — `windows_installer_lifecycle.ps1:35,57`: any same-name process on runner satisfies/orphan-fails. Fix: scope by executable path under install dir.
11. **No direct authenticated request in lifecycle** — ready line implies host verified auth (`main.rs:520` state=ready), but script itself only tests unauthenticated rejection + health. Acceptable if documented; currently overstated.
12. **Uninstall completion race** — `windows_installer_lifecycle.ps1:63-66`: NSIS uninstaller may spawn copy and exit; fixed 3s sleep. Fix: poll until files gone with timeout.
13. **User-data policy asserted by comment only** — `windows_installer_lifecycle.ps1:66`: no user-data file created/checked.
14. **Ruff installed unhashed in CI** — workflow linux ruff step `pip install ruff==0.17.8` without hashes, inconsistent with hash-locked policy. Fix: add to lock or hash pin.
15. **WebView2 absence untested** — config `tauri.conf.json:46-49` downloadBootstrapper silent; workflow only warns if registry missing. Missing-runtime/network-failure behavior UNVERIFIED; needs clean Win11.
16. **Workflow header stale** — says Cargo.lock absent; lock now exists, `--locked` paths active. Cosmetic but evidence confusion.

### LOW / INFORMATIONAL
17. Ruff config appropriate: E,F,W,I,UP,B; E501 + spike E402/B023 exclusions documented in `pyproject.toml`. No hiding of correctness rules.
18. Workflow YAML valid, least-privilege `contents: read`, actions SHA-pinned, exact-head checkout with provenance assertion, timeouts set, logs uploaded `if: always()`, failure propagates (no continue-on-error). Security tests execute (`cargo test ... appcontainer_adversarial_matrix`) not merely compile — subject to finding 1.
19. 157 unit count referenced in `evidence-remediation-01r10/K1-K6-REMEDIATION.md:21`; not rerun in this read-only audit.
20. Sidecar names in lifecycle (`agentoria-backend.exe`) match Tauri externalBin stripping triple suffix — assumption to confirm in CI, not proven here.

## Conclusions
1. **Ready for Windows CI?** Yes to *run* it — it will produce real evidence — but findings 1–5 should be fixed first or CI green may overstate K1/K3.
2. **False-positive risks:** findings 1,2,3,6,7,10.
3. **Unproven guarantees:** installer runtime, WebView2 absence, AppContainer runtime, PR #1 sync (BLOCKED connector), live providers/PostgreSQL/exactly-once (out of scope, not proven).
4. **Correction necessary before CI:** yes — findings 1–5 are concrete test defects; fix then run CI once.
5. **Exact HEAD:** local `70ae6fe`, remote `62f4450`.

## Dispositions (full Batch 01 line-by-line review)
Fixed: all 5 High + Medium 6-8,10,12-14,16; plus full-scope findings: unbounded runner channel (bounded sync_channel), sidecar env inheritance (env_clear+allowlist), frontend stale status (live polling), control-char log injection, gateway classification enforcement in Gateway, cycle-safe deep-freeze, ingestion empty-path crash, run_all aggregate exit + skip visibility, .gitignore gaps, superseded banners.
Documented/remaining: WebView2 absence (needs clean Win11), cross-process write check-then-act window (promote is transactional; write fencing in-process), schema fingerprint collation edge, intent-first completion via resolve path, migration dirty-type quarantine, PR#1 sync BLOCKED. No checkpoint PROVEN without Windows CI.
