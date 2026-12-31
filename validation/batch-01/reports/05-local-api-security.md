# Prompt 05 — Tauri Native Proxy & Local API Security

**Status: BLOCKED (native runtime/WebView2); packaged-backend security PASS**

## Threat model / architecture
React WebView → Tauri Native Commands → Rust layer (holds session secret) → authenticated `127.0.0.1` FastAPI. Threats: malicious local web page/process, DNS rebinding/Host spoofing, credential leakage to JS/logs/argv, unrestricted shell/filesystem capabilities, oversized requests, occupied port.

## Implemented/proved
- Random session secret passed to backend via stdin JSON pipe, never argv; validated with constant-time compare on protected endpoints.
- Backend binds only `127.0.0.1`; `--host 0.0.0.0` rejected. Host allowlist, Origin allowlist, 16 KiB request cap, occupied-port failure.
- Frontend/Rust/capability source contains no session secret/header name, no `shell:`/`allow-execute`/`fs:` permission. Capability grants only app default + two named commands.
- Negative tests against packaged Linux backend: **4 passed** (unauthenticated/wrong secret 401, correct 200, invalid Host 400, untrusted Origin 403, oversized 413, non-loopback rejected, occupied port fails, secret absent from argv, frontend static scan).

## Known weaknesses / NOT RUN
- Rust native proxy itself was **not compiled or run** (no Cargo/WebKitGTK); `backend_status` is a placeholder, so end-to-end React→Rust→FastAPI secret isolation is not runtime-proved.
- Nonexistent native command invocation and JS secret-read attempts in a real WebView: NOT RUN.
- WebView2 existing-runtime/online-bootstrapper/offline-installer comparison and installer size/internet behavior: NOT RUN on Windows; decision remains **Proposed**.
- Local process with same-user privileges remains a residual threat; OS credential/process protections need Windows proof.
