"""Local Agent Runner (Batch 03): separate process, one authorized
envelope on stdin, bounded structured result on stdout. Closed-set
operations only; no shell, no secrets, no network, workspace-confined."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

OPERATIONS = {"noop", "echo", "sleep", "fail"}
MAX_INPUT = 65536


def main() -> int:
    raw = sys.stdin.read(MAX_INPUT + 1)
    if len(raw) > MAX_INPUT:
        print(json.dumps({"ok": False, "error_class": "envelope_too_large"}))
        return 2
    try:
        env = json.loads(raw)
    except json.JSONDecodeError:
        print(json.dumps({"ok": False, "error_class": "envelope_malformed"}))
        return 2
    if not isinstance(env, dict):
        print(json.dumps({"ok": False, "error_class": "envelope_invalid"}))
        return 2
    op = env.get("operation")
    workspace = Path(str(env.get("workspace", "")))
    if op not in OPERATIONS or not env.get("execution_id") or not env.get("attempt_id"):
        print(json.dumps({"ok": False, "error_class": "envelope_invalid"}))
        return 2
    root = os.environ.get("AGENTORIA_WORKSPACE_ROOT", "")
    if (
        not str(env.get("workspace", "")).strip()
        or not workspace.is_dir()
        or workspace.is_symlink()
        or not root
        or Path(root).resolve() not in workspace.resolve().parents
    ):
        print(json.dumps({"ok": False, "error_class": "workspace_invalid"}))
        return 2
    text = str(env.get("input_text", ""))[:2000]
    if op == "noop":
        result = {"ok": True, "output": "noop"}
    elif op == "echo":
        fd = os.open(
            workspace / "output.txt",
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        result = {"ok": True, "output": text, "artifact_text": text}
    elif op == "sleep":
        seconds = min(max(float(env.get("sleep_seconds", 5)), 0), 600)
        time.sleep(seconds)
        result = {"ok": True, "output": f"slept {seconds}"}
    else:  # fail
        result = {"ok": False, "output": "operation failed", "error_class": "operation_failed"}
    print(json.dumps(result))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
