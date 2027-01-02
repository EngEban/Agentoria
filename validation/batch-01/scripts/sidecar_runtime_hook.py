"""PyInstaller runtime hook for the real Agentoria sidecars (H1).

The frozen binaries are built from the real entry points
(``app/backend_main.py`` and ``app/runner_main.py``), but two callers
cannot be expressed by those entry points alone:

1. The Control Plane spawns its one-shot runner as
   ``[sys.executable, "-s", "-m", "app.runner_main"]``
   (``app/execution.py``). In a frozen backend ``sys.executable`` is
   the backend binary itself, so without dispatch that invocation
   would re-enter ``backend_main`` and reject the runner envelope as
   a malformed stdio config. This hook recognises exactly that argv
   shape and runs the runner envelope handler instead.
2. The Tauri host supervises a long-lived runner sidecar and waits
   for its ``{"event": "ready", ...}`` line, then sends ``shutdown``
   (``spikes/desktop-shell/src-tauri/src/main.rs``). The real runner
   is one-shot (one envelope on stdin), so ``serve`` / ``version`` /
   ``self-test`` are answered here with the host protocol, while a
   bare invocation falls through to ``app.runner_main`` unchanged.

Any other argv (notably the backend's ``--stdio-config``) returns
without touching stdin, so the entry point runs exactly as written.
Runtime hooks execute before the entry script; ``sys.exit`` here
therefore never runs the wrong ``main``.
"""

import json
import sys

MAX_LINE_BYTES = 65536
VERSION = "0.1.0"


def _serve(stdin, stdout) -> int:
    print(
        json.dumps({"event": "ready", "service": "agentoria-runner", "version": VERSION}),
        file=stdout,
        flush=True,
    )
    while True:
        line = stdin.readline(MAX_LINE_BYTES + 1)
        if not line:
            break
        if len(line) > MAX_LINE_BYTES:
            print(
                json.dumps({"event": "error", "error": "line_too_large"}),
                file=stdout,
                flush=True,
            )
            break
        command = line.strip()
        if command == "shutdown":
            break
        if command == "ping":
            print(json.dumps({"event": "pong"}), file=stdout, flush=True)
        elif command:
            print(
                json.dumps({"event": "error", "error": "unknown_command"}),
                file=stdout,
                flush=True,
            )
    print(json.dumps({"event": "stopped"}), file=stdout, flush=True)
    return 0


def dispatch(argv, stdin=None, stdout=None):
    """Return an exit code if argv is a sidecar-protocol invocation,
    else None to let the real entry point run."""
    args = list(argv[1:])
    if args in (["-m", "app.runner_main"], ["-s", "-m", "app.runner_main"]):
        from app.runner_main import main as runner_main

        return runner_main()
    if args == ["serve"]:
        return _serve(stdin or sys.stdin, stdout or sys.stdout)
    if args == ["version"]:
        print(
            json.dumps({"service": "agentoria-runner", "version": VERSION}),
            file=stdout or sys.stdout,
            flush=True,
        )
        return 0
    if args == ["self-test"]:
        print(
            json.dumps({"status": "ok", "service": "agentoria-runner", "version": VERSION}),
            file=stdout or sys.stdout,
            flush=True,
        )
        return 0
    return None


if __name__ == "__main__" or getattr(sys, "frozen", False):
    _code = dispatch(sys.argv)
    if _code is not None:
        raise SystemExit(_code)
