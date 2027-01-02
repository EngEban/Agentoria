# Adversarial Audit — Batches 01–04 (2027-01-01)

Enemy-auditor line-by-line review of all code in Batches 01–04, root-cause
redesign fixes only (no band-aids), invariant/regression tests added.

## Verdict
READY TO PUSH for owner review. NOT merged, Batch 04 not pushed before this
audit. Windows/AppContainer/NSIS runtime remains UNVERIFIED until CI on the
owner laptop; live providers UNVERIFIED; exactly-once BLOCKED (not claimed).

## High findings fixed
- Batch02: approval bypass via direct archive/complete/cancel (owner-only now);
  create_all breaking Alembic (migration-at-startup + stamp + parity FK/index/
  checks, env metadata all tables, 0005); unknown approval action fail-open.
- Batch03: fictional authorization (bound execution.run approval consumed once,
  stored input/timeout, claim rechecks, owner-only review); cancel×publish race
  (conditional transitions); unknown retry quarantine + max attempts; spawn/
  artifact failure stuck running; unbounded output/concurrency; predictable
  fencing/runner identity; workspace symlink cross-execution; artifact path trust.
- Batch04: redirect Authorization leak + SSRF private/encoded/DNS-rebinding
  (pinned IP, no redirects); reusable unbound approval (bound+consumed+resume);
  caller-chosen privacy classification (derived floor, rederive external);
  provider-controlled budget (reserve-before-call, usage validation, unknown
  cost honest); mock shadowing real providers (explicit selection/disable).
- Batch01/Rust: missing Tauri capability killed all desktop views; owner secret
  auto-attached (native confirmation, fail-closed); shared AppContainer SID/ACL
  leak (per-workload profile + revoke); begin_tool_operation uncompletable;
  installer script could kill foreign processes/delete user data; workflow did
  not test Batches 02–04 (now does, clippy -D warnings, exact K3).

## Medium/Low fixed (selection)
Pagination/expiry sweep, company singleton race, memory DB, dbPath URL encoding,
idempotency fingerprints/empty keys, false audit events, patch semantics, strict
types, auth header downgrade, audit seq ordering, synchronous=FULL, heartbeat
caps, cost actual on every ending, malformed provider payloads, CAS everywhere,
redaction expansion, context preservation, frontend error/double-submit/stale,
Windows quoting, timeout enforcement, supervisor reap, temp DB fallback removed,
run_all signal returncode, gateway fallback classification, secret-policy
unicode confusables/token shapes, past-clock fencing rejection, false doc claims
corrected in final reports.

## Evidence (local)
- tests/ (Batches 02–04): 114 passed.
- Batch01 spikes (gateway/reliability/isolation/langgraph/sidecars): 162 passed.
- Ruff check + format: clean (app/tests/alembic).
- Frontend build: success 229.55 kB / gzip 71.44 kB.
- rustfmt: verified by Batch01 fixer; not re-run in final pass (rustfmt absent
  in this shell) — CI covers it.
- One pydantic UnsupportedFieldAttributeWarning in tests (Header alias) remains;
  cosmetic, tracked.

## Unfixed / honest limits
- Windows runtime, AppContainer adversarial, NSIS lifecycle, WebView2 absence:
  UNVERIFIED until laptop CI.
- artifact_write remains a recorded proposal, not a real write (Batch03 path).
- No live provider calls; HTTP via pinned-transport seam tests.
- Owner native confirmation Windows-only; other platforms fail-closed.
- PR #1 fast-forward sync still BLOCKED by connector.
