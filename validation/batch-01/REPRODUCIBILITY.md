# Batch 01 validation — reproducibility

All commands run from `validation/batch-01/`. No compiled binaries or
archives are committed; packaging/integration prerequisites are built from
source by the scripts below (and auto-built by the tests if missing).

## Setup (Python 3.12)

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-validation.txt
```

Frontend (Node 24 / npm 10): `cd spikes/desktop-shell && npm ci && npm run build`

## Test groups

| Group | Command | What it proves |
|---|---|---|
| Unit / source-level | `.venv/bin/python scripts/run_all.py unit` | runner isolation, reliability/ledger, model gateway mocks, backend API, LangGraph checkpoint spike |
| Integration (packaged) | `.venv/bin/python scripts/run_all.py integration` | packaged backend local-API security; builds binaries first if missing |
| Packaging (Linux) | `.venv/bin/python scripts/run_all.py packaging` | Linux bundle extract/start/filesystem-presence across restart; builds bundle first if missing |
| All applicable | `.venv/bin/python scripts/run_all.py all` | all of the above |
| Frontend build | `cd spikes/desktop-shell && npm ci && npm run build` | React/TypeScript production build |

Individual spike: `.venv/bin/python -m pytest spikes/<name>/ -q`

## Build prerequisites explicitly

```bash
.venv/bin/python scripts/build_linux_binaries.py   # dist/onefile/agentoria-{backend,runner}
.venv/bin/python scripts/build_linux_bundle.py     # spikes/linux-packaging/*.tar.gz (artifact, not committed)
```

## Blocked / not reproduced here

Windows native Tauri build/launch, NSIS installer, WebView2 variants,
Windows Job Object/junction isolation, and live provider calls remain
**BLOCKED / NOT RUN** — they need a clean Windows 11 machine/CI and, for
providers, authorized credentials with a cost ceiling. Linux results do
not substitute for that proof. Foundation Validation remains BLOCKED.
