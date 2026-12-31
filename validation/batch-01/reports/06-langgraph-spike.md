# Prompt 06 — LangGraph Technical Spike

**Status: PASS (spike scope)**

Versions: langgraph 1.3.6, langgraph-checkpoint-sqlite 3.2.0, Python 3.12.3. Official LangGraph persistence docs consulted: checkpointers persist thread graph state for HITL/fault tolerance; MemorySaver does not survive restart, SqliteSaver is local file-based.

## Graph
Owner Request → Planner → Task Structurer → Reviewer → Approval interrupt → Resume/Reject → Execute-or-block. Mock deterministic nodes; no model calls, no eight-agent company.

## Evidence — 4 passed
- Structured state/transitions/trace verified.
- SQLite checkpoint: graph paused at `approval`, checkpointer/graph objects closed and reopened over same DB file, resumed with `Command(resume='approved')`, completed with exact trace.
- Rejection resumes to `rejected-or-cancelled`; execution side effect does not run.
- Failed node surfaces RuntimeError; retry safety depends on node idempotency/external-effect classification, not checkpointing alone.
- Boundary test: graph approval does not mutate Control Plane task status; only explicit Control Plane transition does.

## Recommendation for ADR-003
Keep ADR-003 **Proposed**, with LangGraph suitable as an Agent Run orchestration candidate inside Execution Plane, not owner of company state. Control Plane must own tasks/approvals/costs/leases/fencing/artifact promotion; external side effects require reliability layer because checkpoint resume can re-enter nodes.
