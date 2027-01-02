"""Batch 03 execution plane tests: real authorization (bound, single-use
execution.run approvals), lease/fencing races, runner identity, runner
process, workspace/artifacts, cancellation, recovery, security."""

import contextlib
import io
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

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


def approve_execution(client, tid, op="echo", input_text="", timeout_seconds=30, **kw):
    r = client.post(
        f"/api/v1/tasks/{tid}/execution-approvals",
        json={
            "operation": op,
            "input_text": input_text,
            "timeout_seconds": timeout_seconds,
            **kw,
        },
        headers=H,
    )
    assert r.status_code == 201, r.text
    approval = r.json()
    r = client.post(f"/api/v1/approvals/{approval['id']}/approve", json={}, headers=HO)
    assert r.status_code == 200, r.text
    return approval


def make_execution(client, tid, op="echo", input_text="", timeout_seconds=30, **kw):
    approval = approve_execution(client, tid, op, input_text, timeout_seconds)
    r = client.post(
        f"/api/v1/tasks/{tid}/executions",
        json={
            "operation": op,
            "approval_id": approval["id"],
            "input_text": input_text,
            "timeout_seconds": timeout_seconds,
            **kw,
        },
        headers=H,
    )
    assert r.status_code == 201, r.text
    return r.json()


def register_runner(client, name):
    r = client.post("/api/v1/runners", json={"name": name}, headers=H)
    assert r.status_code == 201, r.text
    return r.json()


def claim(client, eid, runner, **kw):
    return client.post(
        f"/api/v1/executions/{eid}/claim",
        json={"runner_id": runner["id"], "runner_token": runner["runner_token"], **kw},
        headers=H,
    )


def fenced(runner, claimed, **kw):
    return {
        "runner_id": runner["id"],
        "runner_token": runner["runner_token"],
        "fencing_token": claimed["fencing_token"],
        **kw,
    }


def test_authorization_binding_single_use_and_idempotency(client):
    p = client.post("/api/v1/projects", json={"name": "A"}, headers=H).json()
    t = client.post(f"/api/v1/projects/{p['id']}/tasks", json={"title": "Draft"}, headers=H).json()
    # Draft task cannot even request an execution approval.
    r = client.post(
        f"/api/v1/tasks/{t['id']}/execution-approvals",
        json={"operation": "echo"},
        headers=H,
    )
    assert r.status_code == 422
    assert (
        client.post(
            f"/api/v1/tasks/{t['id']}/execution-approvals",
            json={"operation": "shell"},
            headers=H,
        ).status_code
        == 422
    )
    assert client.get("/api/v1/executions").status_code == 401

    t2 = ready_task(client)
    # No approval at all -> schema rejection; bogus approval -> 403.
    assert (
        client.post(
            f"/api/v1/tasks/{t2['id']}/executions",
            json={"operation": "echo"},
            headers=H,
        ).status_code
        == 422
    )
    r = client.post(
        f"/api/v1/tasks/{t2['id']}/executions",
        json={"operation": "echo", "approval_id": "bogus"},
        headers=H,
    )
    assert r.status_code == 403

    # Binding: operation/input/timeout must match what the owner approved.
    approval = approve_execution(client, t2["id"], "echo", "approved-input", 30)
    for mismatch in (
        {"operation": "noop", "input_text": "approved-input", "timeout_seconds": 30},
        {"operation": "echo", "input_text": "other-input", "timeout_seconds": 30},
        {"operation": "echo", "input_text": "approved-input", "timeout_seconds": 31},
    ):
        r = client.post(
            f"/api/v1/tasks/{t2['id']}/executions",
            json={"approval_id": approval["id"], **mismatch},
            headers=H,
        )
        assert r.status_code == 403, mismatch
    # Mismatches did not consume it; the exact approved work succeeds.
    body = {
        "operation": "echo",
        "approval_id": approval["id"],
        "input_text": "approved-input",
        "timeout_seconds": 30,
        "idempotency_key": "k1",
    }
    e1 = client.post(f"/api/v1/tasks/{t2['id']}/executions", json=body, headers=H)
    assert e1.status_code == 201, e1.text
    e1 = e1.json()
    assert e1["input_hash"] and e1["timeout_seconds"] == 30
    assert "input_text" not in e1
    # Idempotent replay (same fingerprint) returns the same execution
    # without consuming anything again.
    e2 = client.post(f"/api/v1/tasks/{t2['id']}/executions", json=body, headers=H)
    assert e2.status_code == 201 and e2.json()["id"] == e1["id"]
    # Same key, different fingerprint -> conflict.
    r = client.post(
        f"/api/v1/tasks/{t2['id']}/executions",
        json={**body, "input_text": "changed"},
        headers=H,
    )
    assert r.status_code == 409
    # The approval is consumed: a second execution from it is refused.
    r = client.post(
        f"/api/v1/tasks/{t2['id']}/executions",
        json={k: v for k, v in body.items() if k != "idempotency_key"},
        headers=H,
    )
    assert r.status_code == 409

    # A non-execution.run approval never authorizes execution.
    other = ready_task(client)
    task = client.get(f"/api/v1/tasks/{other['id']}", headers=H).json()
    client.post(
        f"/api/v1/tasks/{other['id']}/transition",
        json={"to_status": "in_progress", "version": task["version"]},
        headers=H,
    )
    ap = client.post(
        "/api/v1/approvals",
        json={"action": "task.complete", "target_type": "task", "target_id": other["id"]},
        headers=H,
    ).json()
    assert (
        client.post(f"/api/v1/approvals/{ap['id']}/approve", json={}, headers=HO).status_code == 200
    )
    r = client.post(
        f"/api/v1/tasks/{t2['id']}/executions",
        json={"operation": "echo", "approval_id": ap["id"]},
        headers=H,
    )
    assert r.status_code == 403

    # Unapproved (pending) execution.run approval does not authorize.
    pending = client.post(
        f"/api/v1/tasks/{t2['id']}/execution-approvals",
        json={"operation": "echo"},
        headers=H,
    ).json()
    r = client.post(
        f"/api/v1/tasks/{t2['id']}/executions",
        json={"operation": "echo", "approval_id": pending["id"]},
        headers=H,
    )
    assert r.status_code == 403
    # The service cannot approve its own request (owner-only decision).
    assert (
        client.post(f"/api/v1/approvals/{pending['id']}/approve", json={}, headers=H).status_code
        == 403
    )


def test_run_uses_stored_input_and_timeout_review_owner_only(client):
    t = ready_task(client)
    e = make_execution(client, t["id"], input_text="hello\x07world")
    # Run parameters that differ from the stored/approved ones are refused.
    r = client.post(
        f"/api/v1/executions/{e['id']}/run",
        json={"input_text": "something else"},
        headers=H,
    )
    assert r.status_code == 422
    assert client.get(f"/api/v1/executions/{e['id']}", headers=H).json()["status"] == "authorized"
    r = client.post(f"/api/v1/executions/{e['id']}/run", json={}, headers=H)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "awaiting_review"  # never auto-completes task
    assert "hello" in body["attempt"]["output"]
    assert client.get(f"/api/v1/tasks/{t['id']}", headers=H).json()["status"] == "ready"
    aid = body["attempt"]["id"]
    arts = client.get(f"/api/v1/attempts/{aid}/artifacts", headers=H).json()["items"]
    assert len(arts) == 1 and arts[0]["integrity_ok"]
    detail = client.get(f"/api/v1/executions/{e['id']}", headers=H).json()
    kinds = {c["kind"] for c in detail["cost_records"]}
    assert {"estimated", "actual"} <= kinds
    assert all(c["attempt_id"] == aid for c in detail["cost_records"])
    timeline = client.get(f"/api/v1/executions/{e['id']}/timeline", headers=H).json()
    assert any(i["event_type"] == "ExecutionAuthorized" for i in timeline["items"])
    # Review is owner-only.
    r = client.post(
        f"/api/v1/executions/{e['id']}/review",
        json={"decision": "succeeded"},
        headers=H,
    )
    assert r.status_code == 403
    r = client.post(
        f"/api/v1/executions/{e['id']}/review",
        json={"decision": "succeeded"},
        headers=HO,
    )
    assert r.status_code == 200 and r.json()["status"] == "succeeded"
    r = client.post(
        f"/api/v1/executions/{e['id']}/review",
        json={"decision": "failed"},
        headers=HO,
    )
    assert r.status_code == 422


def test_claim_race_fencing_and_runner_identity(client):
    t = ready_task(client)
    e = make_execution(client, t["id"], op="noop")
    runners = [register_runner(client, f"r{i}") for i in range(4)]
    assert all(len(r["runner_token"]) >= 32 for r in runners)
    # Identity is not exposed in listings.
    listed = client.get("/api/v1/runners", headers=H).json()["items"]
    assert all("runner_token" not in r and "token_hash" not in r for r in listed)
    # A known name cannot be re-registered without its token.
    assert client.post("/api/v1/runners", json={"name": "r0"}, headers=H).status_code == 409
    # Wrong runner token cannot claim.
    r = client.post(
        f"/api/v1/executions/{e['id']}/claim",
        json={"runner_id": runners[0]["id"], "runner_token": "wrong-token"},
        headers=H,
    )
    assert r.status_code == 403

    def do_claim(runner):
        return claim(client, e["id"], runner).status_code

    with ThreadPoolExecutor(4) as pool:
        codes = list(pool.map(do_claim, runners))
    assert codes.count(201) == 1 and codes.count(409) == 3
    detail = client.get(f"/api/v1/executions/{e['id']}", headers=H).json()
    attempt = detail["attempts"][0]
    assert "fencing_token" not in attempt and "workspace" not in attempt
    winner = next(r for r in runners if r["id"] == attempt["runner_id"])
    # Re-claim to learn nothing new is needed: use a fresh execution to
    # inspect the claim payload's unpredictable fencing token.
    e2 = make_execution(client, t["id"], op="noop")
    claimed = claim(client, e2["id"], winner)
    assert claimed.status_code == 201, claimed.text
    claimed = claimed.json()
    assert claimed["fencing_token"] > 1000
    assert claimed["fencing_token"] != claimed["attempt_number"]
    assert claimed["input_text"] == "" and claimed["timeout_seconds"] == 30
    aid = claimed["attempt_id"]
    # Publish before start violates the attempt state machine.
    r = client.post(
        f"/api/v1/attempts/{aid}/result",
        json=fenced(winner, claimed, outcome="succeeded"),
        headers=H,
    )
    assert r.status_code == 422
    # Stale/wrong fencing token rejected for start/heartbeat/result.
    for path, payload in (
        ("start", fenced(winner, {"fencing_token": 999})),
        ("heartbeat", fenced(winner, {"fencing_token": 999})),
        ("result", fenced(winner, {"fencing_token": 999}, outcome="succeeded")),
    ):
        r = client.post(f"/api/v1/attempts/{aid}/{path}", json=payload, headers=H)
        assert r.status_code == 409, (path, r.text)
    # Another runner's identity cannot act on this attempt.
    other = next(r for r in runners if r["id"] != winner["id"])
    r = client.post(
        f"/api/v1/attempts/{aid}/heartbeat",
        json=fenced(other, claimed),
        headers=H,
    )
    assert r.status_code == 403
    # Heartbeat lease is capped by schema and by the attempt deadline.
    r = client.post(
        f"/api/v1/attempts/{aid}/heartbeat",
        json=fenced(winner, claimed, lease_seconds=9999),
        headers=H,
    )
    assert r.status_code == 422
    assert (
        client.post(
            f"/api/v1/attempts/{aid}/start", json=fenced(winner, claimed), headers=H
        ).status_code
        == 200
    )
    hb = client.post(
        f"/api/v1/attempts/{aid}/heartbeat",
        json=fenced(winner, claimed, lease_seconds=300),
        headers=H,
    )
    assert hb.status_code == 200, hb.text
    # Stored timeout 30 + 60 grace caps expiry well below now+300.
    expires = datetime.fromisoformat(hb.json()["expires_at"])
    assert (expires - datetime.now(expires.tzinfo)).total_seconds() <= 95
    r = client.post(
        f"/api/v1/attempts/{aid}/result",
        json=fenced(winner, claimed, outcome="succeeded", exit_code=0),
        headers=H,
    )
    assert r.status_code == 200
    # Duplicate completion and heartbeat-after-terminal are rejected.
    for path, payload in (
        ("result", fenced(winner, claimed, outcome="succeeded")),
        ("heartbeat", fenced(winner, claimed)),
    ):
        r = client.post(f"/api/v1/attempts/{aid}/{path}", json=payload, headers=H)
        assert r.status_code == 409, (path, r.text)


def test_runner_token_rotation(client):
    runner = register_runner(client, "rotate-me")
    rotated = client.post(
        "/api/v1/runners",
        json={"name": "rotate-me", "runner_token": runner["runner_token"]},
        headers=H,
    )
    assert rotated.status_code == 201, rotated.text
    rotated = rotated.json()
    assert rotated["id"] == runner["id"]
    assert rotated["runner_token"] != runner["runner_token"]
    t = ready_task(client)
    e = make_execution(client, t["id"], op="noop")
    assert claim(client, e["id"], runner).status_code == 403  # old token dead
    assert claim(client, e["id"], rotated).status_code == 201


def test_claim_rechecks_task_and_project(client):
    t = ready_task(client)
    e = make_execution(client, t["id"], op="noop")
    runner = register_runner(client, "recheck")
    task = client.get(f"/api/v1/tasks/{t['id']}", headers=H).json()
    client.post(
        f"/api/v1/tasks/{t['id']}/transition",
        json={"to_status": "blocked", "version": task["version"]},
        headers=H,
    )
    assert claim(client, e["id"], runner).status_code == 422
    assert client.get(f"/api/v1/executions/{e['id']}", headers=H).json()["status"] == "authorized"
    task = client.get(f"/api/v1/tasks/{t['id']}", headers=H).json()
    for to in ("pending", "ready"):
        task = client.post(
            f"/api/v1/tasks/{t['id']}/transition",
            json={"to_status": to, "version": task["version"]},
            headers=H,
        ).json()
    assert client.post(f"/api/v1/projects/{t['project_id']}/archive", headers=HO).status_code == 200
    assert claim(client, e["id"], runner).status_code == 409
    assert client.post(f"/api/v1/projects/{t['project_id']}/restore", headers=HO).status_code == 200
    assert claim(client, e["id"], runner).status_code == 201


def test_fail_and_timeout_attempt_state(client):
    t = ready_task(client)
    e = make_execution(client, t["id"], op="fail")
    r = client.post(f"/api/v1/executions/{e['id']}/run", json={}, headers=H)
    assert r.json()["status"] == "failed"
    assert r.json()["attempt"]["status"] == "failed"
    e2 = make_execution(client, t["id"], op="sleep", timeout_seconds=1)
    r = client.post(f"/api/v1/executions/{e2['id']}/run", json={}, headers=H)
    assert r.json()["status"] == "failed"
    # timed_out is a real attempt state, not just an error label.
    assert r.json()["attempt"]["status"] == "timed_out"
    assert r.json()["attempt"]["error_class"] == "timed_out"
    detail = client.get(f"/api/v1/executions/{e2['id']}", headers=H).json()
    assert {c["kind"] for c in detail["cost_records"]} == {"estimated", "actual"}


def test_cancel_during_sleep_and_repeat(client):
    t = ready_task(client)
    e = make_execution(client, t["id"], op="sleep", timeout_seconds=30)
    result = {}

    def run():
        result["r"] = client.post(f"/api/v1/executions/{e['id']}/run", json={}, headers=H)

    th = threading.Thread(target=run)
    th.start()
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
    detail = client.get(f"/api/v1/executions/{e['id']}", headers=H).json()
    assert detail["attempts"][0]["status"] == "cancelled"
    assert {c["kind"] for c in detail["cost_records"]} == {"estimated", "actual"}
    r2 = client.post(f"/api/v1/executions/{e['id']}/cancel", headers=H)
    assert r2.json()["status"] == "cancelled"  # idempotent


def test_cancel_before_claim_records_actual_cost(client):
    t = ready_task(client)
    e = make_execution(client, t["id"], op="noop")
    r = client.post(f"/api/v1/executions/{e['id']}/cancel", headers=H)
    assert r.json()["status"] == "cancelled"
    detail = client.get(f"/api/v1/executions/{e['id']}", headers=H).json()
    assert [(c["kind"], c["amount"]) for c in detail["cost_records"]] == [("actual", 0.0)]
    runner = register_runner(client, "too-late")
    assert claim(client, e["id"], runner).status_code == 409


def test_cancel_publish_race_exactly_one_winner(client):
    t = ready_task(client)
    for i in range(8):
        e = make_execution(client, t["id"], op="noop")
        runner = register_runner(client, f"racer-{i}")
        claimed = claim(client, e["id"], runner).json()
        client.post(
            f"/api/v1/attempts/{claimed['attempt_id']}/start",
            json=fenced(runner, claimed),
            headers=H,
        )
        barrier = threading.Barrier(2)
        outcomes = {}

        def do_cancel():
            barrier.wait()
            outcomes["cancel"] = client.post(f"/api/v1/executions/{e['id']}/cancel", headers=H)

        def do_publish():
            barrier.wait()
            outcomes["publish"] = client.post(
                f"/api/v1/attempts/{claimed['attempt_id']}/result",
                json=fenced(runner, claimed, outcome="succeeded", exit_code=0),
                headers=H,
            )

        threads = [threading.Thread(target=do_cancel), threading.Thread(target=do_publish)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=10)
        detail = client.get(f"/api/v1/executions/{e['id']}", headers=H).json()
        actuals = [c for c in detail["cost_records"] if c["kind"] == "actual"]
        assert len(actuals) == 1, detail
        if outcomes["publish"].status_code == 200:
            assert detail["status"] == "awaiting_review"
            assert detail["attempts"][0]["status"] == "succeeded"
            assert outcomes["cancel"].json()["status"] == "awaiting_review"
        else:
            assert outcomes["publish"].status_code == 409
            # External runner termination is unverifiable -> unknown.
            assert detail["status"] == "unknown"
            assert detail["attempts"][0]["status"] == "unknown"
            assert outcomes["cancel"].json()["status"] == "unknown"


def test_unknown_quarantine_and_max_attempts(client):
    t = ready_task(client)
    e = make_execution(client, t["id"], op="noop")
    runner = register_runner(client, "quarantine")
    claimed = claim(client, e["id"], runner).json()
    client.post(
        f"/api/v1/attempts/{claimed['attempt_id']}/start",
        json=fenced(runner, claimed),
        headers=H,
    )
    r = client.post(f"/api/v1/executions/{e['id']}/cancel", headers=H)
    assert r.json()["status"] == "unknown"
    # Quarantine: service cannot retry, owner must explicitly confirm.
    assert client.post(f"/api/v1/executions/{e['id']}/retry", json={}, headers=H).status_code == 403
    assert (
        client.post(f"/api/v1/executions/{e['id']}/retry", json={}, headers=HO).status_code == 422
    )
    r = client.post(
        f"/api/v1/executions/{e['id']}/retry",
        json={"confirm_unknown_risk": True},
        headers=HO,
    )
    assert r.status_code == 200 and r.json()["status"] == "authorized"

    # Max attempts + estimate/actual per attempt.
    e2 = make_execution(client, t["id"], op="fail")
    for attempt_no in range(3):
        r = client.post(f"/api/v1/executions/{e2['id']}/run", json={}, headers=H)
        assert r.json()["status"] == "failed"
        if attempt_no < 2:
            r = client.post(f"/api/v1/executions/{e2['id']}/retry", json={}, headers=H)
            assert r.status_code == 200, r.text
    r = client.post(f"/api/v1/executions/{e2['id']}/retry", json={}, headers=H)
    assert r.status_code == 409
    detail = client.get(f"/api/v1/executions/{e2['id']}", headers=H).json()
    assert len(detail["attempts"]) == 3
    estimates = [c for c in detail["cost_records"] if c["kind"] == "estimated"]
    actuals = [c for c in detail["cost_records"] if c["kind"] == "actual"]
    assert len(estimates) == 3 and len(actuals) == 3
    assert len({c["attempt_id"] for c in estimates}) == 3
    assert len({c["attempt_id"] for c in actuals}) == 3


def test_recovery_expired_lease(client, tmp_path):
    t = ready_task(client)
    e = make_execution(client, t["id"], op="noop")
    runner = register_runner(client, "rx")
    claimed = claim(client, e["id"], runner, lease_seconds=5).json()
    import sqlite3

    db = sqlite3.connect(tmp_path / "cp.db")
    db.execute("UPDATE execution_leases SET expires_at='2000-01-01 00:00:00+00:00'")
    db.commit()
    db.close()
    # Stale owner cannot publish after expiry.
    r = client.post(
        f"/api/v1/attempts/{claimed['attempt_id']}/result",
        json=fenced(runner, claimed, outcome="succeeded"),
        headers=H,
    )
    assert r.status_code == 409
    rec = client.post("/api/v1/executions/recover", headers=H).json()
    assert e["id"] in rec["recovered"]
    detail = client.get(f"/api/v1/executions/{e['id']}", headers=H).json()
    # External runner claimed (preparing) but never started: it may
    # already have done the work, so recovery quarantines as unknown
    # rather than claiming a clean interruption.
    assert detail["status"] == "unknown"
    assert detail["attempts"][0]["status"] == "unknown"
    assert {c["kind"] for c in detail["cost_records"]} == {"estimated", "actual"}
    # Recovery is idempotent/conditional: nothing left to recover.
    rec2 = client.post("/api/v1/executions/recover", headers=H).json()
    assert rec2["recovered"] == []


def test_spawn_and_artifact_failure_publish_failure(client, monkeypatch):
    import app.execution as execution_module

    t = ready_task(client)
    e = make_execution(client, t["id"], op="echo", input_text="hi")

    def boom(*args, **kwargs):
        raise OSError("no process")

    monkeypatch.setattr(execution_module.subprocess, "Popen", boom)
    r = client.post(f"/api/v1/executions/{e['id']}/run", json={}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "failed"
    assert r.json()["attempt"]["error_class"] == "spawn_failed"
    monkeypatch.undo()

    e2 = make_execution(client, t["id"], op="echo", input_text="hi")

    def bad_artifact(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(execution_module, "_publish_artifact_file", bad_artifact)
    r = client.post(f"/api/v1/executions/{e2['id']}/run", json={}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "failed"
    assert r.json()["attempt"]["error_class"] == "artifact_failed"
    detail = client.get(f"/api/v1/executions/{e2['id']}", headers=H).json()
    assert {c["kind"] for c in detail["cost_records"]} == {"estimated", "actual"}


def test_concurrency_semaphore(client):
    t = ready_task(client)
    executions = [make_execution(client, t["id"], op="sleep", timeout_seconds=30) for _ in range(3)]
    results = {}

    def run(eid):
        results[eid] = client.post(f"/api/v1/executions/{eid}/run", json={}, headers=H)

    threads = [threading.Thread(target=run, args=(e["id"],)) for e in executions[:2]]
    for th in threads:
        th.start()
    for _ in range(50):
        states = [
            client.get(f"/api/v1/executions/{e['id']}", headers=H).json()["status"]
            for e in executions[:2]
        ]
        if states == ["running", "running"]:
            break
        time.sleep(0.1)
    assert states == ["running", "running"]
    # Third concurrent run is refused before claiming anything.
    r = client.post(f"/api/v1/executions/{executions[2]['id']}/run", json={}, headers=H)
    assert r.status_code == 429
    assert (
        client.get(f"/api/v1/executions/{executions[2]['id']}", headers=H).json()["status"]
        == "authorized"
    )
    for e in executions[:2]:
        client.post(f"/api/v1/executions/{e['id']}/cancel", headers=H)
    for th in threads:
        th.join(timeout=10)
        assert not th.is_alive()
    client.post(f"/api/v1/executions/{executions[2]['id']}/cancel", headers=H)


def test_pagination(client):
    t = ready_task(client)
    for _ in range(3):
        make_execution(client, t["id"], op="noop")
    page1 = client.get("/api/v1/executions?limit=2&offset=0", headers=H).json()
    assert page1["total"] >= 3 and len(page1["items"]) == 2
    assert page1["next_offset"] == 2
    page2 = client.get("/api/v1/executions?limit=2&offset=2", headers=H).json()
    assert page2["items"]
    assert {i["id"] for i in page1["items"]}.isdisjoint(i["id"] for i in page2["items"])
    assert client.get("/api/v1/executions?limit=0", headers=H).status_code == 422
    assert client.get("/api/v1/executions?limit=101", headers=H).status_code == 422
    assert client.get("/api/v1/executions?offset=-1", headers=H).status_code == 422
    runners = client.get("/api/v1/runners?limit=1", headers=H).json()
    assert runners["limit"] == 1 and "total" in runners


def test_workspace_symlink_isolation(client, tmp_path):
    t = ready_task(client)
    e = make_execution(client, t["id"], op="noop")
    outside = tmp_path / "outside"
    outside.mkdir()
    ws_root = tmp_path / "ws"
    ws_root.mkdir(exist_ok=True)
    os.symlink(outside, ws_root / e["id"])
    runner = register_runner(client, "symlink-check")
    assert claim(client, e["id"], runner).status_code == 422
    assert client.get(f"/api/v1/executions/{e['id']}", headers=H).json()["status"] == "authorized"
    assert list(outside.iterdir()) == []


def test_artifact_file_containment_and_uniqueness(tmp_path):
    from app.execution import _publish_artifact_file

    ws = tmp_path / "attempt"
    ws.mkdir()
    first = _publish_artifact_file(ws, "attempt-1", "same text")
    second = _publish_artifact_file(ws, "attempt-2", "same text")
    assert first["path"] != second["path"]  # unique per attempt
    assert first["sha256"] == second["sha256"]
    again = _publish_artifact_file(ws, "attempt-1", "same text")
    assert again["path"] == first["path"]  # verified, not overwritten
    assert not list((ws / "artifacts").glob(".tmp-*"))  # no temp leftovers
    # Symlinked artifacts dir is rejected, never followed.
    ws2 = tmp_path / "attempt2"
    ws2.mkdir()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    os.symlink(outside, ws2 / "artifacts")
    with pytest.raises(ValueError):
        _publish_artifact_file(ws2, "attempt-3", "escape")
    assert list(outside.iterdir()) == []


def test_bounded_output_streaming():
    from app.execution import _drain_bounded

    sink = {}
    _drain_bounded(io.BytesIO(b"x" * 200_000), 1000, sink)
    assert len(sink["data"]) == 1000
    assert sink["total"] == 200_000
    assert sink["truncated"] is True


def test_runner_envelope_security(tmp_path):
    import json
    import subprocess
    import sys

    root = tmp_path / "root"
    ws = root / "exec" / "attempt"
    ws.mkdir(parents=True)
    env = {**os.environ, "AGENTORIA_WORKSPACE_ROOT": str(root)}
    good = {
        "operation": "echo",
        "execution_id": "exec",
        "attempt_id": "attempt",
        "workspace": str(ws),
        "input_text": "hi",
        "timeout_seconds": 30,
    }
    p = subprocess.run(
        [sys.executable, "-m", "app.runner_main"],
        input=json.dumps(good),
        capture_output=True,
        text=True,
        env=env,
    )
    assert p.returncode == 0, p.stdout + p.stderr
    # Pre-planted output.txt is never truncated/overwritten.
    p = subprocess.run(
        [sys.executable, "-m", "app.runner_main"],
        input=json.dumps(good),
        capture_output=True,
        text=True,
        env=env,
    )
    assert p.returncode != 0
    assert (ws / "output.txt").read_text() == "hi"

    outside = tmp_path / "outside"
    outside.mkdir()
    link = root / "link"
    os.symlink(outside, link)
    for envelope in (
        {"operation": "shell", "execution_id": "x", "attempt_id": "y", "workspace": str(ws)},
        {"operation": "echo", "workspace": str(ws)},  # no identity
        {**good, "workspace": str(tmp_path / "missing")},
        {**good, "workspace": str(link)},  # symlinked workspace
        {**good, "workspace": str(outside)},  # outside root
        {**good, "input_text": 123},  # wrong type
        {**good, "timeout_seconds": "30"},  # wrong type
        {**good, "unexpected": "key"},
        {**good, "operation": "sleep", "sleep_seconds": "forever"},
    ):
        p = subprocess.run(
            [sys.executable, "-m", "app.runner_main"],
            input=json.dumps(envelope),
            capture_output=True,
            text=True,
            env={**env, "SECRET_SHOULD_NOT_LEAK": "x"},
        )
        assert p.returncode != 0, envelope
        assert "SECRET_SHOULD_NOT_LEAK" not in p.stdout


def test_cancel_claim_race_redrives_to_current_attempt(client, monkeypatch):
    """H1: cancel observes authorized/no-attempt, claim wins before the
    intent write.  The pinned intent must lose and cancel must redrive
    against the now-running attempt, not return stuck 'running' with
    cancel_requested persisted."""
    import app.execution as execution_module

    t = ready_task(client)
    e = make_execution(client, t["id"], op="noop")
    runner = register_runner(client, "h1-claimant")
    original = execution_module._conditional
    interleaved = []

    def claim_first(db, model, conditions, values):
        if (
            not interleaved
            and model.__name__ == "Execution"
            and values.get("cancel_requested") == 1
        ):
            interleaved.append(True)
            claimed = claim(client, e["id"], runner)
            assert claimed.status_code == 201, claimed.text
        return original(db, model, conditions, values)

    monkeypatch.setattr(execution_module, "_conditional", claim_first)
    r = client.post(f"/api/v1/executions/{e['id']}/cancel", headers=H)
    assert interleaved, "race interleaving was not exercised"
    assert r.status_code == 200, r.text
    # External runner termination is unverifiable -> unknown, but the
    # execution is settled/quarantined, never stuck running.
    assert r.json()["status"] == "unknown"
    detail = client.get(f"/api/v1/executions/{e['id']}", headers=H).json()
    assert detail["status"] == "unknown" and detail["cancel_requested"] is True
    assert detail["attempts"][0]["status"] == "unknown"
    assert len([c for c in detail["cost_records"] if c["kind"] == "actual"]) == 1


def test_spawn_in_flight_after_cancel_is_terminated(client, monkeypatch):
    """H2: cancel lands while Popen is in flight (placeholder present,
    proc not yet registered).  Cancel waits for the spawn decision and
    terminates the proc that appears; it must not declare unknown and
    let the sleep run on."""
    import app.execution as execution_module

    t = ready_task(client)
    e = make_execution(client, t["id"], op="sleep", timeout_seconds=30)
    original_popen = execution_module.subprocess.Popen
    spawn_entered = threading.Event()
    release_spawn = threading.Event()

    def blocking_popen(*args, **kwargs):
        spawn_entered.set()
        assert release_spawn.wait(timeout=10)
        return original_popen(*args, **kwargs)

    monkeypatch.setattr(execution_module.subprocess, "Popen", blocking_popen)
    result = {}
    run_thread = threading.Thread(
        target=lambda: result.setdefault(
            "run", client.post(f"/api/v1/executions/{e['id']}/run", json={}, headers=H)
        )
    )
    run_thread.start()
    assert spawn_entered.wait(timeout=10)
    cancel_result = {}
    cancel_thread = threading.Thread(
        target=lambda: cancel_result.setdefault(
            "cancel", client.post(f"/api/v1/executions/{e['id']}/cancel", headers=H)
        )
    )
    cancel_thread.start()
    for _ in range(100):
        detail = client.get(f"/api/v1/executions/{e['id']}", headers=H).json()
        if detail["cancel_requested"]:
            break
        time.sleep(0.05)
    assert detail["cancel_requested"] is True
    release_spawn.set()
    cancel_thread.join(timeout=15)
    run_thread.join(timeout=15)
    assert not cancel_thread.is_alive() and not run_thread.is_alive()
    assert cancel_result["cancel"].json()["status"] == "cancelled"
    detail = client.get(f"/api/v1/executions/{e['id']}", headers=H).json()
    assert detail["status"] == "cancelled"
    assert detail["attempts"][0]["status"] == "cancelled"


def test_cancel_before_spawn_aborts_without_spawning(client, monkeypatch):
    """H2 recheck: cancel intent lands after claim but before spawn;
    the supervised run must not spawn at all and cancel verifies the
    no-spawn abort as cancelled (not unknown)."""
    import app.execution as execution_module

    t = ready_task(client)
    e = make_execution(client, t["id"], op="sleep", timeout_seconds=30)
    spawn_calls = []
    original_popen = execution_module.subprocess.Popen

    def counting_popen(*args, **kwargs):
        spawn_calls.append(True)
        return original_popen(*args, **kwargs)

    monkeypatch.setattr(execution_module.subprocess, "Popen", counting_popen)
    original_fenced = execution_module.FencedIn
    cancel_result = {}
    interleaved = []

    def fenced_then_cancel(**kwargs):
        obj = original_fenced(**kwargs)
        if not interleaved:
            interleaved.append(True)
            thread = threading.Thread(
                target=lambda: cancel_result.setdefault(
                    "cancel",
                    client.post(f"/api/v1/executions/{e['id']}/cancel", headers=H),
                )
            )
            thread.start()
            cancel_result["thread"] = thread
            for _ in range(100):
                detail = client.get(f"/api/v1/executions/{e['id']}", headers=H).json()
                if detail["cancel_requested"]:
                    break
                time.sleep(0.05)
            assert detail["cancel_requested"] is True
        return obj

    monkeypatch.setattr(execution_module, "FencedIn", fenced_then_cancel)
    r = client.post(f"/api/v1/executions/{e['id']}/run", json={}, headers=H)
    assert interleaved
    assert r.status_code == 409, r.text
    cancel_result["thread"].join(timeout=15)
    assert not cancel_result["thread"].is_alive()
    assert spawn_calls == []
    assert cancel_result["cancel"].json()["status"] == "cancelled"
    detail = client.get(f"/api/v1/executions/{e['id']}", headers=H).json()
    assert detail["status"] == "cancelled"
    assert detail["attempts"][0]["status"] == "cancelled"


def test_recover_cancel_intent_and_possibly_live_unknown(client, tmp_path):
    """H3: expired lease + (cancel intent | started attempt) recovers
    to quarantined unknown, never retryable interrupted.  A merely
    preparing external attempt is also unknown: the runner may have
    done the work without ever calling start."""
    import sqlite3

    t = ready_task(client)
    runner = register_runner(client, "h3-runner")

    live = make_execution(client, t["id"], op="noop")
    live_claim = claim(client, live["id"], runner, lease_seconds=5).json()
    assert (
        client.post(
            f"/api/v1/attempts/{live_claim['attempt_id']}/start",
            json=fenced(runner, live_claim),
            headers=H,
        ).status_code
        == 200
    )

    cancelling = make_execution(client, t["id"], op="noop")
    claim(client, cancelling["id"], runner, lease_seconds=5)

    preparing = make_execution(client, t["id"], op="noop")
    claim(client, preparing["id"], runner, lease_seconds=5)

    db = sqlite3.connect(tmp_path / "cp.db")
    db.execute("UPDATE execution_leases SET expires_at='2000-01-01 00:00:00+00:00'")
    # Persisted cancel intent whose finalizer never landed (crash).
    db.execute("UPDATE executions SET cancel_requested=1 WHERE id=?", (cancelling["id"],))
    db.commit()
    db.close()

    rec = client.post("/api/v1/executions/recover", headers=H).json()
    assert {live["id"], cancelling["id"], preparing["id"]} <= set(rec["recovered"])
    for eid, expected in (
        (live["id"], "unknown"),
        (cancelling["id"], "unknown"),
        (preparing["id"], "unknown"),  # external preparing is unproven
    ):
        detail = client.get(f"/api/v1/executions/{eid}", headers=H).json()
        assert detail["status"] == expected, detail
        assert detail["attempts"][0]["status"] == expected
        assert len([c for c in detail["cost_records"] if c["kind"] == "actual"]) == 1
    # Unknown is quarantined: service retry and unconfirmed owner
    # retry both refused.
    assert (
        client.post(f"/api/v1/executions/{live['id']}/retry", json={}, headers=H).status_code == 403
    )
    assert (
        client.post(f"/api/v1/executions/{cancelling['id']}/retry", json={}, headers=HO).status_code
        == 422
    )
    r = client.post(
        f"/api/v1/executions/{cancelling['id']}/retry",
        json={"confirm_unknown_risk": True},
        headers=HO,
    )
    assert r.status_code == 200 and r.json()["status"] == "authorized"
    assert r.json()["cancel_requested"] is False
    assert (
        client.post(f"/api/v1/executions/{preparing['id']}/retry", json={}, headers=H).status_code
        == 403
    )
    r = client.post(
        f"/api/v1/executions/{preparing['id']}/retry",
        json={"confirm_unknown_risk": True},
        headers=HO,
    )
    assert r.status_code == 200 and r.json()["status"] == "authorized"


def test_claim_lease_cap_heartbeat_no_shorten_and_renewal_retry(client, monkeypatch):
    """H4/L1/H5: claim lease is capped at timeout+grace, a heartbeat
    asking for less never shortens it, and a lost renewal race is
    retried inside the heartbeat instead of failing."""
    import app.execution as execution_module

    t = ready_task(client)
    e = make_execution(client, t["id"], op="noop", timeout_seconds=30)
    runner = register_runner(client, "lease-cap")
    claimed = claim(client, e["id"], runner, lease_seconds=300).json()
    claim_expiry = datetime.fromisoformat(claimed["lease_expires_at"])
    # 30s timeout + 60s grace, not now+300.
    assert (claim_expiry - datetime.now(claim_expiry.tzinfo)).total_seconds() <= 95
    assert (
        client.post(
            f"/api/v1/attempts/{claimed['attempt_id']}/start",
            json=fenced(runner, claimed),
            headers=H,
        ).status_code
        == 200
    )
    original = execution_module._conditional
    lost_once = []

    def lose_first_renewal(db, model, conditions, values):
        if not lost_once and model.__name__ == "Lease" and "expires_at" in values:
            lost_once.append(True)
            return 0  # concurrent renewal won this pass
        return original(db, model, conditions, values)

    monkeypatch.setattr(execution_module, "_conditional", lose_first_renewal)
    hb = client.post(
        f"/api/v1/attempts/{claimed['attempt_id']}/heartbeat",
        json=fenced(runner, claimed, lease_seconds=5),
        headers=H,
    )
    assert lost_once
    assert hb.status_code == 200, hb.text
    hb_expiry = datetime.fromisoformat(hb.json()["expires_at"])
    assert hb_expiry >= claim_expiry  # never shortened
    assert (hb_expiry - datetime.now(hb_expiry.tzinfo)).total_seconds() <= 95


def test_publish_deadline_and_outcome_exit_consistency(client, tmp_path):
    """H4: contradictory outcome/exit reports are rejected without
    consuming the attempt, and no result publishes past the
    timeout+grace deadline even on a still-active lease row."""
    import sqlite3

    t = ready_task(client)
    e = make_execution(client, t["id"], op="noop", timeout_seconds=30)
    runner = register_runner(client, "publish-consistency")
    claimed = claim(client, e["id"], runner).json()
    client.post(
        f"/api/v1/attempts/{claimed['attempt_id']}/start",
        json=fenced(runner, claimed),
        headers=H,
    )
    for payload in (
        {"outcome": "succeeded", "exit_code": 1},
        {"outcome": "succeeded", "exit_code": 0, "error_class": "boom"},
        {"outcome": "failed", "exit_code": 0},
        {"outcome": "timed_out", "exit_code": 0},
        {"outcome": "timed_out", "exit_code": 1, "error_class": "boom"},
    ):
        r = client.post(
            f"/api/v1/attempts/{claimed['attempt_id']}/result",
            json=fenced(runner, claimed, **payload),
            headers=H,
        )
        assert r.status_code == 422, (payload, r.text)
    assert client.get(f"/api/v1/executions/{e['id']}", headers=H).json()["status"] == "running"
    # Move the attempt start far past timeout+grace while keeping the
    # lease row active: deadline, not the lease row, is authoritative.
    db = sqlite3.connect(tmp_path / "cp.db")
    db.execute(
        "UPDATE execution_attempts SET started_at='2000-01-01 00:00:00+00:00' WHERE id=?",
        (claimed["attempt_id"],),
    )
    db.execute(
        "UPDATE execution_leases SET expires_at='2999-01-01 00:00:00+00:00' WHERE attempt_id=?",
        (claimed["attempt_id"],),
    )
    db.commit()
    db.close()
    r = client.post(
        f"/api/v1/attempts/{claimed['attempt_id']}/result",
        json=fenced(runner, claimed, outcome="succeeded", exit_code=0),
        headers=H,
    )
    assert r.status_code == 409, r.text
    assert client.get(f"/api/v1/executions/{e['id']}", headers=H).json()["status"] == "running"


def test_approval_rechecked_on_retry_and_every_claim(client, tmp_path):
    """M3: approval expiry after a first failed attempt blocks both
    retry and a later (non-first) claim; restoring the window lets
    the same execution proceed."""
    import sqlite3

    t = ready_task(client)
    runner = register_runner(client, "approval-recheck")

    def set_approval_expiry(eid, value):
        approval_id = client.get(f"/api/v1/executions/{eid}", headers=H).json()["approval_id"]
        db = sqlite3.connect(tmp_path / "cp.db")
        db.execute("UPDATE approvals SET expires_at=? WHERE id=?", (value, approval_id))
        db.commit()
        db.close()

    e = make_execution(client, t["id"], op="fail")
    assert (
        client.post(f"/api/v1/executions/{e['id']}/run", json={}, headers=H).json()["status"]
        == "failed"
    )
    set_approval_expiry(e["id"], "2000-01-01 00:00:00+00:00")
    r = client.post(f"/api/v1/executions/{e['id']}/retry", json={}, headers=H)
    assert r.status_code == 403, r.text
    assert client.get(f"/api/v1/executions/{e['id']}", headers=H).json()["status"] == "failed"
    set_approval_expiry(e["id"], "2999-01-01 00:00:00+00:00")
    assert client.post(f"/api/v1/executions/{e['id']}/retry", json={}, headers=H).status_code == 200
    # Expire again between retry and claim of attempt 2.
    set_approval_expiry(e["id"], "2000-01-01 00:00:00+00:00")
    r = claim(client, e["id"], runner)
    assert r.status_code == 403, r.text
    detail = client.get(f"/api/v1/executions/{e['id']}", headers=H).json()
    assert detail["status"] == "authorized" and len(detail["attempts"]) == 1
    set_approval_expiry(e["id"], "2999-01-01 00:00:00+00:00")
    r = claim(client, e["id"], runner)
    assert r.status_code == 201, r.text
    assert r.json()["attempt_number"] == 2


def test_local_heartbeat_transient_failure_retries(client, tmp_path, monkeypatch):
    """H5: one transient heartbeat failure must not kill the local
    heartbeat thread; the lease is renewed on a later retry while the
    supervised process is still alive."""
    import sqlite3

    import app.execution as execution_module

    t = ready_task(client)
    e = make_execution(client, t["id"], op="sleep", timeout_seconds=300)
    original = execution_module._conditional
    failures = []

    def fail_first_renewal(db, model, conditions, values):
        if not failures and model.__name__ == "Lease" and "expires_at" in values:
            failures.append(True)
            raise RuntimeError("transient lock contention")
        return original(db, model, conditions, values)

    monkeypatch.setattr(execution_module, "_conditional", fail_first_renewal)
    original_popen = execution_module.subprocess.Popen

    def long_lived_popen(*args, **kwargs):
        # Only the runner spawn is replaced. subprocess.run(taskkill)
        # during cancel also goes through Popen, with no stdin kwarg;
        # intercepting it raised KeyError('stdin') on Windows.
        command = args[0] if args else kwargs.get("args", [])
        if "app.runner_main" not in command:
            return original_popen(*args, **kwargs)
        return original_popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdin=kwargs["stdin"],
            stdout=kwargs["stdout"],
            stderr=kwargs["stderr"],
            start_new_session=kwargs.get("start_new_session", False),
        )

    monkeypatch.setattr(execution_module.subprocess, "Popen", long_lived_popen)
    result = {}
    run_thread = threading.Thread(
        target=lambda: result.setdefault(
            "run", client.post(f"/api/v1/executions/{e['id']}/run", json={}, headers=H)
        )
    )
    run_thread.start()

    def lease_expiry():
        db = sqlite3.connect(tmp_path / "cp.db")
        try:
            row = db.execute(
                "SELECT expires_at FROM execution_leases ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            return row[0] if row else None
        finally:
            db.close()

    initial = None
    for _ in range(100):
        detail = client.get(f"/api/v1/executions/{e['id']}", headers=H).json()
        if detail["status"] == "running":
            initial = lease_expiry()
            if initial:
                break
        time.sleep(0.05)
    assert initial
    renewed = None
    for _ in range(240):  # first heartbeat ~5s, retry ~1s later
        current = lease_expiry()
        if failures and current and current > initial:
            renewed = current
            break
        time.sleep(0.05)
    assert failures, "transient heartbeat failure was not exercised"
    assert renewed, "heartbeat never renewed after the transient failure"
    r = client.post(f"/api/v1/executions/{e['id']}/cancel", headers=H)
    assert r.json()["status"] == "cancelled"
    run_thread.join(timeout=15)
    assert not run_thread.is_alive()


def test_local_publish_409_surfaces_when_nothing_settled(client, tmp_path, monkeypatch):
    """H5: if result publication loses (lease expired) and no race
    settled the execution, /run surfaces 409 instead of returning a
    masked 200 'running'."""
    import sqlite3

    import app.execution as execution_module

    t = ready_task(client)
    e = make_execution(client, t["id"], op="echo", input_text="hi")
    original_artifact = execution_module._publish_artifact_file

    def expire_lease_then_publish(workspace, attempt_id, text_value):
        artifact = original_artifact(workspace, attempt_id, text_value)
        db = sqlite3.connect(tmp_path / "cp.db")
        db.execute(
            "UPDATE execution_leases SET expires_at='2000-01-01 00:00:00+00:00' WHERE attempt_id=?",
            (attempt_id,),
        )
        db.commit()
        db.close()
        return artifact

    monkeypatch.setattr(execution_module, "_publish_artifact_file", expire_lease_then_publish)
    r = client.post(f"/api/v1/executions/{e['id']}/run", json={}, headers=H)
    assert r.status_code == 409, r.text
    detail = client.get(f"/api/v1/executions/{e['id']}", headers=H).json()
    assert detail["status"] == "running"  # honest unsettled state
    # Recovery then quarantines the started attempt as unknown.
    rec = client.post("/api/v1/executions/recover", headers=H).json()
    assert e["id"] in rec["recovered"]
    assert client.get(f"/api/v1/executions/{e['id']}", headers=H).json()["status"] == "unknown"


def test_registry_pop_only_own_entry(client, monkeypatch):
    """M5: a finishing run whose cleanup lands after a successor run
    registered must not pop the successor's registry entry; cancelling
    the successor still finds and terminates its process."""
    import app.execution as execution_module

    t = ready_task(client)
    e = make_execution(client, t["id"], op="sleep", timeout_seconds=30)
    original_popen = execution_module.subprocess.Popen
    spawn_count = []
    second_spawned = threading.Event()

    def popen_first_fails(*args, **kwargs):
        # taskkill (subprocess.run) must pass through untouched: it
        # has no stdin kwarg and is not a runner spawn to count.
        command = args[0] if args else kwargs.get("args", [])
        if "app.runner_main" not in command:
            return original_popen(*args, **kwargs)
        spawn_count.append(True)
        if len(spawn_count) == 1:
            return original_popen(
                [sys.executable, "-c", "raise SystemExit(1)"],
                stdin=kwargs["stdin"],
                stdout=kwargs["stdout"],
                stderr=kwargs["stderr"],
            )
        proc = original_popen(*args, **kwargs)
        second_spawned.set()
        return proc

    monkeypatch.setattr(execution_module.subprocess, "Popen", popen_first_fails)
    original_out = execution_module.execution_out
    release_first = threading.Event()
    first_blocked = threading.Event()

    def blocking_out(execution):
        out = original_out(execution)
        if out["status"] == "failed" and not first_blocked.is_set():
            first_blocked.set()
            assert release_first.wait(timeout=15)
        return out

    monkeypatch.setattr(execution_module, "execution_out", blocking_out)
    first_result = {}
    first_thread = threading.Thread(
        target=lambda: first_result.setdefault(
            "run", client.post(f"/api/v1/executions/{e['id']}/run", json={}, headers=H)
        )
    )
    first_thread.start()
    assert first_blocked.wait(timeout=15)
    # First attempt failed and published; retry and start the successor
    # while the first run thread is still before its registry cleanup.
    assert client.post(f"/api/v1/executions/{e['id']}/retry", json={}, headers=H).status_code == 200
    second_result = {}
    second_thread = threading.Thread(
        target=lambda: second_result.setdefault(
            "run", client.post(f"/api/v1/executions/{e['id']}/run", json={}, headers=H)
        )
    )
    second_thread.start()
    assert second_spawned.wait(timeout=15)
    time.sleep(0.3)  # successor proc registered, envelope dispatched
    release_first.set()  # first run cleanup pops only its own entry
    first_thread.join(timeout=15)
    assert not first_thread.is_alive()
    r = client.post(f"/api/v1/executions/{e['id']}/cancel", headers=H)
    assert r.json()["status"] == "cancelled", r.text
    second_thread.join(timeout=15)
    assert not second_thread.is_alive()
    detail = client.get(f"/api/v1/executions/{e['id']}", headers=H).json()
    assert [a["status"] for a in detail["attempts"]] == ["failed", "cancelled"]


def test_failed_local_claim_mints_no_runner(client):
    """M8: /run on a cancelled or already-claimed execution fails the
    claim without minting an orphan local runner row."""
    t = ready_task(client)
    cancelled = make_execution(client, t["id"], op="noop")
    client.post(f"/api/v1/executions/{cancelled['id']}/cancel", headers=H)
    before = client.get("/api/v1/runners", headers=H).json()["total"]
    r = client.post(f"/api/v1/executions/{cancelled['id']}/run", json={}, headers=H)
    assert r.status_code == 409
    assert client.get("/api/v1/runners", headers=H).json()["total"] == before

    claimed_elsewhere = make_execution(client, t["id"], op="noop")
    runner = register_runner(client, "m8-external")
    assert claim(client, claimed_elsewhere["id"], runner).status_code == 201
    before = client.get("/api/v1/runners", headers=H).json()["total"]
    r = client.post(f"/api/v1/executions/{claimed_elsewhere['id']}/run", json={}, headers=H)
    assert r.status_code == 409
    assert client.get("/api/v1/runners", headers=H).json()["total"] == before
    client.post(f"/api/v1/executions/{claimed_elsewhere['id']}/cancel", headers=H)


def test_timeline_orders_by_audit_seq(client, tmp_path):
    """L2: timeline order is audit seq (insertion order), stable even
    when every event shares one timestamp."""
    import sqlite3

    t = ready_task(client)
    e = make_execution(client, t["id"], op="noop")
    assert client.post(f"/api/v1/executions/{e['id']}/run", json={}, headers=H).status_code == 200
    db = sqlite3.connect(tmp_path / "cp.db")
    db.execute("UPDATE audit_records SET created_at='2000-01-01 00:00:00+00:00'")
    db.commit()
    db.close()
    timeline = client.get(f"/api/v1/executions/{e['id']}/timeline", headers=H).json()
    seqs = [item["seq"] for item in timeline["items"]]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    types = [item["event_type"] for item in timeline["items"]]
    assert types.index("ExecutionAuthorized") < types.index("ExecutionClaimed")
    assert types.index("ExecutionClaimed") < types.index("AttemptResultPublished")


# ---- Checkpoint C: verified termination of the whole containment ----
#
# Adversarial real-subprocess tests.  The regression: POSIX sent
# SIGTERM to the process group but verified only the leader, so a
# leader that exited at once while a descendant ignored SIGTERM was
# reported terminated while the descendant kept working.  Windows
# equivalent: descendants must die with the Job Object even after the
# leader exits (exercised in Windows CI; the same tests run there).
# Every helper force-cleans its whole tree in finally, pass or fail.

_CHILD_SCRIPT = """
import os, signal, sys, time
if sys.argv[3] == "1" and hasattr(signal, "SIGTERM"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open(sys.argv[1], "w") as fh:
    fh.write(str(os.getpid()))
end = time.time() + 30
while time.time() < end:
    with open(sys.argv[2], "a") as fh:
        fh.write("x")
    time.sleep(0.05)
"""

_INTERMEDIATE_SCRIPT = """
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", CHILD, sys.argv[1], sys.argv[2], sys.argv[3]])
for _ in range(200):
    try:
        print(open(sys.argv[1]).read().strip(), flush=True)
        break
    except OSError:
        time.sleep(0.05)
""".replace("CHILD", repr(_CHILD_SCRIPT))

_PARENT_SCRIPT = """
import signal, subprocess, sys, time
mode, ready, heartbeat, ignore_child = sys.argv[1:5]
sys.stdin.readline()  # gate: containment is attached before any descendant exists
if mode == "ignore_wait" and hasattr(signal, "SIGTERM"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
if mode == "exit_grandchild":
    # Intermediate child spawns the heartbeat grandchild, reports its
    # pid, then exits; the leader exits too.  The grandchild's parent
    # chain is fully broken before termination starts.
    child = subprocess.Popen(
        [sys.executable, "-c", INTERMEDIATE, ready, heartbeat, ignore_child],
        stdout=subprocess.PIPE,
        text=True,
    )
    print(child.stdout.readline().strip(), flush=True)
    child.wait()
    raise SystemExit(0)
if mode in ("exit", "wait", "ignore_wait"):
    child = subprocess.Popen(
        [sys.executable, "-c", CHILD, ready, heartbeat, ignore_child]
    )
    for _ in range(200):
        try:
            with open(ready) as fh:
                print(fh.read().strip(), flush=True)
            break
        except OSError:
            time.sleep(0.05)
    else:
        raise SystemExit("child never became ready")
    if mode == "exit":
        raise SystemExit(0)
    child.wait()
elif mode == "sleep":
    print("ready", flush=True)
    time.sleep(30)
elif mode == "exit_nochild":
    print("ready", flush=True)
""".replace("CHILD", repr(_CHILD_SCRIPT)).replace("INTERMEDIATE", repr(_INTERMEDIATE_SCRIPT))


def _pid_working(pid):
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return False
        try:
            return kernel32.WaitForSingleObject(handle, 0) == 258  # WAIT_TIMEOUT
        finally:
            kernel32.CloseHandle(handle)
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            state = fh.read().rsplit(b")", 1)[1].split()[0].decode()
        return state not in ("Z", "X", "x")
    except OSError:
        try:
            os.kill(pid, 0)
        except (ProcessLookupError, PermissionError):
            return False
        return True


def _force_kill_pid(pid):
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=10)
    else:
        for target in (pid,):
            try:
                os.killpg(target, 9)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                os.kill(target, 9)
            except (ProcessLookupError, PermissionError):
                pass


def _force_cleanup(proc, child_pid=None):
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
            capture_output=True,
            timeout=10,
        )
        if child_pid:
            subprocess.run(
                ["taskkill", "/PID", str(child_pid), "/T", "/F"],
                capture_output=True,
                timeout=10,
            )
    else:
        for pid in (child_pid, proc.pid):
            if pid:
                try:
                    os.killpg(pid, 9)
                except (ProcessLookupError, PermissionError):
                    pass
                try:
                    os.kill(pid, 9)
                except (ProcessLookupError, PermissionError):
                    pass
    try:
        proc.wait(timeout=5)
    except Exception:
        pass
    proc.close()


@contextlib.contextmanager
def _supervised_parent(tmp_path, mode, ignore_child=True):
    from app.execution import _spawn_supervised

    ready = tmp_path / "child-ready.txt"
    heartbeat = tmp_path / "child-heartbeat.txt"
    proc = _spawn_supervised(
        [
            sys.executable,
            "-c",
            _PARENT_SCRIPT,
            mode,
            str(ready),
            str(heartbeat),
            "1" if ignore_child else "0",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    child_pid = None
    try:
        proc.stdin.write("go\n")
        proc.stdin.flush()
        line = {}

        def _readline():
            line["value"] = proc.stdout.readline().strip()

        reader = threading.Thread(target=_readline, daemon=True)
        reader.start()
        reader.join(timeout=10)
        assert line.get("value"), "supervised parent never reported readiness"
        if line["value"].isdigit():
            child_pid = int(line["value"])
        yield proc, child_pid, heartbeat
    finally:
        _force_cleanup(proc, child_pid)


def _assert_heartbeat_stopped(heartbeat):
    size = heartbeat.stat().st_size if heartbeat.exists() else 0
    time.sleep(0.4)
    assert (heartbeat.stat().st_size if heartbeat.exists() else 0) == size


def test_terminate_leader_exits_child_ignores_sigterm(tmp_path):
    """The Checkpoint C regression, both platforms: leader exits at
    once, descendant ignores the graceful signal (POSIX) / outlives
    the leader (Windows job).  Success may return only after the
    descendant is proven dead, and the descendant must not keep
    working afterwards."""
    with _supervised_parent(tmp_path, "exit") as (proc, child_pid, heartbeat):
        proc.wait(timeout=10)  # leader gone before termination starts
        assert _pid_working(child_pid), "descendant should still be working"
        started = time.monotonic()
        assert proc.terminate_tree(grace_seconds=0.4, verify_seconds=5) is True
        # Grace was honoured before force: not an instant false success.
        assert time.monotonic() - started >= 0.4
        assert not _pid_working(child_pid)
        _assert_heartbeat_stopped(heartbeat)


def test_terminate_orphaned_grandchild_after_chain_breaks(tmp_path):
    """Leader and intermediate both exit, leaving a working grandchild
    whose parent chain is broken.  Termination must still kill it and
    may report success only after it is proven dead; containment must
    not claim empty while it works (Windows CI run 53318842183)."""
    with _supervised_parent(tmp_path, "exit_grandchild") as (proc, child_pid, heartbeat):
        proc.wait(timeout=10)
        assert _pid_working(child_pid), "grandchild should still be working"
        assert proc.containment_empty() is not True
        assert proc.terminate_tree(grace_seconds=0.4, verify_seconds=5) is True
        assert not _pid_working(child_pid)
        _assert_heartbeat_stopped(heartbeat)


def test_terminate_no_child_and_repeated(tmp_path):
    with _supervised_parent(tmp_path, "sleep") as (proc, child_pid, _hb):
        assert child_pid is None
        assert proc.terminate_tree(grace_seconds=0.4, verify_seconds=5) is True
        assert proc.poll() is not None
        # Repeated termination is idempotent and stays verified.
        assert proc.terminate_tree(grace_seconds=0.4, verify_seconds=5) is True
        assert proc.terminate_tree() is True


def test_terminate_parent_already_exited_no_child(tmp_path):
    with _supervised_parent(tmp_path, "exit_nochild") as (proc, _pid, _hb):
        proc.wait(timeout=10)
        assert proc.terminate_tree(grace_seconds=0.4, verify_seconds=5) is True
        assert proc.terminate_tree(grace_seconds=0.4, verify_seconds=5) is True


def test_terminate_parent_and_child_ignore_graceful(tmp_path):
    with _supervised_parent(tmp_path, "ignore_wait") as (proc, child_pid, heartbeat):
        assert _pid_working(proc.pid) and _pid_working(child_pid)
        assert proc.terminate_tree(grace_seconds=0.4, verify_seconds=5) is True
        assert proc.poll() is not None
        assert not _pid_working(child_pid)
        _assert_heartbeat_stopped(heartbeat)


def test_terminate_race_with_natural_exit(tmp_path):
    for _ in range(5):
        with _supervised_parent(tmp_path, "exit_nochild") as (proc, _pid, _hb):
            # Terminate possibly before, during, or after natural exit:
            # never an exception, never a false claim.
            assert proc.terminate_tree(grace_seconds=0.4, verify_seconds=5) is True
            assert proc.poll() is not None


def test_terminate_preserves_unrelated_process(tmp_path):
    unrelated = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=(os.name != "nt"),
    )
    try:
        with _supervised_parent(tmp_path, "wait") as (proc, child_pid, _hb):
            assert proc.terminate_tree(grace_seconds=0.4, verify_seconds=5) is True
            assert not _pid_working(child_pid)
            assert unrelated.poll() is None, "unrelated process must be preserved"
    finally:
        unrelated.kill()
        unrelated.wait(timeout=5)


@pytest.mark.skipif(os.name == "nt", reason="POSIX signal permission race")
def test_terminate_permission_error_is_not_verified(tmp_path, monkeypatch):
    """If the group cannot be signalled, termination must return
    False (unknown quarantine upstream), never a false success --
    and the descendant is honestly still working at that point."""
    with _supervised_parent(tmp_path, "wait") as (proc, child_pid, _hb):

        def denied(pgid, sig):
            raise PermissionError("denied")

        monkeypatch.setattr(os, "killpg", denied)
        try:
            assert proc.terminate_tree(grace_seconds=0.3, verify_seconds=0.6) is False
            assert _pid_working(child_pid)
        finally:
            monkeypatch.undo()
        assert proc.terminate_tree(grace_seconds=0.4, verify_seconds=5) is True
        assert not _pid_working(child_pid)


@pytest.mark.skipif(os.name == "nt", reason="POSIX pgid identity guard")
def test_terminate_never_signals_reused_or_foreign_group(tmp_path, monkeypatch):
    """A group whose leader start-time differs (reused pgid) or which
    contains a member predating this execution is not ours: refuse
    to signal it and return False instead of killing strangers."""
    import app.execution as execution_module

    with _supervised_parent(tmp_path, "sleep") as (proc, _pid, _hb):
        if proc._leader_start is None or proc._floor_ticks is None:
            pytest.skip("no /proc start-time identity on this platform")
        signalled = []
        monkeypatch.setattr(os, "killpg", lambda pgid, sig: signalled.append((pgid, sig)))
        try:
            monkeypatch.setattr(
                execution_module,
                "_posix_group_members",
                lambda pgid: [(proc.pid, "S", proc._leader_start + 10**7)],
            )
            assert proc.terminate_tree(grace_seconds=0.2, verify_seconds=0.2) is False
            monkeypatch.setattr(
                execution_module,
                "_posix_group_members",
                lambda pgid: [(proc.pid + 10**6, "S", 1)],
            )
            assert proc.terminate_tree(grace_seconds=0.2, verify_seconds=0.2) is False
            assert signalled == [], "foreign/reused group must never be signalled"
        finally:
            monkeypatch.undo()
        assert proc.terminate_tree(grace_seconds=0.4, verify_seconds=5) is True


def _descendant_runner_script(tmp_path, *, sleep_after):
    ready = tmp_path / "runner-child-ready.txt"
    heartbeat = tmp_path / "runner-child-heartbeat.txt"
    script = f"""
import json, subprocess, sys, time
sys.stdin.read()  # envelope: containment attached before this returns
child = subprocess.Popen(
    [sys.executable, "-c", {_CHILD_SCRIPT!r}, {str(ready)!r}, {str(heartbeat)!r}, "1"]
)
for _ in range(200):
    try:
        open({str(ready)!r}).read()
        break
    except OSError:
        time.sleep(0.05)
{"time.sleep(60)" if sleep_after else "print(json.dumps({'ok': True, 'output': 'done'}), flush=True)"}
"""
    return script, ready, heartbeat


def _patch_runner(monkeypatch, script):
    import app.execution as execution_module

    original_popen = execution_module.subprocess.Popen

    def fake_popen(argv, **kwargs):
        return original_popen([sys.executable, "-c", script], **kwargs)

    monkeypatch.setattr(execution_module.subprocess, "Popen", fake_popen)


def test_run_does_not_publish_success_with_descendant_active(client, tmp_path, monkeypatch):
    """Leader exits claiming success while its descendant keeps
    working: no terminal success may publish; the descendant is
    terminated and verified, and the attempt fails honestly."""
    script, ready, heartbeat = _descendant_runner_script(tmp_path, sleep_after=False)
    _patch_runner(monkeypatch, script)
    t = ready_task(client)
    e = make_execution(client, t["id"], op="noop", timeout_seconds=30)
    child_pid = None
    try:
        r = client.post(f"/api/v1/executions/{e['id']}/run", json={}, headers=H)
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "failed"
        detail = client.get(f"/api/v1/executions/{e['id']}", headers=H).json()
        assert detail["attempts"][0]["status"] == "failed"
        assert detail["attempts"][0]["error_class"] == "descendant_left_running"
        child_pid = int(ready.read_text().strip())
        assert not _pid_working(child_pid)
        _assert_heartbeat_stopped(heartbeat)
    finally:
        if child_pid and _pid_working(child_pid):
            _force_kill_pid(child_pid)


def test_run_timeout_terminates_descendant(client, tmp_path, monkeypatch):
    """Timeout while a descendant is active: timed_out publishes only
    after the whole containment is verified empty."""
    script, ready, heartbeat = _descendant_runner_script(tmp_path, sleep_after=True)
    _patch_runner(monkeypatch, script)
    t = ready_task(client)
    e = make_execution(client, t["id"], op="sleep", timeout_seconds=1)
    child_pid = None
    try:
        r = client.post(f"/api/v1/executions/{e['id']}/run", json={}, headers=H)
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "failed"
        detail = client.get(f"/api/v1/executions/{e['id']}", headers=H).json()
        assert detail["attempts"][0]["status"] == "timed_out"
        child_pid = int(ready.read_text().strip())
        assert not _pid_working(child_pid)
        _assert_heartbeat_stopped(heartbeat)
    finally:
        if child_pid and _pid_working(child_pid):
            _force_kill_pid(child_pid)


def test_cancel_terminates_descendant_and_verifies(client, tmp_path, monkeypatch):
    """Cancel with a SIGTERM-ignoring descendant: cancelled (not
    unknown, not false-cancelled) only with the descendant proven
    dead; repeated cancel stays cancelled."""
    script, ready, heartbeat = _descendant_runner_script(tmp_path, sleep_after=True)
    _patch_runner(monkeypatch, script)
    t = ready_task(client)
    e = make_execution(client, t["id"], op="sleep", timeout_seconds=60)
    result = {}
    child_pid = None
    run_thread = threading.Thread(
        target=lambda: result.setdefault(
            "run", client.post(f"/api/v1/executions/{e['id']}/run", json={}, headers=H)
        )
    )
    run_thread.start()
    try:
        for _ in range(200):
            if ready.exists() and ready.read_text().strip():
                break
            time.sleep(0.05)
        child_pid = int(ready.read_text().strip())
        assert _pid_working(child_pid)
        r = client.post(f"/api/v1/executions/{e['id']}/cancel", headers=H)
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "cancelled"
        assert not _pid_working(child_pid)
        _assert_heartbeat_stopped(heartbeat)
        r2 = client.post(f"/api/v1/executions/{e['id']}/cancel", headers=H)
        assert r2.json()["status"] == "cancelled"
    finally:
        run_thread.join(timeout=15)
        if child_pid and _pid_working(child_pid):
            _force_kill_pid(child_pid)
    assert not run_thread.is_alive()


def test_l1_owner_cannot_create_execution_approval_and_fingerprint_binds_actor_ttl(client):
    t = ready_task(client)
    # Separation of duties at creation, mirroring general approvals:
    # the owner decides execution approvals, so the owner cannot
    # also be their requester.
    r = client.post(
        f"/api/v1/tasks/{t['id']}/execution-approvals",
        json={"operation": "echo"},
        headers=HO,
    )
    assert r.status_code == 403 and r.json()["error"] == "owner_cannot_request_approval"
    # Idempotency fingerprint binds actor + TTL: same key and body
    # replays, same key with a different TTL conflicts.
    body = {"operation": "echo", "idempotency_key": "l1-key", "ttl_hours": 10}
    first = client.post(f"/api/v1/tasks/{t['id']}/execution-approvals", json=body, headers=H)
    assert first.status_code == 201, first.text
    replay = client.post(f"/api/v1/tasks/{t['id']}/execution-approvals", json=body, headers=H)
    assert replay.status_code == 201 and replay.json()["id"] == first.json()["id"]
    conflict = client.post(
        f"/api/v1/tasks/{t['id']}/execution-approvals",
        json={**body, "ttl_hours": 11},
        headers=H,
    )
    assert conflict.status_code == 409
    # Execution idempotency binds the actor too: the owner replaying
    # the service's key/body is a conflict, not a silent replay.
    approval = approve_execution(client, t["id"], "echo", "", 30)
    exec_body = {
        "operation": "echo",
        "approval_id": approval["id"],
        "input_text": "",
        "timeout_seconds": 30,
        "idempotency_key": "l1-exec-key",
    }
    created = client.post(f"/api/v1/tasks/{t['id']}/executions", json=exec_body, headers=H)
    assert created.status_code == 201, created.text
    same_actor = client.post(f"/api/v1/tasks/{t['id']}/executions", json=exec_body, headers=H)
    assert same_actor.status_code == 201 and same_actor.json()["id"] == created.json()["id"]
    other_actor = client.post(f"/api/v1/tasks/{t['id']}/executions", json=exec_body, headers=HO)
    assert other_actor.status_code == 409
