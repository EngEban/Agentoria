# Batch 01 Final Closure Remediation K1–K6 — evidence

Base remote: continuation `4d5eb2d`, main `15b467b` untouched, PR #1/#2 unmerged.

- K1 Installer lifecycle: `scripts/windows_installer_lifecycle.ps1` + workflow step.
  Silent install, sidecar presence, installed launch, supervisor ready
  (health+authenticated status), unauthenticated 401/403, health 200,
  no orphan sidecars, silent uninstall, files removed. Status: UNVERIFIED
  until Windows CI run with updated workflow.
- K2 WebView2: explicit `webviewInstallMode: downloadBootstrapper, silent`
  in tauri.conf.json + registry presence step. Missing-runtime behavior:
  BLOCKED (no clean Win11 without WebView2 available).
- K3 AppContainer adversarial: `tests/probe.rs` + `appcontainer_adversarial_matrix`
  (outside read/write, profile/credentials, env allowlist, network, junction,
  memory limit, child terminate). Status: BLOCKED as evidence until Windows CI.
- K4 Ruff: pyproject.toml (E,F,W,I,UP,B; E501 excluded documented;
  per-file E402/B023 justified), `ruff check` + `ruff format --check` PASS
  locally (ruff 0.17.8), workflow step added. PROVEN locally.
- K5 PR sync: BLOCKED — connector has no ref fast-forward; no merge/snapshot
  workaround used.
- K6 Local: unit 157 passed after Ruff formatting; frontend/Rust unchanged
  except isolation tests (rustfmt clean). Full CI pending parent workflow upload.

Classifications: K4 PROVEN (local); K1/K2 UNVERIFIED; K3/K5 BLOCKED;
live providers/PostgreSQL/exactly-once remain not proven.
Batch 01 remains OPEN / NOT READY pending Windows CI evidence.
