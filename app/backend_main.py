"""Control Plane sidecar entry point.

Contract with the Tauri native host: one JSON line on stdin,
``{"port": int, "sessionSecret": str, "ownerSecret": str,
"dbPath": str}``; secrets never travel via argv, environment, or logs.
Binds 127.0.0.1 only. Malformed config exits with one secret-free line.
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

_MAX_CONFIG_BYTES = 65536
_STDIN_TIMEOUT_SECONDS = 10.0
_KEYS = {"port", "sessionSecret", "ownerSecret", "dbPath"}


def _fail(message: str) -> None:
    raise SystemExit(f"invalid stdio config: {message}")


def _validate_secret(value: object, name: str) -> str:
    if not isinstance(value, str) or not 16 <= len(value) <= 512:
        _fail(name)
    if value != value.strip() or any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
        _fail(name)
    return value


def parse_config(raw: str) -> tuple[int, str, str, str]:
    """Strictly validate the one-line host config: exact key set,
    strict types (bool is not a port), distinct usable secrets, and a
    non-empty control-character-free database path."""
    if len(raw.encode("utf-8", "ignore")) > _MAX_CONFIG_BYTES:
        _fail("too large")

    def _no_duplicates(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError("duplicate key")
            obj[key] = value
        return obj

    try:
        cfg = json.loads(raw, object_pairs_hook=_no_duplicates)
    except Exception:
        _fail("not JSON")
    if not isinstance(cfg, dict) or set(cfg) != _KEYS:
        _fail("keys")
    port = cfg["port"]
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        _fail("port")
    session_secret = _validate_secret(cfg["sessionSecret"], "sessionSecret")
    owner_secret = _validate_secret(cfg["ownerSecret"], "ownerSecret")
    if session_secret == owner_secret:
        _fail("secrets must differ")
    db_path = cfg["dbPath"]
    if (
        not isinstance(db_path, str)
        or not db_path.strip()
        or len(db_path) > 4096
        or any(ord(c) < 0x20 or ord(c) == 0x7F for c in db_path)
    ):
        _fail("dbPath")
    return port, session_secret, owner_secret, db_path


def db_url(db_path: str):
    """Build the SQLite URL as a URL object, never by string
    interpolation: a path containing ``#``, ``?``, ``%``, spaces, or a
    Windows drive/backslashes must reach SQLite byte-for-byte instead
    of being parsed as URL syntax."""
    from sqlalchemy import URL

    return URL.create("sqlite", database=db_path)


def _read_config_line(stream=None, timeout: float = _STDIN_TIMEOUT_SECONDS) -> str:
    """Read one bounded config line with a deadline. A host that
    spawns the sidecar but never writes must not hang it forever;
    the reader runs on a daemon thread because select() cannot wait
    on a pipe on Windows. On timeout the process exits, so the
    blocked daemon reader cannot outlive it."""
    source = sys.stdin if stream is None else stream
    result: dict = {}

    def _read() -> None:
        try:
            result["line"] = source.readline(_MAX_CONFIG_BYTES + 2)
        except Exception:
            result["error"] = True

    reader = threading.Thread(target=_read, daemon=True)
    reader.start()
    reader.join(timeout)
    if reader.is_alive():
        _fail("stdin timeout")
    if "error" in result:
        _fail("stdin")
    return result.get("line", "")


def main() -> None:
    # Read exactly one bounded line; never read past it — the host may
    # keep stdin open for the life of the sidecar.
    raw = _read_config_line()
    if len(raw) > _MAX_CONFIG_BYTES + 1:
        _fail("too large")
    port, session_secret, owner_secret, db_path = parse_config(raw.strip())
    # SQLite cannot create missing parent directories ("unable to
    # open database file"). The native host creates its app-data dir,
    # but the sidecar must not depend on that: a fresh install/CI
    # checkout may hand it a path whose parent does not exist yet.
    parent = Path(db_path).parent
    if str(parent):
        try:
            parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            _fail("dbPath parent")

    import uvicorn

    from app.control_plane import create_app

    app = create_app(
        db_url(db_path),
        session_secret=session_secret,
        owner_secret=owner_secret,
    )
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
