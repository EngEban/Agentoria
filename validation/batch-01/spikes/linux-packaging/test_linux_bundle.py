import hashlib
import json
import os
import pathlib
import secrets
import socket
import subprocess
import tarfile
import time
import urllib.request

import psutil

ROOT = pathlib.Path(__file__).resolve().parents[2]


def test_bundle_extract_start_filesystem_presence_across_restart(tmp_path):
    # NOTE: the validation backend keeps no application state, so this checks
    # filesystem presence of a data file across backend process restart --
    # it does NOT prove application-state persistence.
    # Always rebuild from current source: a stale tar must never produce PASS.
    import sys

    sys.path.insert(0, str(ROOT / "scripts"))
    from build_linux_bundle import build_bundle

    build_bundle()
    tar = ROOT / "spikes/linux-packaging/agentoria-validation-linux-x86_64.tar.gz"
    with tarfile.open(tar) as t:
        t.extractall(tmp_path, filter="data")
    base = tmp_path / "agentoria-validation"
    backend = base / "bin/agentoria-backend-x86_64-unknown-linux-gnu"
    runner = base / "bin/agentoria-runner-x86_64-unknown-linux-gnu"
    assert os.access(backend, os.X_OK) and os.access(runner, os.X_OK)
    assert (base / "frontend/index.html").exists()
    # Verify bundle integrity manifest; reject extra/missing/tampered members.
    listed = {}
    for line in (base / "SHA256SUMS").read_text().splitlines():
        digest, rel = line.split("  ", 1)
        listed[rel] = digest
    actual = {str(f.relative_to(base)) for f in base.rglob("*") if f.is_file()} - {"SHA256SUMS"}
    assert actual == set(listed), actual ^ set(listed)
    for rel, digest in listed.items():
        assert hashlib.sha256((base / rel).read_bytes()).hexdigest() == digest, rel
    (ROOT / "evidence/tmp").mkdir(parents=True, exist_ok=True)
    assert (
        json.loads(
            subprocess.check_output(
                [str(runner), "self-test"],
                text=True,
                env=dict(
                    os.environ,
                    TMPDIR=str(ROOT / "evidence/tmp"),
                    NO_PROXY="127.0.0.1,localhost",
                    no_proxy="127.0.0.1,localhost",
                ),
            )
        )["status"]
        == "ok"
    )
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    secret = secrets.token_urlsafe(32)
    owner_secret = secrets.token_urlsafe(32)
    # Real backend contract (app/backend_main.py): exact key set with
    # distinct session/owner secrets and an explicit DB path (H1).
    config = json.dumps(
        {
            "port": port,
            "sessionSecret": secret,
            "ownerSecret": owner_secret,
            "dbPath": str(base / "data/agentoria.db"),
        }
    )
    data = base / "data/state.txt"
    data.write_text("persist-me")
    p = subprocess.Popen(
        [str(backend), "--stdio-config"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=dict(
            os.environ,
            TMPDIR=str(ROOT / "evidence/tmp"),
            NO_PROXY="127.0.0.1,localhost",
            no_proxy="127.0.0.1,localhost",
        ),
        start_new_session=True,
    )
    try:
        p.stdin.write(config + "\n")
        p.stdin.flush()
        ok = False
        for _ in range(100):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as r:
                    body = json.loads(r.read())
                    ok = body["status"] == "ok" and body.get("service") == "agentoria-control-plane"
                if ok:
                    break
            except Exception:
                time.sleep(0.1)
        assert ok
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
    assert data.read_text() == "persist-me"

    # Restart backend once more; data file must still be present afterwards.
    p2 = subprocess.Popen(
        [str(backend), "--stdio-config"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=dict(
            os.environ,
            TMPDIR=str(ROOT / "evidence/tmp"),
            NO_PROXY="127.0.0.1,localhost",
            no_proxy="127.0.0.1,localhost",
        ),
        start_new_session=True,
    )
    try:
        p2.stdin.write(config + "\n")
        p2.stdin.flush()
        ok = False
        for _ in range(100):
            if p2.poll() is not None:
                break
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as r:
                    body = json.loads(r.read())
                    ok = body["status"] == "ok" and body.get("service") == "agentoria-control-plane"
                if ok:
                    break
            except Exception:
                time.sleep(0.1)
        assert ok, "backend did not become healthy after restart"
    finally:
        try:
            proc = psutil.Process(p2.pid)
            tree = proc.children(recursive=True) + [proc]
            for x in reversed(tree):
                try:
                    x.terminate()
                except psutil.NoSuchProcess:
                    pass
            psutil.wait_procs(tree, timeout=5)
        except psutil.NoSuchProcess:
            pass
    assert data.read_text() == "persist-me"
