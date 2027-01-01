> **SUPERSEDED:** current verdict is NOT READY — see BATCH-01-FINAL-ENGINEERING-CLOSURE-REPORT.md and PRE-CI-INDEPENDENT-AUDIT.md.

# Agentoria Batch 01 Final Remediation (01R.6) — Tracking

Scope: validation spike only. No Batch 02/01B/MVP, no merge, `main` untouched.
Guarantee language: **Proven** = executed test evidence in this environment;
**Partially proven** / **Unverified** / **Blocked** are used where proof is
narrower. Nothing here claims an OS sandbox or exactly-once external
execution; both remain explicitly BLOCKED/unproven (see `os_isolation.py`
and the reliability module docstring).

Status legend: OPEN (not started in this checkpoint) · IN PROGRESS ·
FIXED (code + tests, evidence below) · BLOCKED.

Checkpoint A covers **H1 + H2 only**. Checkpoint B (01R.7) covers M1–M9 and Lows. Findings are recorded here,
verified against the code at local HEAD `8494ce5` (branch
`review/batch-01-final-closure`), and left OPEN for later checkpoints.
Where a finding could not be fully confirmed from code alone, that is
stated instead of inventing detail.

## High

### H1 — Secret denylist bypassable by ordinary names — FIXED (Checkpoint A)
- Severity: High. Components: `spikes/runner-isolation/isolation.py`
  (`_is_excluded`, seeding in `Runner.create_attempt`, write/read/artifact/
  promote guards), `test_isolation.py`.
- Root cause (verified by reproduction before the fix): exclusion was a
  small exact-name/glob denylist matched only against the final component
  plus a fixed directory set. `_is_excluded` returned `False` for
  `prod.env`, `config.env`, `id_dsa`, `auth_token.json`,
  `service-account.json`, `secrets/x.txt`, `credentials/x.txt`, so all of
  them were seeded into the agent workspace.
- Required fix: layered, default-deny-sensitive policy (not a longer
  superficial denylist): name normalization (case, Unicode NFC, trailing
  dots/spaces, both separators, backup-suffix stripping), hidden-file
  default-deny with a small safe allowlist, sensitive-directory denial at
  any depth, env-file class (`*.env`, `env.*`, `*envrc`), key-material
  extensions and SSH `id_*` identities, credential-token/phrase detection
  on the compacted name, known credential files, plus a content layer
  refusing PEM/OpenSSH private-key material under any name at
  seed/write/promote time. Same predicate guards seed, write, read,
  artifact and promote.
- Tests: adversarial accepted/rejected matrices, original attack scenario
  re-run (all six named bypasses + `secrets/`/`credentials/` trees must
  not seed and must be recorded in `excluded_files`), case/extension/
  hidden/backup variants, private-key content under an innocuous name,
  and legitimate files (`app.py`, `README.md`, `config.py`,
  `settings.json`, `auth.py`, `.gitignore`, `docs/tokenizer.md`, …) still
  seeding. See Checkpoint A evidence at the bottom.
- Residual limit (documented, not hidden): a plaintext secret inside an
  innocuously named ordinary file (e.g. a password typed into
  `notes.txt`) is not detectable by name policy; the private-key content
  layer covers key material only. This is filesystem seeding hygiene,
  NOT an OS sandbox.

### H2 — Runner fencing check-then-act without a lock — FIXED (Checkpoint A)
- Severity: High. Components: `spikes/runner-isolation/isolation.py`
  (`Runner.create_attempt/write/read/diff/artifact/promote/expire/
  spawn_writer/cancel_processes`), `test_isolation.py`.
- Root cause (verified by forced interleaving before the fix):
  `create_attempt` held `self._lock` while superseding, but
  `write`/`promote`/`expire` validated fencing outside any lock.
  Superseding an attempt from another thread *after* promote's final
  `_validate` and during its write loop let the stale attempt finish and
  write both files into the promotion root.
- Required fix: one re-entrant lock (`threading.RLock`) serializing every
  fencing transition and every protected mutation, with `_validate`
  executed inside the same critical section as the mutation it protects
  (write, read, diff, artifact, promote, expire, spawn, cancel, create).
  Linearization: either the protected operation completes entirely before
  supersede/expire (it was still the current attempt), or supersede/
  expire wins and the operation is rejected as stale before mutating.
  No exactly-once claim: this is in-process mutual exclusion only.
- Tests: forced interleavings (supersede attempted mid-promote-write and
  mid-write must block until the operation linearizes, then the old
  attempt is stale), expire-then-reacquire with old worker rejected,
  concurrent write/expire and promote/supersede races, deadlock guard
  (bounded joins), independent runs unaffected. See evidence below.
- Residual limit: per-process only (see M9); a second process or a child
  process holding a pathname is outside this lock. Not an OS sandbox.

## Medium

### M1 — `change_budget` compares against raw committed, not effective — FIXED (Checkpoint B)
- Components: `spikes/reliability/service.py` (`change_budget`,
  `configure_budget`, `_committed`, `_effective_committed`).
- Verified in code: `change_budget` rejects `amount < _committed(totals)`
  (raw), while reserve/settle/adjust enforce against
  `_effective_committed` (raw + legacy-deficit offset). With a negative
  legacy history the budget can therefore be lowered below the effective
  committed amount, after which settling an existing hold is throttled
  by `BudgetExceeded` even though the hold predates the change.
  `configure_budget` inserts a new budget with no committed check at all,
  so a first budget can be configured below already-committed legacy
  amounts.
- Required fix: both paths compare against `_effective_committed` inside
  the same ledger transaction; decide and document whether lowering to
  exactly effective-committed (zero headroom, existing holds settle up to
  their hold) is allowed. Tests: negative-legacy fixture, lower-budget
  boundary, settle existing hold after change, configure below committed.

### M2 — Closed budget blocks later settle/adjust; real cost unrecordable — FIXED (Checkpoint B)
- Components: `service.py` (`close_budget`, `_budget_conn`,
  `settle_reservation`, `adjust_reservation`, `refund_reservation`,
  `release_reservation`).
- Verified in code: `_budget_conn` raises `budget is closed` for every
  caller, and settle/adjust call it for the ceiling check, so after
  `close_budget` a real incurred cost can no longer be settled or
  adjusted into the ledger. (Refund/release do not call `_budget_conn`
  and remain possible — asymmetry to resolve deliberately.)
- Required fix: closing stops *new* reservations; settlement/adjustment
  of pre-existing holds must remain recordable (with the ceiling rule for
  closed budgets defined explicitly: record actuals, flag overage, never
  silently drop a real cost). Tests: close with open hold, settle above/
  below hold, adjust after close, reserve after close still refused.

### M3 — Migration 0004 fails on dirty legacy data, no quarantine path — FIXED (Checkpoint B)
- Components: `spikes/reliability/alembic/versions/0004_persistent_budget.py`.
- Verified in code: upgrade adds check constraint
  `ck_ledger_amount_by_kind` over existing `ledger_entries` with no
  pre-scan. Legacy rows violating it (e.g. `reserved`/`refunded` ≤ 0,
  `actual` < 0, `adjustment` = 0, unknown kinds) make the batch alter
  fail mid-migration with a raw constraint error and no quarantine/
  report path; the operator cannot tell which rows block or preserve
  them aside.
- Required fix: pre-flight scan naming offending rows, quarantine table
  or explicit owner-acknowledged handling that preserves amounts, and a
  resumable upgrade. Tests: dirty fixtures per violation class, clean
  upgrade unchanged, amounts preserved exactly.

### M4 — Old-form 0005 rows (`legacy:<id>` in `reservation_id`) undetected — FIXED (Checkpoint B)
- Components: `0005_legacy_ledger_reconciliation.py`, `service.py`
  (`_reservation_state`, `reconcile_legacy_entry`).
- Verified in code: current 0005 only marks rows with
  `reservation_id IS NULL`. A database that ran the earlier 0005 form
  (rows already carrying `reservation_id='legacy:<id>'`,
  `legacy_ungrouped=0`, `legacy_entry_id` NULL after re-upgrade) is not
  detected: those rows look like an ordinary reservation, so lifecycle
  operations (including a second release of an already-released legacy
  hold) remain possible. The 0005 docstring currently says such
  databases "must be recreated" — that is a documented limitation, not a
  detection/repair path.
- Required fix: detect old-form rows (pattern + absence of legitimate
  lifecycle provenance), migrate them into the legacy identity namespace
  or refuse with an explicit, actionable error; never silently treat
  them as live reservations. Tests: old-form fixture, double-release
  attempt refused, legitimate `legacy:`-prefixed reservation (01R.5
  collision case) still usable.

### M5 — `Store.__init__` mutates schema via `create_all`, raw error on unmigrated DB — FIXED (Checkpoint B)
- Components: `service.py` (`Store.__init__`), `models.py`.
- Verified in code: constructor calls `Base.metadata.create_all(engine)`
  unconditionally — opening a store silently creates missing tables
  (schema mutation outside migrations, and on a partially migrated DB it
  can create current-shape tables that then confuse Alembic), and on an
  unmigrated/old-shape DB the failure surfaces as a raw SQLAlchemy error
  rather than an actionable "run migrations" message.
- Required fix: constructor verifies schema revision/shape read-only and
  raises a typed, actionable error; table creation only via migrations
  (or an explicit, opt-in bootstrap for fresh DBs). Tests: fresh DB,
  unmigrated legacy DB, partially migrated DB, no mutation on open.

### M6 — No recovery path for `unknown` results; no TTL for leaked reservations — FIXED (Checkpoint B)
- Components: `service.py` (`save_tool_result`, `tool_result`,
  `reserve`/`settle_reservation`/`release_reservation`).
- Verified in code: `unknown` tool results can be recorded and read back
  but there is no reconciliation API to resolve one (confirm
  succeeded/failed with evidence, supersede safely); reservations have
  no expiry/TTL or sweeper, so a hold leaked by a crashed owner blocks
  budget headroom forever until manual release by exact id.
- Required fix: explicit unknown-resolution workflow preserving
  at-most-once recording, and reservation TTL with owner-visible expiry
  that cannot double-settle (settle-after-expiry rule defined). Tests:
  unknown → resolved both ways, conflicting resolution refused, leaked
  hold expires and frees headroom exactly once.

### M7 — Gateway validation does not enforce its contract — FIXED (Checkpoint B)
- Components: `spikes/model-gateway/gateway.py` (`Gateway._validate`,
  `Adapter.generate`), `test_gateway.py`.
- Verified in code: `_validate` checks identity, structured-is-dict-if-
  present, usage shape, and cost `kind` only. It does not require
  `structured` to be present when `req.structured` was requested, does
  not reject negative/non-finite cost amounts, and does not check
  `latency_s` (NaN/negative accepted). `_validate` does not even receive
  the request, so request-dependent contract checks are impossible today.
- Required fix: pass the request into validation; enforce structured
  presence/type when requested, finite non-negative cost amount when
  `kind='estimated'` (and `amount is None` when unavailable), finite
  non-negative latency, text type. Tests: adversarial fake adapters
  returning each violation; valid mocks still pass.

### M8 — Two integration tests pass for the wrong reason — FIXED (Checkpoint B)
- Components: `spikes/local-api-security/test_security.py`
  (`test_occupied_port_fails`), `spikes/python-sidecars/tests/test_backend.py`
  (`test_duplicate_and_ambiguous_headers_rejected`).
- Verified in code: `test_occupied_port_fails` launches the backend with
  `--port` but no `--stdio-config`, so it exits on the missing/invalid
  session-secret path regardless of whether the port is occupied — the
  assertion (`returncode != 0`) cannot distinguish the causes.
  `test_duplicate_and_ambiguous_headers_rejected` sends a single
  `Content-Length: 5_0` header (no duplicates at all) and accepts
  `400 or 422`, so it passes via malformed-length handling, never
  exercising the duplicate-header guard in `backend.py`.
- Required fix: occupied-port test must reach the bind step (valid
  config/secret) and assert the bind failure specifically;
  duplicate-headers test must send genuinely duplicated critical headers
  and assert the `duplicate_header` response. Tests are the fix; both
  must fail against a backend with the respective guard removed.

### M9 — Runner/ResourceManager fencing & capacity are per-process, undocumented limit — FIXED as documented boundary (Checkpoint B); multi-process remains BLOCKED
- Components: `isolation.py` (`Runner` in-memory attempts/tokens),
  `service.py` (`ResourceManager` in-memory `_leases`).
- Verified in code: both keep state in process memory only. Two Runner
  processes over the same roots, or two ResourceManager processes, do
  not fence or capacity-limit each other; a restart loses attempt/lease
  state. The ResourceManager docstring notes it is not OS enforcement
  but neither component states the single-process boundary as an
  explicit guarantee limit.
- Required fix: document the boundary precisely in both docstrings and
  the batch report (single-process proof; multi-process needs DB/file
  locking or a supervisor — BLOCKED/unverified until built), or
  implement cross-process state. Tests: doc assertions at minimum;
  two-process test if implemented.

## Low (grouped) — Checkpoint B dispositions
- L1 FIXED: MAX_LEASE_S=3600 (job/ResourceManager), MAX_RESERVATION_TTL_S=7d; over-ceiling refused.
- L2 FIXED: ledger_entries.scope (0006), reserve(scope=) enforced per scope, settle/adjust/refund/release derive the reservation's scope, legacy deficit offsets global only.
- L3 FIXED: promotion ownership marker; foreign/other-attempt non-empty target refused unless allow_reuse=True.
- L4 DOCUMENTED (not fixable in spike scope): spawn_writer pathname limit stated in its docstring; OS isolation BLOCKED.
- L5 FIXED: expire/supersede close the attempt fd; reap_inactive() drops records, optional workspace removal; tokens never reset.
- L6 FIXED: stdio-config parsing clean/secret-free, strict int port.
- L7 FIXED: downgrade losses documented in 0003/0004/0005/0006 docstrings (0004 restores quarantined rows).
Original finding text below for traceability.
- L1 Lease bounds without ceiling: `_valid_lease` (reliability) and
  ResourceManager TTL accept any positive finite value (e.g. 10^9 s),
  effectively disabling expiry. Add documented maxima.
- L2 Budget scope half-implemented: `budget_config.scope` exists and
  configure/change/close accept `scope`, but reserve/settle/adjust always
  use the default `'global'` via `_budget_conn(conn)` and ledger entries
  carry no scope — non-global scopes are configurable but never enforced.
- L3 Promotion target reuse: `promote(name=...)` happily writes into an
  existing promotion directory, merging with/overwriting prior promotion
  content (relied on by the deleted-files test); no freshness/ownership
  marker distinguishes one promotion from another.
- L4 `spawn_writer` by pathname: the child receives an absolute path and
  writes with user privileges; fencing/cancellation is best-effort
  process-group kill, not a capability. Documented spike limit; keep
  explicit.
- L5 Attempt/fd leaks: superseded/expired attempts keep their workspace
  fd in `_attempt_fds` and their directory forever; `close()` is manual
  and there is no attempt GC. Long-lived Runner leaks fds/disk.
- L6 Backend config parsing: `backend.py` `--stdio-config` parsing
  (`json.loads`, `int(cfg.get('port'))`, secret length) raises raw
  tracebacks on malformed config instead of a clean, secret-free error;
  port bool/float coercion via `int()` is unchecked before the range
  test.
- L7 Downgrade losses undocumented: 0003 downgrade drops
  `reservation_id`/`idempotency_key` (identity + idempotency history
  lost) and 0005 downgrade drops legacy marks/identities; 0004 documents
  its loss, 0003/0005 do not state theirs as prominently (0005 notes
  marks are "intentionally irreversible metadata" — amounts/identities
  preserved; 0003 is silent). Document each downgrade's exact loss.

## Checkpoint A evidence (H1/H2)
- Pre-fix reproduction (executed): `_is_excluded` returned `False` for
  all of `prod.env`, `config.env`, `id_dsa`, `auth_token.json`,
  `service-account.json`, `secrets/x.txt`, `credentials/x.txt`; and a
  forced interleaving superseding an attempt after promote's final
  fencing check, during its write loop, let the stale attempt write
  both files into the promotion root.
- H1: local commit `8c090fb`, pushed snapshot remote commit
  `a4dfa9e27eb4f2f9ad05ad84877aa18352cd6859` on
  `review/batch-01-final-closure` (verified via `list_commits` head).
  New tests: original attack scenario, adversarial rejected/accepted
  name matrices, private-key content under any name, excluded-files
  recording. Isolation suite after H1: 30 passed.
- H2: this checkpoint's second commit (local/remote SHAs in the
  Checkpoint A report; snapshot push verified via `list_commits`).
  New tests: supersede-mid-promote forced interleaving (supersede
  blocks, promote linearizes while current, old worker then stale),
  supersede-wins-first rejection, expire-then-reacquire old-worker
  rejection across write/read/diff/artifact/promote/spawn,
  write/expire and promote/supersede race loops with bounded joins
  (no deadlock, no torn/stale promotion), expire-blocks-until-write.
  Isolation suite after H2: 35 passed.
- Full unit gate: `.venv-01r5/bin/python scripts/run_all.py unit`
  -> **94 passed** (isolation + reliability + gateway + backend +
  langgraph). Integration/packaging gates were not run in Checkpoint A
  (unchanged surfaces; M8 concerns those tests and stays OPEN).
- Proven: H1/H2 fixes within the in-process, POSIX, spike scope above.
  Partially proven: name-policy coverage is class-based, not exhaustive
  over every possible secret filename. Unverified: Windows. Blocked:
  OS sandbox, exactly-once, multi-process fencing (M9).

## Checkpoint B evidence (01R.7: M1–M9 + Lows)
- Design decisions: budget lowering/configuring to exactly effective
  committed is allowed (zero headroom); closing a budget stops new
  reservations only -- pre-existing holds settle/adjust/refund/release
  after close, overage recorded with note='overage:closed-budget',
  never dropped. Unknown results resolve only with evidence, original
  recording preserved, conflicting re-resolution refused. Reservation
  TTL expiry is by sweeper (explicit + opportunistic in reserve);
  settle-before-sweep linearizes, settle-after-sweep refused; release
  is exactly-once via held-recheck + per-reservation idempotency key.
  Migration 0004 quarantines dirty rows verbatim (amounts preserved,
  excluded from committed, restored on downgrade). Old-form 0005 rows
  are converted in-migration and guarded in service for already-migrated
  DBs; a legitimate singleton named legacy:<own row id> is
  indistinguishable from old-form output and handled fail-safe
  (documented). Store verifies schema read-only; create_all only on a
  completely empty DB (opt-out via bootstrap_schema=False). M9 is a
  documented single-process boundary, NOT implemented cross-process:
  multi-process fencing/capacity and OS sandbox remain BLOCKED.
- Gates (executed): unit 109 passed (was 94 at Checkpoint A),
  integration 4 passed (packaged backend rebuilt; occupied-port test
  now reaches bind with valid config and asserts the bind error),
  packaging 1 passed. Duplicate-header test mutation-checked: with the
  guard removed it fails (422, not 400 duplicate_header).
- Proven: M1–M8 fixes and L1/L2/L3/L5/L6/L7 within POSIX/SQLite spike
  scope. Partially proven: M4 fail-safe ambiguity above; M9/L4 are
  documented limits, not implementations. Unverified: Windows,
  PostgreSQL. Blocked: OS sandbox, exactly-once external execution,
  multi-process fencing/capacity.
- Commits/pushes: see Checkpoint B report (local/remote SHA per group,
  each verified via list_commits head + adjacent sync record).

## Checkpoint C evidence (01R.8: fresh adversarial review, new findings N1–N10)
Fresh review of the complete implementation (all spikes, code only for
desktop-shell), not limited to H/M/L findings. Every finding below was
reproduced by execution against local HEAD `9ca3d5a` before being
recorded; unproven suspicions were dropped, not recorded.

### N1 — Secret-name policy bypassed by double extensions and ordinary variants — FIXED (Checkpoint C)
- Severity: Medium. `spikes/runner-isolation/isolation.py`
  (`_name_is_excluded`, `_is_excluded`).
- Reproduced: `_is_excluded` returned False for `prod.env.txt`,
  `cert.p12.txt`, `key.pem.txt`, `token.json.txt`, `wallet.dat.txt`,
  `signing.p12.bak.txt` (only the final extension was examined),
  `prod.env.local` / `config.env.production` (env not at an edge),
  `kubeconfig.yaml` / `kube-config.yaml`, `terraform.tfstate`,
  `prod.tfvars`, `authkey.p8`, `deploy_key.json` / `signing-key.json` /
  `key.json` / `ssh_key` / `access-key.json`, bare `shadow`, and
  directory components that are themselves sensitive files
  (`prod.env/config.txt`, `id_rsa/config.txt` via write/read paths).
- Fix: examine the name with trailing extensions stripped recursively,
  env as any dot-segment, kubeconfig variants, tfstate/tfvars/p8 key
  extensions, key-bearing data names, known `shadow`, and apply the
  file-name predicate to every directory component. Legitimate names
  (`monkey.json`, `keyboard.json`, `tokenizer.json`, `environment.txt`,
  `config.json`, `settings.py`) must still seed. Residual: secrets
  inside generically named config (`database.yml`, `settings.py`) are
  not name-detectable; documented, not claimed.

### N2 — User idempotency keys can block reservation TTL expiry; reserve replay ignores scope — FIXED (Checkpoint C)
- Severity: Medium. `spikes/reliability/service.py` (`_expire_conn`,
  `_valid_key`, `reserve`).
- Reproduced: settling/adjusting another reservation with
  `idempotency_key='expire:<open-rid>'` (or reserving with that key)
  makes the sweeper skip that hold forever (sweep `[]`, committed
  unchanged) — internal expire keys and user keys share one namespace.
  Replaying `reserve` with the same key but a different `scope`
  silently returned the original reservation in the other scope.
- Fix: reserve the `expire:` prefix (reject user keys), sweeper
  proceeds with a unique key when its key was pre-claimed by a
  different operation (held-recheck in the serialized transaction is
  the double-release guard), replay checks scope.

### N3 — Migration 0004 downgrade loses quarantined rows on id reuse; 0006 not resumable — FIXED (Checkpoint C)
- Severity: Medium. `alembic/versions/0004_persistent_budget.py`,
  `0006_scope_ttl_resolution.py` (same class in 0002/0003).
- Reproduced: quarantined row id=2 (`reserved -777`) deleted from
  ledger; a new entry reused id=2 (SQLite rowid reuse); downgrade
  `INSERT OR IGNORE` then dropped the quarantine table — the -777 row
  was permanently lost, contradicting "amount-lossless downgrade".
  Upgrade 0004 likewise deletes a dirty row even if quarantine insert
  was ignored due to a conflicting pre-existing id. A partially
  applied 0006 (scope column added, version unstamped) fails re-run
  with raw `duplicate column name: scope`.
- Fix: restore/quarantine preserves amounts under a fresh id when the
  original id is taken by different content; 0002/0003/0006 upgrades
  check existing columns/constraints/indexes before adding.

### N4 — Store schema verification accepts constraint-free shape; FKs not enforced — FIXED (Checkpoint C)
- Severity: Medium. `service.py` (`_verify_or_bootstrap_schema`,
  engine creation).
- Reproduced: tables with exactly the model columns but no check/
  unique constraints and a stamped head were accepted; a duplicate
  idempotency key and a negative `reserved` row could then be
  inserted (committed -400). `attempts.job_id` FK is decorative:
  SQLite `foreign_keys` pragma never enabled, orphan attempt inserted.
- Fix: verify required check constraints, unique column sets and the
  attempts FK (names differ between create_all/migrated, column sets
  do not); enable `PRAGMA foreign_keys=ON` on every connection.

### N5 — Amounts beyond SQLite int64 leak raw OverflowError — FIXED (Checkpoint C)
- Severity: Low. `service.py` budget/ledger amount validation.
- Reproduced: `Store(budget_cents=10**30)` and
  `ledger_add('estimated', 10**30)` raise raw `OverflowError`.
- Fix: one documented cents bound (int64) enforced with LedgerError
  on budget/reserve/settle/refund/adjust/ledger_add paths.

### N6 — Clock/token validation gaps; NULL-lease running job stuck forever — FIXED (Checkpoint C)
- Severity: Low. `service.py` (`renew`, `register_result`,
  `recover_expired`, `claim`, `ResourceManager`).
- Reproduced: `renew(now='x')` raw TypeError; `recover_expired(now=nan)`
  silently recovers nothing; fencing token `True`/`1.0` accepted as
  token 1 by renew; a `running` job with `lease_expires=NULL` can
  neither be claimed nor recovered; `ResourceManager(min_available_mb=-5)`
  disables the memory floor, `available_mb='lots'` raw TypeError.
- Fix: `_valid_now` on every clock-taking API, int-only fencing
  tokens, NULL-lease running jobs recoverable/claimable, validated
  memory parameters.

### N7 — Gateway deadline/contract gaps beyond M7 — FIXED (Checkpoint C)
- Severity: Medium. `spikes/model-gateway/gateway.py`.
- Reproduced: adapter sleeping 1.0s under `timeout_s=0.1` was accepted
  (deadline only bounded fallback); `latency_s=999`, currency `usd`/
  `12$`, `usage={}`, `usage={'inputTokens':10**30}`, 5MB text all
  accepted; `classification=['public']` raw TypeError (unhashable),
  `structured='false'` treated as structured request.
- Fix: request validated before the adapter (types), elapsed-time
  deadline check on success (a blocking adapter cannot be preempted —
  that remains BLOCKED, but its late response is no longer accepted),
  latency bounded by the request deadline, ISO currency shape, usage
  keys/bounds, text/structured size caps, adapter registry validation.

### N8 — Duplicate session/content-type headers ambiguous; Host case — FIXED (Checkpoint C)
- Severity: Low. `spikes/python-sidecars/src/backend.py` GuardMiddleware.
- Reproduced: duplicated `X-Agentoria-Session` (right-then-wrong)
  authenticated — guard dict and FastAPI header parsing disagree on
  which value wins; duplicated Content-Type likewise accepted;
  `Host: LOCALHOST:<port>` rejected though hostnames are
  case-insensitive. A session secret containing characters that cannot
  be sent in a header (e.g. emoji) is accepted at startup and then
  can never authenticate.
- Fix: session/content-type join the duplicate-header guard, Host
  compared case-insensitively, secret validated as header-sendable.

### N9 — Runner lifecycle/promote-recovery/resource gaps — FIXED (Checkpoint C)
- Severity: Low. `spikes/runner-isolation/isolation.py`.
- Reproduced: promote failing mid-write leaves a non-empty markerless
  target; retry by the SAME attempt is refused as foreign content
  (no recovery path). Promote onto an existing file raises raw
  NotADirectoryError. `write` with bytes / `read` of non-UTF8 raise
  raw AttributeError/UnicodeDecodeError. Use after `close()` raises
  raw KeyError. `Runner` with a missing original leaks an fd and
  creates root/promotion dirs before failing. `expire` via a
  DIFFERENT Runner expires another Runner's attempt. No file-count
  bound: seeding/diff/promote scale unboundedly (2000-file seed
  accepted; promote snapshots all changed content in memory).
- Fix: ownership marker written first with in-progress/complete
  status (same-attempt retry recovers, other attempts still refused),
  typed errors, closed-state guard, init validates original before
  creating/pinning anything and closes fds on failure, expire/cancel
  ownership check, documented file-count/depth/snapshot caps with an
  iterative walk. Residual: killpg pid-reuse race and pathname child
  remain documented limits (OS isolation BLOCKED).

### N10 — LangGraph stale approval across thread reuse; tautology test; desktop status claim; sidecar line bound — FIXED (Checkpoint C)
- Severity: Low. `spikes/langgraph/test_langgraph_spike.py`,
  `spikes/desktop-shell/src-tauri/src/main.rs`,
  `spikes/python-sidecars/src/runner.py`, `scripts/run_all.py`.
- Reproduced: re-invoking a completed thread with a new request
  carries `approval='approved'` and `result='executed-after-approval'`
  into the new run's state before any new approval.
  `test_company_state_boundary` asserted on a local dict only and
  could not fail. Desktop `app_info` claimed
  `backend_status='managed-by-native-layer'` while no sidecar
  management exists (`backend_status` command says placeholder).
  Runner `serve` reads unbounded stdin lines and silently ignores
  unknown commands. `run_all.py` silently ignores extra arguments.
- Fix: planner resets approval/result for a new request, boundary
  test drives the real graph, desktop status states the placeholder
  honestly, bounded serve lines with explicit unknown-command error,
  run_all rejects extra args.

Blocked/out-of-scope confirmed again in this review (documented, not
claimed): OS sandbox/untrusted-code execution, Windows/native Tauri,
PostgreSQL ledger locking, live providers, exactly-once external
execution, cross-process Runner/ResourceManager fencing, preempting a
blocking in-process adapter, killpg pid-reuse race, plaintext secrets
in generically named files.

Checkpoint C was pushed as one snapshot commit on
`review/batch-01-final-closure`: local HEAD `259b821` corresponds to
remote `e132f3be862b588200fb989936288e4f92bfb41d` (verified via
`list_commits`). Gates at that point: unit 128, integration 4,
packaging 1.

## Checkpoint D evidence (01R.9: final validation + independent audit)
Fresh-environment validation on local `259b821` (remote `e132f3b`):
unit 128, integration 4, packaging 1, frontend build -- all exit 0.
The independent final audit of the complete diff vs `main`
(`15b467b`, 51 files) then reproduced four further defects by
execution; all are FIXED with tests in Checkpoint D:

### D1 — Cumulative ledger SUM overflows int64 (Medium, financial) — FIXED
- Reproduced: two informational `estimated` entries of MAX_CENTS, or
  three reserve/release cycles at a MAX_CENTS budget, made
  `ledger_totals()`/`committed_cents()`/`reserve()` raise raw SQLite
  `OperationalError: integer overflow`, although every individual
  amount and the net committed value are in range. N5 bounded single
  amounts; cumulative append-only history was unbounded.
- Fix: exact Python summation in `_totals_conn`/`ledger_totals`/legacy
  offset (O(rows), same scan as SQL SUM); totals may exceed int64
  exactly. Tests: both reproductions now exact, reserve unblocked.

### D2 — Session/cookie/auth data files and local data stores seeded (Medium, security) — FIXED
- Reproduced `_is_excluded=False` for `private.json`, `auth.txt`,
  `cookies.json`, `session.json`, `bearer.txt`, `jwt.json`, `otp.txt`,
  `login.json`, `keystore.json`, `export.har`, `app.db`, `db.sqlite`,
  `dump.sql`, `dotenv.txt`, `wp-config.php`, `local_settings.py`,
  `htpasswd`.
- Fix: credential-bearing data-file name class (data extensions only;
  `auth.py`/`session.py` code still seeds), db/sqlite/sqlite3/har
  extensions, database-dump names (`dump.sql`; `schema.sql` source
  still seeds), known files `wp-config.php`/`local_settings.py`/
  `settings_local.py`/`dotenv`/`htpasswd`. Residual unchanged:
  secrets inside generically named config are not name-detectable.

### D3 — Gateway cost amount unbounded; provider/tools types raw (Low) — FIXED
- Reproduced: estimated amount `1e308` accepted; `generate(['x'],...)`
  raw TypeError; 100k tools accepted.
- Fix: amount cap 10^12, provider/fallback must be strings, tools
  list capped at 128. Tests added.

### D4 — Scope/id/note type errors leak raw driver errors (Low) — FIXED
- Reproduced raw sqlite ProgrammingError for list scope in
  change/close budget, list job_id in reserve/tool_result, int note.
- Fix: `_valid_scope`/`_valid_optional_id`/note validation on all
  affected paths; typed LedgerError. Tests added.

Final gates and closure: see `BATCH-01-CLOSURE-REPORT.md` and
`evidence-remediation-final/` (fresh venv from pinned requirements,
clean `npm ci`, exact commands/exit codes/counts, provenance
manifest). Blocked/unverified classifications are unchanged:
Windows/native Tauri, OS isolation/untrusted execution, PostgreSQL,
live providers, exactly-once external execution, cross-process
fencing/capacity, OS resource limits.

Final status (01R.9 Checkpoint D): all H/M/L/N/D findings FIXED or
documented boundary (M9, L4); final fresh validation on tested source
`9f39712`: unit 132, integration 4, packaging 1, frontend build, all
exit 0. Closure report: `BATCH-01-CLOSURE-REPORT.md` --
READY FOR FINAL HUMAN APPROVAL. No merge; `main` untouched; PR #1
content synchronized by snapshot sync commit (not SHA fast-forward).

## 01R.10 addendum
CP-A provenance PROVEN; CP-D cross-process capacity/fencing tests added;
CP-E secret classes/setuid/spawn/close fixed; CP-F intent-first unknown;
CP-G hash lockfile verified. BLOCKED: Windows/Tauri runtime, AppContainer
OS isolation, CI landing (connector 403 on workflow files; browser route
required). Open audit items: promotion cross-process claim, legacy
multi-row/quarantine budget interaction, schema fingerprint, gateway
metadata freezing, sidecar lifecycle/identity, Tauri sidecar integration,
Cargo.lock. Recommendation: NOT READY — REMEDIATION REQUIRED. No merge.

## Checkpoint N/O evidence (01R.10 continuation, owner-authorized)
Branch `review/batch-01r10-platform-closure`. No merge; `main` untouched.

### N — Persistent cross-process Runner fencing + promotion — FIXED (tested scope)
- `spikes/runner-isolation/fencing.py` (new) + `isolation.py`:
  SQLite `runner_ownership` (run_id PK, monotonic generation, owner,
  attempt_id, lease expiry, status) with atomic claim/renew/expire
  CAS in BEGIN IMMEDIATE transactions; claim always advances the
  generation, renew requires the exact unexpired generation, expire
  CAS cannot touch a successor. `Runner(ownership_db=..., owner_id=...,
  lease_s=...)` validates every protected operation against the
  persistent row, so supersede/expire/lease-lapse by any process
  fences stale attempts (write/read/diff/artifact/promote/spawn).
- Promotion in cross-process mode writes a complete immutable staging
  tree (unique name, read-only, manifest of file hashes) and swaps a
  transactional publication pointer (`runner_publications` + history)
  in one transaction that re-checks ownership: that transaction is
  the linearization point, a stale publisher's pointer never moves,
  readers resolve the whole old or whole new tree.
  `publication()`/`resolve_publication(verify=True)` expose and verify
  the pointer/manifest. Publication names belong to the first run;
  takeover needs allow_reuse=True.
- Tests (`test_cross_process_runner.py`, spawn): 4-process claim race
  (generations 1-4, exactly the max generation writes/publishes),
  lease-expiry reclaim fencing the old process's publish, 3-process
  publication-name race (one winner), monotonic generation across
  restart/close, renew/expire CAS, immutable staging + tamper
  detection, name ownership, foreign ownership-DB shape refused,
  in-process mode unchanged without ownership_db.
- Limits: cooperative processes on one host sharing roots + ownership
  DB; NOT an OS sandbox, pathname children unconstrained, no
  exactly-once claim. Windows filesystem isolation remains BLOCKED.

### O — Audit findings closure
- Legacy multi-row/quarantine budget (reliability/service.py):
  ungrouped legacy credits no longer net against holds/actuals before
  owner review of EVERY legacy row (positive contributions only;
  reviewed net floored at zero). Quarantined rows reserve
  abs(amount) budget uncertainty; NULL/non-integer amounts are
  unbounded and fail new financial operations closed, while
  pre-existing holds still settle/adjust, recorded and flagged.
  `effective_committed_cents()` / `budget_uncertainty()` expose the
  conservative quantity; raw committed totals unchanged.
- Schema fingerprint read-only verification: canonical whole-schema
  fingerprint (tables, column affinity/nullability/PK/default, FKs,
  uniques, check name+normalized SQL, indexes, views/triggers, table
  options), exactly two accepted provenances (create_all, migrated
  head) with enumerated allowances. Existing DBs are verified via
  SQLite mode=ro before the engine connects; refusal leaves the file
  byte-identical (tested incl. CHECK(1) weakening, extra
  table/column/trigger/view/index, dropped index, head mismatch).
- Gateway metadata deep immutability: adapter metadata frozen +
  classifications frozenset-copied, Gateway snapshots adapters,
  read-only registry, metadata fingerprint re-verified before
  dispatch; Request/Response frozen with deep-frozen nested
  containers; validation returns a snapshot immune to retained
  adapter references. Simulation knobs remain mutable.
- Secret ingestion explicit policy: `INGESTION_POLICY` decision table
  + `ingestion_decision()` API in isolation.py; matrix tests cover
  every policy row including deliberate allows (config.json,
  settings.py, auth.py, tokenizer.json, schema.sql, safe dotfiles)
  and seed/write/read/artifact/promote application. Residual stated:
  plaintext secrets in generically named config are not detectable
  by name; content layer covers known key/token shapes only.

Still BLOCKED/unverified (unchanged): Windows/Tauri runtime,
AppContainer OS isolation, CI landing via connector (403 workflows),
PostgreSQL, live providers, exactly-once external execution.
Recommendation remains NOT READY until those platform proofs land;
N/O close the cross-process fencing/promotion and the four audit
items above within the tested Linux/SQLite scope.
