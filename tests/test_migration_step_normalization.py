"""Checkpoint D: deterministic agent_steps.step_number normalization.

Real Alembic upgrades against disposable SQLite databases (no copied
SQL): a database is migrated to 0006, seeded with invalid/duplicate
step numbers that the pre-0007 schema allowed, then upgraded to head.

Normalization rule under test (documented in 0007/0009): a run is
affected when any step number is NULL, non-integer, < 1, or duplicated
within the run. Every step of an affected run is renumbered densely
1..N ordered by (original step_number with NULLs first, then numeric
values ascending, then non-numeric values as text, then created_at,
then id). Unaffected runs keep their numbers exactly. Step ids never
change, so approval/audit references to a step stay valid.
"""

import json
import sqlite3

import pytest
from alembic.config import Config
from fastapi.testclient import TestClient

from alembic import command
from app.control_plane import create_app

HEAD = "0009_step_number_normalization"
TS = "2027-01-01 00:00:00"


def _cfg(url):
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def _seed_profile_and_runs(conn, run_ids):
    conn.execute(
        "INSERT INTO agent_profiles (id, role, system_prompt, allowed_tools,"
        " max_steps, budget_units, enabled, created_at)"
        " VALUES ('a1', 'ceo', 'plan', '[]', 8, 100.0, 1, ?)",
        (TS,),
    )
    for run_id in run_ids:
        conn.execute(
            "INSERT INTO agent_runs (id, agent_id, task_id, status,"
            " classification, provider_name, model, input_text, output_text,"
            " steps_used, cost_reserved, cost_actual, error_class,"
            " idempotency_key, version, created_at, ended_at) VALUES"
            " (?, 'a1', NULL, 'failed', 'private', '', '', '', '', 0, 0.0,"
            " NULL, '', NULL, 1, ?, NULL)",
            (run_id, TS),
        )


def _seed_step(
    conn, step_id, run_id, number, created_at=TS, kind="model", status="completed", detail="{}"
):
    conn.execute(
        "INSERT INTO agent_steps (id, run_id, step_number, kind, name,"
        " status, detail, created_at) VALUES (?, ?, ?, ?, 'step', ?, ?, ?)",
        (step_id, run_id, number, kind, status, detail, created_at),
    )


def _db_at_0006(tmp_path, name="mig.db"):
    url = f"sqlite:///{tmp_path}/{name}"
    cfg = _cfg(url)
    command.upgrade(cfg, "0006_approval_snapshot_binding")
    return url, cfg, sqlite3.connect(tmp_path / name)


def _numbers(conn):
    return {row[0]: row[1] for row in conn.execute("SELECT id, step_number FROM agent_steps")}


def _assert_head_invariants(conn):
    assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == HEAD
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    rows = conn.execute(
        "SELECT run_id, step_number, typeof(step_number) FROM agent_steps"
    ).fetchall()
    assert all(isinstance(n, int) and n >= 1 and t == "integer" for _r, n, t in rows)
    assert len({(r, n) for r, n, _t in rows}) == len(rows)


def test_zero_and_one_collision_upgrades(tmp_path):
    """The reproduced defect: 0 -> 1 collided with the existing 1."""
    _url, cfg, conn = _db_at_0006(tmp_path)
    _seed_profile_and_runs(conn, ["r1"])
    _seed_step(conn, "s-zero", "r1", 0, "2027-01-01 00:00:01")
    _seed_step(conn, "s-one", "r1", 1, "2027-01-01 00:00:02")
    conn.commit()
    conn.close()
    command.upgrade(cfg, "head")
    conn = sqlite3.connect(tmp_path / "mig.db")
    # Original order preserved: the 0 step precedes the 1 step.
    assert _numbers(conn) == {"s-zero": 1, "s-one": 2}
    _assert_head_invariants(conn)
    conn.close()


def test_multiple_negatives_and_duplicate_invalid(tmp_path):
    _url, cfg, conn = _db_at_0006(tmp_path)
    _seed_profile_and_runs(conn, ["r1"])
    _seed_step(conn, "s-neg3", "r1", -3)
    # Duplicate invalid value: created_at breaks the tie, then id.
    _seed_step(conn, "s-neg1-late", "r1", -1, "2027-01-01 00:00:09")
    _seed_step(conn, "s-neg1-early", "r1", -1, "2027-01-01 00:00:03")
    _seed_step(conn, "s-zero", "r1", 0)
    _seed_step(conn, "s-two", "r1", 2)
    conn.commit()
    conn.close()
    command.upgrade(cfg, "head")
    conn = sqlite3.connect(tmp_path / "mig.db")
    assert _numbers(conn) == {
        "s-neg3": 1,
        "s-neg1-early": 2,
        "s-neg1-late": 3,
        "s-zero": 4,
        "s-two": 5,
    }
    _assert_head_invariants(conn)
    conn.close()


def test_duplicate_positives_renumbered_densely(tmp_path):
    _url, cfg, conn = _db_at_0006(tmp_path)
    _seed_profile_and_runs(conn, ["r1"])
    _seed_step(conn, "s2a", "r1", 2, "2027-01-01 00:00:01")
    _seed_step(conn, "s2b", "r1", 2, "2027-01-01 00:00:02")
    _seed_step(conn, "s2c", "r1", 2, "2027-01-01 00:00:03")
    _seed_step(conn, "s5", "r1", 5, "2027-01-01 00:00:04")
    conn.commit()
    conn.close()
    command.upgrade(cfg, "head")
    conn = sqlite3.connect(tmp_path / "mig.db")
    assert _numbers(conn) == {"s2a": 1, "s2b": 2, "s2c": 3, "s5": 4}
    _assert_head_invariants(conn)
    conn.close()


def test_multiple_runs_unaffected_run_untouched(tmp_path):
    _url, cfg, conn = _db_at_0006(tmp_path)
    _seed_profile_and_runs(conn, ["r-bad", "r-good", "r-dup"])
    _seed_step(conn, "b0", "r-bad", 0)
    _seed_step(conn, "b1", "r-bad", 1)
    # Valid sparse numbering is not an affected run: keep exactly.
    _seed_step(conn, "g2", "r-good", 2)
    _seed_step(conn, "g5", "r-good", 5)
    _seed_step(conn, "d1a", "r-dup", 1, "2027-01-01 00:00:01")
    _seed_step(conn, "d1b", "r-dup", 1, "2027-01-01 00:00:02")
    conn.commit()
    conn.close()
    command.upgrade(cfg, "head")
    conn = sqlite3.connect(tmp_path / "mig.db")
    assert _numbers(conn) == {
        "b0": 1,
        "b1": 2,
        "g2": 2,
        "g5": 5,
        "d1a": 1,
        "d1b": 2,
    }
    _assert_head_invariants(conn)
    conn.close()


def test_mixed_valid_invalid_and_non_integer(tmp_path):
    _url, cfg, conn = _db_at_0006(tmp_path)
    _seed_profile_and_runs(conn, ["r1"])
    _seed_step(conn, "s-one", "r1", 1)
    _seed_step(conn, "s-zero", "r1", 0)
    _seed_step(conn, "s-three-a", "r1", 3, "2027-01-01 00:00:01")
    _seed_step(conn, "s-three-b", "r1", 3, "2027-01-01 00:00:02")
    _seed_step(conn, "s-neg", "r1", -2)
    _seed_step(conn, "s-real", "r1", 1.5)
    _seed_step(conn, "s-text", "r1", "abc")
    conn.commit()
    conn.close()
    command.upgrade(cfg, "head")
    conn = sqlite3.connect(tmp_path / "mig.db")
    # Numeric order first (-2, 0, 1, 1.5, 3, 3), non-numeric last.
    assert _numbers(conn) == {
        "s-neg": 1,
        "s-zero": 2,
        "s-one": 3,
        "s-real": 4,
        "s-three-a": 5,
        "s-three-b": 6,
        "s-text": 7,
    }
    _assert_head_invariants(conn)
    conn.close()


def test_approval_step_identity_and_references_preserved(tmp_path):
    """An awaiting-approval tool step IS the approval record: its id is
    the approval_id in its detail and in audit_records. Renumbering
    must not change identity or references, and must not delete it."""
    _url, cfg, conn = _db_at_0006(tmp_path)
    _seed_profile_and_runs(conn, ["r1"])
    detail = json.dumps(
        {
            "approval_id": "appr-1",
            "action": "tool:echo",
            "target_type": "agent_run",
            "target_id": "r1",
            "tool": "echo",
            "input": {"text": "hi"},
        }
    )
    _seed_step(conn, "s-model", "r1", 1, "2027-01-01 00:00:01")
    _seed_step(
        conn,
        "appr-1",
        "r1",
        0,
        "2027-01-01 00:00:02",
        kind="tool",
        status="awaiting_approval",
        detail=detail,
    )
    conn.execute(
        "INSERT INTO audit_records (id, event_type, entity_type, entity_id,"
        " actor, detail, created_at) VALUES ('ev1',"
        " 'AgentToolApprovalRequested', 'agent_tool_approval', 'appr-1',"
        " 'agent-runtime', ?, ?)",
        (json.dumps({"run_id": "r1", "approval_id": "appr-1"}), TS),
    )
    conn.commit()
    conn.close()
    command.upgrade(cfg, "head")
    conn = sqlite3.connect(tmp_path / "mig.db")
    assert _numbers(conn) == {"appr-1": 1, "s-model": 2}
    row = conn.execute(
        "SELECT run_id, kind, status, detail FROM agent_steps WHERE id = 'appr-1'"
    ).fetchone()
    assert row[:3] == ("r1", "tool", "awaiting_approval")
    assert json.loads(row[3])["approval_id"] == "appr-1"
    audit = conn.execute("SELECT entity_id, detail FROM audit_records WHERE id = 'ev1'").fetchone()
    assert audit[0] == "appr-1"
    assert json.loads(audit[1])["approval_id"] == "appr-1"
    assert conn.execute("SELECT COUNT(*) FROM agent_steps").fetchone()[0] == 2
    _assert_head_invariants(conn)
    conn.close()


def test_fresh_from_base_and_already_current(tmp_path):
    url = f"sqlite:///{tmp_path}/fresh.db"
    cfg = _cfg(url)
    command.upgrade(cfg, "head")
    conn = sqlite3.connect(tmp_path / "fresh.db")
    _assert_head_invariants(conn)
    conn.close()
    # Already at head: upgrading again is a no-op, not an error.
    command.upgrade(cfg, "head")
    # ORM metadata and migrated schema agree.
    command.check(cfg)
    conn = sqlite3.connect(tmp_path / "fresh.db")
    _assert_head_invariants(conn)
    conn.close()


def test_database_at_0007_and_0008_valid_data_unchanged(tmp_path):
    """Databases that already passed the old 0007 (and 0008) hold
    positive unique numbers enforced by its constraints; the 0009
    corrective migration must leave them byte-identical."""
    url = f"sqlite:///{tmp_path}/mig.db"
    cfg = _cfg(url)
    command.upgrade(cfg, "0007_agent_invariants_slots")
    conn = sqlite3.connect(tmp_path / "mig.db")
    _seed_profile_and_runs(conn, ["r1"])
    _seed_step(conn, "s2", "r1", 2)
    _seed_step(conn, "s5", "r1", 5)
    conn.commit()
    conn.close()
    command.upgrade(cfg, "0008_cancelling_dispatch")
    command.upgrade(cfg, "head")
    conn = sqlite3.connect(tmp_path / "mig.db")
    assert _numbers(conn) == {"s2": 2, "s5": 5}
    _assert_head_invariants(conn)
    conn.close()


def test_database_at_0008_with_missing_constraints_repaired(tmp_path):
    """Forward repair: a database stamped/at 0008 whose agent_steps
    lacks the 0007 check/unique constraints (legacy stamp or tamper)
    and holds NULL/0/duplicate numbers is normalized by 0009 and the
    constraints are restored, instead of being left corrupt."""
    url = f"sqlite:///{tmp_path}/mig.db"
    cfg = _cfg(url)
    command.upgrade(cfg, "0008_cancelling_dispatch")
    conn = sqlite3.connect(tmp_path / "mig.db")
    _seed_profile_and_runs(conn, ["r1"])
    # Rebuild agent_steps without ck/uq and with a nullable number,
    # simulating the constraint-less shape, then seed corrupt rows.
    conn.executescript(
        """
        PRAGMA foreign_keys=OFF;
        CREATE TABLE agent_steps_bare (
          id VARCHAR(36) PRIMARY KEY, run_id VARCHAR(36) NOT NULL
            REFERENCES agent_runs(id),
          step_number INTEGER, kind VARCHAR(20) NOT NULL,
          name VARCHAR(100) NOT NULL, status VARCHAR(20) NOT NULL,
          detail JSON NOT NULL, created_at DATETIME NOT NULL);
        DROP TABLE agent_steps;
        ALTER TABLE agent_steps_bare RENAME TO agent_steps;
        CREATE INDEX ix_agent_steps_run_id ON agent_steps (run_id);
        """
    )
    _seed_step(conn, "s-null", "r1", None, "2027-01-01 00:00:01")
    _seed_step(conn, "s-zero", "r1", 0, "2027-01-01 00:00:02")
    _seed_step(conn, "s-one-a", "r1", 1, "2027-01-01 00:00:03")
    _seed_step(conn, "s-one-b", "r1", 1, "2027-01-01 00:00:04")
    conn.commit()
    conn.close()
    command.upgrade(cfg, "head")
    conn = sqlite3.connect(tmp_path / "mig.db")
    # NULLs first, then numeric order, created_at breaks the 1/1 tie.
    assert _numbers(conn) == {
        "s-null": 1,
        "s-zero": 2,
        "s-one-a": 3,
        "s-one-b": 4,
    }
    _assert_head_invariants(conn)
    # Constraints really restored: database itself rejects violations.
    with pytest.raises(sqlite3.IntegrityError):
        _seed_step(conn, "s-dup", "r1", 1)
    conn.rollback()
    with pytest.raises(sqlite3.IntegrityError):
        _seed_step(conn, "s-bad", "r1", 0)
    conn.rollback()
    conn.close()
    command.check(cfg)


def test_repeated_startup_does_not_corrupt(tmp_path):
    url, cfg, conn = _db_at_0006(tmp_path)
    _seed_profile_and_runs(conn, ["r1"])
    _seed_step(conn, "s-zero", "r1", 0, "2027-01-01 00:00:01")
    _seed_step(conn, "s-one", "r1", 1, "2027-01-01 00:00:02")
    conn.commit()
    conn.close()
    for _ in range(2):
        app = create_app(
            url,
            session_secret="session-secret-0123456789abcdef",
            owner_secret="owner-secret-0123456789abcdef",
        )
        with TestClient(app, base_url="http://127.0.0.1") as client:
            assert client.get("/health").status_code == 200
    conn = sqlite3.connect(tmp_path / "mig.db")
    assert _numbers(conn) == {"s-zero": 1, "s-one": 2}
    _assert_head_invariants(conn)
    conn.close()


def test_l4_null_values_sanitized_by_0007():
    """NULL status/classification/enabled/external/kind survive a bare
    NOT IN (NULL NOT IN (...) is NULL) and pass CHECK constraints, so
    0007 must name IS NULL explicitly and sanitize to the safe side.
    The migrated schema is NOT NULL, so NULLs can only exist in a
    tampered/legacy shape; run the revision's own SANITIZE statements
    against nullable bare tables holding exactly those NULLs."""
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "migration_0007",
        Path(__file__).resolve().parents[1] / "alembic/versions/0007_agent_invariants_slots.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE agent_profiles (max_steps, budget_units, enabled);
        CREATE TABLE model_providers (enabled, external, cost_per_1k);
        CREATE TABLE agent_runs (status, classification, steps_used,
          cost_reserved, cost_actual, version);
        CREATE TABLE agent_steps (kind, status);
        INSERT INTO agent_profiles VALUES (NULL, NULL, NULL);
        INSERT INTO model_providers VALUES (NULL, NULL, -1);
        INSERT INTO agent_runs VALUES (NULL, NULL, NULL, NULL, -1, NULL);
        INSERT INTO agent_steps VALUES (NULL, NULL);
        """
    )
    for statement in module.SANITIZE:
        conn.execute(statement)
    assert conn.execute("SELECT * FROM agent_profiles").fetchone() == (1, 0, 0)
    assert conn.execute("SELECT * FROM model_providers").fetchone() == (0, 1, None)
    assert conn.execute("SELECT * FROM agent_runs").fetchone() == (
        "failed",
        "private",
        0,
        0,
        None,
        1,
    )
    assert conn.execute("SELECT * FROM agent_steps").fetchone() == ("system", "failed")
    conn.close()


def test_l4_null_run_id_step_fails_with_clear_error(tmp_path):
    """A step with NULL run_id cannot be renumbered within a run:
    the migration must fail with an actionable message, not a
    TypeError from sorted() mixing None with run ids. The migrated
    schema is NOT NULL, so rebuild agent_steps bare (tampered shape,
    as in the 0009 repair test) to hold the orphan row."""
    _url, cfg, conn = _db_at_0006(tmp_path)
    _seed_profile_and_runs(conn, ["r1"])
    conn.executescript(
        """
        PRAGMA foreign_keys=OFF;
        CREATE TABLE agent_steps_bare (
          id VARCHAR(36) PRIMARY KEY, run_id VARCHAR(36),
          step_number INTEGER, kind VARCHAR(20) NOT NULL,
          name VARCHAR(100) NOT NULL, status VARCHAR(20) NOT NULL,
          detail JSON NOT NULL, created_at DATETIME NOT NULL);
        DROP TABLE agent_steps;
        ALTER TABLE agent_steps_bare RENAME TO agent_steps;
        """
    )
    _seed_step(conn, "s-orphan", None, 0)
    _seed_step(conn, "s1", "r1", 0)
    conn.commit()
    conn.close()
    with pytest.raises(RuntimeError, match="NULL run_id or id"):
        command.upgrade(cfg, "head")
