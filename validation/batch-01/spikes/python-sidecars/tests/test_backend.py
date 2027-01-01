import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import backend
from fastapi.testclient import TestClient

backend.SESSION_SECRET = "test-secret-not-real"
c = TestClient(backend.app, base_url="http://127.0.0.1:8765")


def test_health():
    assert c.get("/health").json()["status"] == "ok"


def test_ready_version():
    assert c.get("/ready").json()["ready"]
    assert c.get("/version").json()["version"] == "0.1.0"


def test_auth_required():
    assert c.get("/api/status").status_code == 401


def test_auth_ok():
    assert (
        c.get("/api/status", headers={"X-Agentoria-Session": "test-secret-not-real"}).status_code
        == 200
    )


def test_task():
    assert (
        c.post(
            "/api/tasks",
            json={"title": "x"},
            headers={"X-Agentoria-Session": "test-secret-not-real"},
        ).json()["status"]
        == "todo"
    )


def test_oversized_chunked_body_rejected():
    def gen():
        for _ in range(20):
            yield b"x" * 2000

    r = c.post(
        "/api/tasks",
        content=gen(),
        headers={"X-Agentoria-Session": "test-secret-not-real", "Content-Type": "application/json"},
    )
    assert r.status_code == 413


def test_small_chunked_body_accepted():
    def gen():
        yield b'{"title":'
        yield b'"chunked"}'

    r = c.post(
        "/api/tasks",
        content=gen(),
        headers={"X-Agentoria-Session": "test-secret-not-real", "Content-Type": "application/json"},
    )
    assert r.status_code == 200 and r.json()["title"] == "chunked"


def test_malformed_content_length_rejected():
    import asyncio

    sent = []

    async def receive():
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(m):
        sent.append(m)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/tasks",
        "headers": [(b"host", b"127.0.0.1:8765"), (b"content-length", b"not-a-number")],
        "server": ("127.0.0.1", 8765),
        "query_string": b"",
    }
    asyncio.run(backend.app(scope, receive, send))
    assert sent[0]["status"] == 400


def _raw_asgi(headers):
    # Drive the ASGI app with a raw header list so genuinely duplicated
    # headers reach the guard (httpx/TestClient would collapse them).
    import asyncio
    import json

    sent = []

    async def receive():
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(m):
        sent.append(m)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/tasks",
        "headers": headers,
        "server": ("127.0.0.1", 8765),
        "query_string": b"",
    }
    asyncio.run(backend.app(scope, receive, send))
    status = sent[0]["status"]
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return status, json.loads(body or b"{}")


def test_duplicate_and_ambiguous_headers_rejected():
    # 01R.7 M8: each case sends a GENUINELY duplicated critical header and
    # asserts the duplicate_header guard specifically. Removing the guard
    # makes these fail (dict() would collapse duplicates and pass through).
    base = [(b"host", b"127.0.0.1:8765"), (b"x-agentoria-session", b"test-secret-not-real")]
    for dup in [
        [(b"content-length", b"2"), (b"content-length", b"2")],
        [(b"host", b"127.0.0.1:8765")],
        [(b"origin", b"tauri://localhost"), (b"origin", b"tauri://localhost")],
        [(b"transfer-encoding", b"chunked"), (b"transfer-encoding", b"chunked")],
    ]:
        status, body = _raw_asgi(base + dup)
        assert status == 400 and body.get("error") == "duplicate_header", (dup, status, body)
    # Ambiguous framing: Content-Length together with Transfer-Encoding.
    status, body = _raw_asgi(base + [(b"content-length", b"2"), (b"transfer-encoding", b"chunked")])
    assert status == 400 and body.get("error") == "ambiguous_framing", (status, body)
    # Control: the same request without duplication is accepted, proving
    # the rejections above are caused by duplication, not the request.
    status, body = _raw_asgi(
        base + [(b"content-length", b"2"), (b"content-type", b"application/json")]
    )
    assert status in (200, 422) and body.get("error") != "duplicate_header"


def test_docs_not_exposed():
    assert c.get("/docs").status_code == 404
    assert c.get("/openapi.json").status_code == 404


def test_stdio_config_parsing_clean_errors(monkeypatch, capsys):
    # 01R.7 L6: malformed config -> one clean secret-free SystemExit line.
    import io

    import pytest

    secret = "super-secret-value-123456"
    for raw in [
        "not json",
        "[]",
        "{}",
        '{"sessionSecret":123,"port":8765}',
        '{"sessionSecret":"' + secret + '","port":true}',
        '{"sessionSecret":"' + secret + '","port":8765.5}',
        '{"sessionSecret":"' + secret + '","port":"8765"}',
        '{"sessionSecret":"short","port":8765}',
    ]:
        monkeypatch.setattr("sys.argv", ["backend", "--stdio-config"])
        monkeypatch.setattr("sys.stdin", io.StringIO(raw + "\n"))
        with pytest.raises(SystemExit) as e:
            backend.main()
        assert secret not in str(e.value) and secret not in capsys.readouterr().out


def test_n8_duplicate_auth_headers_and_host_case():
    base = [(b"host", b"127.0.0.1:8765")]
    for headers in [
        base
        + [(b"x-agentoria-session", b"test-secret-not-real"), (b"x-agentoria-session", b"wrong")],
        base
        + [(b"x-agentoria-session", b"wrong"), (b"x-agentoria-session", b"test-secret-not-real")],
        base
        + [
            (b"x-agentoria-session", b"test-secret-not-real"),
            (b"content-type", b"text/plain"),
            (b"content-type", b"application/json"),
        ],
    ]:
        status, body = _raw_asgi(headers)
        assert status == 400 and body.get("error") == "duplicate_header", (headers, status, body)
    # Hostnames are case-insensitive: uppercase LOCALHOST is the same host.
    status, body = _raw_asgi(
        [(b"host", b"LOCALHOST:8765"), (b"x-agentoria-session", b"test-secret-not-real")]
    )
    # Past the guard (422 is the {} task body, not invalid_host).
    assert status == 422 and body.get("error") != "invalid_host", (status, body)


def test_n8_secret_must_be_header_sendable(monkeypatch):
    import io

    import pytest

    for secret in ["x" * 15 + "\U0001f600", "x" * 15 + "\n"]:
        monkeypatch.setattr("sys.argv", ["backend", "--stdio-config"])
        monkeypatch.setattr(
            "sys.stdin",
            io.StringIO('{"sessionSecret":' + __import__("json").dumps(secret) + ',"port":8765}\n'),
        )
        with pytest.raises(SystemExit):
            backend.main()


def test_n10_runner_serve_bounded_and_unknown_command():
    import json as _json
    import pathlib
    import subprocess

    runner = pathlib.Path(__file__).parent.parent / "src" / "runner.py"
    p = subprocess.Popen(
        [__import__("sys").executable, str(runner), "serve"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert _json.loads(p.stdout.readline())["event"] == "ready"
    p.stdin.write("bogus\n")
    p.stdin.flush()
    assert _json.loads(p.stdout.readline()) == {"event": "error", "error": "unknown_command"}
    p.stdin.write("x" * 70000 + "\n")
    p.stdin.flush()
    assert _json.loads(p.stdout.readline()) == {"event": "error", "error": "line_too_large"}
    p.wait(timeout=5)


def test_n10_desktop_backend_status_honest():
    import pathlib

    main_rs = (
        pathlib.Path(__file__).parents[2] / "desktop-shell/src-tauri/src/main.rs"
    ).read_text()
    assert "placeholder-until-sidecar-proof" not in main_rs
    assert "backend_status" in main_rs  # real lifecycle status command
    assert "AGENTORIA_VALIDATION_SESSION" in main_rs  # secret via stdin, stripped from child env
