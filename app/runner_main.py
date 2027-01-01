"""Local Agent Runner (Batch 03): separate process, one authorized
envelope on stdin, bounded structured result on stdout. Closed-set
operations only; no shell, no secrets, no network, workspace-confined.

The envelope is validated strictly (types, allowlisted keys, bounded
sizes) and the workspace is checked component by component: a symlinked
component under the workspace root is rejected, never followed.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

OPERATIONS = {"noop", "echo", "sleep", "fail"}
MAX_INPUT = 65536
MAX_TEXT = 2000
ENVELOPE_KEYS = {
    "execution_id",
    "attempt_id",
    "operation",
    "input_text",
    "workspace",
    "timeout_seconds",
    "sleep_seconds",
}
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _fail(error_class: str) -> int:
    print(json.dumps({"ok": False, "error_class": error_class}))
    return 2


def _workspace_ok(workspace: Path) -> bool:
    root_raw = os.environ.get("AGENTORIA_WORKSPACE_ROOT", "")
    if not root_raw or not str(workspace).strip():
        return False
    root = Path(root_raw).resolve()
    if workspace.is_symlink() or not workspace.is_dir():
        return False
    resolved = workspace.resolve()
    if root not in resolved.parents:
        return False
    # Walk every component between root and workspace: any symlink in
    # the chain breaks isolation even if it happens to resolve inside.
    current = root
    for part in resolved.relative_to(root).parts:
        current = current / part
        if current.is_symlink():
            return False
    return True


def main() -> int:
    raw = sys.stdin.read(MAX_INPUT + 1)
    if len(raw) > MAX_INPUT:
        return _fail("envelope_too_large")
    try:
        env = json.loads(raw)
    except json.JSONDecodeError:
        return _fail("envelope_malformed")
    if not isinstance(env, dict) or set(env) - ENVELOPE_KEYS:
        return _fail("envelope_invalid")
    op = env.get("operation")
    execution_id = env.get("execution_id")
    attempt_id = env.get("attempt_id")
    text = env.get("input_text", "")
    timeout = env.get("timeout_seconds", 30)
    if (
        op not in OPERATIONS
        or not isinstance(execution_id, str)
        or not _ID_RE.match(execution_id)
        or not isinstance(attempt_id, str)
        or not _ID_RE.match(attempt_id)
        or not isinstance(text, str)
        or len(text) > MAX_TEXT
        or isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not 1 <= timeout <= 600
    ):
        return _fail("envelope_invalid")
    workspace_raw = env.get("workspace", "")
    if not isinstance(workspace_raw, str) or not _workspace_ok(Path(workspace_raw)):
        return _fail("workspace_invalid")
    workspace = Path(workspace_raw).resolve()
    if op == "noop":
        result = {"ok": True, "output": "noop"}
    elif op == "echo":
        target = workspace / "output.txt"
        if target.is_symlink():
            return _fail("workspace_invalid")
        try:
            # O_EXCL: never truncate a pre-planted file/hardlink.
            fd = os.open(
                target,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
        except OSError:
            return _fail("workspace_invalid")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        result = {"ok": True, "output": text, "artifact_text": text}
    elif op == "sleep":
        seconds = env.get("sleep_seconds", 5)
        if (
            isinstance(seconds, bool)
            or not isinstance(seconds, (int, float))
            or not 0 <= seconds <= 600
        ):
            return _fail("envelope_invalid")
        time.sleep(float(seconds))
        result = {"ok": True, "output": f"slept {seconds}"}
    else:  # fail
        result = {"ok": False, "output": "operation failed", "error_class": "operation_failed"}
    encoded = json.dumps(result)
    if len(encoded) > MAX_INPUT:  # bounded stdout, always
        return _fail("result_too_large")
    print(encoded)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
