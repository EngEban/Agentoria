# Batch 02 Architecture — Control Plane Foundation

Modular monolith: FastAPI + SQLAlchemy + SQLite (WAL, FK on, busy_timeout),
Alembic migrations (`alembic/env.py`, `alembic.ini`, revisions 0001–0002),
Tauri 2 + React desktop. Control Plane is the sole source of truth; no LLM
decides state.

Domains: Company, Projects (active/archived), Tasks
(draft→pending→ready→in_progress→completed, blocked/failed/cancelled per
`TASK_TRANSITIONS`), Approvals (pending→approved/rejected/cancelled/expired,
idempotency key, single decision, TTL), Audit records written in the same
transaction as each state change.

Concurrency: every versioned mutation is one conditional UPDATE
(`WHERE id=? AND version=?`, transitions also pin the source status,
approval decisions pin `status='pending'` and unexpired), so stale writers
lose atomically with 409. Task creation conditionally touches the project
row in the same transaction, serializing against a concurrent archive.

Approvals: closed action set (`project.archive`, `project.restore`,
`task.complete`, `task.cancel`) bound to its target type. Approving applies
the effect conditionally in the decision transaction; an impossible effect
rolls the decision back (approval stays pending). Separation of duties:
the session credential identifies the service/agent caller, a distinct
owner credential identifies the human owner; only the owner may
approve/reject, never their own request; the requester or owner may cancel.

Local API guard: Host allowlist (loopback only), Origin allowlist
(Tauri/loopback), duplicate critical headers rejected, streaming body cap
64 KiB, constant-time secret comparison, fail-closed short secrets.

Desktop: React views call the Rust `control_plane_request` native command
(registered in `build.rs` and granted as `allow-control-plane-request` in
the default capability — both are required, and CI guards their presence);
the host validates method/path, attaches the session secret, and forwards
to the loopback backend, publishing the connection only while the backend
is verified ready. Secrets and port never reach the WebView. The owner
secret is NEVER auto-attached on a WebView invocation: approval
approve/reject first requires explicit native owner confirmation outside
the WebView (Windows MessageBox, default No; platforms without a native
dialog fail closed and refuse the decision), because any WebView script
could otherwise invoke the proxy and self-approve. `app/backend_main.py` is the Control
Plane sidecar entry (stdio JSON config: port, sessionSecret, ownerSecret,
dbPath; binds 127.0.0.1 only).

Errors: `{"error": code}` with 400/401/403/404/409/413/422. Pagination
capped at 100. Backup: copy the SQLite file while stopped (WAL checkpoint
first); restore by replacing the file. No tamper-proof claim for audit
storage.
