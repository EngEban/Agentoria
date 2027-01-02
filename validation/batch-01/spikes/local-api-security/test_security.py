import json
import os
import pathlib
import secrets
import socket
import subprocess
import time

import httpx
import psutil

client = httpx.Client(trust_env=False, timeout=5)
ROOT = pathlib.Path(__file__).resolve().parents[2]
EXE = ROOT / "spikes/python-sidecars/dist/onefile/agentoria-backend"
# Fresh CI checkout: evidence/tmp is not committed, but it is both the
# packaged backend's TMPDIR (PyInstaller extraction) and its dbPath
# parent; without it the backend dies before binding (connection
# refused / unable to open database file).
(ROOT / "evidence/tmp").mkdir(parents=True, exist_ok=True)


def _ensure_binary():
    # Always rebuild from current source: a stale binary must never produce PASS.
    import sys

    sys.path.insert(0, str(ROOT / "scripts"))
    from build_linux_binaries import build

    build()


_ensure_binary()


def stdio_config(port, secret, tmp_name):
    """Real backend contract (app/backend_main.py, H1): exact key set,
    distinct owner secret, explicit DB path under evidence/tmp."""
    return json.dumps(
        {
            "port": port,
            "sessionSecret": secret,
            "ownerSecret": secrets.token_urlsafe(32),
            "dbPath": str(ROOT / "evidence/tmp" / tmp_name),
        }
    )


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def test_packaged_backend_security():
    port = free_port()
    secret = secrets.token_urlsafe(32)
    env = dict(
        os.environ,
        TMPDIR=str(ROOT / "evidence/tmp"),
        NO_PROXY="127.0.0.1,localhost",
        no_proxy="127.0.0.1,localhost",
    )
    p = subprocess.Popen(
        [str(EXE), "--stdio-config"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=env,
        start_new_session=True,
    )
    try:
        p.stdin.write(stdio_config(port, secret, "integration.db") + "\n")
        p.stdin.flush()
        base = f"http://127.0.0.1:{port}"
        for _ in range(100):
            try:
                if client.get(base + "/health", timeout=1).status_code == 200:
                    break
            except Exception:
                time.sleep(0.1)
        assert client.get(base + "/api/status").status_code == 401
        assert (
            client.get(base + "/api/status", headers={"X-Agentoria-Session": "wrong"}).status_code
            == 401
        )
        assert (
            client.get(base + "/api/status", headers={"X-Agentoria-Session": secret}).status_code
            == 200
        )
        assert client.get(base + "/health", headers={"Host": "evil.example"}).status_code == 400
        assert (
            client.get(base + "/health", headers={"Origin": "https://evil.example"}).status_code
            == 403
        )
        assert (
            client.post(
                base + "/api/v1/projects",
                content=b"x" * 70000,
                headers={"X-Agentoria-Session": secret, "Content-Type": "application/json"},
            ).status_code
            == 413
        )
        # Oversized chunked body (no Content-Length) must not bypass the cap.
        with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
            s.sendall(
                (
                    f"POST /api/v1/projects HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nX-Agentoria-Session: {secret}\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
                ).encode()
            )
            chunk = b"x" * 70000
            s.sendall(b"%x\r\n" % len(chunk) + chunk + b"\r\n0\r\n\r\n")
            assert b"413" in s.recv(4096)
        # Malformed Content-Length must be rejected, not crash/500.
        with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
            s.sendall(
                (
                    f"POST /api/v1/projects HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nX-Agentoria-Session: {secret}\r\nContent-Length: not-a-number\r\nConnection: close\r\n\r\n{{}}"
                ).encode()
            )
            resp = s.recv(4096)
            assert b"400" in resp or b"413" in resp, resp
        assert secret not in " ".join(psutil.Process(p.pid).cmdline())
    finally:
        try:
            proc = psutil.Process(p.pid)
            tree = proc.children(recursive=True) + [proc]
            for x in reversed(tree):
                try:
                    x.terminate()
                except psutil.NoSuchProcess:
                    pass
            psutil.wait_procs(tree, timeout=5)
        except psutil.NoSuchProcess:
            pass


def test_argv_host_port_rejected_no_nonloopback_bind():
    # The backend takes NO host/port argv (stdio config only, loopback
    # bind hardcoded); passing --host 0.0.0.0 must fail closed rather
    # than bind a non-loopback interface.
    r = subprocess.run(
        [str(EXE), "--host", "0.0.0.0", "--port", "8765"],
        capture_output=True,
        text=True,
        env=dict(
            os.environ,
            TMPDIR=str(ROOT / "evidence/tmp"),
            NO_PROXY="127.0.0.1,localhost",
            no_proxy="127.0.0.1,localhost",
        ),
        timeout=20,
    )
    assert r.returncode != 0 and "invalid stdio config" in (r.stdout + r.stderr)


def test_frontend_has_no_secret_or_shell():
    shell = ROOT / "spikes/desktop-shell"
    # WebView + capabilities must never see the session secret/header;
    # the native layer (main.rs) legitimately holds it outside the WebView.
    webview = "\n".join(
        x.read_text(errors="ignore")
        for x in [shell / "src/main.tsx", shell / "src-tauri/capabilities/default.json"]
    )
    assert "sessionSecret" not in webview and "X-Agentoria-Session" not in webview
    assert "shell:" not in webview and "allow-execute" not in webview and "fs:" not in webview


def test_occupied_port_fails():
    # 01R.7 M8: valid stdio config (real secret, explicit port) so startup
    # reaches the bind step; assert the BIND failure specifically. The old
    # form passed no config and exited on the secret path regardless of
    # the port, proving nothing about occupancy.
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    port = s.getsockname()[1]
    secret = secrets.token_urlsafe(32)
    env = dict(
        os.environ,
        TMPDIR=str(ROOT / "evidence/tmp"),
        NO_PROXY="127.0.0.1,localhost",
        no_proxy="127.0.0.1,localhost",
    )
    try:
        r = subprocess.run(
            [str(EXE), "--stdio-config"],
            input=stdio_config(port, secret, "occupied.db") + "\n",
            capture_output=True,
            text=True,
            env=env,
            timeout=20,
        )
        out = r.stdout + r.stderr
        assert r.returncode != 0, out
        # Config accepted and bind attempted (uvicorn reports the
        # occupied loopback port); not a config/secret rejection.
        assert "address already in use" in out.lower() or "errno 98" in out.lower(), out
        assert "session secret" not in out.lower(), out  # not the old wrong reason
        assert secret not in out
    finally:
        s.close()
