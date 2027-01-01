# Batch 02 Implementation Plan

Phases 0–10 executed sequentially: discovery/design, domain, persistence,
project API, task lifecycle, approvals, audit/events, desktop views,
restart persistence, security/failure tests, docs + 3 review passes.

Remediation to acceptance (after the three review passes): atomic
conditional updates for version/transition/approval decisions, Rust native
proxy wiring (`control_plane_request` + supervisor connection state +
owner secret), Alembic `env.py`/`alembic.ini` + revision 0002 with
fresh/upgrade/downgrade tests, approval separation of duties with atomic
effects and expiry, Host/Origin/body guard, expanded
security/concurrency/recovery tests.

Known limitations: the packaged backend sidecar binary is still the
Batch 01 validation backend until Batch 01 Windows closure, so the proxy
is wired and unit-tested but not yet proven against a packaged Control
Plane sidecar on Windows; no CI per owner deferral.

Correction (audit remediation): the native proxy command was not
registered in `build.rs`/capabilities, so WebView invokes would have
been denied at runtime, and the owner secret was auto-attached on any
approval-decision invocation (not proof of the human owner). Both are
fixed in code (capability registration + native owner confirmation,
fail-closed off Windows); packaged Windows proof is still pending CI.
