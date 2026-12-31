# Prompt 04 — Python Backend & Sidecar Packaging

**Status: BLOCKED (Windows acceptance gate); Linux sidecar proof PASS**

## Implemented
FastAPI backend (`/health`, `/ready`, `/version`, protected `/api/status`, `POST /api/tasks`, structured startup log, graceful uvicorn shutdown, secret via stdin config not argv) and separate Runner (`version`, `self-test`, `serve` ping/shutdown). Backend unit tests: **5 passed**. PyInstaller 6.22.3 in isolated venv; FastAPI 0.170.8, uvicorn 0.58.0, Python 3.12.3, Ubuntu x86_64.

## Linux measurements (actual)
| Component | Mode | Exe bytes | Total bytes | Build s | Startup s (3 runs) | Process-tree RSS |
|---|---|---:|---:|---:|---|---:|
| Backend | onefile | 16,449,088 | 16,449,088 | 29.04 | 1.464, 1.390, 1.288 | ~57–59 MB |
| Backend | onedir | 6,508,952 | 34,598,892 | 21.01 | 1.956, 1.132, 1.127 | ~57 MB |
| Runner | onefile | 7,512,688 | 7,512,688 | 10.23 | self-test/serve OK | n/a |
| Runner | onedir | 1,396,568 | 19,230,501 | 5.98 | self-test/serve OK | n/a |

One-file copies were placed with Tauri target-triple names `agentoria-backend-x86_64-unknown-linux-gnu` and `agentoria-runner-x86_64-unknown-linux-gnu`; `externalBin` declared in Tauri config. Native Tauri launch not run (Prompt 03 blocker).

## Lifecycle findings
- Health wait, runner ping/shutdown, backend kill detection, restart cycles: PASS on Linux.
- **Defect found:** terminating only the PyInstaller one-file parent initially left a child backend orphan. Fixed harness to terminate the full process tree; final orphan list empty. Native layer must own/kill the whole tree (Windows Job Object equivalent to prove).
- **Defect found:** one-file extraction failed when /tmp filled; reran with TMPDIR under validation. One-file depends on temp extraction space/permissions/antivirus behavior.
- Packaging recommendation: **still Proposed**. One-file fits Tauri externalBin and smaller total download; onedir avoids extraction and was faster after first run but needs a resources layout proof and larger installed footprint. Decide only after Windows NSIS/clean-machine measurements.

## Blocked / NOT RUN
Windows sidecar build, NSIS installer, clean Windows without Python, WebView2, Windows orphan/Job Object behavior: **BLOCKED/NOT RUN** (no Windows; no push to trigger CI). Therefore Prompt 04 acceptance gate is not PASS.
