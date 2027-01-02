# Batch 01R.3 — Final Engineering Correctness Review

Starting commit: `4f062f365228b810eca92f8b4862748ce25586f9`
Branch: `review/batch-01-remediation` (PR #1, unmerged; main untouched)
Source commit tested in CP5: `cb5cfd850409674c747620a374ca08ad178ae782`
(this report/evidence commit follows it; code under test is identical).

## Checkpoint 1 — Filesystem write atomicity and root trust
Root cause: `_safe_write_bytes` opened the destination inode, checked
hardlink count, then truncated that same inode — a hardlink created
between check and truncate aliases an outside file. Root identity was
path-based (dev+inode re-stat), leaving a validate-then-use window.
Alternatives: (a) flock/lease files — does not stop same-user races;
(b) reject multi-link harder — still racy; (c) temp-file + atomic
rename from pinned directory fds — chosen.
Design: O_EXCL temp in the pinned parent directory, write, fchmod to
the replaced file's mode (or 0600), fsync, renameat over the name,
fsync directory; temp cleaned on failure. Runner pins root/original/
promotion/attempt directory fds at construction and traverses only
from them; `_verify_roots` rejects if a path no longer resolves to the
pinned inode. Promotion writes traverse only from the pinned promotion
fd. Trade-off: replacing a hardlinked name now succeeds (outside inode
untouched) instead of being rejected; inode identity/mtime of replaced
files changes by design.
Tests: isolation 26 passed, incl. concurrent hardlink attacker thread,
ancestor substitution for attempts and promotion, failed-rename
preservation with no temp left, mode preservation.
Classification: Proven on POSIX/Linux. Partially Proven overall
(child processes still receive pathnames). Windows BLOCKED.
Same-user hostile processes can still race names inside the workspace
after a write; this is not an OS sandbox.

## Checkpoint 2 — Persistent financial budget invariant
Root cause: `budget_cents=None` made the caller-supplied argument the
authoritative budget via `_effective_budget`.
Design: `budget_config` table (scope PK, ISO-4217 currency, positive
amount check constraint, active/closed lifecycle). Owner configures
once (`configure_budget`), changes only via `change_budget` (never
below committed), closes via `close_budget`. `reserve`/`settle`/
`adjust` no longer accept a budget argument; the budget is read inside
the same BEGIN IMMEDIATE transaction that enforces committed <= budget.
Constructor budget persists as initial config and a differing restart
argument is rejected. Ledger amount-by-kind check constraint added
(migration 0004; downgrade drops budget state, amounts preserved).
Tests: restart persistence, no-budget refusal, lifecycle, concurrent
overspend from separate Store instances (3 of 10 x 30 against 100).
Classification: Proven on SQLite. PostgreSQL BLOCKED/unverified.

## Checkpoint 3 — Atomic attempt fencing for tool results
Root cause: fencing was optional (`aid=None` skipped it) and validated
in a separate transaction from insertion.
Design: attempt identity + fencing token are mandatory; validation and
insertion run in one BEGIN IMMEDIATE transaction, so reclaim cannot
interleave. Identical replay returns `replayed`, different payload
conflicts, stale workers are refused even for identical replay.
Tests: missing/wrong identity, stale-after-reclaim, concurrent
reclaim vs delayed stale write, 8-writer concurrent recording.
Classification: Proven for at-most-once recording on SQLite.
Exactly-once external execution is explicitly NOT claimed.

## Checkpoint 4 — Legacy ledger migration
Design: migration 0005 preserves every legacy amount exactly, assigns
deterministic per-entry `legacy:<id>` identities to financial entries
lacking reservation identity, and marks them
`reconciliation_required=1`; lifecycle operations refuse marked
reservations until `reconcile_reservation` (owner acknowledgement, no
amount change). No reservation grouping is fabricated. Downgrade is
amount-lossless but intentionally irreversible for marks/identities.
Tests: populated 0001 schema (reserved/settled/released/refunded/
estimated) upgraded to head: amounts and committed total (60)
preserved, marks present, informational entries untouched, new
lifecycle works post-upgrade, downgrade preserves amounts.
Classification: Proven on SQLite for the tested legacy shapes.

## Checkpoint 5 — Reproducibility evidence
Fresh `.venv-fresh` from pinned `requirements-validation.txt`
(transitive versions recorded in the environment, not hash-locked —
Partially Proven), Python 3.12.3, Node v24.22.1, npm 10.9.4.
Commands and results (evidence-remediation-01r3/):
- `.venv-fresh/bin/python scripts/run_all.py unit` — 77 passed
- `.venv-fresh/bin/python scripts/run_all.py integration` — 4 passed
  (binaries rebuilt from source by the test harness)
- `.venv-fresh/bin/python scripts/run_all.py packaging` — 1 passed
- `npm ci && npm run build` (fresh node_modules/dist) — passed
Exact tested source SHA: `cb5cfd850409674c747620a374ca08ad178ae782`.
Local passes are not independent verification.

## Remaining risks / Blocked
- OS-level isolation / safe untrusted-code execution: BLOCKED.
- Windows filesystem/Tauri/NSIS/WebView2 proof: BLOCKED.
- PostgreSQL ledger locking: BLOCKED/unverified.
- Foundation Validation: BLOCKED pending Windows/native proof.
- Transitive dependency hash-locking: Partially Proven.
- Reservations have no TTL/sweeper; `unknown` tool results have no
  reconciliation transition yet.

## Provenance correction (Batch 01R.4 CP3)
The CP5 tested SHA cited above (`cb5cfd8...`) is a local-only commit
(snapshot-push workflow) and is not resolvable on GitHub; its content
was published remotely as `481f208`. Fresh gates were rerun in 01R.4
against existing remote SHA `3246a8d4dc641a713d329fc7fabed7fdcf2be672`;
see `evidence-remediation-01r4/provenance-manifest.txt`.
