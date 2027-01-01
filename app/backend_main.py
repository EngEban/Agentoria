"""Control Plane sidecar entry point.

Contract with the Tauri native host: one JSON line on stdin,
``{"port": int, "sessionSecret": str, "ownerSecret": str,
"dbPath": str}``; secrets never travel via argv, environment, or logs.
Binds 127.0.0.1 only. Malformed config exits with one secret-free line.
"""

from __future__ import annotations

import json
import sys


def _fail(message: str) -> None:
    raise SystemExit(f"invalid stdio config: {message}")


def main() -> None:
    raw = sys.stdin.readline(65537)
    if len(raw) > 65536:
        _fail("too large")
    try:
        cfg = json.loads(raw)
    except Exception:
        _fail("not JSON")
    if not isinstance(cfg, dict):
        _fail("not an object")
    port = cfg.get("port")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        _fail("port")
    session_secret = cfg.get("sessionSecret")
    owner_secret = cfg.get("ownerSecret")
    db_path = cfg.get("dbPath")
    for value, name in (
        (session_secret, "sessionSecret"),
        (owner_secret, "ownerSecret"),
    ):
        if not isinstance(value, str) or len(value) < 16:
            _fail(name)
    if session_secret == owner_secret:
        _fail("secrets must differ")
    if not isinstance(db_path, str) or not db_path:
        _fail("dbPath")

    import uvicorn

    from app.control_plane import create_app

    app = create_app(
        f"sqlite:///{db_path}",
        session_secret=session_secret,
        owner_secret=owner_secret,
    )
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
