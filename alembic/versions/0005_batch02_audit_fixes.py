"""Batch 02 audit remediation.

Brings every pre-existing database shape to the current models:
create_all-era databases (stamped by the application), databases
migrated by the first revisions of 0001/0003/0004 (which omitted
foreign keys, indexes, and unique constraints), and fresh databases.

Adds: company singleton uniqueness (deduplicating race-created rows,
keeping the earliest), audit ``seq`` AUTOINCREMENT ordering key
(backfilled in created_at/id order), approval request fingerprint,
check constraints, and FK/index/unique parity repairs. Pending
approvals with an unknown or target-mismatched action are cancelled
by ``system`` with an audit record instead of ever being grantable;
decided rows in that state fail the check-constraint step loudly
rather than having history rewritten; the pending row itself is
removed (its id and action preserved in the audit record) because
the check constraint rightly forbids storing it at all. Downgrade removes the added
columns/constraints; parity repairs and the cancellation of unknown
pending approvals are intentionally not reversed.
"""

import json
import uuid

import sqlalchemy as sa

from alembic import op

revision = "0005_batch02_audit_fixes"
down_revision = "0004_agent_runtime"
branch_labels = None
depends_on = None

CHECKS = {
    "company": [("ck_company_singleton", "singleton = 1")],
    "projects": [
        ("ck_projects_status", "status IN ('active', 'archived')"),
        ("ck_projects_version", "version >= 1"),
        ("ck_projects_name", "length(trim(name)) > 0"),
    ],
    "tasks": [
        (
            "ck_tasks_status",
            "status IN ('draft', 'pending', 'ready', 'in_progress', 'blocked',"
            " 'failed', 'completed', 'cancelled')",
        ),
        ("ck_tasks_priority", "priority IN ('low', 'normal', 'high', 'urgent')"),
        ("ck_tasks_version", "version >= 1"),
        ("ck_tasks_title", "length(trim(title)) > 0"),
        ("ck_tasks_category", "length(trim(category)) > 0"),
    ],
    "approvals": [
        (
            "ck_approvals_action_target",
            "(action IN ('project.archive', 'project.restore') AND target_type = 'project')"
            " OR (action IN ('task.complete', 'task.cancel', 'execution.run') AND target_type = 'task')",
        ),
        (
            "ck_approvals_status",
            "status IN ('pending', 'approved', 'rejected', 'cancelled', 'expired')",
        ),
        ("ck_approvals_version", "version >= 1"),
        ("ck_approvals_requested_by", "length(trim(requested_by)) > 0"),
    ],
    "audit_records": [
        ("ck_audit_records_seq", "seq > 0"),
        ("ck_audit_records_event_type", "length(trim(event_type)) > 0"),
    ],
}

# (table, column, referenced table) — every ForeignKey in the models.
FOREIGN_KEYS = [
    ("tasks", "project_id", "projects"),
    ("execution_authorizations", "approval_id", "approvals"),
    ("execution_authorizations", "task_id", "tasks"),
    ("executions", "task_id", "tasks"),
    ("execution_attempts", "execution_id", "executions"),
    ("execution_leases", "attempt_id", "execution_attempts"),
    ("execution_artifacts", "attempt_id", "execution_attempts"),
    ("execution_cost_records", "execution_id", "executions"),
    ("agent_runs", "agent_id", "agent_profiles"),
    ("agent_steps", "run_id", "agent_runs"),
]

UNIQUES = [
    ("approvals", ("idempotency_key",)),
    ("audit_records", ("id",)),
    ("execution_authorizations", ("consumed_execution_id",)),
    ("executions", ("idempotency_key",)),
    ("execution_attempts", ("execution_id", "attempt_number")),
    ("runner_instances", ("name",)),
    ("execution_artifacts", ("attempt_id", "name")),
    ("execution_artifacts", ("attempt_id", "sha256")),
    ("execution_cost_records", ("attempt_id", "kind")),
    ("model_providers", ("name",)),
    ("agent_runs", ("idempotency_key",)),
]

INDEXES = [
    ("ix_projects_name", "projects", ["name"], False),
    ("ix_projects_status", "projects", ["status"], False),
    ("ix_tasks_project_id", "tasks", ["project_id"], False),
    ("ix_tasks_status", "tasks", ["status"], False),
    ("ix_approvals_target_id", "approvals", ["target_id"], False),
    ("ix_approvals_status", "approvals", ["status"], False),
    ("ix_audit_records_event_type", "audit_records", ["event_type"], False),
    ("ix_audit_records_entity_id", "audit_records", ["entity_id"], False),
    ("ix_audit_records_created_at", "audit_records", ["created_at"], False),
    ("ix_execution_authorizations_approval_id", "execution_authorizations", ["approval_id"], True),
    ("ix_execution_authorizations_task_id", "execution_authorizations", ["task_id"], False),
    ("ix_executions_task_id", "executions", ["task_id"], False),
    ("ix_executions_status", "executions", ["status"], False),
    ("ix_executions_correlation_id", "executions", ["correlation_id"], False),
    ("ix_execution_attempts_execution_id", "execution_attempts", ["execution_id"], False),
    ("ix_execution_attempts_status", "execution_attempts", ["status"], False),
    ("ix_execution_leases_attempt_id", "execution_leases", ["attempt_id"], True),
    ("ix_execution_leases_state", "execution_leases", ["state"], False),
    ("ix_execution_artifacts_attempt_id", "execution_artifacts", ["attempt_id"], False),
    ("ix_execution_cost_records_execution_id", "execution_cost_records", ["execution_id"], False),
    ("ix_execution_cost_records_kind", "execution_cost_records", ["kind"], False),
    ("ix_agent_profiles_role", "agent_profiles", ["role"], True),
    ("ix_agent_runs_agent_id", "agent_runs", ["agent_id"], False),
    ("ix_agent_runs_task_id", "agent_runs", ["task_id"], False),
    ("ix_agent_runs_status", "agent_runs", ["status"], False),
    ("ix_agent_steps_run_id", "agent_steps", ["run_id"], False),
]

# Columns added to existing tables when missing:
# (table, column, type, nullable, server_default-or-None)
ADD_COLUMNS = [
    ("approvals", "request_fingerprint", sa.String(64), True, None),
    ("executions", "input_text", sa.String(2000), False, ""),
    ("executions", "input_hash", sa.String(64), False, ""),
    ("executions", "timeout_seconds", sa.Integer(), False, "30"),
    ("executions", "request_fingerprint", sa.String(64), True, None),
    ("executions", "max_attempts", sa.Integer(), False, "3"),
    ("runner_instances", "token_hash", sa.String(64), True, None),
]

# Server defaults that exist only to backfill added columns (or came
# from 0002) and must not remain: the models define none of them.
DROP_SERVER_DEFAULTS = {
    "approvals": ["version"],
    "executions": ["input_text", "input_hash", "timeout_seconds", "max_attempts"],
}


def _insp():
    return sa.inspect(op.get_bind())


def _tables():
    return set(_insp().get_table_names())


def _columns(table):
    return {c["name"]: c for c in _insp().get_columns(table)}


def _create_authorizations():
    op.create_table(
        "execution_authorizations",
        sa.Column("id", sa.String(36), primary_key=True, nullable=False),
        sa.Column("approval_id", sa.String(36), sa.ForeignKey("approvals.id"), nullable=False),
        sa.Column("task_id", sa.String(36), sa.ForeignKey("tasks.id"), nullable=False),
        sa.Column("operation", sa.String(50), nullable=False),
        sa.Column("input_text", sa.String(2000), nullable=False),
        sa.Column("input_hash", sa.String(64), nullable=False),
        sa.Column("timeout_seconds", sa.Integer(), nullable=False),
        sa.Column("request_fingerprint", sa.String(64), nullable=False),
        sa.Column("consumed_execution_id", sa.String(36), nullable=True, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )


def _recreate_audit(with_seq: bool):
    if with_seq:
        op.execute(
            "CREATE TABLE audit_records_0005 ("
            "seq INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, "
            "id VARCHAR(36) NOT NULL, event_type VARCHAR(80) NOT NULL, "
            "entity_type VARCHAR(50) NOT NULL, entity_id VARCHAR(36) NOT NULL, "
            "actor VARCHAR(100) NOT NULL, detail JSON NOT NULL, "
            "created_at DATETIME NOT NULL, "
            "CONSTRAINT uq_audit_records_id UNIQUE (id), "
            "CONSTRAINT ck_audit_records_seq CHECK (seq > 0), "
            "CONSTRAINT ck_audit_records_event_type "
            "CHECK (length(trim(event_type)) > 0))"
        )
        op.execute(
            "INSERT INTO audit_records_0005 "
            "(seq, id, event_type, entity_type, entity_id, actor, detail, created_at) "
            "SELECT ROW_NUMBER() OVER (ORDER BY created_at, id), "
            "id, event_type, entity_type, entity_id, actor, detail, created_at "
            "FROM audit_records"
        )
    else:
        op.execute(
            "CREATE TABLE audit_records_0005 ("
            "id VARCHAR(36) PRIMARY KEY, event_type VARCHAR(80) NOT NULL, "
            "entity_type VARCHAR(50) NOT NULL, entity_id VARCHAR(36) NOT NULL, "
            "actor VARCHAR(100) NOT NULL, detail JSON NOT NULL, "
            "created_at DATETIME NOT NULL)"
        )
        op.execute(
            "INSERT INTO audit_records_0005 "
            "(id, event_type, entity_type, entity_id, actor, detail, created_at) "
            "SELECT id, event_type, entity_type, entity_id, actor, detail, created_at "
            "FROM audit_records ORDER BY seq"
        )
    op.execute("DROP TABLE audit_records")
    op.execute("ALTER TABLE audit_records_0005 RENAME TO audit_records")
    for name, _table, cols, _unique in INDEXES:
        if _table == "audit_records":
            op.create_index(name, "audit_records", cols)


def _assert_fk_integrity(bind):
    violations = bind.execute(sa.text("PRAGMA foreign_key_check")).fetchall()
    if violations:
        raise RuntimeError(f"foreign key violations after migration: {violations!r}")


def upgrade():
    # Batch table rebuilds follow SQLite's documented procedure:
    # foreign_keys OFF + legacy_alter_table ON (set by the migration
    # runner before the transaction), verified by foreign_key_check
    # below before commit.
    bind = op.get_bind()
    tables = _tables()

    for table, column, type_, nullable, server_default in ADD_COLUMNS:
        if table in tables and column not in _columns(table):
            op.add_column(
                table,
                sa.Column(column, type_, nullable=nullable, server_default=server_default),
            )
    if "execution_authorizations" not in tables:
        _create_authorizations()

    # Company singleton: dedupe race-created rows, then pin uniqueness.
    if "singleton" not in _columns("company"):
        op.add_column(
            "company", sa.Column("singleton", sa.Integer(), nullable=True, server_default="1")
        )
    bind.execute(
        sa.text("UPDATE company SET singleton = 1 WHERE singleton IS NULL OR singleton <> 1")
    )
    bind.execute(
        sa.text(
            "DELETE FROM company WHERE id NOT IN "
            "(SELECT id FROM company ORDER BY created_at, id LIMIT 1)"
        )
    )
    company_uniques = {tuple(u["column_names"]) for u in _insp().get_unique_constraints("company")}
    company_checks = {c["name"] for c in _insp().get_check_constraints("company")}
    if (
        _columns("company")["singleton"]["nullable"]
        or ("singleton",) not in company_uniques
        or "ck_company_singleton" not in company_checks
    ):
        with op.batch_alter_table("company", recreate="always") as batch:
            batch.alter_column(
                "singleton", existing_type=sa.Integer(), nullable=False, server_default="1"
            )
            if ("singleton",) not in company_uniques:
                batch.create_unique_constraint("uq_company_singleton", ["singleton"])
            if "ck_company_singleton" not in company_checks:
                batch.create_check_constraint("ck_company_singleton", "singleton = 1")

    if "seq" not in _columns("audit_records"):
        _recreate_audit(with_seq=True)

    # Unknown/mismatched pending approvals can never be granted.
    rows = bind.execute(
        sa.text(
            "SELECT id, action FROM approvals WHERE status = 'pending' AND NOT ("
            "(action IN ('project.archive', 'project.restore') AND target_type = 'project')"
            " OR (action IN ('task.complete', 'task.cancel', 'execution.run') AND target_type = 'task'))"
        )
    ).fetchall()
    for approval_id, action in rows:
        bind.execute(
            sa.text("DELETE FROM approvals WHERE id = :id AND status = 'pending'"),
            {"id": approval_id},
        )
        bind.execute(
            sa.text(
                "INSERT INTO audit_records "
                "(id, event_type, entity_type, entity_id, actor, detail, created_at) "
                "VALUES (:id, 'ApprovalCancelled', 'approval', :entity_id, 'system', "
                ":detail, CURRENT_TIMESTAMP)"
            ),
            {
                "id": str(uuid.uuid4()),
                "entity_id": approval_id,
                "detail": json.dumps({"reason": "unknown_or_mismatched_action", "action": action}),
            },
        )

    # Foreign-key parity repairs.
    for table, column, ref_table in FOREIGN_KEYS:
        if table not in _tables():
            continue
        existing = {tuple(fk["constrained_columns"]) for fk in _insp().get_foreign_keys(table)}
        if (column,) not in existing:
            with op.batch_alter_table(table, recreate="always") as batch:
                batch.create_foreign_key(f"fk_{table}_{column}", ref_table, [column], ["id"])

    # Unique-constraint parity repairs.
    for table, cols in UNIQUES:
        if table not in _tables():
            continue
        existing = {tuple(u["column_names"]) for u in _insp().get_unique_constraints(table)}
        if cols not in existing:
            with op.batch_alter_table(table, recreate="always") as batch:
                batch.create_unique_constraint(f"uq_{table}_{'_'.join(cols)}", list(cols))

    # Index parity repairs.
    for name, table, cols, unique in INDEXES:
        if table in _tables() and name not in {ix["name"] for ix in _insp().get_indexes(table)}:
            op.create_index(name, table, cols, unique=unique)

    # Check constraints + backfill-only server-default removal.
    for table in sorted(set(CHECKS) | set(DROP_SERVER_DEFAULTS)):
        if table not in _tables():
            continue
        existing_checks = {c["name"] for c in _insp().get_check_constraints(table)}
        missing_checks = [
            (name, sql) for name, sql in CHECKS.get(table, []) if name not in existing_checks
        ]
        columns = _columns(table)
        drop_defaults = [
            col
            for col in DROP_SERVER_DEFAULTS.get(table, [])
            if col in columns and columns[col]["default"] is not None
        ]
        if not missing_checks and not drop_defaults:
            continue
        with op.batch_alter_table(table, recreate="always") as batch:
            for name, sql in missing_checks:
                batch.create_check_constraint(name, sql)
            for col in drop_defaults:
                batch.alter_column(col, server_default=None)
    _assert_fk_integrity(bind)


def downgrade():
    bind = op.get_bind()
    for table, checks in CHECKS.items():
        if table not in _tables():
            continue
        existing = {c["name"] for c in _insp().get_check_constraints(table)}
        present = [name for name, _sql in checks if name in existing]
        if present:
            with op.batch_alter_table(table, recreate="always") as batch:
                for name in present:
                    batch.drop_constraint(name, type_="check")
    if "request_fingerprint" in _columns("approvals"):
        with op.batch_alter_table("approvals", recreate="always") as batch:
            batch.alter_column("version", server_default="1")
            batch.drop_column("request_fingerprint")
    if "singleton" in _columns("company"):
        unique_names = [
            u["name"]
            for u in _insp().get_unique_constraints("company")
            if tuple(u["column_names"]) == ("singleton",) and u["name"]
        ]
        with op.batch_alter_table("company", recreate="always") as batch:
            for name in unique_names:
                batch.drop_constraint(name, type_="unique")
            batch.drop_column("singleton")
    if "seq" in _columns("audit_records"):
        _recreate_audit(with_seq=False)
    _assert_fk_integrity(bind)
