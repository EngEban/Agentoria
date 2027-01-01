"""Batch 03 execution plane tests: authorization, lease/fencing races,
runner process, workspace/artifacts, cancellation, recovery, security."""

import os
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

SECRET = "session-secret-0123456789"
OWNER = "owner-secret-0123456789"
H = {"X-Agentoria-Session": SECRET}
HO = {"X-Agentoria-Session": SECRET, "X-Agentoria-Owner": OWNER}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTORIA_WORKSPACE_ROOT", str(tmp_path / "ws"))
    from app.control_plane import create_app

    app = create_app(f"sqlite:///{tmp_path}/cp.db", session_secret=SECRET, owner_secret=OWNER)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        yield c


def ready_task(client):
    p = client.post("/api/v1/projects", json={"name": "Alpha"}, headers=H).json()
    t = client.post(f"/api/v1/projects/{p['id']}/tasks", json={"title": "Build"}, headers=H).json()
    for to in ("pending", "ready"):
        t = client.post(
            f"/api/v1/tasks/{t['id']}/transition",
            json={"to_status": to, "version": t["version"]},
            headers=H,
        ).json()
    return t


def make_execution(client, tid, op="echo", **kw):
    r = client.post(
        f"/api/v1/tasks/{tid}/executions",
        json={"operation": op, **kw},
        headers=H,
    )
    assert r.status_code == 201, r.text
    return r.json()


def test_authorization_and_idempotency(client):
    p = client.post("/api/v1/projects", json={"name": "A"}, headers=H).json()
    t = client.post(f"/api/v1/projects/{p['id']}/tasks", json={"title": "Draft"}, headers=H).json()
    r = client.post(f"/api/v1/tasks/{t['id']}/executions", json={"operation": "echo"}, headers=H)
    assert r.status_code == 422  # draft not executable
    assert (
        client.post(
            f"/api/v1/tasks/{t['id']}/executions",
            json={"operation": "shell"},
            headers=H,
        ).status_code
        == 422
    )
    assert client.get("/api/v1/executions").status_code == 401
    t2 = ready_task(client)
    e1 = make_execution(client, t2["id"], idempotency_key="k1")
    e2 = make_execution(client, t2["id"], idempotency_key="k1")
    assert e1["id"] == e2["id"]
    r = client.post(
        f"/api/v1/tasks/{t2['id']}/executions",
        json={"operation": "noop", "idempotency_key": "k1"},
        headers=H,
    )
    assert r.status_code == 409
    r = client.post(
        f"/api/v1/tasks/{t2['id']}/executions",
        json={"operation": "echo", "approval_id": "bogus"},
        headers=H,
    )
    assert r.status_code == 403


def test_run_echo_artifact_cost_timeline(client):
    t = ready_task(client)
    e = make_execution(client, t["id"])
    r = client.post(
        f"/api/v1/executions/{e['id']}/run",
        json={"operation": "echo", "input_text": "hello\x07world"},
        headers=H,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "awaiting_review"  # never auto-completes task
    assert client.get(f"/api/v1/tasks/{t['id']}", headers=H).json()["status"] == "ready"
    aid = body["attempt"]["id"]
    arts = client.get(f"/api/v1/attempts/{aid}/artifacts", headers=H).json()["items"]
    assert len(arts) == 1 and arts[0]["integrity_ok"]
    detail = client.get(f"/api/v1/executions/{e['id']}", headers=H).json()
    kinds = {c["kind"] for c in detail["cost_records"]}
    assert {"estimated", "actual"} <= kinds
    timeline = client.get(f"/api/v1/executions/{e['id']}/timeline", headers=H).json()
    assert any(i["event_type"] == "ExecutionAuthorized" for i in timeline["items"])


def test_claim_race_and_fencing(client):
    t = ready_task(client)
    e = make_execution(client, t["id"], op="noop")
    runners = [
        client.post("/api/v1/runners", json={"name": f"r{i}"}, headers=H).json() for i in range(4)
    ]

    def claim(r):
        return client.post(
            f"/api/v1/executions/{e['id']}/claim",
            json={"runner_id": r["id"]},
            headers=H,
        ).status_code

    with ThreadPoolExecutor(4) as pool:
        codes = list(pool.map(claim, runners))
    assert codes.count(201) == 1 and codes.count(409) == 3
    detail = client.get(f"/api/v1/executions/{e['id']}", headers=H).json()
    attempt = detail["attempts"][0]
    # Stale/wrong fencing token rejected for heartbeat and result.
    for path, payload in (
        ("heartbeat", {"runner_id": attempt["runner_id"], "fencing_token": 999}),
        (
            "result",
            {
                "runner_id": attempt["runner_id"],
                "fencing_token": 999,
                "outcome": "succeeded",
            },
        ),
    ):
        r = client.post(f"/api/v1/attempts/{attempt['id']}/{path}", json=payload, headers=H)
        assert r.status_code == 409, (path, r.text)
    ok = {
        "runner_id": attempt["runner_id"],
        "fencing_token": attempt["fencing_token"],
    }
    assert (
        client.post(f"/api/v1/attempts/{attempt['id']}/heartbeat", json=ok, headers=H).status_code
        == 200
    )
    r = client.post(
        f"/api/v1/attempts/{attempt['id']}/result",
        json={**ok, "outcome": "succeeded", "exit_code": 0},
        headers=H,
    )
    assert r.status_code == 200
    # Duplicate completion rejected.
    r = client.post(
        f"/api/v1/attempts/{attempt['id']}/result",
        json={**ok, "outcome": "succeeded"},
        headers=H,
    )
    assert r.status_code == 409


def test_fail_and_timeout(client):
    t = ready_task(client)
    e = make_execution(client, t["id"], op="fail")
    r = client.post(f"/api/v1/executions/{e['id']}/run", json={"operation": "fail"}, headers=H)
    assert r.json()["status"] == "failed"
    e2 = make_execution(client, t["id"], op="sleep")
    r = client.post(
        f"/api/v1/executions/{e2['id']}/run",
        json={"operation": "sleep", "timeout_seconds": 1},
        headers=H,
    )
    assert r.json()["status"] == "failed"
    assert r.json()["attempt"]["error_class"] == "timed_out"


def test_cancel_during_sleep_and_repeat(client):
    t = ready_task(client)
    e = make_execution(client, t["id"], op="sleep")
    result = {}

    def run():
        result["r"] = client.post(
            f"/api/v1/executions/{e['id']}/run",
            json={"operation": "sleep", "timeout_seconds": 30},
            headers=H,
        )

    th = threading.Thread(target=run)
    th.start()
    import time

    for _ in range(50):
        d = client.get(f"/api/v1/executions/{e['id']}", headers=H).json()
        if d["status"] == "running":
            break
        time.sleep(0.1)
    r = client.post(f"/api/v1/executions/{e['id']}/cancel", headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "cancelled"
    th.join(timeout=10)
    assert not th.is_alive()
    r2 = client.post(f"/api/v1/executions/{e['id']}/cancel", headers=H)
    assert r2.json()["status"] == "cancelled"  # idempotent


def test_recovery_expired_lease(client, tmp_path):
    t = ready_task(client)
    e = make_execution(client, t["id"], op="noop")
    runner = client.post("/api/v1/runners", json={"name": "rx"}, headers=H).json()
    claimed = client.post(
        f"/api/v1/executions/{e['id']}/claim",
        json={"runner_id": runner["id"], "lease_seconds": 5},
        headers=H,
    ).json()
    # Force expiry directly in DB (simulates crash + time passing).
    import sqlite3

    db = sqlite3.connect(tmp_path / "cp.db")
    db.execute("UPDATE execution_leases SET expires_at='2000-01-01 00:00:00+00:00'")
    db.commit()
    db.close()
    # Stale owner cannot publish after expiry.
    r = client.post(
        f"/api/v1/attempts/{claimed['attempt_id']}/result",
        json={
            "runner_id": runner["id"],
            "fencing_token": claimed["fencing_token"],
            "outcome": "succeeded",
        },
        headers=H,
    )
    assert r.status_code == 409
    rec = client.post("/api/v1/executions/recover", headers=H).json()
    assert e["id"] in rec["recovered"]
    detail = client.get(f"/api/v1/executions/{e['id']}", headers=H).json()
    assert detail["status"] == "interrupted"
    assert detail["attempts"][0]["status"] == "interrupted"


def test_runner_envelope_security(tmp_path):
    import json
    import subprocess
    import sys

    ws = tmp_path / "ws"
    ws.mkdir()
    for envelope in (
        {"operation": "shell", "execution_id": "x", "attempt_id": "y", "workspace": str(ws)},
        {"operation": "echo", "workspace": str(ws)},  # no identity
        {
            "operation": "echo",
            "execution_id": "x",
            "attempt_id": "y",
            "workspace": str(tmp_path / "missing"),
        },
    ):
        p = subprocess.run(
            [sys.executable, "-m", "app.runner_main"],
            input=json.dumps(envelope),
            capture_output=True,
            text=True,
            env={**os.environ, "SECRET_SHOULD_NOT_LEAK": "x"},
        )
        assert p.returncode != 0
        assert "SECRET_SHOULD_NOT_LEAK" not in p.stdout
