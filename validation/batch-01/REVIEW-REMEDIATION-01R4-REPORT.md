# Batch 01R.4 — Legacy Ledger Integrity & Evidence Provenance

Branch: `review/batch-01r4-legacy-ledger` (from PR #1 branch head
`b95fbbcbf63a59901d4c7d455e836635b855e59f`). PR #1 not merged; main untouched.

## CP1 — Immutable ungrouped legacy history
Root cause: migration 0005 gave each legacy entry its own identity and
`reconcile_reservation()` clearing the mark made an isolated legacy
`reserved` entry settle/release-eligible while its historical partners
stayed separate — duplicate release/settlement could corrupt committed.
Chosen design: ungrouped legacy entries are immutable accounting
history, marked by explicit migration-owned `legacy_ungrouped=1`;
acknowledgement clears only `reconciliation_required` (idempotent,
amount-neutral) and never enables mutation. Rejected: owner-supplied
grouping reconstruction (no UI/owner workflow exists in spike scope;
fabrication risk), acknowledgement-as-unlock (the defect itself).
Also: negative legacy committed no longer creates budget headroom
(`_effective_committed` adds back the legacy deficit in reserve/settle/
adjust budget checks). Adversarial tests: reserved+released,
reserved+actual+released, refund/adjustment mixes, repeated ack,
settle/release/refund/adjust attempts after ack with committed/totals
asserted unchanged, negative-committed headroom, new reservations
after migration. Reliability suite 33 passed.

## CP2 — Downgrade safety
0005 amended pre-merge (PR unmerged, no production schema; DBs that ran
the pre-01R.4 form must be recreated): downgrade clears `reservation_id`
only where `legacy_ungrouped=1`, never by `legacy:` prefix. Populated
test with legitimate pre-existing `legacy:owner-1` reservation proves
identity + all amounts preserved through upgrade/downgrade/re-upgrade.
Marks are intentionally irreversible metadata; amounts are lossless.

## CP3 — Evidence provenance
01R.3 cited local-only SHA `cb5cfd8...` (snapshot pushes; not on
GitHub; content published as `481f208`). Fresh gates rerun against
existing remote SHA `3246a8d4dc641a713d329fc7fabed7fdcf2be672`:
unit 83 passed, integration 4, packaging 1, frontend build exit 0.
Manifest + logs: `evidence-remediation-01r4/`. Not independent verification.

## Classification
Proven (POSIX/SQLite spike): legacy immutability, no duplicate
settlement/release/refund/adjustment via lifecycle APIs, downgrade
identity/amount preservation, budget headroom invariant.
Partially Proven: dependency reproducibility (pinned direct, transitive
not hash-locked). Unverified: PostgreSQL, Windows. Blocked: OS
isolation/untrusted execution, Foundation Validation.
