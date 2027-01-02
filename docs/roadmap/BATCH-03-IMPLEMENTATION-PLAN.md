# Batch 03 — Implementation Plan

Sequential phases, local tests only (CI deferred by owner decision):
0 discovery/architecture (this doc + architecture doc);
1 domain models + Alembic 0003; 2 state machines; 3 authorization bridge
from Batch 02 tasks/approvals with idempotency; 4 leases/fencing with race
tests; 5 Runner process + envelope validation; 6 per-attempt workspaces;
7 process supervision/cancellation; 8 results/artifacts (hash, atomic
publish); 9 cost/resource records; 10 recovery/reconciliation;
11 observability endpoints; 12 desktop integration (Executions view via
native proxy); 13 adversarial tests; 14 docs + three independent reviews +
`validation/batch-03/BATCH-03-FINAL-REPORT.md`. No merge without owner
approval; no autonomous agents/providers/shell in this batch.
