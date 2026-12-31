# Prompt 09 — Reliability, Cost Ledger & Resource Manager Spike

**Status: PASS (spike scope)**

Versions: SQLAlchemy 2.1.10, Alembic 1.20.1, psutil 7.2.2, SQLite via Python 3.12. No Celery/Redis/Kafka.

## Evidence — 5 passed
- Job registration/claim: second worker cannot claim active lease; lease renewal works; after expiry takeover increments monotonic fencing token.
- Stale worker result/artifact registration rejected with `StaleWorker`; newer worker completes.
- Crash/restart simulation: new Store over same SQLite DB recovers expired lease to queued, preserves events/tool results; succeeded tool result is read back instead of re-executed; `unknown` external operation remains unknown (not auto-retried, no exactly-once claim).
- Alembic `upgrade head` creates schema on a fresh SQLite DB.
- Ledger append-only API distinguishes estimated/reserved/actual/adjustment/released_reservation/subscription/local_resource (integer cents). Reconciliation: actual 70 + adjustment -5 = 65; reservation beyond 100-cent budget raises BudgetExceeded. No prices hardcoded; silent modification has no API (DB-level immutability/audit hash remains production work).
- Resource snapshot actual: RAM total 8,386,322,432 B, available 379,858,944 B at measurement, 4 CPU, GPU none-detected. Conservative manager refuses start below 512 MiB available or above concurrency cap; graceful degradation is queue/refuse, not load large models.

## Limits
Single-process SQLite contention, WAL tuning, multi-worker process races, backup/restore, and Windows resource behavior not proved. SQLite limits from FOUNDATION.md remain.
