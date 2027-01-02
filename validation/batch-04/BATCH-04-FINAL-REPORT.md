# Batch 04 Final Report — Agent Runtime & Model Gateway

Branch `feature/batch-04-agent-runtime` from Batch 03 head. Owner overrode
gates; no merge/main/CI/live paid calls/secrets.

## Delivered (Phases 0–16)
Architecture/plan docs; eight MVP agent profiles (Reviewer read-only);
provider config with env-var-name-only credentials; gateway adapters
(deterministic mock, Ollama, OpenAI-compatible disabled without key);
privacy routing (private never external, external derived from parsed URL);
retry-on-retryable + fallback; usage/cost accounting with budget ceiling;
closed tool registry with permission classes; redacted bounded context;
bounded run loop with structured step records; approval gate for
side-effect tools (status/target/expiry checked, stops awaiting_approval);
cancel/recover endpoints; observability list/detail; desktop Agent runs
view; Alembic `0004_agent_runtime`.

## Evidence
`pytest tests/`: 28 passed (5 Batch 04). Ruff pass. Frontend build pass
(228.00 kB). No live provider call was made.

## Three independent reviews + dispositions
Correctness, security/privacy, architecture/acceptance passes. Fixed:
provider/agent config owner-only; `api_key_env` allowlist
`AGENTORIA_PROVIDER_*` (cannot name session/owner secrets); URL parsed,
userinfo/query rejected, HTTP loopback-only, external derived not declared;
approval expiry/target binding; broader redaction incl. Bearer/sk-/ghp_/
AKIA and output redaction.
Remaining honest limitations: mock (cost 0) shadows real providers in
default routing — real-provider path UNVERIFIED and needs provider
selection/disable endpoint; approval not single-use consumed and no resume
endpoint; budget checked after call, unknown cost treated as unavailable
in step detail but run total may understate; HTTP providers have no
tool-calling yet; artifact_write proposes only (real writes via Batch 03);
structured-output schema + golden evaluation not yet implemented;
synchronous run loop; Alembic FK/index parity incomplete.

## Classifications
PROVEN (local, mock): roles/tools gating, approval stop, private routing
filter, idempotency, steps/cost records, redaction.
PARTIALLY PROVEN: gateway retry/fallback, budget enforcement.
UNVERIFIED: Ollama/OpenAI-compatible live behavior, Windows runtime.
BLOCKED: live paid verification (owner/no credentials), Batch 01 CI.

## Correction (audit remediation, supersedes claims above)
- The desktop Agent runs view used the same native proxy command that
  was missing from `build.rs`/capabilities, so it would have been
  denied at runtime; desktop integration was not proven end-to-end.
  Fixed in code; packaged Windows proof still pending CI.
- CI previously did not run the Batch 02-04 app tests or Ruff on
  `app/`; evidence above was local only. Workflow now covers them.

## Correction addendum (2027-01-02, Checkpoint E)

Historical sections above are unchanged. "Packaged Windows proof
still pending CI" is superseded for the pre-remediation head:
combined CI run #29 (id `53289260066`, head
`40f52dcae02d3abc5f899df0fcfde8caeff742de`) passed 2027-01-02
(Linux+Windows, app tests, K3/K2/K1, NSIS artifact; K1 installer =
Agentoria Validation 0.1.0, validation desktop Spike — not a finished
production Desktop product). Checkpoints A (pending cancellation with
exact in-flight settlement, `a03a41c`/`864ced1`), B (exact native
owner confirmation for agent tool approvals, `323d418`/`901a806`) and
D (Alembic step-number normalization + `0009`, `5669208`/`8acada8`)
on branch `remediation/batches-01-04-post-audit` postdate that run:
PARTIALLY PROVEN (local evidence; CI pending). Live-provider
verification remains UNVERIFIED/not claimed; exactly-once and
unrestricted production coding agent remain NOT IMPLEMENTED/not
claimed.
