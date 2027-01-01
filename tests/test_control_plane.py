import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from alembic import command
from app.control_plane import create_app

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
    with TestClient(
        create_app(f"sqlite:///{tmp_path}/a.db", session_secret="short"),
        base_url="http://127.0.0.1",
    ) as c:
        assert (
            c.get("/api/v1/projects", headers={"X-Agentoria-Session": "short"}).status_code == 401
        )
    with TestClient(
        create_app(f"sqlite:///{tmp_path}/b.db", session_secret=SECRET),
        base_url="http://127.0.0.1",
    ) as c:
        assert c.get("/api/v1/projects").status_code == 401
        assert c.get("/api/v1/projects", headers=H).status_code == 200
        assert c.get("/health").json()["service"] == "agentoria-control-plane"
        assert c.get("/api/status", headers=H).json() == {"status": "protected-ok"}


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
        headers=H,
    )
    assert bad.status_code == 422
    for i, s in enumerate(["pending", "ready", "in_progress", "completed"], start=1):
        r = client.post(
            f"/api/v1/tasks/{t['id']}/transition",
            json={"to_status": s, "version": i},
            headers=H,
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
    client.post(f"/api/v1/projects/{p['id']}/archive", headers=H)
    # archive is idempotent
    again = client.post(f"/api/v1/projects/{p['id']}/archive", headers=H)
    assert again.status_code == 200 and again.json()["status"] == "archived"
    r = client.post(f"/api/v1/projects/{p['id']}/tasks", json={"title": "T"}, headers=H)
    assert r.status_code == 409
    client.post(f"/api/v1/projects/{p['id']}/restore", headers=H)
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


def test_approval_owner_cannot_decide_own_request(client):
    p = make_project(client, "Delta")
    a = client.post(
        "/api/v1/approvals",
        json={"action": "project.archive", "target_type": "project", "target_id": p["id"]},
        headers=HO,
    ).json()
    assert a["requested_by"] == "owner"
    r = client.post(f"/api/v1/approvals/{a['id']}/approve", json={}, headers=HO)
    assert r.status_code == 403 and r.json()["error"] == "separation_of_duties"
    # requester may cancel
    c = client.post(f"/api/v1/approvals/{a['id']}/cancel", json={}, headers=HO)
    assert c.status_code == 200 and c.json()["status"] == "cancelled"


def test_approval_action_validation_and_effect_conflict_rolls_back(client):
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
    # task is draft: completing via approval must fail and stay pending
    a = client.post(
        "/api/v1/approvals",
        json={"action": "task.complete", "target_type": "task", "target_id": t["id"]},
        headers=H,
    ).json()
    r = client.post(f"/api/v1/approvals/{a['id']}/approve", json={}, headers=HO)
    assert r.status_code == 409
    items = client.get("/api/v1/approvals", params={"status": "pending"}, headers=H).json()
    assert [i["id"] for i in items["items"]] == [a["id"]]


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
        "0003_execution_plane"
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
    row = conn.execute("SELECT status, version, expires_at FROM approvals WHERE id='a1'").fetchone()
    assert row == ("pending", 1, None)
    conn.close()
