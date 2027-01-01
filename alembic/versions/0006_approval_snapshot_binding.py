"""Approval snapshot binding + duplicate-pending invariant.

Adds ``approvals.target_version`` / ``target_status``: the target
state captured when an approval is requested. Approving applies the
effect only against that exact snapshot, so a stale approval cannot
resurrect an effect after the target moved on (even back to the same
status at a newer version).

Pending control-plane approvals that cannot be bound safely are
cancelled by ``system`` with an audit record instead of being
retroactively bound to whatever state the target is in now:
unbound (pre-0006) rows, owner-created rows (never decidable under
separation of duties), rows whose effect is already impossible or
whose snapshot no longer matches the target, and duplicates beyond
the earliest pending approval per (action, target). Decided rows and
``execution.run`` approvals (bound by their authorization row) are
untouched. A partial unique index then makes one-pending-per-
(action, target) a database invariant.

Downgrade drops the index, checks, and snapshot columns; approvals
cancelled by the upgrade are not resurrected.
"""

import json
import uuid

import sqlalchemy as sa

from alembic import op

revision = "0006_approval_snapshot_binding"
down_revision = "0005_batch02_audit_fixes"
branch_labels = None
depends_on = None

CONTROL_ACTIONS = "('project.archive', 'project.restore', 'task.complete', 'task.cancel')"
INDEX_NAME = "uq_approvals_pending_action_target"
CHECKS = [
    (
        "ck_approvals_target_snapshot",
        "(target_version IS NULL AND target_status IS NULL)"
        " OR (target_version >= 1 AND ("
        "(action = 'project.archive' AND target_status = 'active')"
        " OR (action = 'project.restore' AND target_status = 'archived')"
        " OR (action = 'task.complete' AND target_status = 'in_progress')"
        " OR (action = 'task.cancel' AND target_status IN"
        " ('draft', 'pending', 'ready', 'in_progress', 'blocked', 'failed'))"
        " OR (action = 'execution.run' AND target_status IN"
        " ('draft', 'pending', 'ready', 'in_progress', 'blocked', 'failed',"
        " 'completed', 'cancelled'))))",
    ),
    (
        "ck_approvals_pending_snapshot",
        "status <> 'pending' OR action = 'execution.run'"
        " OR (target_version IS NOT NULL AND target_status IS NOT NULL)",
    ),
]


def _insp():
    return sa.inspect(op.get_bind())


def _columns(table):
    return {c["name"] for c in _insp().get_columns(table)}


def _cancel(bind, approval_id: str, reason: str) -> None:
    bind.execute(
        sa.text(
            "UPDATE approvals SET status = 'cancelled', decided_by = 'system',"
            " reason = :reason, decided_at = CURRENT_TIMESTAMP,"
            " version = version + 1 WHERE id = :id AND status = 'pending'"
        ),
        {"id": approval_id, "reason": reason},
    )
    bind.execute(
        sa.text(
            "INSERT INTO audit_records"
            " (id, event_type, entity_type, entity_id, actor, detail, created_at)"
            " VALUES (:id, 'ApprovalCancelled', 'approval', :entity_id, 'system',"
            " :detail, CURRENT_TIMESTAMP)"
        ),
        {
            "id": str(uuid.uuid4()),
            "entity_id": approval_id,
            "detail": json.dumps({"reason": reason}),
        },
    )


def upgrade():
    bind = op.get_bind()
    columns = _columns("approvals")
    if "target_version" not in columns:
        op.add_column("approvals", sa.Column("target_version", sa.Integer(), nullable=True))
    if "target_status" not in columns:
        op.add_column("approvals", sa.Column("target_status", sa.String(20), nullable=True))

    # Cancel pending control approvals that can never legitimately be
    # granted, in a deterministic order, before the constraints land.
    rows = bind.execute(
        sa.text(
            "SELECT a.id, a.action, a.target_type, a.target_id, a.requested_by,"
            " a.target_version, a.target_status,"
            " p.version, p.status, t.version, t.status, tp.status"
            " FROM approvals a"
            " LEFT JOIN projects p ON a.target_type = 'project' AND p.id = a.target_id"
            " LEFT JOIN tasks t ON a.target_type = 'task' AND t.id = a.target_id"
            " LEFT JOIN projects tp ON tp.id = t.project_id"
            f" WHERE a.status = 'pending' AND a.action IN {CONTROL_ACTIONS}"
            " ORDER BY a.created_at, a.id"
        )
    ).fetchall()
    seen: set[tuple[str, str, str]] = set()
    for (
        approval_id,
        action,
        target_type,
        target_id,
        requested_by,
        snap_version,
        snap_status,
        project_version,
        project_status,
        task_version,
        task_status,
        task_project_status,
    ) in rows:
        if requested_by == "owner":
            reason = "owner_created_approval"
        elif snap_version is None or snap_status is None:
            # Pre-0006 row: binding it to the target's current state
            # would resurrect a request made against unknown state.
            reason = "approval_snapshot_missing"
        elif target_type == "project" and (
            project_version != snap_version or project_status != snap_status
        ):
            reason = "stale_approval"
        elif target_type == "task" and (
            task_version != snap_version
            or task_status != snap_status
            or task_project_status != "active"
        ):
            reason = "stale_approval"
        elif (action, target_type, target_id) in seen:
            reason = "duplicate_pending_approval"
        else:
            seen.add((action, target_type, target_id))
            continue
        _cancel(bind, approval_id, reason)

    existing_checks = {c["name"] for c in _insp().get_check_constraints("approvals")}
    missing = [(name, sql) for name, sql in CHECKS if name not in existing_checks]
    if missing:
        with op.batch_alter_table("approvals", recreate="always") as batch:
            for name, sql in missing:
                batch.create_check_constraint(name, sql)

    index_names = {ix["name"] for ix in _insp().get_indexes("approvals")}
    if INDEX_NAME not in index_names:
        op.create_index(
            INDEX_NAME,
            "approvals",
            ["action", "target_type", "target_id"],
            unique=True,
            sqlite_where=sa.text(f"status = 'pending' AND action IN {CONTROL_ACTIONS}"),
        )
    violations = bind.execute(sa.text("PRAGMA foreign_key_check")).fetchall()
    if violations:
        raise RuntimeError(f"foreign key violations after migration: {violations!r}")


def downgrade():
    bind = op.get_bind()
    index_names = {ix["name"] for ix in _insp().get_indexes("approvals")}
    if INDEX_NAME in index_names:
        op.drop_index(INDEX_NAME, table_name="approvals")
    existing_checks = {c["name"] for c in _insp().get_check_constraints("approvals")}
    present = [name for name, _sql in CHECKS if name in existing_checks]
    columns = _columns("approvals")
    drop_columns = [c for c in ("target_version", "target_status") if c in columns]
    if present or drop_columns:
        with op.batch_alter_table("approvals", recreate="always") as batch:
            for name in present:
                batch.drop_constraint(name, type_="check")
            for column in drop_columns:
                batch.drop_column(column)
    violations = bind.execute(sa.text("PRAGMA foreign_key_check")).fetchall()
    if violations:
        raise RuntimeError(f"foreign key violations after migration: {violations!r}")
