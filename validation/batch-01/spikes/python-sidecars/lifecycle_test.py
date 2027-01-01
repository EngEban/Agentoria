import json
import os
import pathlib
import secrets
import socket
import subprocess
import time
import urllib.request

import psutil

root = pathlib.Path(__file__).resolve().parent


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def measure_backend(exe):
    times = []
    rss = []
    for _i in range(3):
        port = free_port()
        secret = secrets.token_urlsafe(32)
        t = time.time()
        p = subprocess.Popen(
            [str(exe), "--stdio-config"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
        p.stdin.write(json.dumps({"port": port, "sessionSecret": secret}) + "\n")
        p.stdin.flush()
        ok = False
        while time.time() - t < 15:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as r:
                    ok = r.status == 200
                if ok:
                    break
            except Exception:
                time.sleep(0.05)
        times.append(round(time.time() - t, 3))
        rss.append(
            sum(
                x.memory_info().rss
                for x in [psutil.Process(p.pid)] + psutil.Process(p.pid).children(recursive=True)
            )
            if p.poll() is None
            else None
        )
        try:
            proc = psutil.Process(p.pid)
            tree = proc.children(recursive=True) + [proc]
            for x in reversed(tree):
                try:
                    x.terminate()
                except psutil.NoSuchProcess:
                    pass
            psutil.wait_procs(tree, timeout=5)
            for x in tree:
                if x.is_running():
                    x.kill()
        except psutil.NoSuchProcess:
            pass
        try:
            p.wait(timeout=5)
        except Exception:
            pass
        assert ok and p.poll() is not None
    return {"startupSeconds": times, "rssBytes": rss}


def runner_test(exe):
    out = subprocess.check_output([str(exe), "self-test"], text=True)
    assert json.loads(out)["status"] == "ok"
    p = subprocess.Popen(
        [str(exe), "serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    assert json.loads(p.stdout.readline())["event"] == "ready"
    p.stdin.write("ping\n")
    p.stdin.flush()
    assert json.loads(p.stdout.readline())["event"] == "pong"
    p.stdin.write("shutdown\n")
    p.stdin.flush()
    p.wait(timeout=5)
    assert p.returncode == 0
    return {"selfTest": "ok", "servePingShutdown": "ok"}


res = {}
for mode in ["onefile", "onedir"]:
    b = (
        root / "dist" / mode / "agentoria-backend"
        if mode == "onefile"
        else root / "dist" / mode / "agentoria-backend" / "agentoria-backend"
    )
    r = (
        root / "dist" / mode / "agentoria-runner"
        if mode == "onefile"
        else root / "dist" / mode / "agentoria-runner" / "agentoria-runner"
    )
    res[mode] = {"backend": measure_backend(b), "runner": runner_test(r)}
# failure/restart + orphan check with onefile backend
port = free_port()
secret = secrets.token_urlsafe(32)
exe = root / "dist/onefile/agentoria-backend"
p = subprocess.Popen(
    [str(exe), "--stdio-config"],
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    text=True,
    start_new_session=True,
)
p.stdin.write(json.dumps({"port": port, "sessionSecret": secret}) + "\n")
p.stdin.flush()
time.sleep(1)
try:
    proc = psutil.Process(p.pid)
    [x.kill() for x in proc.children(recursive=True) + [proc]]
except psutil.NoSuchProcess:
    pass
p.wait()
res["backendKillDetected"] = p.returncode is not None
res["orphans"] = [
    x.pid
    for x in psutil.process_iter(["name", "cmdline"])
    if x.info.get("cmdline")
    and any(
        "agentoria-backend" in str(c) or "agentoria-runner" in str(c) for c in x.info["cmdline"]
    )
    and x.pid != os.getpid()
]
print(json.dumps(res, indent=2))
(root.parents[1] / "evidence" / "04-lifecycle.json").write_text(json.dumps(res, indent=2))
