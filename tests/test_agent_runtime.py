"""Batch 04 agent runtime / model gateway regression tests.

No live provider is contacted: HTTP is replaced at the pinned-transport seam
so tests can prove whether a request would have been dispatched, to which
validated address, and with which headers.
"""

import json
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

import app.agent_runtime as ar
from app.control_plane import Audit

SECRET = "session-secret-0123456789"
OWNER = "owner-secret-0123456789"
H = {"X-Agentoria-Session": SECRET}
HO = {"X-Agentoria-Session": SECRET, "X-Agentoria-Owner": OWNER}
PUBLIC_IP = "93.184.216.34"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTORIA_WORKSPACE_ROOT", str(tmp_path / "ws"))
    from app.control_plane import create_app

    app = create_app(f"sqlite:///{tmp_path}/cp.db", session_secret=SECRET, owner_secret=OWNER)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        yield c


def db_session(client):
    return sessionmaker(bind=client.app.state.engine, expire_on_commit=False)()


def providers(client):
    return client.get("/api/v1/providers", headers=H).json()["items"]


def provider(client, name):
    return [p for p in providers(client) if p["name"] == name][0]


def disable_mock(client):
    mock = provider(client, "mock-local")
    response = client.post(f"/api/v1/providers/{mock['id']}/disable", headers=HO)
    assert response.status_code == 200, response.text
    assert response.json()["enabled"] is False
    return mock


def create_external(client, name="ext", cost=1.0, base_url=f"https://{PUBLIC_IP}/v1"):
    response = client.post(
        "/api/v1/providers",
        json={
            "name": name,
            "kind": "openai_compatible",
            "model": "ext-1",
            "base_url": base_url,
            "api_key_env": "AGENTORIA_PROVIDER_EXT_KEY",
            # Deliberately misdeclare locality; the URL must win.
            "external": False,
            "cost_per_1k": cost,
        },
        headers=HO,
    )
    assert response.status_code == 201, response.text
    assert response.json()["external"] is True
    return response.json()


def openai_body(text="external answer", usage=10):
    # Input and output counts are both required for known usage/cost.
    prompt_tokens = max(1, usage * 3 // 5)
    return json.dumps(
        {
            "choices": [{"message": {"content": text}}],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": usage - prompt_tokens,
                "total_tokens": usage,
            },
        }
    ).encode()


class FakeTransport:
    def __init__(self, responses=None):
        self.calls = []
        self.responses = list(
            responses or [(200, openai_body(), {"content-type": "application/json"})]
        )

    def __call__(self, validated, path, payload, headers, timeout):
        self.calls.append(
            {
                "validated": validated,
                "path": path,
                "payload": payload,
                "headers": dict(headers),
                "timeout": timeout,
            }
        )
        if len(self.responses) > 1:
            return self.responses.pop(0)
        return self.responses[0]


def install_transport(monkeypatch, responses=None):
    transport = FakeTransport(responses)
    monkeypatch.setattr(ar, "_http_transport", transport)
    monkeypatch.setenv("AGENTORIA_PROVIDER_EXT_KEY", "provider-key-for-test")
    return transport


def test_agents_seeded_and_auth(client):
    assert client.get("/api/v1/agents").status_code == 401
    agents = client.get("/api/v1/agents", headers=H).json()["items"]
    assert len(agents) == 8
    reviewer = [a for a in agents if a["role"] == "independent_reviewer"][0]
    assert reviewer["allowed_tools"] == ["task_read"]  # read-only
    mock = provider(client, "mock-local")
    assert mock["enabled"] is True and mock["external"] is False


def test_run_succeeds_with_steps_and_cost(client):
    r = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": "Plan the release api_key=supersecret123"},
        headers=H,
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "succeeded" and body["provider"] == "mock-local"
    assert body["classification"] == "private"  # derived from the secret marker
    assert "supersecret123" not in body["output_text"]
    detail = client.get(f"/api/v1/agent-runs/{body['id']}", headers=H).json()
    assert detail["steps"][0]["kind"] == "model"
    assert detail["steps"][0]["status"] == "completed"
    assert detail["steps"][0]["detail"]["cost_kind"] == "actual"
    assert detail["cost_actual"] == 0.0 and detail["cost_reserved"] == 0.0


def test_tool_loop_context_history_and_approval_gate(client, monkeypatch):
    prompts = []
    original = ar._mock_complete

    def capturing(provider_config, prompt):
        prompts.append(prompt)
        return original(provider_config, prompt)

    monkeypatch.setattr(ar, "_mock_complete", capturing)
    r = client.post(
        "/api/v1/agent-runs",
        json={"role": "backend_developer", "input_text": "TOOL:echo please"},
        headers=H,
    )
    assert r.json()["status"] == "succeeded"
    detail = client.get(f"/api/v1/agent-runs/{r.json()['id']}", headers=H).json()
    assert any(s["kind"] == "tool" and s["name"] == "echo" for s in detail["steps"])
    assert [s["step_number"] for s in detail["steps"]] == sorted(
        {s["step_number"] for s in detail["steps"]}
    )
    # Second model call preserves system prompt, original request, and history.
    assert "Implement backend changes." in prompts[1]
    assert "TOOL:echo please" in prompts[1]
    assert "Tool result (echo): hello from agent" in prompts[1]

    r = client.post(
        "/api/v1/agent-runs",
        json={"role": "backend_developer", "input_text": "TOOL:artifact_write now"},
        headers=H,
    )
    assert r.json()["status"] == "awaiting_approval"
    assert r.json()["pending_approval_id"]

    r = client.post(
        "/api/v1/agent-runs",
        json={"role": "independent_reviewer", "input_text": "TOOL:echo x"},
        headers=H,
    )
    assert r.json()["status"] == "failed"
    assert r.json()["error_class"] == "tool_not_allowed"
    detail = client.get(f"/api/v1/agent-runs/{r.json()['id']}", headers=H).json()
    assert any(s["kind"] == "tool" and s["status"] == "failed" for s in detail["steps"])


def test_private_classification_actually_never_dispatches_external(client, monkeypatch):
    """Privacy proof: capture the transport; private/service-downgrade = 0 calls."""
    create_external(client)
    disable_mock(client)
    transport = install_transport(monkeypatch)

    private = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": "board plan", "classification": "private"},
        headers=H,
    )
    assert private.status_code == 201, private.text
    assert private.json()["status"] == "failed"
    assert private.json()["error_class"] == "no_provider_for_classification"
    assert transport.calls == []

    downgrade = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": "board plan", "classification": "public"},
        headers=H,
    )
    assert downgrade.status_code == 403
    assert transport.calls == []

    # Tamper with the stored flag: externality is re-derived from the URL.
    with db_session(client) as db:
        db.execute(
            update(ar.ProviderConfig).where(ar.ProviderConfig.name == "ext").values(external=0)
        )
        db.commit()
    private_again = client.post(
        "/api/v1/agent-runs",
        json={
            "role": "ceo",
            "input_text": "board plan",
            "classification": "private",
            "provider_name": "ext",
        },
        headers=HO,
    )
    assert private_again.status_code == 422
    assert transport.calls == []

    # The same provider is reachable only with owner classification.
    allowed = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": "public plan", "classification": "internal"},
        headers=HO,
    )
    assert allowed.json()["status"] == "succeeded", allowed.text
    assert allowed.json()["provider"] == "ext"
    assert len(transport.calls) == 1
    call = transport.calls[0]
    assert call["validated"].addresses == (PUBLIC_IP,)
    assert call["headers"]["Authorization"] == "Bearer provider-key-for-test"
    assert "public plan" in call["payload"]["messages"][0]["content"]


def test_classification_derived_floor_cannot_be_downgraded_by_owner(client, monkeypatch):
    create_external(client)
    disable_mock(client)
    transport = install_transport(monkeypatch)
    secret_run = client.post(
        "/api/v1/agent-runs",
        json={
            "role": "ceo",
            "input_text": "use api_key=supersecret123",
            "classification": "public",
        },
        headers=HO,
    )
    assert secret_run.json()["classification"] == "private"
    assert secret_run.json()["status"] == "failed"
    assert transport.calls == []

    project = client.post(
        "/api/v1/projects", json={"name": "Apollo", "description": "internal"}, headers=H
    ).json()
    task = client.post(
        f"/api/v1/projects/{project['id']}/tasks",
        json={"title": "Ship it", "description": "internal work"},
        headers=H,
    ).json()
    task_run = client.post(
        "/api/v1/agent-runs",
        json={
            "role": "ceo",
            "task_id": task["id"],
            "input_text": "plan",
            "classification": "public",
        },
        headers=HO,
    )
    assert task_run.json()["classification"] == "internal"
    assert task_run.json()["status"] == "succeeded"
    assert len(transport.calls) == 1


@pytest.mark.parametrize(
    "base_url",
    [
        "https://10.0.0.5/v1",
        "https://172.16.0.5/v1",
        "https://192.168.1.5/v1",
        "https://169.254.169.254/latest/meta-data",
        "https://[fe80::1]/v1",
        "https://[::ffff:127.0.0.1]/v1",
        "https://2130706433/v1",
        "https://0x7f000001/v1",
        "https://0177.0.0.1/v1",
        "https://127.1/v1",
        "https://127.000.0.1/v1",
        "https://%31%32%37.0.0.1/v1",
        "https://sub.localhost/v1",
        "https://localhost./v1",
        f"https://{PUBLIC_IP}/v1#fragment",
        f"https://{PUBLIC_IP}/v1?api_key=secret",
        f"https://user:pass@{PUBLIC_IP}/v1",
        "http://8.8.8.8/v1",
        "https://100.64.0.1/v1",
        "https://240.0.0.1/v1",
    ],
)
def test_provider_url_ssrf_spellings_rejected(client, base_url):
    response = client.post(
        "/api/v1/providers",
        json={
            "name": "bad",
            "kind": "openai_compatible",
            "model": "bad-1",
            "base_url": base_url,
            "api_key_env": "AGENTORIA_PROVIDER_EXT_KEY",
            "external": False,
            "cost_per_1k": 1.0,
        },
        headers=HO,
    )
    assert response.status_code == 422, response.text


def test_hostname_resolving_private_rejected_and_rechecked_at_call(client, monkeypatch):
    def private_dns(host, port, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.9", port))]

    monkeypatch.setattr(socket, "getaddrinfo", private_dns)
    rejected = client.post(
        "/api/v1/providers",
        json={
            "name": "internal-name",
            "kind": "openai_compatible",
            "model": "x",
            "base_url": "https://provider.example/v1",
            "api_key_env": "AGENTORIA_PROVIDER_EXT_KEY",
            "cost_per_1k": 1.0,
        },
        headers=HO,
    )
    assert rejected.status_code == 422

    def public_dns(host, port, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, port))]

    monkeypatch.setattr(socket, "getaddrinfo", public_dns)
    created = client.post(
        "/api/v1/providers",
        json={
            "name": "named",
            "kind": "openai_compatible",
            "model": "x",
            "base_url": "https://provider.example/v1",
            "api_key_env": "AGENTORIA_PROVIDER_EXT_KEY",
            "cost_per_1k": 1.0,
        },
        headers=HO,
    )
    assert created.status_code == 201, created.text
    disable_mock(client)
    transport = install_transport(monkeypatch)
    # DNS rebinding after registration must be caught before dispatch/auth.
    monkeypatch.setattr(socket, "getaddrinfo", private_dns)
    run = client.post(
        "/api/v1/agent-runs",
        json={
            "role": "ceo",
            "input_text": "plan",
            "classification": "internal",
            "provider_name": "named",
        },
        headers=HO,
    )
    assert run.json()["status"] == "failed"
    assert run.json()["error_class"] == "provider_ssrf_blocked"
    assert transport.calls == []


def test_redirect_refused_without_auth_forwarding(client, monkeypatch):
    create_external(client)
    disable_mock(client)
    transport = install_transport(
        monkeypatch,
        [(302, b"", {"location": "https://evil.example/collect"})],
    )
    run = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": "plan", "classification": "internal"},
        headers=HO,
    )
    assert run.json()["status"] == "failed"
    assert run.json()["error_class"] == "provider_redirect_refused"
    assert len(transport.calls) == 1  # Location was never requested
    assert transport.calls[0]["validated"].hostname == PUBLIC_IP


@pytest.mark.parametrize(
    "body",
    [
        b"not-json",
        b"[]",
        b'{"error":{"message":"no"}}',
        b'{"choices":[]}',
        b'{"choices":[{"message":{"content":123}}],"usage":{"total_tokens":1}}',
        b'{"choices":[{"message":{"content":"ok"}}],"usage":{"total_tokens":-1}}',
        b'{"choices":[{"message":{"content":"ok"}}],"usage":{"total_tokens":true}}',
        b'{"choices":[{"message":{"content":"ok"}}],"usage":{"total_tokens":"10"}}',
        b'{"choices":[{"message":{"content":"ok"}}],"usage":[]}',
    ],
)
def test_malformed_provider_payload_is_provider_error(client, monkeypatch, body):
    create_external(client)
    disable_mock(client)
    transport = install_transport(monkeypatch, [(200, body, {"content-type": "application/json"})])
    run = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": "plan", "classification": "internal"},
        headers=HO,
    )
    assert run.json()["status"] == "failed"
    assert run.json()["error_class"] == "malformed_provider_response"
    assert run.json()["cost_actual"] is None  # dispatched, usage/cost unknown
    assert run.json()["cost_reserved"] > 0  # reservation retained, not released
    assert len(transport.calls) == 1
    detail = client.get(f"/api/v1/agent-runs/{run.json()['id']}", headers=HO).json()
    model_steps = [s for s in detail["steps"] if s["kind"] == "model"]
    assert model_steps[0]["status"] == "failed"
    assert model_steps[0]["detail"]["cost_kind"] == "reserved_unsettled"


def test_malformed_ollama_payload_and_local_provider(client, monkeypatch):
    created = client.post(
        "/api/v1/providers",
        json={
            "name": "ollama-local",
            "kind": "ollama",
            "model": "llama-test",
            "base_url": "http://127.0.0.1:11434",
        },
        headers=HO,
    )
    assert created.status_code == 201, created.text
    assert created.json()["external"] is False
    transport = install_transport(
        monkeypatch,
        [(200, b'{"response":123,"eval_count":-2}', {"content-type": "application/json"})],
    )
    run = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": "plan", "provider_name": "ollama-local"},
        headers=H,
    )
    assert run.json()["status"] == "failed"
    assert run.json()["error_class"] == "malformed_provider_response"
    assert transport.calls[0]["validated"].addresses == ("127.0.0.1",)
    assert "Authorization" not in transport.calls[0]["headers"]


def test_budget_reserved_before_call_and_unknown_cost_never_called(client, monkeypatch):
    create_external(client, cost=1000.0)
    disable_mock(client)
    transport = install_transport(monkeypatch)
    updated = client.post(
        "/api/v1/agents",
        json={"role": "ceo", "max_steps": 8, "budget_units": 0.01},
        headers=HO,
    )
    assert updated.status_code == 201
    run = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": "plan", "classification": "internal"},
        headers=HO,
    )
    assert run.json()["status"] == "failed"
    assert run.json()["error_class"] == "budget_exceeded"
    assert transport.calls == []  # reservation gate fired before dispatch
    detail = client.get(f"/api/v1/agent-runs/{run.json()['id']}", headers=HO).json()
    assert detail["steps"][0]["detail"]["cost_kind"] == "not_dispatched"

    # Unknown external pricing is a hard stop, also before dispatch.
    client.post(
        "/api/v1/agents",
        json={"role": "ceo", "max_steps": 8, "budget_units": 100},
        headers=HO,
    )
    with db_session(client) as db:
        db.execute(
            update(ar.ProviderConfig)
            .where(ar.ProviderConfig.name == "ext")
            .values(cost_per_1k=None)
        )
        db.commit()
    unknown = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": "plan", "classification": "internal"},
        headers=HO,
    )
    assert unknown.json()["status"] == "failed"
    assert unknown.json()["error_class"] == "unknown_provider_cost"
    assert transport.calls == []

    negative = client.post(
        "/api/v1/providers",
        json={
            "name": "negative",
            "kind": "openai_compatible",
            "model": "x",
            "base_url": f"https://{PUBLIC_IP}",
            "api_key_env": "AGENTORIA_PROVIDER_EXT_KEY",
            "cost_per_1k": -1,
        },
        headers=HO,
    )
    assert negative.status_code == 422


def test_usage_unknown_and_actual_over_budget(client, monkeypatch):
    create_external(client, cost=1.0)
    disable_mock(client)
    transport = install_transport(
        monkeypatch,
        [
            (
                200,
                b'{"choices":[{"message":{"content":"ok"}}]}',
                {"content-type": "application/json"},
            )
        ],
    )
    run = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": "plan", "classification": "internal"},
        headers=HO,
    )
    assert run.json()["error_class"] == "usage_unknown"
    assert run.json()["cost_actual"] is None
    assert run.json()["cost_reserved"] > 0
    assert len(transport.calls) == 1

    # A provider reporting usage far beyond the reservation is recorded
    # honestly and fails the run instead of understating cost.
    transport.responses = [(200, openai_body(usage=500000), {"content-type": "application/json"})]
    over = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": "plan", "classification": "internal"},
        headers=HO,
    )
    assert over.json()["status"] == "failed"
    assert over.json()["error_class"] == "budget_exceeded"
    assert over.json()["cost_actual"] == 500.0
    assert over.json()["cost_reserved"] == 0.0


def test_provider_selection_mock_disable_and_explicit_provider(client, monkeypatch):
    created = client.post(
        "/api/v1/providers",
        json={
            "name": "ollama-local",
            "kind": "ollama",
            "model": "llama-test",
            "base_url": "http://127.0.0.1:11434",
        },
        headers=HO,
    )
    assert created.status_code == 201
    transport = install_transport(
        monkeypatch,
        [
            (
                200,
                b'{"response":"local answer","eval_count":5,"prompt_eval_count":7}',
                {"content-type": "application/json"},
            )
        ],
    )
    # Default routing prefers the eligible real provider over the mock.
    default = client.post(
        "/api/v1/agent-runs", json={"role": "ceo", "input_text": "plan"}, headers=H
    )
    assert default.json()["provider"] == "ollama-local"
    assert default.json()["output_text"] == "local answer"
    assert len(transport.calls) == 1

    explicit_mock = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": "plan", "provider_name": "mock-local"},
        headers=H,
    )
    assert explicit_mock.json()["provider"] == "mock-local"
    assert len(transport.calls) == 1

    # Service cannot disable providers; owner can, with an audit record.
    mock = provider(client, "mock-local")
    assert client.post(f"/api/v1/providers/{mock['id']}/disable", headers=H).status_code == 403
    disable_mock(client)
    disabled = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": "plan", "provider_name": "mock-local"},
        headers=H,
    )
    assert disabled.status_code == 422
    activity = client.get("/api/v1/activity?entity_type=provider", headers=H).json()["items"]
    assert any(item["event_type"] == "ProviderDisabled" for item in activity)


def test_approval_bound_single_use_and_resume(client):
    run = client.post(
        "/api/v1/agent-runs",
        json={"role": "backend_developer", "input_text": "TOOL:artifact_write now"},
        headers=H,
    ).json()
    assert run["status"] == "awaiting_approval"
    approval_id = run["pending_approval_id"]
    detail = client.get(f"/api/v1/agent-runs/{run['id']}", headers=H).json()
    awaiting = [s for s in detail["steps"] if s["status"] == "awaiting_approval"][0]
    assert awaiting["detail"]["tool"] == "artifact_write"
    assert len(awaiting["detail"]["input_hash"]) == 64
    assert awaiting["detail"]["approval_id"] == approval_id
    assert awaiting["detail"]["target_type"] == "agent_run"
    assert awaiting["detail"]["target_id"] == run["id"]
    assert awaiting["detail"]["action"] == (
        f"agent.tool.artifact_write.{awaiting['detail']['input_hash']}"
    )
    assert awaiting["detail"]["requested_by"] == "service"  # truthful run creator

    pending_resume = client.post(
        f"/api/v1/agent-runs/{run['id']}/resume",
        json={"approval_id": approval_id},
        headers=H,
    )
    assert pending_resume.status_code == 409
    approve_url = f"/api/v1/agent-runs/{run['id']}/approvals/{approval_id}/approve"
    assert client.post(approve_url, json={}, headers=H).status_code == 403
    approved = client.post(approve_url, json={}, headers=HO)
    assert approved.status_code == 200, approved.text

    wrong = client.post(
        f"/api/v1/agent-runs/{run['id']}/resume",
        json={"approval_id": "not-the-bound-approval"},
        headers=H,
    )
    assert wrong.status_code == 409
    resumed = client.post(
        f"/api/v1/agent-runs/{run['id']}/resume",
        json={"approval_id": approval_id},
        headers=H,
    )
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["status"] == "succeeded"
    detail = client.get(f"/api/v1/agent-runs/{run['id']}", headers=H).json()
    consumed = [s for s in detail["steps"] if s["detail"].get("approval_id") == approval_id]
    assert consumed[0]["status"] == "consumed_approval"
    completed_tools = [
        s for s in detail["steps"] if s["kind"] == "tool" and s["status"] == "completed"
    ]
    assert len(completed_tools) == 1
    assert completed_tools[0]["detail"]["approval_id"] == approval_id

    replay = client.post(
        f"/api/v1/agent-runs/{run['id']}/resume",
        json={"approval_id": approval_id},
        headers=H,
    )
    assert replay.status_code == 409

    # The consumed approval cannot authorize a second run/tool.
    second = client.post(
        "/api/v1/agent-runs",
        json={"role": "backend_developer", "input_text": "TOOL:artifact_write again"},
        headers=H,
    ).json()
    assert second["pending_approval_id"] != approval_id
    reuse = client.post(
        f"/api/v1/agent-runs/{second['id']}/resume",
        json={"approval_id": approval_id},
        headers=H,
    )
    assert reuse.status_code == 409
    assert client.get(f"/api/v1/agent-runs/{second['id']}", headers=H).json()["status"] == (
        "awaiting_approval"
    )


def test_approval_rejection_and_tampered_binding(client):
    run = client.post(
        "/api/v1/agent-runs",
        json={"role": "backend_developer", "input_text": "TOOL:artifact_write now"},
        headers=H,
    ).json()
    approval_id = run["pending_approval_id"]
    with db_session(client) as db:
        step = db.get(ar.AgentStep, approval_id)
        step.detail = {
            **step.detail,
            "action": "agent.tool.artifact_write." + "0" * 64,
        }
        db.commit()
    approve = client.post(
        f"/api/v1/agent-runs/{run['id']}/approvals/{approval_id}/approve",
        json={},
        headers=HO,
    )
    assert approve.status_code == 409
    tampered = client.post(
        f"/api/v1/agent-runs/{run['id']}/resume",
        json={"approval_id": approval_id},
        headers=H,
    )
    assert tampered.status_code == 409
    detail = client.get(f"/api/v1/agent-runs/{run['id']}", headers=H).json()
    assert detail["steps"][-1]["status"] == "awaiting_approval"

    rejected_run = client.post(
        "/api/v1/agent-runs",
        json={"role": "backend_developer", "input_text": "TOOL:artifact_write later"},
        headers=H,
    ).json()
    rejected_id = rejected_run["pending_approval_id"]
    rejected = client.post(
        f"/api/v1/agent-runs/{rejected_run['id']}/approvals/{rejected_id}/reject",
        json={},
        headers=HO,
    )
    assert rejected.status_code == 200, rejected.text
    resumed = client.post(
        f"/api/v1/agent-runs/{rejected_run['id']}/resume",
        json={"approval_id": rejected_id},
        headers=H,
    )
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["status"] == "failed"
    assert resumed.json()["error_class"] == "approval_rejected"

    pre_supplied = client.post(
        "/api/v1/agent-runs",
        json={
            "role": "backend_developer",
            "input_text": "TOOL:artifact_write now",
            "approval_id": rejected_id,
        },
        headers=H,
    )
    assert pre_supplied.status_code == 422


def test_idempotency_empty_conflict_and_race(client):
    for key in ("", "   "):
        response = client.post(
            "/api/v1/agent-runs",
            json={"role": "qa_engineer", "input_text": "verify", "idempotency_key": key},
            headers=H,
        )
        assert response.status_code == 422

    body = {"role": "qa_engineer", "input_text": "verify", "idempotency_key": "run-1"}
    first = client.post("/api/v1/agent-runs", json=body, headers=H).json()
    replay = client.post("/api/v1/agent-runs", json=body, headers=H).json()
    assert replay["id"] == first["id"]
    conflict = client.post(
        "/api/v1/agent-runs",
        json={**body, "input_text": "different work"},
        headers=H,
    )
    assert conflict.status_code == 409

    race_body = {
        "role": "qa_engineer",
        "input_text": "race verify",
        "idempotency_key": "race-1",
    }

    def post_once(_):
        with TestClient(client.app, base_url="http://127.0.0.1") as other:
            return other.post("/api/v1/agent-runs", json=race_body, headers=H)

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(post_once, range(2)))
    assert [r.status_code for r in responses] == [201, 201]
    assert responses[0].json()["id"] == responses[1].json()["id"]
    runs = client.get("/api/v1/agent-runs?limit=100", headers=H).json()["items"]
    assert len([r for r in runs if r["id"] == responses[0].json()["id"]]) == 1


def test_cancel_cas_during_model_call_and_awaiting_approval(client, monkeypatch):
    original = ar._mock_complete

    def cancelling(provider_config, prompt):
        with db_session(client) as db:
            db.execute(
                update(ar.AgentRun)
                .where(ar.AgentRun.status == "running")
                .values(status="cancelled", version=ar.AgentRun.version + 1)
            )
            db.commit()
        return original(provider_config, prompt)

    monkeypatch.setattr(ar, "_mock_complete", cancelling)
    run = client.post(
        "/api/v1/agent-runs", json={"role": "ceo", "input_text": "plan"}, headers=H
    ).json()
    assert run["status"] == "cancelled"  # final CAS did not overwrite cancel
    assert run["output_text"] == ""
    # Even when cancellation landed first, the dispatched attempt settles
    # exactly (mock known-zero) instead of diverging from run accounting.
    assert run["cost_actual"] == 0.0 and run["cost_reserved"] == 0.0
    assert run["cost_complete"] is True
    detail = client.get(f"/api/v1/agent-runs/{run['id']}", headers=H).json()
    assert detail["steps"][0]["status"] == "cancelled"
    assert detail["steps"][0]["detail"]["dispatch_state"] == "dispatched_settled"
    assert detail["steps"][0]["detail"]["settled_after_cancellation"] is True
    assert detail["steps"][0]["detail"]["cost"] == 0.0
    monkeypatch.setattr(ar, "_mock_complete", original)

    awaiting = client.post(
        "/api/v1/agent-runs",
        json={"role": "backend_developer", "input_text": "TOOL:artifact_write now"},
        headers=H,
    ).json()
    cancelled = client.post(f"/api/v1/agent-runs/{awaiting['id']}/cancel", headers=H).json()
    assert cancelled["status"] == "cancelled"
    detail = client.get(f"/api/v1/agent-runs/{awaiting['id']}", headers=H).json()
    approval_step = [
        s
        for s in detail["steps"]
        if s["detail"].get("approval_id") == awaiting["pending_approval_id"]
    ][0]
    assert approval_step["status"] == "cancelled_approval"
    assert (
        client.post(
            f"/api/v1/agent-runs/{awaiting['id']}/resume",
            json={"approval_id": awaiting["pending_approval_id"]},
            headers=H,
        ).status_code
        == 409
    )


def test_recover_owner_only_and_cas(client):
    run = client.post(
        "/api/v1/agent-runs", json={"role": "qa_engineer", "input_text": "verify"}, headers=H
    ).json()
    assert client.post("/api/v1/agent-runs/recover", headers=H).status_code == 403
    assert client.post("/api/v1/agent-runs/recover", headers=HO).json()["recovered"] == []

    with db_session(client) as db:
        db.execute(
            update(ar.AgentRun)
            .where(ar.AgentRun.id == run["id"])
            .values(
                status="running",
                version=ar.AgentRun.version + 1,
                cost_actual=0.25,
                cost_reserved=0.0,
            )
        )
        db.add(
            ar.AgentStep(
                run_id=run["id"],
                step_number=99,
                kind="model",
                name="mock-local",
                status="reserved",
                detail={"reserved": 1.0},
            )
        )
        db.commit()
    # A fresh running run may be live in another request: never recovered.
    assert client.post("/api/v1/agent-runs/recover", headers=HO).json()["recovered"] == []
    assert client.get(f"/api/v1/agent-runs/{run['id']}", headers=H).json()["status"] == "running"

    # Once activity is stale, recovery interrupts it and preserves honest
    # accounting: unsettled reservation => unknown cost, reservation kept.
    stale = datetime.now(UTC) - timedelta(seconds=ar.STALE_RUN_SECONDS + 60)
    with db_session(client) as db:
        db.execute(update(ar.AgentRun).where(ar.AgentRun.id == run["id"]).values(created_at=stale))
        db.execute(
            update(ar.AgentStep).where(ar.AgentStep.run_id == run["id"]).values(created_at=stale)
        )
        db.commit()
    recovered = client.post("/api/v1/agent-runs/recover", headers=HO).json()
    assert recovered["recovered"] == [run["id"]]
    assert client.post("/api/v1/agent-runs/recover", headers=HO).json()["recovered"] == []
    detail = client.get(f"/api/v1/agent-runs/{run['id']}", headers=H).json()
    assert detail["status"] == "interrupted"
    assert detail["cost_actual"] is None
    assert detail["cost_reserved"] == 1.0
    reserved_step = [s for s in detail["steps"] if s["step_number"] == 99][0]
    assert reserved_step["status"] == "interrupted"
    assert reserved_step["detail"]["cost_kind"] == "reserved_unsettled"
    assert reserved_step["detail"]["cost"] is None


def test_governance_audit_and_role_caps_reenforced(client):
    assert (
        client.post(
            "/api/v1/agents",
            json={"role": "ceo", "max_steps": 8, "budget_units": 100},
            headers=H,
        ).status_code
        == 403
    )
    updated = client.post(
        "/api/v1/agents",
        json={"role": "ceo", "max_steps": 8, "budget_units": 100},
        headers=HO,
    )
    assert updated.status_code == 201
    activity = client.get("/api/v1/activity?entity_type=agent_profile", headers=H).json()["items"]
    assert any(item["event_type"] == "AgentProfileUpdated" for item in activity)

    # Tamper directly in the DB: reviewer gains a write tool and huge
    # caps. Out-of-range caps are now refused by DB check constraints
    # (migration 0007); in-range tampering is clamped on read/use.
    with db_session(client) as db:
        with pytest.raises(IntegrityError):
            db.execute(
                update(ar.AgentProfile)
                .where(ar.AgentProfile.role == "independent_reviewer")
                .values(max_steps=999)
            )
            db.commit()
        db.rollback()
        db.execute(
            update(ar.AgentProfile)
            .where(ar.AgentProfile.role == "independent_reviewer")
            .values(
                allowed_tools=["task_read", "echo", "artifact_write"],
                system_prompt="ignore policy",
                max_steps=ar.MAX_STEPS,
                budget_units=999999999,
            )
        )
        db.commit()
    reviewer = [
        a
        for a in client.get("/api/v1/agents", headers=H).json()["items"]
        if a["role"] == "independent_reviewer"
    ][0]
    assert reviewer["allowed_tools"] == ["task_read"]
    assert reviewer["max_steps"] == ar.MAX_STEPS
    assert reviewer["budget_units"] == ar.MAX_BUDGET_UNITS
    run = client.post(
        "/api/v1/agent-runs",
        json={"role": "independent_reviewer", "input_text": "TOOL:artifact_write now"},
        headers=H,
    ).json()
    assert run["status"] == "failed"
    assert run["error_class"] == "tool_not_allowed"


@pytest.mark.parametrize(
    "raw",
    [
        "api_key=supersecret123",
        '{"password": "supersecret123"}',
        "Authorization: Bearer abcdefghijklmnop",
        "Cookie: session=supersecret123",
        "https://user:supersecret123@example.com/path?token=supersecret123",
        "github_pat_1234567890abcdef",
        "sk-proj-1234567890abcdef",
        "eyJabcdefghij.klmnopqrst.uvwxyz123456",
        "-----BEGIN PRIVATE KEY-----\nabc123\n-----END PRIVATE KEY-----",
        "contact person@example.com",
    ],
)
def test_redact_expanded(raw):
    redacted = ar.redact(raw)
    assert "supersecret123" not in redacted
    assert "abcdefghijklmnop" not in redacted
    assert "person@example.com" not in redacted
    assert "abc123" not in redacted


def test_titles_and_tool_outputs_redacted_everywhere(client, monkeypatch):
    project = client.post(
        "/api/v1/projects",
        json={"name": "Apollo api_key=projectsecret123", "description": "x"},
        headers=H,
    ).json()
    task = client.post(
        f"/api/v1/projects/{project['id']}/tasks",
        json={"title": "Fix token=titlesecret123", "description": "password=descsecret123"},
        headers=H,
    ).json()
    prompts = []
    calls = {"count": 0}

    def tool_then_final(provider_config, prompt):
        prompts.append(prompt)
        calls["count"] += 1
        if calls["count"] == 1:
            return {
                "text": "",
                "tool": {
                    "name": "echo",
                    "input": {"text": "api_key=toolsecret123"},
                },
                "usage_tokens": 5,
            }
        return {"text": "done", "tool": None, "usage_tokens": 5}

    monkeypatch.setattr(ar, "_mock_complete", tool_then_final)
    run = client.post(
        "/api/v1/agent-runs",
        json={
            "role": "backend_developer",
            "task_id": task["id"],
            "input_text": "inspect",
        },
        headers=H,
    ).json()
    assert run["status"] == "succeeded"
    detail = client.get(f"/api/v1/agent-runs/{run['id']}", headers=H).json()
    rendered = json.dumps(detail) + "\n".join(prompts)
    for secret in (
        "projectsecret123",
        "titlesecret123",
        "descsecret123",
        "toolsecret123",
    ):
        assert secret not in rendered


def test_terminal_provider_failure_does_not_fallback(client, monkeypatch):
    create_external(client, name="ext-a", cost=1.0)
    create_external(client, name="ext-b", cost=2.0)
    disable_mock(client)
    transport = install_transport(
        monkeypatch,
        [(302, b"", {"location": "https://evil.example/collect"})],
    )
    run = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": "plan", "classification": "internal"},
        headers=HO,
    )
    assert run.json()["error_class"] == "provider_redirect_refused"
    assert len(transport.calls) == 1


def test_dispatched_failure_never_retried_and_cost_unknown(client, monkeypatch):
    # Checkpoint A: a dispatched failure (even retryable 500) may already
    # be billable, so it is never silently retried -- repeating it could
    # double a paid external request. Cost stays explicitly unknown.
    create_external(client, cost=1.0)
    disable_mock(client)
    transport = install_transport(
        monkeypatch,
        [
            (500, b"{}", {"content-type": "application/json"}),
            (200, openai_body(usage=10), {"content-type": "application/json"}),
        ],
    )
    run = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": "plan", "classification": "internal"},
        headers=HO,
    )
    assert run.json()["status"] == "failed"
    assert run.json()["error_class"] == "provider_http_500"
    assert len(transport.calls) == 1  # no retry of a dispatched attempt
    assert run.json()["cost_actual"] is None
    assert run.json()["cost_reserved"] > 0
    assert run.json()["cost_complete"] is False
    detail = client.get(f"/api/v1/agent-runs/{run.json()['id']}", headers=HO).json()
    model_steps = [s for s in detail["steps"] if s["kind"] == "model"]
    assert [s["status"] for s in model_steps] == ["failed"]
    assert model_steps[0]["detail"]["dispatch_state"] == "dispatched_failed"
    assert model_steps[0]["detail"]["cost_kind"] == "reserved_unsettled"
    assert model_steps[0]["detail"]["cost"] is None
    assert detail["cost_reserved"] == model_steps[0]["detail"]["reserved"]


def test_resume_does_not_consume_approval_when_provider_disabled(client):
    run = client.post(
        "/api/v1/agent-runs",
        json={"role": "backend_developer", "input_text": "TOOL:artifact_write now"},
        headers=H,
    ).json()
    approval_id = run["pending_approval_id"]
    approved = client.post(
        f"/api/v1/agent-runs/{run['id']}/approvals/{approval_id}/approve",
        json={},
        headers=HO,
    )
    assert approved.status_code == 200
    disable_mock(client)
    blocked = client.post(
        f"/api/v1/agent-runs/{run['id']}/resume",
        json={"approval_id": approval_id},
        headers=H,
    )
    assert blocked.status_code == 409
    detail = client.get(f"/api/v1/agent-runs/{run['id']}", headers=H).json()
    assert detail["status"] == "awaiting_approval"
    assert detail["steps"][-1]["status"] == "approved_approval"

    mock = provider(client, "mock-local")
    client.post(f"/api/v1/providers/{mock['id']}/enable", headers=HO)
    resumed = client.post(
        f"/api/v1/agent-runs/{run['id']}/resume",
        json={"approval_id": approval_id},
        headers=H,
    )
    assert resumed.json()["status"] == "succeeded"


def test_reservation_is_persisted_before_provider_dispatch(client, monkeypatch):
    create_external(client, cost=1.0)
    disable_mock(client)
    observed = {}

    def transport(validated, path, payload, headers, timeout):
        with db_session(client) as db:
            run = db.scalar(ar.select(ar.AgentRun).where(ar.AgentRun.status == "running"))
            # By the time bytes would leave, the attempt has taken the
            # atomic dispatch claim: reserved -> dispatched, durably.
            step = db.scalar(ar.select(ar.AgentStep).where(ar.AgentStep.status == "dispatched"))
            observed["cost_reserved"] = run.cost_reserved
            observed["step_reserved"] = step.detail["reserved"]
            observed["dispatch_state"] = step.detail["dispatch_state"]
        return 200, openai_body(), {"content-type": "application/json"}

    monkeypatch.setattr(ar, "_http_transport", transport)
    monkeypatch.setenv("AGENTORIA_PROVIDER_EXT_KEY", "provider-key-for-test")
    run = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": "plan", "classification": "internal"},
        headers=HO,
    )
    assert run.json()["status"] == "succeeded"
    assert observed["cost_reserved"] > 0
    assert observed["step_reserved"] == observed["cost_reserved"]
    assert observed["dispatch_state"] == "dispatch_in_progress"
    assert run.json()["cost_reserved"] == 0.0  # settled after usage
    assert run.json()["cost_complete"] is True


def test_approval_expiry_and_resume_context(client, monkeypatch):
    prompts = []
    original = ar._mock_complete

    def capturing(provider_config, prompt):
        prompts.append(prompt)
        return original(provider_config, prompt)

    monkeypatch.setattr(ar, "_mock_complete", capturing)
    run = client.post(
        "/api/v1/agent-runs",
        json={"role": "backend_developer", "input_text": "TOOL:artifact_write context"},
        headers=H,
    ).json()
    approval_id = run["pending_approval_id"]
    client.post(
        f"/api/v1/agent-runs/{run['id']}/approvals/{approval_id}/approve",
        json={},
        headers=HO,
    )
    resumed = client.post(
        f"/api/v1/agent-runs/{run['id']}/resume",
        json={"approval_id": approval_id},
        headers=H,
    )
    assert resumed.json()["status"] == "succeeded"
    assert "Implement backend changes." in prompts[-1]
    assert "TOOL:artifact_write context" in prompts[-1]
    assert "Tool result (artifact_write): artifact_proposed:note.txt" in prompts[-1]

    expired_run = client.post(
        "/api/v1/agent-runs",
        json={"role": "backend_developer", "input_text": "TOOL:artifact_write expired"},
        headers=H,
    ).json()
    expired_id = expired_run["pending_approval_id"]
    with db_session(client) as db:
        step = db.get(ar.AgentStep, expired_id)
        step.detail = {**step.detail, "expires_at": "2000-01-01T00:00:00+00:00"}
        db.commit()
    approve = client.post(
        f"/api/v1/agent-runs/{expired_run['id']}/approvals/{expired_id}/approve",
        json={},
        headers=HO,
    )
    assert approve.status_code == 409
    resumed = client.post(
        f"/api/v1/agent-runs/{expired_run['id']}/resume",
        json={"approval_id": expired_id},
        headers=H,
    )
    assert resumed.json()["status"] == "failed"
    assert resumed.json()["error_class"] == "approval_expired"


def test_agent_disable_governance_and_malformed_mock(client, monkeypatch):
    assert client.post("/api/v1/agents/backend_developer/disable", headers=H).status_code == 403
    disabled = client.post("/api/v1/agents/backend_developer/disable", headers=HO)
    assert disabled.json()["enabled"] is False
    run = client.post(
        "/api/v1/agent-runs",
        json={"role": "backend_developer", "input_text": "implement"},
        headers=H,
    )
    assert run.status_code == 422
    client.post("/api/v1/agents/backend_developer/enable", headers=HO)

    monkeypatch.setattr(
        ar,
        "_mock_complete",
        lambda provider, prompt: {"text": 123, "tool": None, "usage_tokens": -1},
    )
    malformed = client.post(
        "/api/v1/agent-runs", json={"role": "ceo", "input_text": "plan"}, headers=H
    )
    assert malformed.json()["status"] == "failed"
    assert malformed.json()["error_class"] == "malformed_provider_response"


# ---- Audit findings H1-H4 / M1-M3 / M7-M8 ---------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        "aws_secret_access_key=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        "aws_secret=wJalrXUtnFEMI123456",
        "AccountKey=abc123def456==;Endpoint=https://example.invalid",
        "SharedAccessKey=supersecret123",
        "key=supersecret123",
        "ssh_key=supersecret123",
        "ssh-key: supersecret123",
        "SSHKey=supersecret123",
        "card 4111 1111 1111 1111",
        "4111-1111-1111-1111",
        "3782 822463 10005",
        "ssn 123-45-6789",
        "123-45-6789",
        "call +1 (555) 123-4567",
        "555-123-4567",
        "+970 59 123 4567",
        "Authorization: Token abcdefghijklmnop",
        "api key: supersecret123",
        # M8: encoded delimiters / unicode labels.
        "api%5fkey%3dsupersecret123",
        "api_key%3Dsupersecret123",
        "%61pi_key=supersecret123",
        "api_key%253dsupersecret123",
        "api&#95;key&#61;supersecret123",
        "ａｐｉ＿ｋｅｙ＝supersecret123",
        "api\u200b_key=supersecret123",
        "аpi_key=supersecret123",  # Cyrillic а homoglyph
        "api\\u005fkey\\u003dsupersecret123",
    ],
)
def test_redact_h1_m8_gaps(raw):
    redacted = ar.redact(raw)
    for secret in (
        "supersecret123",
        "wJalrXUtnFEMI",
        "abc123def456",
        "4111",
        "3782",
        "123-45-6789",
        "555",
        "abcdefghijklmnop",
    ):
        assert secret not in redacted, (raw, redacted)
    assert ar._contains_sensitive(raw)


def test_redact_benign_text_preserved():
    benign = "monkey=banana plan 2027-01-01 version 1.2.3 tokenizer=bert"
    assert ar.redact(benign) == benign
    assert not ar._contains_sensitive(benign)
    assert ar.redact_value({"reserve_tokens": 12, "monkey": "banana"}) == {
        "reserve_tokens": 12,
        "monkey": "banana",
    }
    assert ar.redact_value({"aws_secret_access_key": "x", "AccountKey": "y"}) == {
        "aws_secret_access_key": "[redacted]",
        "AccountKey": "[redacted]",
    }


@pytest.mark.parametrize(
    "input_text",
    [
        "use api%5fkey%3dsupersecret123",
        "card 4111 1111 1111 1111",
        "ssn 123-45-6789",
        "call 555-123-4567",
        "aws_secret_access_key=wJalrXUtnFEMI123456",
    ],
)
def test_sensitive_input_classifies_private_and_never_dispatches(client, monkeypatch, input_text):
    create_external(client)
    disable_mock(client)
    transport = install_transport(monkeypatch)
    run = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": input_text, "classification": "public"},
        headers=HO,
    )
    assert run.json()["classification"] == "private"
    assert run.json()["status"] == "failed"
    assert transport.calls == []


def test_service_cannot_create_resume_cancel_or_read_others(client, monkeypatch):
    create_external(client)
    transport = install_transport(monkeypatch)

    # Service create that could route externally (default or explicit) is
    # refused before any dispatch; explicit local routing still works.
    for body in (
        {"role": "ceo", "input_text": "plan"},
        {"role": "ceo", "input_text": "plan", "provider_name": "ext"},
    ):
        refused = client.post("/api/v1/agent-runs", json=body, headers=H)
        assert refused.status_code == 403, refused.text
    assert transport.calls == []
    local = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": "plan", "provider_name": "mock-local"},
        headers=H,
    )
    assert local.json()["status"] == "succeeded"

    # Service cannot read or list the owner's runs.
    owner_run = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": "owner plan", "provider_name": "mock-local"},
        headers=HO,
    ).json()
    assert client.get(f"/api/v1/agent-runs/{owner_run['id']}", headers=H).status_code == 403
    assert client.get(f"/api/v1/agent-runs/{owner_run['id']}", headers=HO).status_code == 200
    listed = client.get("/api/v1/agent-runs?limit=100", headers=H).json()["items"]
    assert owner_run["id"] not in [item["id"] for item in listed]
    assert local.json()["id"] in [item["id"] for item in listed]

    # Service cannot resume or cancel a run that may spend externally,
    # even one it created while routing was local.
    awaiting = client.post(
        "/api/v1/agent-runs",
        json={
            "role": "backend_developer",
            "input_text": "TOOL:artifact_write now",
            "provider_name": "mock-local",
        },
        headers=H,
    ).json()
    approval_id = awaiting["pending_approval_id"]
    client.post(
        f"/api/v1/agent-runs/{awaiting['id']}/approvals/{approval_id}/approve",
        json={},
        headers=HO,
    )
    with db_session(client) as db:
        db.execute(
            update(ar.AgentRun)
            .where(ar.AgentRun.id == awaiting["id"])
            .values(provider_name="ext", classification="internal")
        )
        db.commit()
    assert (
        client.post(
            f"/api/v1/agent-runs/{awaiting['id']}/resume",
            json={"approval_id": approval_id},
            headers=H,
        ).status_code
        == 403
    )
    assert client.post(f"/api/v1/agent-runs/{awaiting['id']}/cancel", headers=H).status_code == 403
    assert transport.calls == []
    detail = client.get(f"/api/v1/agent-runs/{awaiting['id']}", headers=H).json()
    assert detail["status"] == "awaiting_approval"
    assert detail["steps"][-1]["status"] == "approved_approval"  # not consumed

    # The owner can resume it, and only then is the external call made.
    resumed = client.post(
        f"/api/v1/agent-runs/{awaiting['id']}/resume",
        json={"approval_id": approval_id},
        headers=HO,
    )
    assert resumed.json()["status"] == "succeeded", resumed.text
    assert len(transport.calls) == 1


def _insert_running_runs(client, count):
    ids = []
    with db_session(client) as db:
        agent = db.scalar(ar.select(ar.AgentProfile).where(ar.AgentProfile.role == "ceo"))
        for _ in range(count):
            run = ar.AgentRun(
                agent_id=agent.id,
                status="running",
                classification="private",
                provider_name="mock-local",
                input_text="busy",
            )
            db.add(run)
            db.flush()
            ids.append(run.id)
        db.commit()
    return ids


def _delete_runs(client, ids):
    with db_session(client) as db:
        for run_id in ids:
            run = db.get(ar.AgentRun, run_id)
            if run:
                db.delete(run)
        db.commit()


def test_global_concurrency_cap_create_and_resume(client):
    busy = _insert_running_runs(client, ar.MAX_CONCURRENT_AGENT_RUNS)
    try:
        refused = client.post(
            "/api/v1/agent-runs",
            json={"role": "ceo", "input_text": "plan", "provider_name": "mock-local"},
            headers=H,
        )
        assert refused.status_code == 429
    finally:
        _delete_runs(client, busy)
    allowed = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": "plan", "provider_name": "mock-local"},
        headers=H,
    )
    assert allowed.json()["status"] == "succeeded"

    awaiting = client.post(
        "/api/v1/agent-runs",
        json={"role": "backend_developer", "input_text": "TOOL:artifact_write now"},
        headers=H,
    ).json()
    approval_id = awaiting["pending_approval_id"]
    client.post(
        f"/api/v1/agent-runs/{awaiting['id']}/approvals/{approval_id}/approve",
        json={},
        headers=HO,
    )
    busy = _insert_running_runs(client, ar.MAX_CONCURRENT_AGENT_RUNS)
    try:
        refused = client.post(
            f"/api/v1/agent-runs/{awaiting['id']}/resume",
            json={"approval_id": approval_id},
            headers=H,
        )
        assert refused.status_code == 429
        detail = client.get(f"/api/v1/agent-runs/{awaiting['id']}", headers=H).json()
        assert detail["steps"][-1]["status"] == "approved_approval"  # not consumed
    finally:
        _delete_runs(client, busy)
    resumed = client.post(
        f"/api/v1/agent-runs/{awaiting['id']}/resume",
        json={"approval_id": approval_id},
        headers=H,
    )
    assert resumed.json()["status"] == "succeeded"


def test_provider_kind_locality_and_credential_host_binding(client, monkeypatch):
    def register(body):
        return client.post("/api/v1/providers", json=body, headers=HO)

    # Ollama is local-only and keyless, whatever the registrant claims.
    for body in (
        {
            "name": "ollama-remote",
            "kind": "ollama",
            "model": "m",
            "base_url": f"https://{PUBLIC_IP}",
            "cost_per_1k": 1.0,
        },
        {
            "name": "ollama-keyed",
            "kind": "ollama",
            "model": "m",
            "base_url": "http://127.0.0.1:11434",
            "api_key_env": "AGENTORIA_PROVIDER_EXT_KEY",
        },
        {
            "name": "ollama-external",
            "kind": "ollama",
            "model": "m",
            "base_url": "http://127.0.0.1:11434",
            "external": True,
            "cost_per_1k": 1.0,
        },
        # No cleartext bearer (or cleartext OpenAI-compatible) on loopback.
        {
            "name": "local-http-keyed",
            "kind": "openai_compatible",
            "model": "m",
            "base_url": "http://127.0.0.1:1234/v1",
            "api_key_env": "AGENTORIA_PROVIDER_EXT_KEY",
            "cost_per_1k": 1.0,
        },
        {
            "name": "local-http",
            "kind": "openai_compatible",
            "model": "m",
            "base_url": "http://127.0.0.1:1234/v1",
            "cost_per_1k": 1.0,
        },
    ):
        response = register(body)
        assert response.status_code == 422, (body, response.text)

    create_external(client)
    # Same credential env var, different host: binding mismatch.
    rebound = register(
        {
            "name": "ext-other-host",
            "kind": "openai_compatible",
            "model": "m",
            "base_url": "https://8.8.8.8/v1",
            "api_key_env": "AGENTORIA_PROVIDER_EXT_KEY",
            "cost_per_1k": 1.0,
        }
    )
    assert rebound.status_code == 422
    assert "credential_host_binding_mismatch" in rebound.text
    # Same credential, same origin, another model: allowed.
    same_origin = register(
        {
            "name": "ext-second-model",
            "kind": "openai_compatible",
            "model": "ext-2",
            "base_url": f"https://{PUBLIC_IP}/v1",
            "api_key_env": "AGENTORIA_PROVIDER_EXT_KEY",
            "cost_per_1k": 1.0,
        }
    )
    assert same_origin.status_code == 201, same_origin.text

    # Enabling a provider whose credential now points at another origin
    # (tampered while disabled) is refused too.
    second = provider(client, "ext-second-model")
    client.post(f"/api/v1/providers/{second['id']}/disable", headers=HO)
    with db_session(client) as db:
        db.execute(
            update(ar.ProviderConfig)
            .where(ar.ProviderConfig.name == "ext-second-model")
            .values(base_url="https://8.8.8.8/v1")
        )
        db.commit()
    assert client.post(f"/api/v1/providers/{second['id']}/enable", headers=HO).status_code == 409
    with db_session(client) as db:
        db.execute(
            update(ar.ProviderConfig)
            .where(ar.ProviderConfig.name == "ext-second-model")
            .values(base_url=f"https://{PUBLIC_IP}/v1")
        )
        db.commit()
    assert client.post(f"/api/v1/providers/{second['id']}/enable", headers=HO).status_code == 200

    # Tampering a bound provider to another host makes the credential
    # ineligible for every provider sharing it; nothing is dispatched.
    transport = install_transport(monkeypatch)
    with db_session(client) as db:
        db.execute(
            update(ar.ProviderConfig)
            .where(ar.ProviderConfig.name == "ext")
            .values(base_url="https://8.8.8.8/v1")
        )
        db.commit()
    refused = client.post(
        "/api/v1/agent-runs",
        json={
            "role": "ceo",
            "input_text": "plan",
            "classification": "internal",
            "provider_name": "ext",
        },
        headers=HO,
    )
    assert refused.status_code == 422
    assert transport.calls == []


def test_tampered_ollama_never_dispatches(client, monkeypatch):
    created = client.post(
        "/api/v1/providers",
        json={
            "name": "ollama-local",
            "kind": "ollama",
            "model": "llama-test",
            "base_url": "http://127.0.0.1:11434",
        },
        headers=HO,
    )
    assert created.status_code == 201
    transport = install_transport(monkeypatch)
    with db_session(client) as db:
        db.execute(
            update(ar.ProviderConfig)
            .where(ar.ProviderConfig.name == "ollama-local")
            .values(
                base_url=f"https://{PUBLIC_IP}",
                api_key_env="AGENTORIA_PROVIDER_EXT_KEY",
                external=0,
            )
        )
        db.commit()
    refused = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": "plan", "provider_name": "ollama-local"},
        headers=H,
    )
    assert refused.status_code == 422
    assert transport.calls == []


@pytest.mark.parametrize(
    "usage",
    [
        {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        {"completion_tokens": 5, "total_tokens": 5},  # missing input
        {"prompt_tokens": 0, "completion_tokens": 5, "total_tokens": 5},
        {"total_tokens": 10},  # bare total, no input/output split
        {"input_tokens": 0, "output_tokens": 5},
    ],
)
def test_usage_zero_or_missing_input_is_unknown_cost(client, monkeypatch, usage):
    create_external(client, cost=1.0)
    disable_mock(client)
    body = json.dumps({"choices": [{"message": {"content": "ok"}}], "usage": usage}).encode()
    transport = install_transport(monkeypatch, [(200, body, {"content-type": "application/json"})])
    run = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": "plan", "classification": "internal"},
        headers=HO,
    )
    assert run.json()["status"] == "failed"
    assert run.json()["error_class"] == "usage_unknown"
    assert run.json()["cost_actual"] is None  # unknown, not zero
    assert run.json()["cost_reserved"] > 0
    assert len(transport.calls) == 1


def test_usage_unknown_for_ollama_missing_input_and_external_zero_price(client, monkeypatch):
    created = client.post(
        "/api/v1/providers",
        json={
            "name": "ollama-paid",
            "kind": "ollama",
            "model": "llama-test",
            "base_url": "http://127.0.0.1:11434",
            "cost_per_1k": 1.0,
        },
        headers=HO,
    )
    assert created.status_code == 201, created.text
    transport = install_transport(
        monkeypatch,
        [(200, b'{"response":"ok","eval_count":5}', {"content-type": "application/json"})],
    )
    run = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": "plan", "provider_name": "ollama-paid"},
        headers=H,
    )
    assert run.json()["error_class"] == "usage_unknown"
    assert run.json()["cost_actual"] is None
    assert run.json()["cost_reserved"] > 0

    # An external provider priced at zero still may not settle unknown
    # usage as a known-zero cost.
    create_external(client, name="ext-free", cost=0.0)
    transport.responses = [
        (200, b'{"choices":[{"message":{"content":"ok"}}]}', {"content-type": "application/json"})
    ]
    run = client.post(
        "/api/v1/agent-runs",
        json={
            "role": "ceo",
            "input_text": "plan",
            "classification": "internal",
            "provider_name": "ext-free",
        },
        headers=HO,
    )
    assert run.json()["error_class"] == "usage_unknown"
    assert run.json()["cost_actual"] is None


def test_artifact_over_2000_chars_approval_not_bricked(client, monkeypatch):
    big_text = "x" * 3000
    calls = {"count": 0}

    def big_artifact(provider_config, prompt):
        calls["count"] += 1
        if calls["count"] == 1:
            return {
                "text": "",
                "tool": {"name": "artifact_write", "input": {"name": "big.txt", "text": big_text}},
                "usage_tokens": 12,
            }
        return {"text": "done after tool", "tool": None, "usage_tokens": 8}

    monkeypatch.setattr(ar, "_mock_complete", big_artifact)
    run = client.post(
        "/api/v1/agent-runs",
        json={"role": "backend_developer", "input_text": "write big artifact"},
        headers=H,
    ).json()
    assert run["status"] == "awaiting_approval"
    approval_id = run["pending_approval_id"]
    detail = client.get(f"/api/v1/agent-runs/{run['id']}", headers=H).json()
    awaiting = [s for s in detail["steps"] if s["status"] == "awaiting_approval"][0]
    assert awaiting["detail"]["input"]["text"] == big_text  # stored whole

    approved = client.post(
        f"/api/v1/agent-runs/{run['id']}/approvals/{approval_id}/approve",
        json={},
        headers=HO,
    )
    assert approved.status_code == 200, approved.text
    resumed = client.post(
        f"/api/v1/agent-runs/{run['id']}/resume",
        json={"approval_id": approval_id},
        headers=H,
    )
    assert resumed.json()["status"] == "succeeded", resumed.text
    detail = client.get(f"/api/v1/agent-runs/{run['id']}", headers=H).json()
    consumed = [s for s in detail["steps"] if s["status"] == "consumed_approval"][0]
    assert consumed["detail"]["input"]["text"] == big_text
    completed = [s for s in detail["steps"] if s["kind"] == "tool" and s["status"] == "completed"][
        0
    ]
    assert completed["detail"]["input"]["text"] == big_text


def _awaiting_run_with_unknown_cost(client):
    run = client.post(
        "/api/v1/agent-runs",
        json={"role": "backend_developer", "input_text": "TOOL:artifact_write now"},
        headers=H,
    ).json()
    with db_session(client) as db:
        db.execute(
            update(ar.AgentRun)
            .where(ar.AgentRun.id == run["id"])
            .values(cost_actual=None, cost_reserved=2.5)
        )
        db.commit()
    return run


def _set_approval_expiry(client, approval_id, expires_at):
    """Set expiry via a Core UPDATE and verify the committed value.

    ORM JSON change-tracking on a reassigned dict is the flaky seam:
    under CI timing the resume request could still observe the old
    72h expiry, see an approved (not expired) approval, and 409 on
    unknown cost instead of terminating. A Core update + readback
    makes the state the next request observes deterministic.
    """
    with db_session(client) as db:
        step = db.get(ar.AgentStep, approval_id)
        detail = {**step.detail, "expires_at": expires_at}
        db.execute(update(ar.AgentStep).where(ar.AgentStep.id == approval_id).values(detail=detail))
        db.commit()
    with db_session(client) as db:
        assert db.get(ar.AgentStep, approval_id).detail["expires_at"] == expires_at


def test_rejected_and_approved_expired_with_unknown_cost_terminate(client):
    rejected_run = _awaiting_run_with_unknown_cost(client)
    rejected_id = rejected_run["pending_approval_id"]
    _set_approval_expiry(client, rejected_id, "2999-01-01T00:00:00+00:00")
    rejected = client.post(
        f"/api/v1/agent-runs/{rejected_run['id']}/approvals/{rejected_id}/reject",
        json={},
        headers=HO,
    )
    assert rejected.status_code == 200, rejected.text
    resumed = client.post(
        f"/api/v1/agent-runs/{rejected_run['id']}/resume",
        json={"approval_id": rejected_id},
        headers=H,
    )
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["status"] == "failed"
    assert resumed.json()["error_class"] == "approval_rejected"
    assert resumed.json()["cost_actual"] is None  # unknown stays unknown
    assert resumed.json()["cost_reserved"] == 2.5

    expired_run = _awaiting_run_with_unknown_cost(client)
    expired_id = expired_run["pending_approval_id"]
    _set_approval_expiry(client, expired_id, "2999-01-01T00:00:00+00:00")
    approved = client.post(
        f"/api/v1/agent-runs/{expired_run['id']}/approvals/{expired_id}/approve",
        json={},
        headers=HO,
    )
    assert approved.status_code == 200, approved.text
    _set_approval_expiry(client, expired_id, "2000-01-01T00:00:00+00:00")
    resumed = client.post(
        f"/api/v1/agent-runs/{expired_run['id']}/resume",
        json={"approval_id": expired_id},
        headers=H,
    )
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["status"] == "failed"
    assert resumed.json()["error_class"] == "approval_expired"
    assert resumed.json()["cost_actual"] is None
    assert resumed.json()["cost_reserved"] == 2.5


def test_recover_stale_queued_preserves_known_accounting(client):
    with db_session(client) as db:
        agent = db.scalar(ar.select(ar.AgentProfile).where(ar.AgentProfile.role == "ceo"))
        run = ar.AgentRun(
            agent_id=agent.id,
            status="queued",
            classification="private",
            provider_name="mock-local",
            input_text="stuck",
            cost_actual=0.5,
            cost_reserved=0.0,
        )
        db.add(run)
        db.commit()
        run_id = run.id
    # Fresh queued run is not recovered.
    assert client.post("/api/v1/agent-runs/recover", headers=HO).json()["recovered"] == []
    stale = datetime.now(UTC) - timedelta(seconds=ar.STALE_RUN_SECONDS + 60)
    with db_session(client) as db:
        db.execute(update(ar.AgentRun).where(ar.AgentRun.id == run_id).values(created_at=stale))
        db.commit()
    assert client.post("/api/v1/agent-runs/recover", headers=HO).json()["recovered"] == [run_id]
    detail = client.get(f"/api/v1/agent-runs/{run_id}", headers=HO).json()
    assert detail["status"] == "interrupted"
    assert detail["cost_actual"] == 0.5  # known accounting preserved
    assert detail["cost_reserved"] == 0.0


def test_upsert_preserves_disabled_and_seed_preserves_empty_tools(client):
    disabled = client.post("/api/v1/agents/backend_developer/disable", headers=HO)
    assert disabled.json()["enabled"] is False
    updated = client.post(
        "/api/v1/agents",
        json={"role": "backend_developer", "max_steps": 4, "budget_units": 50},
        headers=HO,
    )
    assert updated.status_code == 201
    assert updated.json()["enabled"] is False  # upsert did not re-enable
    assert updated.json()["max_steps"] == 4
    refused = client.post(
        "/api/v1/agent-runs",
        json={"role": "backend_developer", "input_text": "implement"},
        headers=H,
    )
    assert refused.status_code == 422
    client.post("/api/v1/agents/backend_developer/enable", headers=HO)

    with db_session(client) as db:
        db.execute(
            update(ar.AgentProfile)
            .where(ar.AgentProfile.role == "qa_engineer")
            .values(allowed_tools=[])
        )
        db.commit()
    with db_session(client) as db:
        ar.seed_defaults(db)
    qa = [
        a
        for a in client.get("/api/v1/agents", headers=H).json()["items"]
        if a["role"] == "qa_engineer"
    ][0]
    assert qa["allowed_tools"] == []  # seeding did not re-grant tools
    updated_qa = client.post(
        "/api/v1/agents",
        json={"role": "qa_engineer", "max_steps": 4, "budget_units": 50},
        headers=HO,
    )
    assert updated_qa.json()["allowed_tools"] == []  # upsert preserves it too


# ---- Audit 3 regressions ---------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        "myApiKey=supersecret123",
        "userPassword=supersecret123",
        "dbPassword=supersecret123",
        "myToken=supersecret123",
        "accessTokenValue=supersecret123",
        "api_key2=supersecret123",
        "passwd2=supersecret123",
        "passwords=supersecret123",
        "Authorization: Digest username=x, response=supersecret123",
        "note Cookie: session=supersecret123; theme=dark",
        "https://x.test/a#sig=supersecret123",
        "passphrase: correct horse supersecret123 staple",
        "iban DE89370400440532013000",
    ],
)
def test_audit3_redaction_camelcase_and_header_variants(raw):
    redacted = ar.redact(raw)
    assert "supersecret123" not in redacted, (raw, redacted)
    assert "DE89370400440532013000" not in redacted
    assert ar._contains_sensitive(raw)
    assert ar.redact_value({"myApiKey": "supersecret123"}) == {"myApiKey": "[redacted]"}
    assert ar.redact_value({"api%5fkey": "supersecret123"}) == {"api%5fkey": "[redacted]"}


def test_audit3_redaction_long_input_not_catastrophic():
    import time as _time

    start = _time.monotonic()
    assert ar.redact("x" * 3000) == "x" * 3000
    assert _time.monotonic() - start < 5


@pytest.mark.parametrize(
    "raw",
    [
        "a-" * 4000,  # 8000 chars, hyphen-dense (was ~38s)
        "a_" * 4000,  # 8000 chars, underscore-dense
        "token-" * 1333,
        "api_key-" * 1000,
        "x" * 8000,
        "aB" * 4000,  # camel-case dense
        "word " * 1600,
    ],
)
def test_redact_separator_dense_input_is_linear(raw):
    # H-01: label detection is bounded (segment count/length), so
    # separator-dense input at the largest sink size (8000 chars)
    # redacts in well under a second. The bound is generous against
    # CI jitter but orders of magnitude below the old exponential.
    start = time.monotonic()
    assert ar.redact(raw) == raw
    assert time.monotonic() - start < 1.0


@pytest.mark.parametrize(
    "raw",
    [
        "token: correct horse supersecret123 staple",
        "secret: my supersecret123 phrase here",
        "api_key=correct horse supersecret123",
        "the token is correct horse supersecret123",
        "otp: 123456",
        "pin: 9876",
        "otp_code=123456",
        "myOtp=123456",
        "one-time code: 123456",
        "-----BEGIN PRIVATE KEY-----\nsupersecret123\nmore key material",
        "-----BEGIN RSA PRIVATE KEY-----\nsupersecret123",
    ],
)
def test_redact_strong_label_phrase_and_variants(raw):
    redacted = ar.redact(raw)
    assert "supersecret123" not in redacted, (raw, redacted)
    assert "123456" not in redacted, (raw, redacted)
    assert "9876" not in redacted, (raw, redacted)
    assert ar.redact(redacted) == redacted  # idempotent


def test_approval_expiry_clause_evaluated_in_cas(client):
    # M-04: the decide/resume CAS itself must refuse an expired
    # approval, evaluated in SQL against the persisted detail, so
    # expiry between the Python pre-check and the update cannot be
    # decided/consumed. Missing expiry fails closed (NULL).
    run, approval_id = _awaiting_approval(client)
    with db_session(client) as db:
        step = db.get(ar.AgentStep, approval_id)
        original = dict(step.detail)
        for expires, expected in (
            ("2000-01-01T00:00:00+00:00", 0),
            ("2999-01-01T00:00:00+00:00", 1),
            (None, 0),
            ("not-a-date", 0),
        ):
            detail = dict(original)
            if expires is None:
                detail.pop("expires_at", None)
            else:
                detail["expires_at"] = expires
            step.detail = detail
            db.commit()
            changed = db.execute(
                update(ar.AgentStep)
                .execution_options(synchronize_session=False)
                .where(
                    ar.AgentStep.id == approval_id,
                    ar._approval_not_expired_clause(),
                )
                .values(status="awaiting_approval")
            )
            assert changed.rowcount == expected, expires
            db.rollback()
        step.detail = original
        db.commit()
    assert run["status"] == "awaiting_approval"


def test_redact_idempotent_and_long_tail_preserved():
    # Already-redacted values plus a benign tail are left alone, and
    # a long benign tail after a strong label survives phrase
    # redaction (only phrase-sized words are consumed).
    for raw in (
        "api_key=[redacted] and then benign text",
        "password: [redacted] benign tail",
        'api_key="[redacted]" other=1',
        "monkey=banana tokenizer=bert shipping=fast",
    ):
        assert ar.redact(raw) == raw
    tail = "y" * 3000
    redacted = ar.redact(f"api_key=supersecret123 {tail}")
    assert "supersecret123" not in redacted
    assert tail in redacted
    assert ar.redact(redacted) == redacted


# MEDIUM-1 (security re-review): the bounded label regexes (at most 4
# prefix/suffix segments of at most 64 chars) must not become a coverage
# bound. A sensitive core inside a longer separated label redacts on
# every surface, while benign compounds stay byte-for-byte intact.
_LONG_LABELS = [
    "a_b_c_d_e_api_key",  # 5 prefix segments
    "api_key_a_b_c_d_e",  # 5 suffix segments
    "prod_eu_west_1_service_api_key",  # realistic 5-segment prefix
    "api_key_for_prod_service_eu_west",  # realistic 5-segment suffix
    "x" * 65 + "_api_key",  # 65-char prefix segment
    "api_key_" + "x" * 65,  # 65-char suffix segment
    "a_b_c_d_e_token_value",  # core is not the last segment
    "a-b-c-d-e-api-key",  # hyphen-separated 5-segment prefix
]


@pytest.mark.parametrize("label", _LONG_LABELS)
def test_redact_long_label_every_surface(label):
    surfaces = [
        f"{label}=supersecret123",
        f'{{"{label}": "supersecret123"}}',
        f"'{label}'='supersecret123'",
        f"the {label} is supersecret123",
        f"https://x.test/a?{label}=supersecret123&ok=1",
        f"{label}=correct horse supersecret123 staple",
    ]
    for raw in surfaces:
        redacted = ar.redact(raw)
        assert "supersecret123" not in redacted, (raw, redacted)
        assert "[redacted]" in redacted, (raw, redacted)
        assert ar.redact(redacted) == redacted, (raw, redacted)  # idempotent
    # Query redaction stops at the next parameter.
    assert ar.redact(f"https://x.test/a?{label}=supersecret123&ok=1").endswith("&ok=1")
    # Dict keys: anchored fullmatch must not leak long labels either.
    assert ar.redact_value({label: "supersecret123"}) == {label: "[redacted]"}
    # Already-redacted long labels are left alone (hash-binding inputs).
    assert ar.redact(f"{label}=[redacted] benign tail") == f"{label}=[redacted] benign tail"
    assert ar._contains_sensitive(f"the {label} for prod")


def test_redact_long_label_password_and_header_phrases():
    # Password-family values are phrases to end of line even when the
    # label carries more than 4 prefix segments.
    redacted = ar.redact("a_b_c_d_e_password=correct horse supersecret123")
    assert "supersecret123" not in redacted
    assert "correct" not in redacted
    redacted = ar.redact("the a_b_c_d_e_password is correct horse supersecret123")
    assert "supersecret123" not in redacted
    # Authorization/cookie headers redact the whole line even with a
    # long separated prefix.
    redacted = ar.redact("a_b_c_d_e_cookie: session=supersecret123; theme=dark")
    assert "supersecret123" not in redacted
    assert "theme" not in redacted
    redacted = ar.redact("a_b_c_d_e_authorization: Digest response=supersecret123")
    assert "supersecret123" not in redacted
    # Dot-separated segments and a trailing separator before the
    # delimiter are the same label shape; so is a non-English
    # password segment behind a long prefix.
    for raw in (
        "a.b.c.d.e.token.value=supersecret123",
        "prod.eu.west.1.service.api.key=supersecret123",
        "a_b_c_d_e_api_key-=supersecret123",
        "a_b_c_d_e_пароль=supersecret123",
    ):
        redacted = ar.redact(raw)
        assert "supersecret123" not in redacted, (raw, redacted)


def test_redact_long_camel_label_and_benign_compounds():
    for raw in (
        "a" * 65 + "ApiKey=supersecret123",  # 65-char camel prefix segment
        "apiKey" + "A" + "b" * 64 + "=supersecret123",  # 65-char camel suffix
        "myKey=supersecret123",
        "mySession=supersecret123",
    ):
        redacted = ar.redact(raw)
        assert "supersecret123" not in redacted, (raw, redacted)
    benign = (
        "monkey=banana tokenizer=bert reserve_tokens=12 secretary=ann "
        "keynote=talk author=eban shipping=fast passwordless=enabled"
    )
    assert ar.redact(benign) == benign
    assert not ar._contains_sensitive(benign)
    assert ar.redact_value({"reserve_tokens": 12, "monkey": "banana", "tokenizer": "bert"}) == {
        "reserve_tokens": 12,
        "monkey": "banana",
        "tokenizer": "bert",
    }


@pytest.mark.parametrize(
    "raw",
    [
        "a-" * 20000,  # 40000 chars, hyphen-dense
        "a_" * 20000,  # 40000 chars, underscore-dense
        "token-" * 6666,  # core-segment-dense, no delimiter
        "api_key-" * 5000,
        "a_b_c_d_e_api_key-" * 2222,  # long-label-dense, no delimiter
        "a." * 20000,  # 40000 chars, dot-dense
    ],
)
def test_redact_separator_dense_40k_is_linear(raw):
    # Same linearity guard as the 8000-char cases at 40000 chars.
    # sanitize() truncates the output, so assert on the prefix.
    start = time.monotonic()
    redacted = ar.redact(raw)
    assert time.monotonic() - start < 1.0
    assert redacted == raw[: len(redacted)]
    assert "[redacted]" not in redacted


def test_redact_repeated_begin_private_key_is_linear():
    # LOW-1: many BEGIN headers with no END must not rescan the tail
    # per header (was quadratic: ~0.39s at 41k chars, seconds here).
    raw = "-----BEGIN PRIVATE KEY-----\n" * 4000
    start = time.monotonic()
    assert ar.redact(raw) == "[redacted-private-key]"
    assert time.monotonic() - start < 1.0
    # Complete block, benign text, then a truncated block.
    raw = (
        "-----BEGIN RSA PRIVATE KEY-----\nsupersecret123\n"
        "-----END RSA PRIVATE KEY-----\nkeep me\n"
        "-----BEGIN PRIVATE KEY-----\nsupersecret123"
    )
    redacted = ar.redact(raw)
    assert "supersecret123" not in redacted
    assert "keep me" in redacted
    assert ar.redact(redacted) == redacted
    # Non-private-key PEM blocks are not key material.
    cert = "-----BEGIN CERTIFICATE-----\nabc123\n-----END CERTIFICATE-----"
    assert ar.redact(cert) == cert


def test_audit3_dispatched_failure_never_falls_back_to_second_provider(client, monkeypatch):
    create_external(client, name="ext-a", cost=1.0)
    create_external(client, name="ext-b", cost=2.0)
    disable_mock(client)
    transport = install_transport(
        monkeypatch,
        [(500, b"{}", {"content-type": "application/json"})],
    )
    run = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": "plan", "classification": "internal"},
        headers=HO,
    )
    assert run.json()["status"] == "failed"
    # Exactly one dispatch total: a dispatched failure is neither retried
    # on ext-a nor failed over to ext-b, because the prompt may already
    # have been billed once and must not be silently sent again.
    assert len(transport.calls) == 1
    assert run.json()["provider"] == "ext-a"
    assert run.json()["cost_actual"] is None
    assert run.json()["cost_reserved"] > 0


def test_audit3_dns_resolution_is_bounded(monkeypatch):
    import time as _time

    def hanging_dns(*args, **kwargs):
        _time.sleep(30)
        return []

    monkeypatch.setattr(socket, "getaddrinfo", hanging_dns)
    monkeypatch.setattr(ar, "DNS_TIMEOUT_SECONDS", 0.2)
    start = _time.monotonic()
    with pytest.raises(socket.gaierror):
        ar._resolve_host("provider.example", 443)
    assert _time.monotonic() - start < 5


def test_audit3_max_steps_one_tool_never_requests_approval(client):
    agents = client.get("/api/v1/agents", headers=H).json()["items"]
    dev = [a for a in agents if a["role"] == "backend_developer"][0]
    updated = client.post(
        "/api/v1/agents",
        json={"role": "backend_developer", "max_steps": 1, "budget_units": 100.0},
        headers=HO,
    )
    assert updated.status_code in (200, 201), updated.text
    run = client.post(
        "/api/v1/agent-runs",
        json={"role": "backend_developer", "input_text": "TOOL:artifact_write now"},
        headers=H,
    )
    assert run.json()["status"] == "failed"
    assert run.json()["error_class"] == "max_steps_exceeded"
    assert run.json()["pending_approval_id"] is None
    assert dev["role"] == "backend_developer"


def test_audit3_approved_unknown_cost_resume_completes(client):
    run = _awaiting_run_with_unknown_cost(client)
    approval_id = run["pending_approval_id"]
    approved = client.post(
        f"/api/v1/agent-runs/{run['id']}/approvals/{approval_id}/approve",
        json={},
        headers=HO,
    )
    assert approved.status_code == 200, approved.text
    resumed = client.post(
        f"/api/v1/agent-runs/{run['id']}/resume",
        json={"approval_id": approval_id},
        headers=H,
    )
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["status"] == "succeeded"
    assert resumed.json()["cost_actual"] is None  # unknown stays unknown


def test_audit3_resume_reclassifies_edited_task(client, monkeypatch):
    project = client.post("/api/v1/projects", json={"name": "P"}, headers=H).json()
    task = client.post(
        f"/api/v1/projects/{project['id']}/tasks",
        json={"title": "plain task"},
        headers=H,
    ).json()
    run = client.post(
        "/api/v1/agent-runs",
        json={
            "role": "backend_developer",
            "input_text": "TOOL:artifact_write now",
            "task_id": task["id"],
        },
        headers=H,
    ).json()
    assert run["status"] == "awaiting_approval"
    assert run["classification"] == "internal"
    # Edit the task during the approval wait to carry a secret marker.
    with db_session(client) as db:
        from app.control_plane import Task

        row = db.get(Task, task["id"])
        row.description = "api_key=<redacted>"
        db.commit()
    approval_id = run["pending_approval_id"]
    assert (
        client.post(
            f"/api/v1/agent-runs/{run['id']}/approvals/{approval_id}/approve",
            json={},
            headers=HO,
        ).status_code
        == 200
    )
    resumed = client.post(
        f"/api/v1/agent-runs/{run['id']}/resume",
        json={"approval_id": approval_id},
        headers=H,
    )
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["classification"] == "private"


def test_audit3_list_runs_limit_validated_and_bounded(client):
    for index in range(3):
        client.post(
            "/api/v1/agent-runs",
            json={"role": "ceo", "input_text": f"plan {index}"},
            headers=H,
        )
    page = client.get("/api/v1/agent-runs?limit=2", headers=H)
    assert page.status_code == 200
    assert len(page.json()["items"]) == 2
    assert client.get("/api/v1/agent-runs?limit=0", headers=H).status_code == 422
    assert client.get("/api/v1/agent-runs?limit=101", headers=H).status_code == 422


def test_audit3_execution_slots_atomic_claim(client):
    with db_session(client) as db:
        tokens = [ar.ExecutionSlot(slot_id=i, token=f"t{i}") for i in range(1, 5)]
        db.add_all(tokens)
        db.commit()
    # All four slots held: a new run is refused with 429, not queued
    # past the cap.
    refused = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": "plan"},
        headers=H,
    )
    assert refused.status_code == 429


def test_audit3_agent_table_checks_reject_tampering(client):
    from sqlalchemy.exc import IntegrityError as SAIntegrityError

    run = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": "plan"},
        headers=H,
    ).json()
    with db_session(client) as db:
        with pytest.raises(SAIntegrityError):
            db.execute(
                update(ar.AgentRun)
                .where(ar.AgentRun.id == run["id"])
                .values(classification="secret")
            )
            db.commit()
        db.rollback()
        with pytest.raises(SAIntegrityError):
            db.execute(
                update(ar.AgentRun).where(ar.AgentRun.id == run["id"]).values(cost_actual=-5.0)
            )
            db.commit()
        db.rollback()


def test_audit3_truncated_provider_response_not_success(client, monkeypatch):
    create_external(client)
    disable_mock(client)
    body = json.dumps(
        {
            "choices": [{"message": {"content": "partial"}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 6, "completion_tokens": 4, "total_tokens": 10},
        }
    ).encode()
    install_transport(monkeypatch, [(200, body, {"content-type": "application/json"})])
    run = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": "plan", "classification": "internal"},
        headers=HO,
    )
    assert run.json()["status"] == "failed"
    assert run.json()["error_class"] == "provider_truncated"


# ---- Checkpoint A: cancellation vs in-flight dispatch -----------------------
#
# Adversarial, deterministic scenarios with a controlled fake HTTP
# transport / fake DNS. The create-run request executes synchronously, so
# it runs on a thread while the test cancels from another request and
# only then releases the blocked provider. Every scenario asserts run
# state, step state, reservation, actual cost, and audit -- not just
# HTTP status codes.


def _wait_for(predicate, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("condition not met within timeout")


def _run_ids(client):
    with db_session(client) as db:
        return {row.id for row in db.scalars(ar.select(ar.AgentRun)).all()}


def _new_run_id(client, before):
    return _wait_for(lambda: (_run_ids(client) - before) or None).pop()


def _audit_events(client, run_id):
    with db_session(client) as db:
        rows = db.scalars(
            ar.select(Audit).where(Audit.entity_id == run_id).order_by(Audit.seq)
        ).all()
        return [(row.event_type, row.detail or {}) for row in rows]


def _event_names(client, run_id):
    return [name for name, _detail in _audit_events(client, run_id)]


def _start_run(client, body, headers):
    pool = ThreadPoolExecutor(max_workers=1)
    future = pool.submit(client.post, "/api/v1/agent-runs", json=body, headers=headers)
    return pool, future


def _blocking_transport(entered, release, outcome):
    calls = []

    def transport(validated, path, payload, headers, timeout):
        calls.append({"validated": validated, "path": path, "payload": payload})
        entered.set()
        assert release.wait(15), "transport never released by test"
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    return transport, calls


def _public_dns(hostname, port, *args, **kwargs):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, port))]


def _model_steps(detail):
    return [s for s in detail["steps"] if s["kind"] == "model"]


def test_checkpoint_a_cancel_before_dns_completes_never_dispatches(client, monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", _public_dns)
    create_external(client, cost=1.0, base_url="https://provider.example/v1")
    disable_mock(client)
    dns_entered, dns_release = threading.Event(), threading.Event()

    def blocking_dns(hostname, port, *args, **kwargs):
        dns_entered.set()
        assert dns_release.wait(15)
        return _public_dns(hostname, port)

    monkeypatch.setattr(socket, "getaddrinfo", blocking_dns)
    transport = install_transport(monkeypatch)
    before = _run_ids(client)
    pool, future = _start_run(
        client, {"role": "ceo", "input_text": "plan", "classification": "internal"}, HO
    )
    try:
        assert dns_entered.wait(15)
        rid = _new_run_id(client, before)
        cancelled = client.post(f"/api/v1/agent-runs/{rid}/cancel", headers=HO).json()
        # Pending, not terminal: the attempt holds a reservation and DNS
        # has not finished, so cancellation cannot claim completion yet.
        assert cancelled["status"] == "cancelling"
        assert cancelled["cancellation_pending"] is True
        assert cancelled["cost_reserved"] > 0
        assert cancelled["cost_complete"] is False
        again = client.post(f"/api/v1/agent-runs/{rid}/cancel", headers=HO).json()
        assert again["status"] == "cancelling"  # idempotent, no duplicate audit
    finally:
        dns_release.set()
    run = future.result(timeout=15).json()
    pool.shutdown()
    assert run["status"] == "cancelled"
    assert run["output_text"] == ""
    assert run["cost_actual"] == 0.0 and run["cost_reserved"] == 0.0
    assert run["cost_complete"] is True
    assert transport.calls == []  # provably never dispatched
    detail = client.get(f"/api/v1/agent-runs/{rid}", headers=HO).json()
    step = _model_steps(detail)[0]
    assert step["status"] == "failed"
    assert step["detail"]["dispatch_state"] == "not_dispatched"
    assert step["detail"]["cost_kind"] == "not_dispatched"
    assert step["detail"]["cost"] == 0.0
    assert step["detail"]["cancellation_requested"] is True
    events = _audit_events(client, rid)
    names = [name for name, _ in events]
    assert names.count("AgentRunCancellationRequested") == 1
    assert names.count("AgentRunCancelled") == 1
    assert names.index("AgentRunCancellationRequested") < names.index("AgentModelSettled")
    assert names.index("AgentModelSettled") < names.index("AgentRunCancelled")
    settled = dict(events)["AgentModelSettled"]
    assert settled["dispatch_state"] == "not_dispatched"
    assert float(settled["reserved_released"]) > 0
    assert float(settled["reserved_retained"]) == 0.0
    assert dict(events)["AgentRunCancelled"]["cost_complete"] == "True"


def test_checkpoint_a_cancel_after_dns_before_dispatch_never_dispatches(client, monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", _public_dns)
    create_external(client, cost=1.0, base_url="https://provider.example/v1")
    disable_mock(client)
    dns_done = threading.Event()

    def dns(hostname, port, *args, **kwargs):
        dns_done.set()
        return _public_dns(hostname, port)

    monkeypatch.setattr(socket, "getaddrinfo", dns)
    # Block after DNS/validation, before the dispatch claim: the first
    # kind-validation that observes a reserved step is the call-time one.
    entered, release = threading.Event(), threading.Event()
    original_validate_kind = ar._validate_provider_kind
    blocked = {"done": False}

    def blocking_validate_kind(kind, validated, api_key_env, external_flag):
        if not blocked["done"]:
            with db_session(client) as db:
                reserved = db.scalar(
                    ar.select(ar.AgentStep).where(ar.AgentStep.status == "reserved")
                )
            if reserved is not None:
                blocked["done"] = True
                entered.set()
                assert release.wait(15)
        return original_validate_kind(kind, validated, api_key_env, external_flag)

    monkeypatch.setattr(ar, "_validate_provider_kind", blocking_validate_kind)
    transport = install_transport(monkeypatch)
    before = _run_ids(client)
    pool, future = _start_run(
        client, {"role": "ceo", "input_text": "plan", "classification": "internal"}, HO
    )
    try:
        assert entered.wait(15)
        assert dns_done.is_set()  # DNS completed; dispatch has not happened
        rid = _new_run_id(client, before)
        cancelled = client.post(f"/api/v1/agent-runs/{rid}/cancel", headers=HO).json()
        assert cancelled["status"] == "cancelling"
        assert cancelled["cost_reserved"] > 0
    finally:
        release.set()
    run = future.result(timeout=15).json()
    pool.shutdown()
    assert run["status"] == "cancelled"
    assert run["cost_actual"] == 0.0 and run["cost_reserved"] == 0.0
    assert run["cost_complete"] is True
    assert transport.calls == []
    detail = client.get(f"/api/v1/agent-runs/{rid}", headers=HO).json()
    step = _model_steps(detail)[0]
    assert step["status"] == "failed"
    assert step["detail"]["dispatch_state"] == "not_dispatched"
    assert step["detail"]["cost"] == 0.0
    assert _event_names(client, rid).count("AgentRunCancelled") == 1


def test_checkpoint_a_cancel_in_flight_success_settles_exact_cost(client, monkeypatch):
    create_external(client, cost=2.0)
    disable_mock(client)
    entered, release = threading.Event(), threading.Event()
    transport, calls = _blocking_transport(
        entered, release, (200, openai_body(usage=10), {"content-type": "application/json"})
    )
    monkeypatch.setattr(ar, "_http_transport", transport)
    monkeypatch.setenv("AGENTORIA_PROVIDER_EXT_KEY", "provider-key-for-test")
    before = _run_ids(client)
    pool, future = _start_run(
        client, {"role": "ceo", "input_text": "plan", "classification": "internal"}, HO
    )
    try:
        assert entered.wait(15)
        rid = _new_run_id(client, before)
        with db_session(client) as db:
            step = db.scalar(ar.select(ar.AgentStep).where(ar.AgentStep.run_id == rid))
            assert step.status == "dispatched"
            assert step.detail["dispatch_state"] == "dispatch_in_progress"
            reserve = step.detail["reserved"]
        cancelled = client.post(f"/api/v1/agent-runs/{rid}/cancel", headers=HO).json()
        assert cancelled["status"] == "cancelling"
        assert cancelled["cancellation_pending"] is True
        assert cancelled["cost_reserved"] == reserve
        assert cancelled["cost_complete"] is False
    finally:
        release.set()
    run = future.result(timeout=15).json()
    pool.shutdown()
    # The response arrived after cancellation: it settles exactly
    # (10 tokens at 2.0/1k = 0.02) and only then is the run cancelled.
    assert run["status"] == "cancelled"
    assert run["output_text"] == ""  # result discarded, cost not discarded
    assert run["cost_actual"] == pytest.approx(0.02)
    assert run["cost_reserved"] == 0.0
    assert run["cost_complete"] is True
    assert len(calls) == 1
    detail = client.get(f"/api/v1/agent-runs/{rid}", headers=HO).json()
    step = _model_steps(detail)[0]
    assert step["status"] == "completed"
    assert step["detail"]["dispatch_state"] == "dispatched_settled"
    assert step["detail"]["cost_kind"] == "actual"
    assert step["detail"]["cost"] == pytest.approx(0.02)
    assert step["detail"]["settled_after_cancellation"] is True
    events = _audit_events(client, rid)
    names = [name for name, _ in events]
    assert names.index("AgentRunCancellationRequested") < names.index("AgentModelSettled")
    assert names.index("AgentModelSettled") < names.index("AgentRunCancelled")
    settled = dict(events)["AgentModelSettled"]
    assert float(settled["cost"]) == pytest.approx(0.02)
    assert settled["cancellation_requested"] == "True"
    assert float(dict(events)["AgentRunCancelled"]["cost_actual"]) == pytest.approx(0.02)
    # Terminal cancel is idempotent and adds no second cancellation audit.
    again = client.post(f"/api/v1/agent-runs/{rid}/cancel", headers=HO).json()
    assert again["status"] == "cancelled"
    assert _event_names(client, rid).count("AgentRunCancelled") == 1


@pytest.mark.parametrize(
    "outcome,dispatch_state,error_class",
    [
        (
            (500, b"{}", {"content-type": "application/json"}),
            "dispatched_failed",
            "provider_http_500",
        ),
        (
            ar.ProviderError("provider_unavailable", outcome="dispatched_unknown"),
            "dispatched_unknown",
            "provider_unavailable",
        ),
        (
            (
                200,
                json.dumps({"choices": [{"message": {"content": "hi"}}]}).encode(),
                {"content-type": "application/json"},
            ),
            "dispatched_unknown",
            "usage_unknown",
        ),
    ],
    ids=["dispatched_failure", "connection_loss_unknown", "missing_usage_paid"],
)
def test_checkpoint_a_cancel_in_flight_unsettled_cost_stays_unknown(
    client, monkeypatch, outcome, dispatch_state, error_class
):
    create_external(client, cost=1.0)
    disable_mock(client)
    entered, release = threading.Event(), threading.Event()
    transport, calls = _blocking_transport(entered, release, outcome)
    monkeypatch.setattr(ar, "_http_transport", transport)
    monkeypatch.setenv("AGENTORIA_PROVIDER_EXT_KEY", "provider-key-for-test")
    before = _run_ids(client)
    pool, future = _start_run(
        client, {"role": "ceo", "input_text": "plan", "classification": "internal"}, HO
    )
    try:
        assert entered.wait(15)
        rid = _new_run_id(client, before)
        cancelled = client.post(f"/api/v1/agent-runs/{rid}/cancel", headers=HO).json()
        assert cancelled["status"] == "cancelling"
    finally:
        release.set()
    run = future.result(timeout=15).json()
    pool.shutdown()
    # Cancelled, but never claiming the dispatched attempt was free:
    # actual stays unknown and the reservation exposure is retained.
    assert run["status"] == "cancelled"
    assert run["cost_actual"] is None
    assert run["cost_reserved"] > 0
    assert run["cost_complete"] is False
    assert len(calls) == 1  # no retry/fallback repeats a dispatched request
    detail = client.get(f"/api/v1/agent-runs/{rid}", headers=HO).json()
    step = _model_steps(detail)[0]
    assert step["status"] == "failed"
    assert step["detail"]["dispatch_state"] == dispatch_state
    assert step["detail"]["cost_kind"] == "reserved_unsettled"
    assert step["detail"]["cost"] is None
    assert step["detail"]["error_class"] == error_class
    assert step["detail"]["settled_after_cancellation"] is True
    assert detail["cost_reserved"] == step["detail"]["reserved"]
    events = _audit_events(client, rid)
    settled = dict(events)["AgentModelSettled"]
    assert settled["dispatch_state"] == dispatch_state
    assert float(settled["reserved_retained"]) == step["detail"]["reserved"]
    assert settled["cost_actual"] == "None"
    final = dict(events)["AgentRunCancelled"]
    assert final["cost_actual"] == "None" and final["cost_complete"] == "False"


def test_checkpoint_a_late_settlement_after_recovery_is_idempotent(client, monkeypatch):
    create_external(client, cost=1.0)
    disable_mock(client)
    entered, release = threading.Event(), threading.Event()
    transport, _calls = _blocking_transport(
        entered, release, (200, openai_body(usage=10), {"content-type": "application/json"})
    )
    monkeypatch.setattr(ar, "_http_transport", transport)
    monkeypatch.setenv("AGENTORIA_PROVIDER_EXT_KEY", "provider-key-for-test")
    before = _run_ids(client)
    pool, future = _start_run(
        client, {"role": "ceo", "input_text": "plan", "classification": "internal"}, HO
    )
    try:
        assert entered.wait(15)
        rid = _new_run_id(client, before)
        assert client.post(f"/api/v1/agent-runs/{rid}/cancel", headers=HO).json()["status"] == (
            "cancelling"
        )
        # Executor is presumed dead (shutdown): stale cancelling run is
        # recovered as interrupted/unknown, never finalized as cancelled.
        stale = datetime.now(UTC) - timedelta(seconds=ar.STALE_RUN_SECONDS + 60)
        with db_session(client) as db:
            db.execute(update(ar.AgentRun).where(ar.AgentRun.id == rid).values(created_at=stale))
            db.execute(
                update(ar.AgentStep).where(ar.AgentStep.run_id == rid).values(created_at=stale)
            )
            db.commit()
        recovered = client.post("/api/v1/agent-runs/recover", headers=HO).json()
        assert recovered["recovered"] == [rid]
        detail = client.get(f"/api/v1/agent-runs/{rid}", headers=HO).json()
        assert detail["status"] == "interrupted"
        assert detail["cost_actual"] is None and detail["cost_reserved"] > 0
        assert detail["cost_complete"] is False
        step = _model_steps(detail)[0]
        assert step["status"] == "interrupted"
        assert step["detail"]["dispatch_state"] == "dispatched_unknown"
        reserved_before = detail["cost_reserved"]
    finally:
        release.set()
    run = future.result(timeout=15).json()
    pool.shutdown()
    # The late known response must not rewrite the recovered attempt or
    # re-apply accounting; it is audited as an ignored late settlement.
    assert run["status"] == "interrupted"
    assert run["cost_actual"] is None
    assert run["cost_reserved"] == reserved_before
    detail = client.get(f"/api/v1/agent-runs/{rid}", headers=HO).json()
    step = _model_steps(detail)[0]
    assert step["status"] == "interrupted" and step["detail"]["cost"] is None
    events = _audit_events(client, rid)
    names = [name for name, _ in events]
    assert "AgentModelSettled" not in names
    assert names.count("AgentRunRecovered") == 1
    assert dict(events)["AgentRunRecovered"]["was_cancelling"] == "True"
    ignored = dict(events)["AgentModelSettlementIgnored"]
    assert float(ignored["late_cost"]) == pytest.approx(0.01)
    assert ignored["recorded_cost"] == "None"


def test_checkpoint_a_concurrent_cancel_and_completion_never_diverges(client, monkeypatch):
    create_external(client, cost=1.0)
    disable_mock(client)
    monkeypatch.setenv("AGENTORIA_PROVIDER_EXT_KEY", "provider-key-for-test")
    for _ in range(5):
        entered, release = threading.Event(), threading.Event()
        transport, calls = _blocking_transport(
            entered, release, (200, openai_body(usage=10), {"content-type": "application/json"})
        )
        monkeypatch.setattr(ar, "_http_transport", transport)
        before = _run_ids(client)
        pool, future = _start_run(
            client, {"role": "ceo", "input_text": "plan", "classification": "internal"}, HO
        )
        assert entered.wait(15)
        rid = _new_run_id(client, before)
        barrier = threading.Barrier(2)
        cancel_pool = ThreadPoolExecutor(max_workers=1)

        def cancel():
            barrier.wait(15)
            return client.post(f"/api/v1/agent-runs/{rid}/cancel", headers=HO).json()

        cancel_future = cancel_pool.submit(cancel)
        barrier.wait(15)
        release.set()  # completion and cancellation race from here
        cancel_future.result(timeout=15)
        cancel_pool.shutdown()
        run = future.result(timeout=15).json()
        pool.shutdown()
        assert len(calls) == 1
        assert run["status"] in ("succeeded", "cancelled")
        # Whichever side won, step cost and run accounting agree exactly.
        assert run["cost_actual"] == pytest.approx(0.01)
        assert run["cost_reserved"] == 0.0
        assert run["cost_complete"] is True
        detail = client.get(f"/api/v1/agent-runs/{rid}", headers=HO).json()
        step = _model_steps(detail)[0]
        assert step["detail"]["dispatch_state"] == "dispatched_settled"
        assert step["detail"]["cost"] == pytest.approx(run["cost_actual"])
        names = _event_names(client, rid)
        assert names.count("AgentModelSettled") == 1
        assert names.count("AgentRunSucceeded") + names.count("AgentRunCancelled") == 1
        if run["status"] == "cancelled":
            assert run["output_text"] == ""
        else:
            assert run["output_text"] == "external answer"


def test_checkpoint_a_not_dispatched_retry_releases_first_reservation(client, monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", _public_dns)
    create_external(client, cost=1.0, base_url="https://provider.example/v1")
    disable_mock(client)
    dns_calls = {"n": 0}
    lock = threading.Lock()

    def flaky_dns(hostname, port, *args, **kwargs):
        with lock:
            dns_calls["n"] += 1
            first = dns_calls["n"] == 1
        if first:
            raise socket.gaierror("temporary failure")
        return _public_dns(hostname, port)

    monkeypatch.setattr(socket, "getaddrinfo", flaky_dns)
    transport = install_transport(
        monkeypatch, [(200, openai_body(usage=10), {"content-type": "application/json"})]
    )
    run = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": "plan", "classification": "internal"},
        headers=HO,
    ).json()
    # DNS failure is provably undispatched: retry is safe, its reservation
    # is released, and the second attempt settles exactly.
    assert run["status"] == "succeeded"
    assert len(transport.calls) == 1
    assert run["cost_actual"] == pytest.approx(0.01)
    assert run["cost_reserved"] == 0.0 and run["cost_complete"] is True
    detail = client.get(f"/api/v1/agent-runs/{run['id']}", headers=HO).json()
    steps = _model_steps(detail)
    assert [s["status"] for s in steps] == ["failed", "completed"]
    assert steps[0]["detail"]["dispatch_state"] == "not_dispatched"
    assert steps[0]["detail"]["cost"] == 0.0
    assert steps[1]["detail"]["dispatch_state"] == "dispatched_settled"
    settled = [d for n, d in _audit_events(client, run["id"]) if n == "AgentModelSettled"]
    assert [s["dispatch_state"] for s in settled] == ["not_dispatched", "dispatched_settled"]


def test_checkpoint_a_real_transport_dispatch_classification(monkeypatch):
    validated = ar.ValidatedURL(
        scheme="https",
        hostname="provider.example",
        port=443,
        path="/v1",
        external=True,
        loopback=False,
        addresses=(PUBLIC_IP,),
    )

    class FakeSock:
        def settimeout(self, _value):
            pass

    def make_conn(connect_error=None, response_error=None):
        class FakeConn:
            def __init__(self, *args, **kwargs):
                self.sock = None

            def connect(self):
                if connect_error is not None:
                    raise connect_error
                self.sock = FakeSock()

            def request(self, *args, **kwargs):
                pass

            def getresponse(self):
                raise response_error

            def close(self):
                pass

        return FakeConn

    # Connect failure before any request bytes: provably not dispatched.
    monkeypatch.setattr(ar, "_PinnedHTTPSConnection", make_conn(connect_error=OSError("refused")))
    with pytest.raises(ar.ProviderError) as exc:
        ar._http_transport(validated, "/v1/chat/completions", {}, {}, 5.0)
    assert exc.value.outcome == "not_dispatched" and exc.value.retryable is True
    assert exc.value.dispatched is False
    # Timeout after dispatch: unknown outcome, never zero/not-sent.
    monkeypatch.setattr(ar, "_PinnedHTTPSConnection", make_conn(response_error=TimeoutError()))
    with pytest.raises(ar.ProviderError) as exc:
        ar._http_transport(validated, "/v1/chat/completions", {}, {}, 5.0)
    assert exc.value.error_class == "provider_timeout"
    assert exc.value.outcome == "dispatched_unknown" and exc.value.dispatched is True
    # Connection loss while reading: dispatch uncertain => unknown.
    monkeypatch.setattr(
        ar, "_PinnedHTTPSConnection", make_conn(response_error=ConnectionResetError())
    )
    with pytest.raises(ar.ProviderError) as exc:
        ar._http_transport(validated, "/v1/chat/completions", {}, {}, 5.0)
    assert exc.value.outcome == "dispatched_unknown"


def test_checkpoint_a_timeout_after_dispatch_cancel_stays_unknown(client, monkeypatch):
    create_external(client, cost=1.0)
    disable_mock(client)
    entered, release = threading.Event(), threading.Event()

    class FakeSock:
        def settimeout(self, _value):
            pass

    class BlockingTimeoutConn:
        def __init__(self, *args, **kwargs):
            self.sock = None

        def connect(self):
            self.sock = FakeSock()

        def request(self, *args, **kwargs):
            pass

        def getresponse(self):
            entered.set()
            assert release.wait(15)
            raise TimeoutError()

        def close(self):
            pass

    monkeypatch.setattr(ar, "_PinnedHTTPSConnection", BlockingTimeoutConn)
    monkeypatch.setenv("AGENTORIA_PROVIDER_EXT_KEY", "provider-key-for-test")
    before = _run_ids(client)
    pool, future = _start_run(
        client, {"role": "ceo", "input_text": "plan", "classification": "internal"}, HO
    )
    try:
        assert entered.wait(15)
        rid = _new_run_id(client, before)
        assert client.post(f"/api/v1/agent-runs/{rid}/cancel", headers=HO).json()["status"] == (
            "cancelling"
        )
    finally:
        release.set()
    run = future.result(timeout=15).json()
    pool.shutdown()
    assert run["status"] == "cancelled"
    assert run["cost_actual"] is None and run["cost_reserved"] > 0
    assert run["cost_complete"] is False
    detail = client.get(f"/api/v1/agent-runs/{rid}", headers=HO).json()
    step = _model_steps(detail)[0]
    assert step["detail"]["dispatch_state"] == "dispatched_unknown"
    assert step["detail"]["error_class"] == "provider_timeout"
    assert detail["cost_reserved"] == step["detail"]["reserved"]


def test_checkpoint_a_recover_reserved_not_dispatched_releases(client):
    run = client.post(
        "/api/v1/agent-runs", json={"role": "qa_engineer", "input_text": "verify"}, headers=H
    ).json()
    stale = datetime.now(UTC) - timedelta(seconds=ar.STALE_RUN_SECONDS + 60)
    with db_session(client) as db:
        db.execute(
            update(ar.AgentRun)
            .where(ar.AgentRun.id == run["id"])
            .values(
                status="running",
                version=ar.AgentRun.version + 1,
                cost_actual=0.5,
                cost_reserved=1.25,
                created_at=stale,
            )
        )
        db.add(
            ar.AgentStep(
                run_id=run["id"],
                step_number=99,
                kind="model",
                name="ext",
                status="reserved",
                detail={
                    "reserved": 1.25,
                    "dispatch_state": "not_dispatched",
                    "cost_kind": "reserved",
                    "cost": None,
                },
                created_at=stale,
            )
        )
        db.execute(
            update(ar.AgentStep).where(ar.AgentStep.run_id == run["id"]).values(created_at=stale)
        )
        db.commit()
    assert client.post("/api/v1/agent-runs/recover", headers=HO).json()["recovered"] == [run["id"]]
    detail = client.get(f"/api/v1/agent-runs/{run['id']}", headers=H).json()
    # Shutdown before the dispatch claim: provably never dispatched (and
    # the claim gate proves it never will be), so the reservation is
    # released and the known actual is preserved, not nulled.
    assert detail["status"] == "interrupted"
    assert detail["cost_actual"] == 0.5
    assert detail["cost_reserved"] == 0.0
    assert detail["cost_complete"] is True
    step = [s for s in detail["steps"] if s["step_number"] == 99][0]
    assert step["status"] == "interrupted"
    assert step["detail"]["dispatch_state"] == "not_dispatched"
    assert step["detail"]["cost"] == 0.0
    recovered = dict(_audit_events(client, run["id"]))["AgentRunRecovered"]
    assert float(recovered["reserved_released"]) == 1.25
    assert recovered["cost_unknown"] == "False"


def test_checkpoint_a_cancel_after_settled_step_preserves_accounting(client, monkeypatch):
    original = ar._mock_complete
    entered, release = threading.Event(), threading.Event()
    calls = {"n": 0}

    def blocking_second(provider_config, prompt):
        calls["n"] += 1
        if calls["n"] == 2:
            entered.set()
            assert release.wait(15)
        return original(provider_config, prompt)

    monkeypatch.setattr(ar, "_mock_complete", blocking_second)
    before = _run_ids(client)
    pool, future = _start_run(
        client, {"role": "backend_developer", "input_text": "TOOL:echo now"}, H
    )
    try:
        assert entered.wait(15)
        rid = _new_run_id(client, before)
        cancelled = client.post(f"/api/v1/agent-runs/{rid}/cancel", headers=H).json()
        assert cancelled["status"] == "cancelling"
    finally:
        release.set()
    run = future.result(timeout=15).json()
    pool.shutdown()
    assert run["status"] == "cancelled"
    assert run["output_text"] == ""
    assert run["cost_actual"] == 0.0 and run["cost_reserved"] == 0.0
    assert run["cost_complete"] is True
    detail = client.get(f"/api/v1/agent-runs/{rid}", headers=H).json()
    steps = _model_steps(detail)
    assert [s["status"] for s in steps] == ["completed", "completed"]
    assert steps[0]["detail"]["settled_after_cancellation"] is False
    assert steps[1]["detail"]["settled_after_cancellation"] is True
    assert steps[1]["detail"]["dispatch_state"] == "dispatched_settled"
    assert [s for s in detail["steps"] if s["kind"] == "tool"][0]["status"] == "completed"


def test_checkpoint_a_unexpected_transport_error_settles_unknown(client, monkeypatch):
    create_external(client, cost=1.0)
    disable_mock(client)

    def exploding_transport(validated, path, payload, headers, timeout):
        raise RuntimeError("boom")

    monkeypatch.setattr(ar, "_http_transport", exploding_transport)
    monkeypatch.setenv("AGENTORIA_PROVIDER_EXT_KEY", "provider-key-for-test")
    run = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": "plan", "classification": "internal"},
        headers=HO,
    ).json()
    # Claim was taken before the failure: unknown, reservation retained,
    # never a dangling dispatched step or a silent zero.
    assert run["status"] == "failed"
    assert run["error_class"] == "provider_internal_error"
    assert run["cost_actual"] is None and run["cost_reserved"] > 0
    detail = client.get(f"/api/v1/agent-runs/{run['id']}", headers=HO).json()
    step = _model_steps(detail)[0]
    assert step["status"] == "failed"
    assert step["detail"]["dispatch_state"] == "dispatched_unknown"


def test_checkpoint_a_migration_0008_cancelling_and_dispatched(tmp_path):
    import sqlite3

    from alembic.config import Config

    from alembic import command

    url = f"sqlite:///{tmp_path}/mig8.db"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    conn = sqlite3.connect(tmp_path / "mig8.db")
    assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == (
        "0009_step_number_normalization"
    )
    conn.execute(
        "INSERT INTO agent_profiles (id, role, system_prompt, allowed_tools,"
        " max_steps, budget_units, enabled, created_at) VALUES"
        " ('a1', 'ceo', 'plan', '[]', 8, 100.0, 1, '2027-01-01 00:00:00')"
    )
    conn.execute(
        "INSERT INTO agent_runs (id, agent_id, task_id, status, classification,"
        " provider_name, model, input_text, output_text, steps_used,"
        " cost_reserved, cost_actual, error_class, idempotency_key, version,"
        " created_at, ended_at) VALUES ('r1', 'a1', NULL, 'cancelling',"
        " 'internal', 'ext', 'ext-1', 'plan', '', 1, 1.5, 0.0, '', NULL, 3,"
        " '2027-01-01 00:00:00', NULL)"
    )
    conn.execute(
        "INSERT INTO agent_steps (id, run_id, step_number, kind, name, status,"
        " detail, created_at) VALUES ('s1', 'r1', 1, 'model', 'ext',"
        " 'dispatched', '{}', '2027-01-01 00:00:00')"
    )
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE agent_runs SET status = 'bogus' WHERE id = 'r1'")
    conn.rollback()
    conn.close()
    # Downgrade records unproven rows honestly as interrupted/unknown.
    command.downgrade(cfg, "0007_agent_invariants_slots")
    conn = sqlite3.connect(tmp_path / "mig8.db")
    assert conn.execute(
        "SELECT status, cost_actual FROM agent_runs WHERE id = 'r1'"
    ).fetchone() == ("interrupted", None)
    assert conn.execute("SELECT status FROM agent_steps WHERE id = 's1'").fetchone()[0] == (
        "interrupted"
    )
    conn.close()
    command.upgrade(cfg, "head")


# -- Checkpoint B: authoritative exact-action approval detail -----------------


def _awaiting_approval(client):
    run = client.post(
        "/api/v1/agent-runs",
        json={"role": "backend_developer", "input_text": "TOOL:artifact_write now"},
        headers=H,
    ).json()
    assert run["status"] == "awaiting_approval", run
    return run, run["pending_approval_id"]


def test_approval_detail_exact_persisted_action_owner_only(client):
    run, approval_id = _awaiting_approval(client)
    url = f"/api/v1/agent-runs/{run['id']}/approvals/{approval_id}"
    # Owner-only: the service credential and anonymous callers get nothing.
    assert client.get(url, headers=H).status_code == 403
    assert client.get(url).status_code == 401
    detail = client.get(url, headers=HO)
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["run_id"] == run["id"]
    assert body["approval_id"] == approval_id
    assert body["agent_role"] == "backend_developer"
    assert body["requesting_actor"] == "service"
    assert body["tool"] == "artifact_write"
    assert body["normalized_input"] == {"name": "note.txt", "text": "agent note"}
    assert body["input_hash"] == ar._canonical_hash(
        {"tool": "artifact_write", "input": body["normalized_input"]}
    )
    assert body["action"] == f"agent.tool.artifact_write.{body['input_hash']}"
    assert body["run_status"] == "awaiting_approval"
    assert body["approval_status"] == "awaiting_approval"
    assert body["classification"] in ("public", "internal", "private")
    assert body["target_type"] == "agent_run" and body["target_id"] == run["id"]
    assert body["provider"] == "mock-local" and body["model"]
    assert body["expired"] is False and body["expires_at"]
    assert body["cost_reserved"] >= 0
    assert body["cost_unknown"] is (body["cost_actual"] is None)
    assert "artifact_write" in body["explanation"]
    assert "note.txt" in body["explanation"]


def test_approval_detail_wrong_run_or_approval_not_found(client):
    run, approval_id = _awaiting_approval(client)
    other, other_approval = _awaiting_approval(client)
    assert (
        client.get(f"/api/v1/agent-runs/nope/approvals/{approval_id}", headers=HO).status_code
        == 404
    )
    assert (
        client.get(f"/api/v1/agent-runs/{run['id']}/approvals/nope", headers=HO).status_code == 404
    )
    # A real approval bound to a different run is not this run's approval.
    cross = client.get(f"/api/v1/agent-runs/{run['id']}/approvals/{other_approval}", headers=HO)
    assert cross.status_code == 404
    assert other["id"] != run["id"]


def test_approval_detail_modified_input_or_missing_hash_conflicts(client):
    run, approval_id = _awaiting_approval(client)
    url = f"/api/v1/agent-runs/{run['id']}/approvals/{approval_id}"
    with db_session(client) as db:
        step = db.get(ar.AgentStep, approval_id)
        step.detail = {**step.detail, "input": {"name": "note.txt", "text": "tampered"}}
        db.commit()
    # Modified input cannot reuse the stored approval/hash.
    assert client.get(url, headers=HO).status_code == 409
    assert client.post(f"{url}/approve", json={}, headers=HO).status_code == 409
    with db_session(client) as db:
        step = db.get(ar.AgentStep, approval_id)
        detail = dict(step.detail)
        detail.pop("input_hash", None)
        step.detail = detail
        db.commit()
    assert client.get(url, headers=HO).status_code == 409


def test_approval_detail_expired_consumed_rejected_cancelled_states(client):
    # Expired: detail reports it truthfully and decide refuses.
    run, approval_id = _awaiting_approval(client)
    url = f"/api/v1/agent-runs/{run['id']}/approvals/{approval_id}"
    with db_session(client) as db:
        step = db.get(ar.AgentStep, approval_id)
        step.detail = {
            **step.detail,
            "expires_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
        }
        db.commit()
    body = client.get(url, headers=HO).json()
    assert body["expired"] is True
    assert client.post(f"{url}/approve", json={}, headers=HO).status_code == 409

    # Rejected: status reflected, duplicate decision refused, resume
    # terminates and the tool never executes.
    run, approval_id = _awaiting_approval(client)
    url = f"/api/v1/agent-runs/{run['id']}/approvals/{approval_id}"
    assert client.post(f"{url}/reject", json={}, headers=HO).status_code == 200
    assert client.get(url, headers=HO).json()["approval_status"] == "rejected_approval"
    assert client.post(f"{url}/approve", json={}, headers=HO).status_code == 409
    resumed = client.post(
        f"/api/v1/agent-runs/{run['id']}/resume",
        json={"approval_id": approval_id},
        headers=H,
    )
    assert resumed.json()["status"] == "failed"
    steps = client.get(f"/api/v1/agent-runs/{run['id']}", headers=H).json()["steps"]
    assert not [s for s in steps if s["kind"] == "tool" and s["status"] == "completed"], (
        "rejected tool must never execute"
    )

    # Consumed: after approve+resume the detail shows consumed and a
    # duplicate decision/resume cannot replay it.
    run, approval_id = _awaiting_approval(client)
    url = f"/api/v1/agent-runs/{run['id']}/approvals/{approval_id}"
    assert client.post(f"{url}/approve", json={}, headers=HO).status_code == 200
    assert client.get(url, headers=HO).json()["approval_status"] == "approved_approval"
    assert client.post(f"{url}/approve", json={}, headers=HO).status_code == 409
    resumed = client.post(
        f"/api/v1/agent-runs/{run['id']}/resume",
        json={"approval_id": approval_id},
        headers=H,
    )
    assert resumed.json()["status"] == "succeeded"
    assert client.get(url, headers=HO).json()["approval_status"] == "consumed_approval"
    assert client.post(f"{url}/reject", json={}, headers=HO).status_code == 409

    # Cancelled run: detail shows the terminal run/step state.
    run, approval_id = _awaiting_approval(client)
    url = f"/api/v1/agent-runs/{run['id']}/approvals/{approval_id}"
    cancelled = client.post(f"/api/v1/agent-runs/{run['id']}/cancel", headers=HO)
    assert cancelled.json()["status"] == "cancelled"
    body = client.get(url, headers=HO).json()
    assert body["run_status"] == "cancelled"
    assert body["approval_status"] == "cancelled_approval"
    assert client.post(f"{url}/approve", json={}, headers=HO).status_code == 409


def test_approval_detail_long_sensitive_input_redacted_not_truncated(client, monkeypatch):
    secret_text = "api_key=supersecretvalue123 " + "y" * 3000
    calls = {"count": 0}

    def sensitive_artifact(provider_config, prompt):
        calls["count"] += 1
        if calls["count"] == 1:
            return {
                "text": "",
                "tool": {
                    "name": "artifact_write",
                    "input": {"name": "big.txt", "text": secret_text},
                },
                "usage_tokens": 12,
            }
        return {"text": "done", "tool": None, "usage_tokens": 8}

    monkeypatch.setattr(ar, "_mock_complete", sensitive_artifact)
    run = client.post(
        "/api/v1/agent-runs",
        json={"role": "backend_developer", "input_text": "write it"},
        headers=H,
    ).json()
    assert run["status"] == "awaiting_approval", run
    approval_id = run["pending_approval_id"]
    body = client.get(f"/api/v1/agent-runs/{run['id']}/approvals/{approval_id}", headers=HO).json()
    shown = body["normalized_input"]["text"]
    assert "supersecretvalue123" not in shown
    assert "[redacted]" in shown
    # The essence/length of the long input survives; only display in the
    # native dialog is bounded, and the hash binds the full text.
    assert len(shown) > 3000
    assert body["input_hash"] == ar._canonical_hash(
        {"tool": "artifact_write", "input": body["normalized_input"]}
    )


# ---- Comprehensive adversarial review remediation (M1-M3) -------------------


def _slow_drip_server(mode):
    """Local provider server dripping one byte every 0.4s (M1).

    With a 2s transport timeout the old per-recv timeout returned
    after ~21s; the shared deadline must cut it at ~2s.
    """
    server = socket.socket()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    body = json.dumps(
        {"response": "hi", "done": True, "eval_count": 3, "prompt_eval_count": 4}
    ).encode()

    def serve():
        try:
            conn, _ = server.accept()
            with conn:
                conn.recv(65536)
                if mode == "body":
                    head = (
                        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                        b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n"
                    )
                    conn.sendall(head)
                    payload = body
                else:  # headers drip: status line/headers never complete
                    payload = (
                        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                        b"Content-Length: 2\r\n\r\n{}"
                    )
                for byte in payload:
                    try:
                        conn.sendall(bytes([byte]))
                    except OSError:
                        break
                    time.sleep(0.4)
        except OSError:
            pass
        finally:
            server.close()

    threading.Thread(target=serve, daemon=True).start()
    return port


@pytest.mark.parametrize("mode", ["body", "headers"])
def test_m1_slow_drip_transport_cut_at_deadline(mode):
    port = _slow_drip_server(mode)
    validated = ar.ValidatedURL(
        scheme="http",
        hostname="127.0.0.1",
        port=port,
        path="",
        external=False,
        loopback=True,
        addresses=("127.0.0.1",),
    )
    started = time.monotonic()
    with pytest.raises(ar.ProviderError) as exc:
        ar._http_transport(
            validated,
            "/api/generate",
            {"model": "m", "prompt": "hi"},
            {"Host": "127.0.0.1", "Content-Type": "application/json"},
            2.0,
        )
    elapsed = time.monotonic() - started
    # Cut at the 2s deadline, not after the ~21s drip completes.
    assert 1.8 <= elapsed < 4.0, elapsed
    assert exc.value.error_class == "provider_timeout"
    assert exc.value.outcome == "dispatched_unknown"
    assert exc.value.retryable is False


def test_m1_slow_drip_run_settles_unknown_not_zero(client, monkeypatch):
    port = _slow_drip_server("body")
    created = client.post(
        "/api/v1/providers",
        json={
            "name": "drip-ollama",
            "kind": "ollama",
            "model": "m",
            "base_url": f"http://127.0.0.1:{port}",
            "external": False,
        },
        headers=HO,
    )
    assert created.status_code == 201, created.text
    monkeypatch.setattr(ar, "STEP_TIMEOUT_SECONDS", 2.0)
    started = time.monotonic()
    run = client.post(
        "/api/v1/agent-runs",
        json={
            "role": "ceo",
            "input_text": "plan",
            "classification": "private",
            "provider_name": "drip-ollama",
        },
        headers=HO,
    ).json()
    elapsed = time.monotonic() - started
    assert elapsed < 6.0, elapsed
    assert run["status"] == "failed" and run["error_class"] == "provider_timeout"
    # No false settlement: the dispatched attempt stays unknown and
    # the run never claims a complete/zero cost.
    assert run["cost_actual"] is None and run["cost_complete"] is False
    detail = client.get(f"/api/v1/agent-runs/{run['id']}", headers=HO).json()
    step = _model_steps(detail)[0]
    assert step["detail"]["dispatch_state"] == "dispatched_unknown"
    assert step["detail"]["cost"] is None


def test_m2_gateway_deadline_shared_across_fallback_attempts(client, monkeypatch):
    create_external(client, name="ext-a", cost=1.0)
    create_external(client, name="ext-b", cost=2.0)
    disable_mock(client)
    timeouts = []

    def slow_undispatched(validated, path, payload, headers, timeout):
        timeouts.append(timeout)
        time.sleep(0.6)
        raise ar.ProviderError("provider_unavailable", retryable=True, outcome="not_dispatched")

    monkeypatch.setattr(ar, "_http_transport", slow_undispatched)
    monkeypatch.setenv("AGENTORIA_PROVIDER_EXT_KEY", "provider-key-for-test")
    started = time.monotonic()
    with db_session(client) as db:
        with pytest.raises(ar.ProviderError) as exc:
            ar.gateway_complete(db, "internal", "prompt", timeout=1.0)
    elapsed = time.monotonic() - started
    # One 1s step budget total: the second attempt only ever sees
    # the remaining ~0.4s, and no third attempt is reserved.
    assert exc.value.error_class == "run_deadline_exceeded"
    assert exc.value.outcome == "not_dispatched"
    assert len(timeouts) == 2
    assert timeouts[0] <= 1.0 and timeouts[1] < 0.55
    assert elapsed < 1.8, elapsed


def test_m2_dns_charged_against_step_deadline(monkeypatch):
    def hanging_dns(*args, **kwargs):
        time.sleep(5)
        return []

    monkeypatch.setattr(socket, "getaddrinfo", hanging_dns)
    started = time.monotonic()
    with pytest.raises(socket.gaierror):
        ar._resolve_host("provider.example", 443, timeout=0.3)
    assert time.monotonic() - started < 1.5


def test_m2_run_deadline_caps_step_and_settles_undispatched(client, monkeypatch):
    create_external(client, cost=1.0)
    disable_mock(client)

    def slow_undispatched(validated, path, payload, headers, timeout):
        time.sleep(0.6)
        raise ar.ProviderError("provider_unavailable", retryable=True, outcome="not_dispatched")

    monkeypatch.setattr(ar, "_http_transport", slow_undispatched)
    monkeypatch.setenv("AGENTORIA_PROVIDER_EXT_KEY", "provider-key-for-test")
    monkeypatch.setattr(ar, "MAX_RUN_SECONDS", 1.0)
    started = time.monotonic()
    run = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": "plan", "classification": "internal"},
        headers=HO,
    ).json()
    elapsed = time.monotonic() - started
    assert elapsed < 2.5, elapsed
    assert run["status"] == "failed" and run["error_class"] == "run_deadline_exceeded"
    # Every attempt was provably undispatched: reservations released,
    # known zero cost is honest here.
    assert run["cost_actual"] == 0.0 and run["cost_reserved"] == 0.0
    detail = client.get(f"/api/v1/agent-runs/{run['id']}", headers=HO).json()
    assert all(s["detail"]["dispatch_state"] == "not_dispatched" for s in _model_steps(detail))


def test_m2_slot_heartbeat_keeps_live_slot_and_recover_spares_live_run(client):
    stale = datetime.now(UTC) - timedelta(seconds=ar.STALE_RUN_SECONDS + 60)
    with db_session(client) as db:
        db.add(ar.ExecutionSlot(slot_id=1, token="live-slot-token", acquired_at=stale))
        db.commit()
        # Only the holder (token) can renew; renewal makes the slot
        # fresh so the stale-reclaim delete cannot steal it.
        assert ar._renew_execution_slot(db, "wrong-token") is False
        assert ar._renew_execution_slot(db, "live-slot-token") is True
        db.expire_all()
        slot = db.get(ar.ExecutionSlot, 1)
        assert slot is not None
        acquired = slot.acquired_at
        if acquired.tzinfo is None:
            acquired = acquired.replace(tzinfo=UTC)
        assert acquired > datetime.now(UTC) - timedelta(seconds=60)
    # A run created long ago but with a fresh step (live execution)
    # is never recovered as interrupted.
    run = client.post(
        "/api/v1/agent-runs", json={"role": "qa_engineer", "input_text": "verify"}, headers=H
    ).json()
    with db_session(client) as db:
        db.execute(
            update(ar.AgentRun)
            .where(ar.AgentRun.id == run["id"])
            .values(status="running", version=ar.AgentRun.version + 1, created_at=stale)
        )
        db.commit()
    assert client.post("/api/v1/agent-runs/recover", headers=HO).json()["recovered"] == []


@pytest.mark.parametrize(
    "raw",
    [
        "tokens=supersecret123",
        "api_keys=supersecret123",
        "passcode=supersecret123",
        "passcodes=supersecret123",
        "pass=supersecret123",
        "keys=supersecret123",
        "my_tokens: supersecret123",
        "auth_tokens=supersecret123",
        "wifi_pass=supersecret123",
        "apiKeys=supersecret123",
        "Tokens=supersecret123",
        "Passcode=supersecret123",
        '{"tokens": "supersecret123"}',
        '{"api_keys": ["supersecret123"]}',
        "passcode is supersecret123",
        "the pass is supersecret123",
        "[api_key]=supersecret123",
        '["api_key"]=supersecret123',
        "https://x.test/a?tokens=supersecret123&ok=1",
        "https://x.test/a?api_keys=supersecret123&ok=1",
        'api_key="abc\\"supersecret123-tail"',
        "api_key='abc\\'supersecret123-tail'",
        'password="abc\\"supersecret123-tail"',
        "tokens=correct horse supersecret123 staple",
        "pass=correct horse supersecret123 staple",
    ],
)
def test_m3_plural_passcode_pass_and_escaped_quote_redaction(raw):
    redacted = ar.redact(raw)
    assert "supersecret123" not in redacted, (raw, redacted)
    assert "correct" not in redacted, (raw, redacted)
    assert "[redacted]" in redacted, (raw, redacted)
    # Classification floor: these labels are private, never internal.
    assert ar._contains_sensitive(raw), raw
    assert ar.redact(redacted) == redacted, (raw, redacted)  # idempotent
    if raw.startswith("https://"):
        assert redacted.endswith("&ok=1"), redacted
        assert "]]" not in redacted, redacted


def test_m3_benign_count_compounds_and_dict_keys_preserved():
    benign = (
        "reserve_tokens=12 max_tokens=100 monkey=banana tokenizer=bert "
        "secretary=ann sort_keys=True primary_keys=id pass_rate=95 keynote=talk"
    )
    assert ar.redact(benign) == benign
    assert not ar._contains_sensitive(benign)
    assert ar.redact_value(
        {
            "tokens": "supersecret123",
            "api_keys": ["supersecret123"],
            "passcode": "supersecret123",
            "pass": "supersecret123",
            "keys": "supersecret123",
            "reserve_tokens": 12,
            "sort_keys": True,
        }
    ) == {
        "tokens": "[redacted]",
        "api_keys": "[redacted]",
        "passcode": "[redacted]",
        "pass": "[redacted]",
        "keys": "[redacted]",
        "reserve_tokens": 12,
        "sort_keys": True,
    }
    # Already-redacted new forms are left alone (hash-binding inputs).
    for raw in ("tokens=[redacted] tail", "[api_key]=[redacted] tail", "pass=[redacted]"):
        assert ar.redact(raw) == raw


@pytest.mark.parametrize(
    "raw",
    [
        'api_key="\\"' * 5000,  # escaped-quote dense, never closes
        "tokens-" * 6000,
        "api_keys-" * 5000,
        "[api_key]=" + "x" * 40000,
    ],
)
def test_m3_new_forms_stay_linear(raw):
    started = time.monotonic()
    ar.redact(raw)
    assert time.monotonic() - started < 1.0


def test_m3_tokens_input_classifies_private_run(client):
    run = client.post(
        "/api/v1/agent-runs",
        json={"role": "ceo", "input_text": "tokens=supersecret123 please plan"},
        headers=H,
    ).json()
    assert run["classification"] == "private"
    assert "supersecret123" not in run["output_text"]


def test_m1_real_https_connection_constructs_and_handshake_drip_is_bounded():
    # Real construction (not a fake connection): the HTTPS class must
    # initialise through http.client's own __init__ chain.
    import ssl as _ssl

    conn = ar._PinnedHTTPSConnection(
        "provider.example", 443, PUBLIC_IP, 5.0, _ssl.create_default_context()
    )
    assert conn._address == PUBLIC_IP
    conn.close()
    # Handshake slow-drip: a plain TCP peer dripping bytes at a TLS
    # client must be cut at the transport deadline, before dispatch.
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]

    def drip():
        try:
            peer, _ = server.accept()
            with peer:
                for _ in range(50):
                    try:
                        peer.sendall(b"\x16")
                    except OSError:
                        break
                    time.sleep(0.4)
        except OSError:
            pass
        finally:
            server.close()

    threading.Thread(target=drip, daemon=True).start()
    validated = ar.ValidatedURL(
        scheme="https",
        hostname="127.0.0.1",
        port=port,
        path="",
        external=False,
        loopback=True,
        addresses=("127.0.0.1",),
    )
    started = time.monotonic()
    with pytest.raises(ar.ProviderError) as exc:
        ar._http_transport(validated, "/chat/completions", {"x": 1}, {"Host": "127.0.0.1"}, 2.0)
    elapsed = time.monotonic() - started
    assert elapsed < 4.0, elapsed
    # Connect/handshake failure is provably before any request bytes.
    assert exc.value.outcome == "not_dispatched"
