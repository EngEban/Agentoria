# Prompt 03 — Tauri Desktop Host Spike

**Status: BLOCKED (native build/launch); frontend PASS**

## Implemented
Minimal React 19.3.1 + TypeScript 5.9.3 + Vite 6.4.6 English UI showing app name/version/platform/native-runtime/backend placeholder. Tauri 2 Rust source with only `app_info` and `backend_status` commands, AppManifest command allowlist, one main-window capability (`core:app:default`, `allow-app-info`, `allow-backend-status`), strict CSP, no shell/filesystem/http plugin permissions, no credentials. `@tauri-apps/api` 2.13.0. Official Tauri v2 capabilities docs consulted.

## Evidence
- `npm install` exit 0; `npm run build` exit 0 in 4.457s wall; Vite built 29 modules, JS 224.82 kB (gzip 69.94 kB), dist 224K. Log: `evidence/03-frontend-build.log`.
- Screenshot: NOT RUN (no native window/browser screenshot route for local preview in this subagent environment).

## Blocker
Native Tauri build/dev launch/reopen/close and React→Rust runtime communication could not run: Cargo/Rust missing and WebKitGTK/GTK/libsoup dev packages missing on Ubuntu VM. Source/config are prepared but **not compiled**, so acceptance gate is not PASS. Windows host also NOT RUN.
