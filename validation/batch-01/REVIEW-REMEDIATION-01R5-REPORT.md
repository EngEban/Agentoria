# Batch 01R.5 — Legacy Identity Collision Elimination

Branch: `review/batch-01r5-legacy-identity` (from `review/batch-01r4-legacy-ledger` @ remote 3638e4e)
PR #1 not merged; main untouched; no 01B/MVP.

## Root cause
Migration 0005 assigned `reservation_id='legacy:'||id` to ungrouped
historical entries. A legitimate reservation already holding exactly
that id collided: `_reservation_state` treated it as immutable legacy
history and `reconcile_reservation` updated every row sharing the id.

## Chosen design
Separate explicit legacy-entry identity: new UNIQUE column
`legacy_entry_id` (`legacy-entry:<id>`, unique because id is the PK,
enforced by DB constraint); ungrouped entries keep
`reservation_id=NULL` — they are not reservations. Distinct column =
distinct namespace: no legacy identity can join, equal, or be
addressed as a reservation_id, so collision is impossible by
construction, not by prefix convention. Reconciliation
(`reconcile_legacy_entry`, alias `reconcile_reservation`) targets only
`legacy_entry_id AND legacy_ungrouped=1`. Lifecycle APIs refuse a
legacy identity explicitly, but reservation namespace wins: a
legitimate reservation whose id textually equals a legacy-entry
identity remains fully usable (legacy rows have NULL reservation_id
and never enter its totals). Ungrouped history stays immutable after
acknowledgement (01R.4 semantics preserved).

Rejected: collision-checked generated reservation_id (still one
namespace; future caller-chosen ids could collide; reconcile would
need marker filtering forever) and longer/random prefixes (prefix is
not proof of ownership).

## Migration behavior
Upgrade: adds markers + legacy_entry_id, marks only NULL-reservation
financial rows; legitimate rows untouched. Downgrade: drops only
migration-owned columns, never writes reservation_id — amounts and
legitimate identities (incl. `legacy:...`) preserved exactly; marks
are intentionally irreversible metadata. Amended pre-merge (spike,
no production schema): DBs that ran earlier 0005 forms must be
recreated.

## Adversarial tests (CP2)
Populated pre-migration DB: ungrouped legacy ids 1-3 plus legitimate
reservations `legacy:1`, `legacy:2` (exact old generated ids) and
`legacy-entry:1` (exact new identity text). Proven: legitimate
settle/replay-conflict/refund-idempotency/release lifecycle correct;
acknowledging all legacy entries modifies no legitimate row; legacy
immutable; no duplicate entries; global committed exact at each step
(590 -> 220); two downgrade/re-upgrade cycles preserve every amount
and identity exactly. Reliability suite 35 passed.

## Evidence (CP3)
Fresh venv + clean npm ci on exact remote source
`70d51f9ac0dd57b7ef0e52d7a32210efe668fd36`: unit 85, integration 4,
packaging 1, frontend build exit 0. See
`evidence-remediation-01r5/provenance-manifest.txt`. Local tests are
not independent verification.

## Classifications
- Proven (POSIX/SQLite): identity-collision elimination, legitimate
  lifecycle preservation, legacy immutability, amount/identity
  preservation across migration cycles.
- Partially Proven: dependency reproducibility (pinned direct, not
  hash-locked).
- Unverified: PostgreSQL, Windows.
- Blocked: OS isolation, Foundation Validation.
