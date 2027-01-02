import os
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from starlette.websockets import WebSocketDisconnect

from alembic import command
from app.backend_main import _read_config_line, db_url, parse_config
from app.control_plane import Base, create_app, make_engine

SECRET = "test-secret-0123456789"
OWNER = "owner-secret-0123456789"
H = {"X-Agentoria-Session": SECRET}
HO = {"X-Agentoria-Session": SECRET, "X-Agentoria-Owner": OWNER}


@pytest.fixture()
def app(tmp_path):
    return create_app(f"sqlite:///{tmp_path}/cp.db", session_secret=SECRET, owner_secret=OWNER)


@pytest.fixture()
def client(app):
    with TestClient(app, base_url="http://127.0.0.1") as c:
        yield c


def make_project(client, name="Alpha"):
    r = client.post("/api/v1/projects", json={"name": name}, headers=H)
    assert r.status_code == 201, r.text
    return r.json()


def make_task(client, pid, title="Build"):
    r = client.post(
        f"/api/v1/projects/{pid}/tasks",
        json={"title": title, "priority": "high"},
        headers=H,
    )
    assert r.status_code == 201, r.text
    return r.json()


def test_auth_required_and_fail_closed(tmp_path):
    # Secret validation happens at startup, not per-request.
    for kwargs in (
        {"session_secret": "short"},
        {"session_secret": ""},
        {"session_secret": SECRET, "owner_secret": "short"},
        {"session_secret": SECRET, "owner_secret": SECRET},
        {"session_secret": f" {SECRET}"},
    ):
        with pytest.raises(ValueError):
            create_app(f"sqlite:///{tmp_path}/bad.db", **kwargs)
    with TestClient(
        create_app(f"sqlite:///{tmp_path}/b.db", session_secret=SECRET),
        base_url="http://127.0.0.1",
    ) as c:
        assert c.get("/api/v1/projects").status_code == 401
        assert c.get("/api/v1/projects", headers=H).status_code == 200
        assert c.get("/health").json()["service"] == "agentoria-control-plane"
        assert c.get("/api/status", headers=H).json() == {"status": "protected-ok"}
        # Owner header present but no owner configured: 401, no downgrade.
        assert c.get("/api/v1/projects", headers=HO).status_code == 401


def test_wrong_owner_header_is_401_not_service_downgrade(client):
    wrong = {"X-Agentoria-Session": SECRET, "X-Agentoria-Owner": "wrong-owner-0123456789"}
    assert client.get("/api/v1/projects", headers=wrong).status_code == 401
    assert client.get("/api/v1/projects", headers=HO).status_code == 200


def test_host_origin_and_body_guards(client):
    assert client.get("/api/v1/projects", headers={**H, "Host": "evil.example"}).status_code == 400
    assert (
        client.get("/api/v1/projects", headers={**H, "Origin": "https://evil.example"}).status_code
        == 403
    )
    assert (
        client.get("/api/v1/projects", headers={**H, "Origin": "tauri://localhost"}).status_code
        == 200
    )
    big = client.post("/api/v1/projects", json={"name": "x", "description": "y" * 70000}, headers=H)
    assert big.status_code == 413


def test_project_task_lifecycle_and_audit(client):
    p = make_project(client)
    t = make_task(client, p["id"])
    assert t["status"] == "draft"
    bad = client.post(
        f"/api/v1/tasks/{t['id']}/transition",
        json={"to_status": "completed", "version": 1},
        headers=HO,
    )
    assert bad.status_code == 422
    for i, s in enumerate(["pending", "ready", "in_progress"], start=1):
        r = client.post(
            f"/api/v1/tasks/{t['id']}/transition",
            json={"to_status": s, "version": i},
            headers=H,
        )
        assert r.status_code == 200, r.text
    # Direct completion is owner-only; the service must use approval.
    denied = client.post(
        f"/api/v1/tasks/{t['id']}/transition",
        json={"to_status": "completed", "version": 4},
        headers=H,
    )
    assert denied.status_code == 403
    r = client.post(
        f"/api/v1/tasks/{t['id']}/transition",
        json={"to_status": "completed", "version": 4},
        headers=HO,
    )
    assert r.status_code == 200, r.text
    conflict = client.patch(
        f"/api/v1/tasks/{t['id']}", json={"title": "X", "version": 1}, headers=H
    )
    assert conflict.status_code == 409
    act = client.get("/api/v1/activity", params={"entity_id": t["id"]}, headers=H).json()
    assert [a["event_type"] for a in act["items"]].count("TaskStatusChanged") == 4


def test_archived_project_rejects_tasks_and_restore(client):
    p = make_project(client, "Beta")
    # Service credential cannot archive/restore directly (approval bypass).
    assert client.post(f"/api/v1/projects/{p['id']}/archive", headers=H).status_code == 403
    client.post(f"/api/v1/projects/{p['id']}/archive", headers=HO)
    # archive is idempotent for the owner, with no second audit event
    again = client.post(f"/api/v1/projects/{p['id']}/archive", headers=HO)
    assert again.status_code == 200 and again.json()["status"] == "archived"
    act = client.get("/api/v1/activity", params={"entity_id": p["id"]}, headers=H).json()
    assert [a["event_type"] for a in act["items"]].count("ProjectArchived") == 1
    r = client.post(f"/api/v1/projects/{p['id']}/tasks", json={"title": "T"}, headers=H)
    assert r.status_code == 409
    assert client.post(f"/api/v1/projects/{p['id']}/restore", headers=H).status_code == 403
    client.post(f"/api/v1/projects/{p['id']}/restore", headers=HO)
    assert (
        client.post(f"/api/v1/projects/{p['id']}/tasks", json={"title": "T"}, headers=H).status_code
        == 201
    )


def test_approval_separation_effect_and_single_decision(client):
    p = make_project(client, "Gamma")
    body = {
        "action": "project.archive",
        "target_type": "project",
        "target_id": p["id"],
        "idempotency_key": "k1",
    }
    a1 = client.post("/api/v1/approvals", json=body, headers=H).json()
    a2 = client.post("/api/v1/approvals", json=body, headers=H).json()
    assert a1["id"] == a2["id"] and a1["requested_by"] == "service"
    # service credential alone cannot decide (separation of duties)
    denied = client.post(f"/api/v1/approvals/{a1['id']}/approve", json={}, headers=H)
    assert denied.status_code == 403
    assert client.get(f"/api/v1/projects/{p['id']}", headers=H).json()["status"] == "active"
    ok = client.post(f"/api/v1/approvals/{a1['id']}/approve", json={"reason": "go"}, headers=HO)
    assert ok.status_code == 200 and ok.json()["status"] == "approved"
    assert ok.json()["decided_by"] == "owner"
    # effect applied atomically with the decision
    assert client.get(f"/api/v1/projects/{p['id']}", headers=H).json()["status"] == "archived"
    again = client.post(f"/api/v1/approvals/{a1['id']}/reject", json={}, headers=HO)
    assert again.status_code == 409


def test_approval_owner_cannot_create_or_decide_own_request(client):
    p = make_project(client, "Delta")
    # Owner-created approvals are rejected at create: the owner can
    # act directly, and could never decide their own request.
    r = client.post(
        "/api/v1/approvals",
        json={"action": "project.archive", "target_type": "project", "target_id": p["id"]},
        headers=HO,
    )
    assert r.status_code == 403 and r.json()["error"] == "owner_cannot_request_approval"
    assert client.get("/api/v1/approvals", headers=H).json()["items"] == []
    # The service requests; the requester may cancel its own request.
    a = client.post(
        "/api/v1/approvals",
        json={"action": "project.archive", "target_type": "project", "target_id": p["id"]},
        headers=H,
    ).json()
    c = client.post(f"/api/v1/approvals/{a['id']}/cancel", json={}, headers=H)
    assert c.status_code == 200 and c.json()["status"] == "cancelled"


def test_approval_action_validation_and_impossible_rejected_at_create(client):
    p = make_project(client, "Epsilon")
    t = make_task(client, p["id"])
    mismatch = client.post(
        "/api/v1/approvals",
        json={"action": "task.complete", "target_type": "project", "target_id": p["id"]},
        headers=H,
    )
    assert mismatch.status_code == 422
    unknown = client.post(
        "/api/v1/approvals",
        json={"action": "deploy", "target_type": "project", "target_id": p["id"]},
        headers=H,
    )
    assert unknown.status_code == 422
    # task is draft: completing it is impossible, so the approval is
    # rejected at create instead of pending until expiry.
    r = client.post(
        "/api/v1/approvals",
        json={"action": "task.complete", "target_type": "task", "target_id": t["id"]},
        headers=H,
    )
    assert r.status_code == 409 and r.json()["error"] == "target_state_conflict"
    items = client.get("/api/v1/approvals", params={"status": "pending"}, headers=H).json()
    assert items["items"] == []


def test_approval_expiry(client, app):
    p = make_project(client, "Zeta")
    a = client.post(
        "/api/v1/approvals",
        json={
            "action": "project.archive",
            "target_type": "project",
            "target_id": p["id"],
            "ttl_hours": 1,
        },
        headers=H,
    ).json()
    assert a["expires_at"]
    with app.state.engine.begin() as conn:
        conn.execute(
            text("UPDATE approvals SET expires_at=:t WHERE id=:i"),
            {"t": (datetime.now(UTC) - timedelta(hours=1)).isoformat(sep=" "), "i": a["id"]},
        )
    r = client.post(f"/api/v1/approvals/{a['id']}/approve", json={}, headers=HO)
    assert r.status_code == 409 and r.json()["error"] == "approval_expired"
    items = client.get("/api/v1/approvals", params={"status": "expired"}, headers=H).json()
    assert [i["id"] for i in items["items"]] == [a["id"]]
    assert client.get(f"/api/v1/projects/{p['id']}", headers=H).json()["status"] == "active"


def test_validation_and_missing_refs(client):
    assert client.post("/api/v1/projects", json={"name": ""}, headers=H).status_code == 422
    assert client.post("/api/v1/projects", json={"name": "  "}, headers=H).status_code == 422
    assert (
        client.post("/api/v1/projects", json={"name": "x", "evil": 1}, headers=H).status_code == 422
    )
    assert client.get("/api/v1/projects/nope", headers=H).status_code == 404
    assert (
        client.patch(
            "/api/v1/projects/nope", json={"name": "x", "version": 1}, headers=H
        ).status_code
        == 404
    )
    r = client.post(
        "/api/v1/approvals",
        headers=H,
        json={"action": "project.archive", "target_type": "project", "target_id": "missing"},
    )
    assert r.status_code == 404


def test_concurrent_patch_exactly_one_wins(app):
    with TestClient(app, base_url="http://127.0.0.1") as c:
        p = make_project(c, "Race")
    barrier = threading.Barrier(8)

    def patch(i):
        with TestClient(app, base_url="http://127.0.0.1") as c:
            barrier.wait(timeout=10)
            return c.patch(
                f"/api/v1/projects/{p['id']}",
                json={"name": f"Name{i}", "version": 1},
                headers=H,
            ).status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        codes = list(pool.map(patch, range(8)))
    assert codes.count(200) == 1 and codes.count(409) == 7
    with TestClient(app, base_url="http://127.0.0.1") as c:
        final = c.get(f"/api/v1/projects/{p['id']}", headers=H).json()
        assert final["version"] == 2
        act = c.get("/api/v1/activity", params={"entity_id": p["id"]}, headers=H).json()
        assert [a["event_type"] for a in act["items"]].count("ProjectUpdated") == 1


def test_concurrent_approval_decision_exactly_one_wins(app):
    with TestClient(app, base_url="http://127.0.0.1") as c:
        p = make_project(c, "RaceApproval")
        a = c.post(
            "/api/v1/approvals",
            json={"action": "project.archive", "target_type": "project", "target_id": p["id"]},
            headers=H,
        ).json()
    barrier = threading.Barrier(6)

    def decide(i):
        verb = "approve" if i % 2 == 0 else "reject"
        with TestClient(app, base_url="http://127.0.0.1") as c:
            barrier.wait(timeout=10)
            return c.post(f"/api/v1/approvals/{a['id']}/{verb}", json={}, headers=HO).status_code

    with ThreadPoolExecutor(max_workers=6) as pool:
        codes = list(pool.map(decide, range(6)))
    assert codes.count(200) == 1 and codes.count(409) == 5


def test_concurrent_idempotent_approval_create(app):
    with TestClient(app, base_url="http://127.0.0.1") as c:
        p = make_project(c, "RaceIdem")
    body = {
        "action": "project.archive",
        "target_type": "project",
        "target_id": p["id"],
        "idempotency_key": "race-key",
    }
    barrier = threading.Barrier(6)

    def create(_i):
        with TestClient(app, base_url="http://127.0.0.1") as c:
            barrier.wait(timeout=10)
            r = c.post("/api/v1/approvals", json=body, headers=H)
            return r.status_code, r.json().get("id")

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(create, range(6)))
    assert all(code == 201 for code, _ in results)
    assert len({aid for _, aid in results}) == 1
    # same key, different payload -> conflict, not silent replay
    with TestClient(app, base_url="http://127.0.0.1") as c:
        conflict = c.post(
            "/api/v1/approvals",
            json={**body, "action": "project.restore"},
            headers=H,
        )
        assert conflict.status_code == 409


def test_persistence_across_restart(tmp_path):
    url = f"sqlite:///{tmp_path}/cp.db"
    with TestClient(
        create_app(url, session_secret=SECRET, owner_secret=OWNER),
        base_url="http://127.0.0.1",
    ) as c:
        c.post("/api/v1/projects", json={"name": "Persist"}, headers=H)
    with TestClient(
        create_app(url, session_secret=SECRET, owner_secret=OWNER),
        base_url="http://127.0.0.1",
    ) as c:
        items = c.get("/api/v1/projects", headers=H).json()["items"]
        assert [i["name"] for i in items] == ["Persist"]


def test_corrupt_database_fails_loudly(tmp_path):
    db = tmp_path / "cp.db"
    db.write_bytes(b"not a sqlite database" * 64)
    with pytest.raises(SQLAlchemyError):
        create_app(f"sqlite:///{db}", session_secret=SECRET, owner_secret=OWNER)


def _alembic_config(url):
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def test_alembic_fresh_upgrade_downgrade(tmp_path):
    url = f"sqlite:///{tmp_path}/mig.db"
    cfg = _alembic_config(url)
    command.upgrade(cfg, "head")
    conn = sqlite3.connect(tmp_path / "mig.db")
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"company", "projects", "tasks", "approvals", "audit_records"} <= tables
    cols = {r[1] for r in conn.execute("PRAGMA table_info(approvals)")}
    assert {"expires_at", "version"} <= cols
    assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == (
        "0009_step_number_normalization"
    )
    command.downgrade(cfg, "0001_control_plane")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(approvals)")}
    assert "expires_at" not in cols and "version" not in cols
    command.upgrade(cfg, "head")
    conn.close()


def test_alembic_upgrade_from_0001_preserves_rows(tmp_path):
    url = f"sqlite:///{tmp_path}/mig2.db"
    cfg = _alembic_config(url)
    command.upgrade(cfg, "0001_control_plane")
    conn = sqlite3.connect(tmp_path / "mig2.db")
    conn.execute(
        "INSERT INTO approvals (id, action, target_type, target_id, requested_by,"
        " status, reason, created_at) VALUES ('a1','project.archive','project','p1',"
        "'service','pending','', '2027-01-01 00:00:00')"
    )
    conn.commit()
    command.upgrade(cfg, "head")
    # The row survives, but a pre-snapshot pending approval is
    # cancelled by 0006 rather than retroactively bound (M1).
    row = conn.execute(
        "SELECT status, version, expires_at, decided_by, reason FROM approvals WHERE id='a1'"
    ).fetchone()
    assert row == ("cancelled", 2, None, "system", "approval_snapshot_missing")
    conn.close()


# ---- Batch 02 audit regression tests ----


def test_service_cannot_cancel_task_directly_but_approval_can(client):
    p = make_project(client, "CancelGate")
    t = make_task(client, p["id"])
    denied = client.post(
        f"/api/v1/tasks/{t['id']}/transition",
        json={"to_status": "cancelled", "version": 1},
        headers=H,
    )
    assert denied.status_code == 403
    assert client.get(f"/api/v1/tasks/{t['id']}", headers=H).json()["status"] == "draft"
    a = client.post(
        "/api/v1/approvals",
        json={"action": "task.cancel", "target_type": "task", "target_id": t["id"]},
        headers=H,
    ).json()
    ok = client.post(f"/api/v1/approvals/{a['id']}/approve", json={}, headers=HO)
    assert ok.status_code == 200
    assert client.get(f"/api/v1/tasks/{t['id']}", headers=H).json()["status"] == "cancelled"
    act = client.get("/api/v1/activity", params={"entity_id": t["id"]}, headers=H).json()
    changed = [x for x in act["items"] if x["event_type"] == "TaskStatusChanged"]
    assert changed[0]["detail"]["from"] == "draft"
    assert changed[0]["detail"]["to"] == "cancelled"


def test_approval_effect_already_in_state_rejected_at_create(client):
    p = make_project(client, "AlreadyArchived")
    client.post(f"/api/v1/projects/{p['id']}/archive", headers=HO)
    r = client.post(
        "/api/v1/approvals",
        json={"action": "project.archive", "target_type": "project", "target_id": p["id"]},
        headers=H,
    )
    assert r.status_code == 409 and r.json()["error"] == "target_state_conflict"
    act = client.get("/api/v1/activity", params={"entity_id": p["id"]}, headers=H).json()
    assert [x["event_type"] for x in act["items"]].count("ProjectArchived") == 1


def test_approvals_pagination_and_expiry_sweep_on_list(client, app):
    ids = []
    for i in range(3):
        p = make_project(client, f"Sweep{i}")
        a = client.post(
            "/api/v1/approvals",
            json={"action": "project.archive", "target_type": "project", "target_id": p["id"]},
            headers=H,
        ).json()
        ids.append(a["id"])
    with app.state.engine.begin() as conn:
        conn.execute(
            text("UPDATE approvals SET expires_at=:t WHERE id=:i"),
            {"t": (datetime.now(UTC) - timedelta(hours=1)).isoformat(sep=" "), "i": ids[0]},
        )
    pending = client.get("/api/v1/approvals", params={"status": "pending"}, headers=H).json()
    assert ids[0] not in [i["id"] for i in pending["items"]]
    expired = client.get("/api/v1/approvals", params={"status": "expired"}, headers=H).json()
    assert [i["id"] for i in expired["items"]] == [ids[0]]
    # Second list must not re-audit the same expiry.
    client.get("/api/v1/approvals", headers=H)
    act = client.get("/api/v1/activity", params={"entity_id": ids[0]}, headers=H).json()
    expired_events = [x for x in act["items"] if x["event_type"] == "ApprovalExpired"]
    assert len(expired_events) == 1 and expired_events[0]["actor"] == "system"
    page1 = client.get("/api/v1/approvals", params={"limit": 1, "offset": 0}, headers=H).json()
    page2 = client.get("/api/v1/approvals", params={"limit": 1, "offset": 1}, headers=H).json()
    assert page1["items"][0]["id"] != page2["items"][0]["id"]
    assert page1["limit"] == 1 and page2["offset"] == 1
    for params in ({"limit": 0}, {"limit": 101}, {"offset": -1}, {"status": "bogus"}):
        assert client.get("/api/v1/approvals", params=params, headers=H).status_code == 422
    for params in ({"limit": 0}, {"offset": -1}):
        assert client.get("/api/v1/activity", params=params, headers=H).status_code == 422
        assert client.get("/api/v1/projects", params=params, headers=H).status_code == 422


def test_idempotency_empty_conflict_and_replay_semantics(client, app):
    p = make_project(client, "Idem")
    base = {"action": "project.archive", "target_type": "project", "target_id": p["id"]}
    for key in ("", "   ", " padded", "padded "):
        r = client.post("/api/v1/approvals", json={**base, "idempotency_key": key}, headers=H)
        assert r.status_code == 422, key
    body = {**base, "idempotency_key": "key-1", "ttl_hours": 10}
    a1 = client.post("/api/v1/approvals", json=body, headers=H).json()
    # Same key, different TTL: conflict, not replay. Owner: rejected (L1).
    assert (
        client.post("/api/v1/approvals", json={**body, "ttl_hours": 11}, headers=H).status_code
        == 409
    )
    assert client.post("/api/v1/approvals", json=body, headers=HO).status_code == 403
    # Exact replay returns the same approval and records no new event.
    a2 = client.post("/api/v1/approvals", json=body, headers=H).json()
    assert a2["id"] == a1["id"]
    act = client.get("/api/v1/activity", params={"entity_id": a1["id"]}, headers=H).json()
    assert [x["event_type"] for x in act["items"]].count("ApprovalRequested") == 1
    # Replay after expiry returns the expired original, never a fresh one.
    with app.state.engine.begin() as conn:
        conn.execute(
            text("UPDATE approvals SET expires_at=:t WHERE id=:i"),
            {"t": (datetime.now(UTC) - timedelta(hours=1)).isoformat(sep=" "), "i": a1["id"]},
        )
    a3 = client.post("/api/v1/approvals", json=body, headers=H).json()
    assert a3["id"] == a1["id"] and a3["status"] == "expired"


def test_patch_semantics(client):
    p = make_project(client, "Patchy")
    t = client.post(
        f"/api/v1/projects/{p['id']}/tasks",
        json={"title": "T", "assignee": "sam", "category": "backend"},
        headers=H,
    ).json()
    # Empty patch and explicit null for non-clearable fields are errors.
    assert (
        client.patch(f"/api/v1/projects/{p['id']}", json={"version": 1}, headers=H).status_code
        == 422
    )
    assert (
        client.patch(
            f"/api/v1/projects/{p['id']}", json={"name": None, "version": 1}, headers=H
        ).status_code
        == 422
    )
    assert (
        client.patch(
            f"/api/v1/tasks/{t['id']}", json={"title": None, "version": 1}, headers=H
        ).status_code
        == 422
    )
    assert (
        client.patch(
            f"/api/v1/tasks/{t['id']}", json={"assignee": "  ", "version": 1}, headers=H
        ).status_code
        == 422
    )
    # Explicit null clears the assignee; category is patchable.
    r = client.patch(
        f"/api/v1/tasks/{t['id']}",
        json={"assignee": None, "category": "frontend", "version": 1},
        headers=H,
    )
    assert r.status_code == 200 and r.json()["assignee"] is None
    assert r.json()["category"] == "frontend" and r.json()["version"] == 2
    # No-change patch: no version bump, no false audit event.
    r = client.patch(
        f"/api/v1/tasks/{t['id']}", json={"category": "frontend", "version": 2}, headers=H
    )
    assert r.status_code == 200 and r.json()["version"] == 2
    act = client.get("/api/v1/activity", params={"entity_id": t["id"]}, headers=H).json()
    assert [x["event_type"] for x in act["items"]].count("TaskUpdated") == 1


def test_patch_state_restrictions(client):
    p = make_project(client, "Frozen")
    t = make_task(client, p["id"])
    client.post(f"/api/v1/projects/{p['id']}/archive", headers=HO)
    assert (
        client.patch(
            f"/api/v1/projects/{p['id']}",
            json={"name": "New", "version": 2},
            headers=H,
        ).status_code
        == 409
    )
    assert (
        client.patch(
            f"/api/v1/tasks/{t['id']}", json={"title": "New", "version": 1}, headers=H
        ).status_code
        == 409
    )
    client.post(f"/api/v1/projects/{p['id']}/restore", headers=HO)
    client.post(
        f"/api/v1/tasks/{t['id']}/transition",
        json={"to_status": "cancelled", "version": 1},
        headers=HO,
    )
    assert (
        client.patch(
            f"/api/v1/tasks/{t['id']}", json={"title": "New", "version": 2}, headers=H
        ).status_code
        == 409
    )


def test_strict_types_rejected(client):
    p = make_project(client, "Strict")
    for version in ("1", True, 1.0, 0, -1):
        r = client.patch(
            f"/api/v1/projects/{p['id']}", json={"name": "X", "version": version}, headers=H
        )
        assert r.status_code == 422, version
    assert client.post("/api/v1/projects", json={"name": 123}, headers=H).status_code == 422
    assert (
        client.post("/api/v1/projects", json={"name": "bad\x01name"}, headers=H).status_code == 422
    )
    for ttl in ("72", 72.0, True):
        r = client.post(
            "/api/v1/approvals",
            json={
                "action": "project.archive",
                "target_type": "project",
                "target_id": p["id"],
                "ttl_hours": ttl,
            },
            headers=H,
        )
        assert r.status_code == 422, ttl
    assert client.get("/api/v1/projects", params={"limit": "abc"}, headers=H).status_code == 422
    assert (
        client.get(
            f"/api/v1/projects/{p['id']}/tasks", params={"status": "bogus"}, headers=H
        ).status_code
        == 422
    )


def test_memory_database_and_synchronous_full():
    app = create_app("sqlite://", session_secret=SECRET, owner_secret=OWNER)
    assert type(app.state.engine.pool).__name__ == "StaticPool"
    with TestClient(app, base_url="http://127.0.0.1") as c:
        p = make_project(c, "Memory")
        assert c.get(f"/api/v1/projects/{p['id']}", headers=H).status_code == 200
    with app.state.engine.connect() as conn:
        assert conn.execute(text("PRAGMA synchronous")).scalar() == 2  # FULL
        assert conn.execute(text("PRAGMA foreign_keys")).scalar() == 1


def test_dbpath_url_encoding_and_config_validation(tmp_path):
    # "?" is URL syntax worth proving on POSIX, but it is an illegal
    # NTFS filename character: on Windows SQLite rightly reports
    # "unable to open database file" for a path that cannot exist.
    # Keep every other URL-significant character (#, %, spaces).
    filename = "cp#1%y.db" if os.name == "nt" else "cp#1?x%y.db"
    weird = tmp_path / "dir with spaces" / filename
    weird.parent.mkdir()
    app = create_app(db_url(str(weird)), session_secret=SECRET, owner_secret=OWNER)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        assert c.get("/api/v1/company", headers=H).status_code == 200
    assert weird.exists()
    assert db_url(r"C:\Users\a b\cp#1.db").database == r"C:\Users\a b\cp#1.db"
    good = (
        '{"port": 1234, "sessionSecret": "session-secret-0123",'
        ' "ownerSecret": "owner-secret-012345", "dbPath": "/tmp/cp.db"}'
    )
    assert parse_config(good)[0] == 1234
    for bad in (
        good.replace("1234", "true"),
        good.replace('"dbPath": "/tmp/cp.db"', '"dbPath": "/tmp/cp.db", "extra": 1'),
        good.replace("owner-secret-012345", "session-secret-0123"),
        good.replace("/tmp/cp.db", ""),
        good.replace("session-secret-0123", "short"),
        "not json",
    ):
        with pytest.raises(SystemExit):
            parse_config(bad)


def test_company_singleton_race_and_unique(tmp_path):
    url = f"sqlite:///{tmp_path}/race.db"
    barrier = threading.Barrier(4)

    def boot(_i):
        barrier.wait(timeout=10)
        app = create_app(url, session_secret=SECRET, owner_secret=OWNER)
        with TestClient(app, base_url="http://127.0.0.1") as c:
            return c.get("/api/v1/company", headers=H).json()["id"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(boot, range(4)))
    assert len(set(ids)) == 1
    conn = sqlite3.connect(tmp_path / "race.db")
    assert conn.execute("SELECT COUNT(*) FROM company").fetchone()[0] == 1
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO company (id, singleton, name, created_at, updated_at)"
            " VALUES ('x', 1, 'Second', '2027-01-01', '2027-01-01')"
        )
    conn.close()


def test_audit_seq_ordering_and_pagination(client):
    p = make_project(client, "Seq")
    for i in range(3):
        make_task(client, p["id"], title=f"T{i}")
    items = client.get("/api/v1/activity", params={"limit": 100}, headers=H).json()["items"]
    seqs = [i["seq"] for i in items]
    assert seqs == sorted(seqs, reverse=True)
    assert len(set(seqs)) == len(seqs)
    first = client.get("/api/v1/activity", params={"limit": 2}, headers=H).json()["items"]
    second = client.get("/api/v1/activity", params={"limit": 2, "offset": 2}, headers=H).json()[
        "items"
    ]
    assert [i["seq"] for i in first] == seqs[:2]
    assert [i["seq"] for i in second] == seqs[2:4]


def test_alembic_parity_fk_index_checks_and_check_command(tmp_path):
    url = f"sqlite:///{tmp_path}/parity.db"
    cfg = _alembic_config(url)
    command.upgrade(cfg, "head")
    conn = sqlite3.connect(tmp_path / "parity.db")
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "execution_authorizations" in tables
    for table, ref in (
        ("tasks", "projects"),
        ("executions", "tasks"),
        ("execution_attempts", "executions"),
        ("execution_leases", "execution_attempts"),
        ("agent_runs", "agent_profiles"),
        ("agent_steps", "agent_runs"),
        ("execution_authorizations", "approvals"),
    ):
        refs = {r[2] for r in conn.execute(f"PRAGMA foreign_key_list({table})")}
        assert ref in refs, (table, refs)
    indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert {
        "ix_projects_status",
        "ix_tasks_project_id",
        "ix_approvals_status",
        "ix_executions_task_id",
        "ix_agent_runs_agent_id",
    } <= indexes
    sql = {
        r[0]: r[1] for r in conn.execute("SELECT name, sql FROM sqlite_master WHERE type='table'")
    }
    assert "CHECK" in sql["projects"] and "ck_projects_status" in sql["projects"]
    assert "ck_approvals_action_target" in sql["approvals"]
    assert "AUTOINCREMENT" in sql["audit_records"]
    # Unknown approval actions are rejected by the database itself.
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO approvals (id, action, target_type, target_id, requested_by,"
            " status, reason, version, created_at) VALUES ('bad','deploy','project','p',"
            "'service','pending','',1,'2027-01-01 00:00:00')"
        )
    conn.close()
    # env metadata covers every table: no drift at head.
    command.check(cfg)


def test_alembic_downgrade_0005_removes_remediation_columns(tmp_path):
    url = f"sqlite:///{tmp_path}/down.db"
    cfg = _alembic_config(url)
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0004_agent_runtime")
    conn = sqlite3.connect(tmp_path / "down.db")
    assert "seq" not in {r[1] for r in conn.execute("PRAGMA table_info(audit_records)")}
    assert "singleton" not in {r[1] for r in conn.execute("PRAGMA table_info(company)")}
    assert "request_fingerprint" not in {r[1] for r in conn.execute("PRAGMA table_info(approvals)")}
    conn.close()
    command.upgrade(cfg, "head")


def test_legacy_0001_database_stamped_and_migrated_on_startup(tmp_path):
    url = f"sqlite:///{tmp_path}/legacy.db"
    cfg = _alembic_config(url)
    command.upgrade(cfg, "0001_control_plane")
    conn = sqlite3.connect(tmp_path / "legacy.db")
    # Simulate a pre-Alembic database: no version table at all.
    conn.execute("DROP TABLE alembic_version")
    conn.execute(
        "INSERT INTO company (id, name, created_at, updated_at)"
        " VALUES ('c1','Agentoria','2027-01-01 00:00:00','2027-01-01 00:00:00')"
    )
    conn.execute(
        "INSERT INTO company (id, name, created_at, updated_at)"
        " VALUES ('c2','Duplicate','2027-01-02 00:00:00','2027-01-02 00:00:00')"
    )
    conn.execute(
        "INSERT INTO projects (id, name, description, status, version, created_at,"
        " updated_at) VALUES ('p1','Legacy','','active',1,"
        "'2027-01-01 00:00:00','2027-01-01 00:00:00')"
    )
    conn.execute(
        "INSERT INTO approvals (id, action, target_type, target_id, requested_by,"
        " status, reason, created_at) VALUES ('a-bad','deploy','project','p1',"
        "'service','pending','','2027-01-01 00:00:00')"
    )
    conn.execute(
        "INSERT INTO audit_records (id, event_type, entity_type, entity_id, actor,"
        " detail, created_at) VALUES ('e1','ProjectCreated','project','p1','service',"
        "'{}','2027-01-01 00:00:00')"
    )
    conn.commit()
    conn.close()
    app = create_app(url, session_secret=SECRET, owner_secret=OWNER)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        items = c.get("/api/v1/projects", headers=H).json()["items"]
        assert [i["name"] for i in items] == ["Legacy"]
        assert c.get("/api/v1/company", headers=H).json()["id"] == "c1"
        approvals = c.get("/api/v1/approvals", headers=H).json()["items"]
        # Unknown-action pending approval is quarantined out of the
        # table (check constraint forbids storing it), preserved in audit.
        assert [a for a in approvals if a["id"] == "a-bad"] == []
        act = c.get("/api/v1/activity", params={"limit": 100}, headers=H).json()["items"]
        quarantined = [
            i for i in act if i["entity_id"] == "a-bad" and i["event_type"] == "ApprovalCancelled"
        ]
        assert len(quarantined) == 1
        assert quarantined[0]["detail"]["action"] == "deploy"
        assert all(i["seq"] >= 1 for i in act)
    conn = sqlite3.connect(tmp_path / "legacy.db")
    assert conn.execute("SELECT COUNT(*) FROM company").fetchone()[0] == 1
    assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == (
        "0009_step_number_normalization"
    )
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    conn.close()


def test_create_all_era_database_stamped_at_head(tmp_path):
    url = f"sqlite:///{tmp_path}/createall.db"
    eng = make_engine(url)
    import app.agent_runtime  # noqa: F401
    import app.execution  # noqa: F401

    Base.metadata.create_all(eng)
    with eng.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO company (id, singleton, name, created_at, updated_at)"
                " VALUES ('c1', 1, 'Agentoria', '2027-01-01 00:00:00',"
                " '2027-01-01 00:00:00')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO projects (id, name, description, status, version,"
                " created_at, updated_at) VALUES ('p1','Kept','','active',1,"
                " '2027-01-01 00:00:00','2027-01-01 00:00:00')"
            )
        )
    eng.dispose()
    app = create_app(url, session_secret=SECRET, owner_secret=OWNER)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        assert [i["name"] for i in c.get("/api/v1/projects", headers=H).json()["items"]] == ["Kept"]


def test_legacy_old_0004_schema_repaired_by_0005(tmp_path):
    """Database migrated by the first 0003/0004 revisions: no FKs, no
    indexes, no execution_authorizations, missing execution columns."""
    url = f"sqlite:///{tmp_path}/old0004.db"
    cfg = _alembic_config(url)
    command.upgrade(cfg, "0002_approval_expiry")
    conn = sqlite3.connect(tmp_path / "old0004.db")
    conn.executescript(
        """
        CREATE TABLE executions (id VARCHAR(36) PRIMARY KEY, task_id VARCHAR(36) NOT NULL,
          operation VARCHAR(50) NOT NULL, status VARCHAR(20) NOT NULL,
          requested_by VARCHAR(100) NOT NULL, approval_id VARCHAR(36),
          correlation_id VARCHAR(36) NOT NULL, idempotency_key VARCHAR(100) UNIQUE,
          current_attempt_id VARCHAR(36), cancel_requested INTEGER NOT NULL,
          version INTEGER NOT NULL, created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL);
        CREATE TABLE execution_attempts (id VARCHAR(36) PRIMARY KEY,
          execution_id VARCHAR(36) NOT NULL, attempt_number INTEGER NOT NULL,
          status VARCHAR(20) NOT NULL, runner_id VARCHAR(36), fencing_token INTEGER NOT NULL,
          workspace VARCHAR(500) NOT NULL, exit_code INTEGER, error_class VARCHAR(50) NOT NULL,
          output VARCHAR(16384) NOT NULL, started_at DATETIME, ended_at DATETIME,
          version INTEGER NOT NULL, created_at DATETIME NOT NULL);
        CREATE TABLE runner_instances (id VARCHAR(36) PRIMARY KEY,
          name VARCHAR(100) NOT NULL UNIQUE, version VARCHAR(50) NOT NULL,
          capabilities JSON NOT NULL, status VARCHAR(20) NOT NULL,
          last_seen_at DATETIME NOT NULL, created_at DATETIME NOT NULL);
        CREATE TABLE execution_leases (id VARCHAR(36) PRIMARY KEY,
          attempt_id VARCHAR(36) NOT NULL UNIQUE, owner VARCHAR(36) NOT NULL,
          fencing_token INTEGER NOT NULL, state VARCHAR(20) NOT NULL,
          expires_at DATETIME NOT NULL, renewed_at DATETIME NOT NULL, version INTEGER NOT NULL);
        CREATE TABLE execution_artifacts (id VARCHAR(36) PRIMARY KEY,
          attempt_id VARCHAR(36) NOT NULL, name VARCHAR(200) NOT NULL, sha256 VARCHAR(64) NOT NULL,
          size INTEGER NOT NULL, content_type VARCHAR(100) NOT NULL, path VARCHAR(500) NOT NULL,
          created_at DATETIME NOT NULL);
        CREATE TABLE execution_cost_records (id VARCHAR(36) PRIMARY KEY,
          execution_id VARCHAR(36) NOT NULL, attempt_id VARCHAR(36), kind VARCHAR(20) NOT NULL,
          amount FLOAT, unit VARCHAR(20) NOT NULL, detail JSON NOT NULL, created_at DATETIME NOT NULL);
        CREATE TABLE agent_profiles (id VARCHAR(36) PRIMARY KEY, role VARCHAR(50) NOT NULL UNIQUE,
          system_prompt VARCHAR(2000) NOT NULL, allowed_tools JSON NOT NULL,
          max_steps INTEGER NOT NULL, budget_units FLOAT NOT NULL, enabled INTEGER NOT NULL,
          created_at DATETIME NOT NULL);
        CREATE TABLE model_providers (id VARCHAR(36) PRIMARY KEY, name VARCHAR(100) NOT NULL UNIQUE,
          kind VARCHAR(30) NOT NULL, model VARCHAR(100) NOT NULL, base_url VARCHAR(300) NOT NULL,
          api_key_env VARCHAR(100) NOT NULL, external INTEGER NOT NULL, cost_per_1k FLOAT,
          enabled INTEGER NOT NULL, created_at DATETIME NOT NULL);
        CREATE TABLE agent_runs (id VARCHAR(36) PRIMARY KEY, agent_id VARCHAR(36) NOT NULL,
          task_id VARCHAR(36), status VARCHAR(20) NOT NULL, classification VARCHAR(20) NOT NULL,
          provider_name VARCHAR(100) NOT NULL, model VARCHAR(100) NOT NULL,
          input_text VARCHAR(4000) NOT NULL, output_text VARCHAR(8000) NOT NULL,
          steps_used INTEGER NOT NULL, cost_reserved FLOAT NOT NULL, cost_actual FLOAT,
          error_class VARCHAR(50) NOT NULL, idempotency_key VARCHAR(100) UNIQUE,
          version INTEGER NOT NULL, created_at DATETIME NOT NULL, ended_at DATETIME);
        CREATE TABLE agent_steps (id VARCHAR(36) PRIMARY KEY, run_id VARCHAR(36) NOT NULL,
          step_number INTEGER NOT NULL, kind VARCHAR(20) NOT NULL, name VARCHAR(100) NOT NULL,
          status VARCHAR(20) NOT NULL, detail JSON NOT NULL, created_at DATETIME NOT NULL);
        INSERT INTO projects (id, name, description, status, version, created_at, updated_at)
          VALUES ('p1','Old','','active',1,'2027-01-01 00:00:00','2027-01-01 00:00:00');
        INSERT INTO tasks (id, project_id, title, description, category, priority, status,
          version, created_at, updated_at)
          VALUES ('t1','p1','Old task','','general','normal','draft',1,
          '2027-01-01 00:00:00','2027-01-01 00:00:00');
        INSERT INTO executions (id, task_id, operation, status, requested_by, correlation_id,
          cancel_requested, version, created_at, updated_at)
          VALUES ('e1','t1','run','queued','service','corr-1',0,1,
          '2027-01-01 00:00:00','2027-01-01 00:00:00');
        UPDATE alembic_version SET version_num = '0004_agent_runtime';
        """
    )
    conn.commit()
    conn.close()
    app = create_app(url, session_secret=SECRET, owner_secret=OWNER)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        assert c.get("/api/v1/projects/p1", headers=H).status_code == 200
    conn = sqlite3.connect(tmp_path / "old0004.db")
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "execution_authorizations" in tables
    assert {r[2] for r in conn.execute("PRAGMA foreign_key_list(executions)")} == {"tasks"}
    assert {r[2] for r in conn.execute("PRAGMA foreign_key_list(agent_runs)")} == {"agent_profiles"}
    indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert {"ix_executions_task_id", "ix_agent_runs_agent_id", "ix_projects_status"} <= indexes
    row = conn.execute(
        "SELECT input_text, timeout_seconds, max_attempts FROM executions WHERE id='e1'"
    ).fetchone()
    assert row == ("", 30, 3)
    assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == (
        "0009_step_number_normalization"
    )
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    conn.close()


# ---- Fresh audit regression tests (M1-M3, L1, L4, L5, L7) ----


def _request_approval(client, action, target_type, target_id, **extra):
    return client.post(
        "/api/v1/approvals",
        json={"action": action, "target_type": target_type, "target_id": target_id, **extra},
        headers=H,
    )


def _move_task(client, tid, *statuses, start_version=1):
    version = start_version
    for status in statuses:
        r = client.post(
            f"/api/v1/tasks/{tid}/transition",
            json={"to_status": status, "version": version},
            headers=H,
        )
        assert r.status_code == 200, r.text
        version += 1
    return version


def test_stale_approval_cannot_resurrect_project_state(client):
    # Archive approval bound to (active, v1); owner archives and
    # restores, so the project is active again but at v3. Approving
    # the stale request must not re-archive it.
    p = make_project(client, "StaleArchive")
    a = _request_approval(client, "project.archive", "project", p["id"]).json()
    assert (a["target_version"], a["target_status"]) == (1, "active")
    client.post(f"/api/v1/projects/{p['id']}/archive", headers=HO)
    client.post(f"/api/v1/projects/{p['id']}/restore", headers=HO)
    r = client.post(f"/api/v1/approvals/{a['id']}/approve", json={}, headers=HO)
    assert r.status_code == 409 and r.json()["error"] == "stale_approval"
    project = client.get(f"/api/v1/projects/{p['id']}", headers=H).json()
    assert project["status"] == "active" and project["version"] == 3
    # Terminal conflict resolves: cancelled, not pending forever.
    items = client.get("/api/v1/approvals", headers=H).json()["items"]
    assert items[0]["status"] == "cancelled" and items[0]["decided_by"] == "system"
    assert items[0]["reason"] == "stale_approval"
    again = client.post(f"/api/v1/approvals/{a['id']}/approve", json={}, headers=HO)
    assert again.status_code == 409 and again.json()["error"] == "already_decided"
    act = client.get("/api/v1/activity", params={"entity_id": a["id"]}, headers=H).json()
    cancelled = [x for x in act["items"] if x["event_type"] == "ApprovalCancelled"]
    assert len(cancelled) == 1 and cancelled[0]["actor"] == "system"

    # Mirror image: restore approval cannot resurrect an archived
    # project after a restore/re-archive cycle.
    q = make_project(client, "StaleRestore")
    client.post(f"/api/v1/projects/{q['id']}/archive", headers=HO)
    a2 = _request_approval(client, "project.restore", "project", q["id"]).json()
    assert (a2["target_version"], a2["target_status"]) == (2, "archived")
    client.post(f"/api/v1/projects/{q['id']}/restore", headers=HO)
    client.post(f"/api/v1/projects/{q['id']}/archive", headers=HO)
    r = client.post(f"/api/v1/approvals/{a2['id']}/approve", json={}, headers=HO)
    assert r.status_code == 409
    assert client.get(f"/api/v1/projects/{q['id']}", headers=H).json()["status"] == "archived"


def test_stale_task_approvals_and_terminal_conflict_resolves(client):
    p = make_project(client, "StaleTask")
    t = make_task(client, p["id"])
    cancel = _request_approval(client, "task.cancel", "task", t["id"]).json()
    assert (cancel["target_version"], cancel["target_status"]) == (1, "draft")
    _move_task(client, t["id"], "pending")
    r = client.post(f"/api/v1/approvals/{cancel['id']}/approve", json={}, headers=HO)
    assert r.status_code == 409 and r.json()["error"] == "stale_approval"
    assert client.get(f"/api/v1/tasks/{t['id']}", headers=H).json()["status"] == "pending"

    # Complete approval, then the owner completes directly: approving
    # afterwards is a terminal conflict that resolves to cancelled.
    _move_task(client, t["id"], "ready", "in_progress", start_version=2)
    complete = _request_approval(client, "task.complete", "task", t["id"]).json()
    assert (complete["target_version"], complete["target_status"]) == (4, "in_progress")
    done = client.post(
        f"/api/v1/tasks/{t['id']}/transition",
        json={"to_status": "completed", "version": 4},
        headers=HO,
    )
    assert done.status_code == 200
    r = client.post(f"/api/v1/approvals/{complete['id']}/approve", json={}, headers=HO)
    assert r.status_code == 409
    items = client.get("/api/v1/approvals", params={"status": "pending"}, headers=H).json()
    assert items["items"] == []
    by_id = {i["id"]: i for i in client.get("/api/v1/approvals", headers=H).json()["items"]}
    assert by_id[complete["id"]]["status"] == "cancelled"
    assert by_id[cancel["id"]]["status"] == "cancelled"


def test_duplicate_pending_approval_rejected_and_recreate_after_resolution(client, app):
    p = make_project(client, "DuplicatePending")
    a1 = _request_approval(client, "project.archive", "project", p["id"])
    assert a1.status_code == 201
    dup = _request_approval(client, "project.archive", "project", p["id"])
    assert dup.status_code == 409 and dup.json()["error"] == "duplicate_pending_approval"
    # A different action for the same target is not a duplicate, but
    # restore is impossible while active, so it is rejected as such.
    other = _request_approval(client, "project.restore", "project", p["id"])
    assert other.status_code == 409 and other.json()["error"] == "target_state_conflict"
    # After rejection the same request may be made again.
    client.post(f"/api/v1/approvals/{a1.json()['id']}/reject", json={}, headers=HO)
    a2 = _request_approval(client, "project.archive", "project", p["id"])
    assert a2.status_code == 201 and a2.json()["id"] != a1.json()["id"]
    # After expiry, a fresh request replaces the expired pending one.
    with app.state.engine.begin() as conn:
        conn.execute(
            text("UPDATE approvals SET expires_at=:t WHERE id=:i"),
            {
                "t": (datetime.now(UTC) - timedelta(hours=1)).isoformat(sep=" "),
                "i": a2.json()["id"],
            },
        )
    a3 = _request_approval(client, "project.archive", "project", p["id"])
    assert a3.status_code == 201 and a3.json()["id"] != a2.json()["id"]
    expired = client.get("/api/v1/approvals", params={"status": "expired"}, headers=H).json()
    assert [i["id"] for i in expired["items"]] == [a2.json()["id"]]


def test_concurrent_duplicate_pending_approval_exactly_one_wins(app):
    with TestClient(app, base_url="http://127.0.0.1") as c:
        p = make_project(c, "RaceDuplicate")
    barrier = threading.Barrier(6)

    def create(_i):
        with TestClient(app, base_url="http://127.0.0.1") as c:
            barrier.wait(timeout=10)
            return _request_approval(c, "project.archive", "project", p["id"]).status_code

    with ThreadPoolExecutor(max_workers=6) as pool:
        codes = list(pool.map(create, range(6)))
    assert codes.count(201) == 1 and codes.count(409) == 5


def test_impossible_approvals_rejected_at_create(client):
    p = make_project(client, "Impossible")
    t = make_task(client, p["id"])
    # Restore an active project.
    assert _request_approval(client, "project.restore", "project", p["id"]).status_code == 409
    # Cancel a terminal task.
    client.post(
        f"/api/v1/tasks/{t['id']}/transition",
        json={"to_status": "cancelled", "version": 1},
        headers=HO,
    )
    assert _request_approval(client, "task.cancel", "task", t["id"]).status_code == 409
    # Complete/cancel a task inside an archived project.
    t2 = make_task(client, p["id"], title="Frozen")
    _move_task(client, t2["id"], "pending", "ready", "in_progress")
    client.post(f"/api/v1/projects/{p['id']}/archive", headers=HO)
    assert _request_approval(client, "task.complete", "task", t2["id"]).status_code == 409
    assert _request_approval(client, "task.cancel", "task", t2["id"]).status_code == 409
    assert client.get("/api/v1/approvals", headers=H).json()["items"] == []


def test_archived_project_task_transition_and_patch_rejected(client):
    p = make_project(client, "ArchivedFrozen")
    t = make_task(client, p["id"])
    pending = _request_approval(client, "task.cancel", "task", t["id"]).json()
    client.post(f"/api/v1/projects/{p['id']}/archive", headers=HO)
    # Approving a pre-archive task approval cannot mutate the frozen
    # project either; it resolves terminally as stale.
    r = client.post(f"/api/v1/approvals/{pending['id']}/approve", json={}, headers=HO)
    assert r.status_code == 409 and r.json()["error"] == "stale_approval"
    items = client.get("/api/v1/approvals", headers=H).json()["items"]
    assert items[0]["status"] == "cancelled"
    r = client.post(
        f"/api/v1/tasks/{t['id']}/transition",
        json={"to_status": "pending", "version": 1},
        headers=H,
    )
    assert r.status_code == 409 and r.json()["error"] == "project_archived"
    # Even the owner's direct cancel cannot mutate a frozen project.
    r = client.post(
        f"/api/v1/tasks/{t['id']}/transition",
        json={"to_status": "cancelled", "version": 1},
        headers=HO,
    )
    assert r.status_code == 409 and r.json()["error"] == "project_archived"
    # Changed and no-op patches alike.
    for body in ({"title": "New", "version": 1}, {"title": "Build", "version": 1}):
        r = client.patch(f"/api/v1/tasks/{t['id']}", json=body, headers=H)
        assert r.status_code == 409 and r.json()["error"] == "project_archived"
    task = client.get(f"/api/v1/tasks/{t['id']}", headers=H).json()
    assert task["status"] == "draft" and task["version"] == 1


def test_timestamps_are_utc_with_z_suffix(client):
    p = make_project(client, "Utc")
    t = make_task(client, p["id"])
    a = _request_approval(client, "project.archive", "project", p["id"]).json()
    act = client.get("/api/v1/activity", headers=H).json()["items"]
    stamps = [
        p["created_at"],
        p["updated_at"],
        t["created_at"],
        t["updated_at"],
        a["created_at"],
        a["expires_at"],
        act[0]["created_at"],
    ]
    for stamp in stamps:
        assert stamp.endswith("Z"), stamp
        parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        assert parsed.utcoffset() == timedelta(0)
    decided = client.post(f"/api/v1/approvals/{a['id']}/approve", json={}, headers=HO).json()
    assert decided["decided_at"].endswith("Z")


def test_websocket_scope_rejected(client):
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/api/v1/projects", headers=H):
            pass
    assert exc_info.value.code == 1008


def test_duplicate_json_keys_and_bidi_names_rejected(client):
    dup = client.post(
        "/api/v1/projects",
        content=b'{"name": "A", "name": "B"}',
        headers={**H, "Content-Type": "application/json"},
    )
    assert dup.status_code == 400 and dup.json()["error"] == "duplicate_json_key"
    nested = client.post(
        "/api/v1/projects",
        content=b'{"name": "A", "description": "x", "extra": {"k": 1, "k": 2}}',
        headers={**H, "Content-Type": "application/json"},
    )
    assert nested.status_code == 400
    # Bidi controls (override/isolate/marks) in names and titles.
    for name in ("bad\u202ename", "bad\u2066name", "bad\u200fname", "bad\u061cname"):
        r = client.post("/api/v1/projects", json={"name": name}, headers=H)
        assert r.status_code == 422, name.encode("unicode_escape")
    p = make_project(client, "مشروع عربي")
    for body in (
        {"title": "bad\u202etitle"},
        {"title": "T", "assignee": "bad\u200fperson"},
        {"title": "T", "category": "bad\u2069cat"},
    ):
        r = client.post(f"/api/v1/projects/{p['id']}/tasks", json=body, headers=H)
        assert r.status_code == 422, body


def test_secret_length_cap_and_backend_config_guards(tmp_path):
    with pytest.raises(ValueError):
        create_app(f"sqlite:///{tmp_path}/cap.db", session_secret="s" * 513)
    with pytest.raises(ValueError):
        create_app(
            f"sqlite:///{tmp_path}/cap2.db",
            session_secret=SECRET,
            owner_secret="o" * 513,
        )
    # Duplicate keys in the sidecar config are rejected, not last-wins.
    dup = (
        '{"port": 1234, "port": 5678, "sessionSecret": "session-secret-0123",'
        ' "ownerSecret": "owner-secret-012345", "dbPath": "/tmp/cp.db"}'
    )
    with pytest.raises(SystemExit):
        parse_config(dup)


def test_backend_stdin_timeout():
    import io

    assert _read_config_line(io.StringIO('{"port": 1}\n'), timeout=1) == '{"port": 1}\n'
    release = threading.Event()

    class BlockingStream:
        def readline(self, _limit=-1):
            release.wait(timeout=30)
            return ""

    try:
        with pytest.raises(SystemExit):
            _read_config_line(BlockingStream(), timeout=0.05)
    finally:
        release.set()


def test_alembic_0006_cancels_unbound_pending_and_enforces_invariants(tmp_path):
    url = f"sqlite:///{tmp_path}/mig6.db"
    cfg = _alembic_config(url)
    command.upgrade(cfg, "0005_batch02_audit_fixes")
    conn = sqlite3.connect(tmp_path / "mig6.db")
    conn.executescript(
        """
        INSERT INTO projects (id, name, description, status, version, created_at, updated_at)
          VALUES ('p1','One','','active',3,'2027-01-01 00:00:00','2027-01-01 00:00:00'),
                 ('p2','Two','','archived',2,'2027-01-01 00:00:00','2027-01-01 00:00:00'),
                 ('p3','Three','','active',1,'2027-01-01 00:00:00','2027-01-01 00:00:00');
        INSERT INTO tasks (id, project_id, title, description, category, priority, status,
          version, created_at, updated_at)
          VALUES ('t1','p1','Task','','general','normal','draft',1,
          '2027-01-01 00:00:00','2027-01-01 00:00:00');
        INSERT INTO approvals (id, action, target_type, target_id, requested_by, status,
          reason, version, created_at) VALUES
          ('a1','project.archive','project','p1','service','pending','',1,'2027-01-01 00:00:00'),
          ('a2','project.archive','project','p1','service','pending','',1,'2027-01-01 00:01:00'),
          ('a3','project.restore','project','p2','owner','pending','',1,'2027-01-01 00:02:00'),
          ('a4','execution.run','task','t1','service','pending','',1,'2027-01-01 00:03:00');
        INSERT INTO approvals (id, action, target_type, target_id, requested_by, status,
          decided_by, reason, version, created_at)
          VALUES ('a5','project.archive','project','p1','service','approved','owner','',2,
          '2027-01-01 00:04:00');
        """
    )
    conn.commit()
    command.upgrade(cfg, "head")
    rows = {
        r[0]: r[1:] for r in conn.execute("SELECT id, status, decided_by, reason FROM approvals")
    }
    assert rows["a1"] == ("cancelled", "system", "approval_snapshot_missing")
    assert rows["a2"] == ("cancelled", "system", "approval_snapshot_missing")
    assert rows["a3"] == ("cancelled", "system", "owner_created_approval")
    assert rows["a4"][0] == "pending"  # execution.run bound by authorization row
    assert rows["a5"][0] == "approved"  # decided history untouched
    cols = {r[1] for r in conn.execute("PRAGMA table_info(approvals)")}
    assert {"target_version", "target_status"} <= cols
    indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert "uq_approvals_pending_action_target" in indexes
    cancelled = conn.execute(
        "SELECT COUNT(*) FROM audit_records WHERE event_type='ApprovalCancelled'"
        " AND entity_id IN ('a1','a2','a3')"
    ).fetchone()[0]
    assert cancelled == 3
    # DB invariants: pending control approval needs a snapshot, and
    # only one pending approval per (action, target).
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO approvals (id, action, target_type, target_id, requested_by,"
            " status, reason, version, created_at) VALUES ('b1','project.archive',"
            "'project','p3','service','pending','',1,'2027-01-01 00:00:00')"
        )
    conn.execute(
        "INSERT INTO approvals (id, action, target_type, target_id, requested_by,"
        " status, reason, version, target_version, target_status, created_at)"
        " VALUES ('b2','project.archive','project','p3','service','pending','',1,1,"
        "'active','2027-01-01 00:00:00')"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO approvals (id, action, target_type, target_id, requested_by,"
            " status, reason, version, target_version, target_status, created_at)"
            " VALUES ('b3','project.archive','project','p3','service','pending','',1,1,"
            "'active','2027-01-01 00:00:00')"
        )
    conn.commit()
    conn.close()
    # Downgrade removes the 0006 schema; re-upgrade re-cancels the
    # now-unbound pending row instead of resurrecting it.
    command.downgrade(cfg, "0005_batch02_audit_fixes")
    conn = sqlite3.connect(tmp_path / "mig6.db")
    assert "target_version" not in {r[1] for r in conn.execute("PRAGMA table_info(approvals)")}
    assert "uq_approvals_pending_action_target" not in {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
    }
    conn.close()
    command.upgrade(cfg, "head")
    conn = sqlite3.connect(tmp_path / "mig6.db")
    assert conn.execute("SELECT status FROM approvals WHERE id='b2'").fetchone()[0] == "cancelled"
    assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == (
        "0009_step_number_normalization"
    )
    conn.close()


def test_l3_audit_values_redacted_centrally(client):
    # Project name is a free-text audit detail value: a credential in
    # it must not persist into audit_records (activity feed).
    p = make_project(client, name="Alpha api_key=supersecret123")
    act = client.get("/api/v1/activity", params={"entity_id": p["id"]}, headers=H).json()
    assert "supersecret123" not in str(act)
    created = [i for i in act["items"] if i["event_type"] == "ProjectCreated"][0]
    assert "[redacted]" in created["detail"]["name"]
    # Decision reason likewise: owner approves with a reason carrying
    # a credential; the audit detail is redacted at the write sink.
    t = make_task(client, p["id"])
    for to in ("pending", "ready", "in_progress"):
        t = client.post(
            f"/api/v1/tasks/{t['id']}/transition",
            json={"to_status": to, "version": t["version"]},
            headers=H,
        ).json()
    approval = client.post(
        "/api/v1/approvals",
        json={"action": "task.complete", "target_type": "task", "target_id": t["id"]},
        headers=H,
    ).json()
    decided = client.post(
        f"/api/v1/approvals/{approval['id']}/approve",
        json={"reason": "ok token=supersecret123 passcode=supersecret123"},
        headers=HO,
    )
    assert decided.status_code == 200, decided.text
    act = client.get("/api/v1/activity", params={"entity_id": approval["id"]}, headers=H).json()
    assert "supersecret123" not in str(act)
    granted = [i for i in act["items"] if i["event_type"] == "ApprovalGranted"][0]
    assert "[redacted]" in granted["detail"]["reason"]
