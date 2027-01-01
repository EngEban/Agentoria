import argparse
import asyncio
import json
import os
import re
import secrets
import sys
import time

import uvicorn
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

VERSION = "0.1.0"
START = time.time()
SESSION_SECRET = ""
app = FastAPI(
    title="Agentoria Validation Backend",
    version=VERSION,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

MAX_BODY_BYTES = 16384


class GuardMiddleware:
    """Pure-ASGI guard. Enforces Host/Origin and a hard request-body cap
    while streaming: the body is buffered only up to the cap (+1 byte to
    detect overflow), so chunked/streamed requests without Content-Length
    cannot bypass the limit or force unbounded buffering."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        raw_headers = [
            (k.decode("latin-1").lower(), v.decode("latin-1")) for k, v in scope.get("headers", [])
        ]
        if len(raw_headers) > 100 or any(len(k) + len(v) > 8192 for k, v in raw_headers):
            await JSONResponse({"error": "headers_too_large"}, status_code=431)(
                scope, receive, send
            )
            return
        for critical in (
            "host",
            "content-length",
            "origin",
            "transfer-encoding",
            "x-agentoria-session",
            "content-type",
        ):
            if sum(1 for k, _ in raw_headers if k == critical) > 1:
                await JSONResponse({"error": "duplicate_header"}, status_code=400)(
                    scope, receive, send
                )
                return
        headers = dict(raw_headers)
        port = scope.get("server", [None, None])[1]
        if headers.get("host", "").lower() not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
            await JSONResponse({"error": "invalid_host"}, status_code=400)(scope, receive, send)
            return
        origin = headers.get("origin")
        if origin and origin not in {"tauri://localhost", "http://tauri.localhost"}:
            await JSONResponse({"error": "invalid_origin"}, status_code=403)(scope, receive, send)
            return
        raw_length = headers.get("content-length")
        if raw_length is not None and "transfer-encoding" in headers:
            await JSONResponse({"error": "ambiguous_framing"}, status_code=400)(
                scope, receive, send
            )
            return
        if raw_length is not None:
            if not re.fullmatch(r"0|[1-9][0-9]*", raw_length):
                await JSONResponse({"error": "invalid_content_length"}, status_code=400)(
                    scope, receive, send
                )
                return
            length = int(raw_length)
            if length > MAX_BODY_BYTES:
                await JSONResponse({"error": "request_too_large"}, status_code=413)(
                    scope, receive, send
                )
                return
        body = b""
        more = True
        deadline = asyncio.get_running_loop().time() + 10
        while more:
            try:
                message = await asyncio.wait_for(
                    receive(), timeout=max(0, deadline - asyncio.get_running_loop().time())
                )
            except TimeoutError:
                await JSONResponse({"error": "body_timeout"}, status_code=408)(scope, receive, send)
                return
            if message["type"] == "http.disconnect":
                return
            if message["type"] != "http.request":
                continue
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > MAX_BODY_BYTES:
                await JSONResponse({"error": "request_too_large"}, status_code=413)(
                    scope, receive, send
                )
                return
            body += chunk
            more = message.get("more_body", False)
        replayed = False

        async def replay_receive():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay_receive, send)


app.add_middleware(GuardMiddleware)


def require_session(value: str | None):
    if (
        not SESSION_SECRET
        or not value
        or not secrets.compare_digest(
            value.encode("utf-8", "surrogatepass"), SESSION_SECRET.encode()
        )
    ):
        raise HTTPException(401, "unauthorized")


@app.get("/health")
def health():
    return {
        "status": "ok",
        "service": "agentoria-backend",
        "version": VERSION,
        "uptimeSeconds": round(time.time() - START, 3),
    }


@app.get("/ready")
def ready():
    return {"ready": True, "version": VERSION}


@app.get("/version")
def version():
    return {"version": VERSION}


@app.get("/api/status")
def status(x_agentoria_session: str | None = Header(default=None)):
    require_session(x_agentoria_session)
    return {"status": "protected-ok"}


class TaskIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=500)


@app.post("/api/tasks")
def create_task(body: TaskIn, x_agentoria_session: str | None = Header(default=None)):
    require_session(x_agentoria_session)
    if not body.title.strip():
        raise HTTPException(422, "title required")
    return {"title": body.title, "status": "todo"}


def main():
    global SESSION_SECRET
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--stdio-config", action="store_true")
    a = ap.parse_args()
    if a.host != "127.0.0.1":
        raise SystemExit("only 127.0.0.1 is allowed")
    port = a.port
    if a.stdio_config:
        # Clean, secret-free config errors (01R.7 L6): malformed JSON,
        # non-object config, missing/wrong-typed fields and bool/float/
        # string ports are refused with one line, never a traceback and
        # never echoing config content (which contains the secret).
        raw = sys.stdin.readline(65537)
        if len(raw) > 65536:
            raise SystemExit("invalid stdio config: too large")
        try:
            cfg = json.loads(raw)
        except Exception:
            raise SystemExit("invalid stdio config: not JSON") from None
        if not isinstance(cfg, dict):
            raise SystemExit("invalid stdio config: expected a JSON object")
        secret = cfg.get("sessionSecret")
        if not isinstance(secret, str):
            raise SystemExit("invalid stdio config: sessionSecret must be a string")
        SESSION_SECRET = secret
        cfg_port = cfg.get("port", port)
        if isinstance(cfg_port, bool) or not isinstance(cfg_port, int):
            raise SystemExit("invalid stdio config: port must be an integer")
        port = cfg_port
    else:
        SESSION_SECRET = os.environ.get("AGENTORIA_VALIDATION_SESSION", "")
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise SystemExit("explicit valid port required")
    if not isinstance(SESSION_SECRET, str) or len(SESSION_SECRET) < 16:
        raise SystemExit("session secret must be a string of at least 16 characters")
    # The secret must be sendable in an HTTP header value (01R.8 N8):
    # a secret with control/non-latin-1 characters would start fine and
    # then never authenticate. Refuse it cleanly at startup.
    try:
        SESSION_SECRET.encode("latin-1")
    except UnicodeEncodeError:
        raise SystemExit("session secret must be header-sendable (latin-1)") from None
    if any(ord(c) < 32 or ord(c) == 127 for c in SESSION_SECRET):
        raise SystemExit("session secret must not contain control characters")
    print(
        json.dumps({"event": "starting", "host": a.host, "port": port, "version": VERSION}),
        flush=True,
    )
    uvicorn.run(app, host=a.host, port=port, log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
