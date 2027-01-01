import io
import json
import os
import subprocess
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(__file__))
import run_all
import sidecar_runtime_hook as hook


def test_signal_killed_group_is_failure_not_success(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["run_all.py", "unit"])
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=-9))
    assert run_all.main() == 137


def test_normal_failure_and_success_codes(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["run_all.py", "unit"])
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=3))
    assert run_all.main() == 3
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0))
    assert run_all.main() == 0


def test_sidecar_hook_serve_protocol_and_fallthrough():
    out = io.StringIO()
    code = hook.dispatch(
        ["agentoria-runner", "serve"],
        stdin=io.StringIO("ping\nbogus\nshutdown\n"),
        stdout=out,
    )
    assert code == 0
    events = [json.loads(line) for line in out.getvalue().splitlines()]
    assert events[0] == {
        "event": "ready",
        "service": "agentoria-runner",
        "version": hook.VERSION,
    }
    assert [e["event"] for e in events[1:]] == ["pong", "error", "stopped"]
    # Real entry points must run untouched for their own argv shapes.
    assert hook.dispatch(["agentoria-backend", "--stdio-config"]) is None
    assert hook.dispatch(["agentoria-runner"]) is None
    out = io.StringIO()
    assert hook.dispatch(["agentoria-runner", "self-test"], stdout=out) == 0
    assert json.loads(out.getvalue())["status"] == "ok"


def test_sidecar_hook_dispatches_frozen_runner_module_invocation(monkeypatch):
    # app/execution.py spawns [sys.executable, "-s", "-m",
    # "app.runner_main"]; frozen, sys.executable is the backend binary,
    # so the hook must route that exact shape to the runner envelope
    # handler and nothing else (e.g. not "-m app.backend_main").
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
    monkeypatch.syspath_prepend(repo_root)
    import app.runner_main as runner_main

    monkeypatch.setattr(runner_main, "main", lambda: 7)
    assert hook.dispatch(["agentoria-backend", "-s", "-m", "app.runner_main"]) == 7
    assert hook.dispatch(["agentoria-backend", "-m", "app.backend_main"]) is None
