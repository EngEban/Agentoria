"""Build Linux one-file backend/runner binaries from source with PyInstaller.

The sidecars are the REAL entry points (``app/backend_main.py`` /
``app/runner_main.py`` at the repo root), not the Batch 01 spikes
under ``spikes/python-sidecars/src`` -- building the spikes shipped a
backend without the Control Plane API (H1). Packaging requirements
discovered from the real entry points:

- ``--paths <repo root>`` so ``import app...`` resolves (the entry
  scripts live inside the ``app`` package directory).
- ``--add-data <repo root>/alembic:alembic``: the backend runs
  Alembic migrations at startup from ``<root>/alembic`` (script
  location derived from ``app/control_plane.py``'s ``__file__``,
  which is ``sys._MEIPASS`` when frozen), so the migration scripts
  must be bundled as data, not just imported.
- ``--hidden-import app.runner_main``: the frozen backend re-invokes
  itself as ``-m app.runner_main`` for executions; that submodule is
  not imported by the backend entry point.
- ``--runtime-hook scripts/sidecar_runtime_hook.py``: dispatches the
  frozen ``-m app.runner_main`` shape and the host's runner
  ``serve`` protocol (see that file).
- uvicorn implementation modules are named explicitly: uvicorn picks
  its HTTP/WebSocket/loop implementations dynamically, and the
  hash-locked environment has no httptools/uvloop, so h11 +
  websockets + asyncio are the implementations that must be present.

Output: spikes/python-sidecars/dist/onefile/agentoria-{backend,runner}
No prebuilt binaries are committed; reviewers build them with this script.
"""

import os
import pathlib
import platform
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
REPO_ROOT = ROOT.parents[1]
SIDECARS = ROOT / "spikes/python-sidecars"

UVICORN_HIDDEN_IMPORTS = [
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets.websockets_impl",
    "uvicorn.loops.asyncio",
]


def pyinstaller_args(name, entry, distpath, workpath, specpath):
    """Shared PyInstaller invocation for one sidecar (also mirrored by
    .github/workflows/validation.yml for Windows)."""
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--name",
        name,
        "--paths",
        str(REPO_ROOT),
        "--hidden-import",
        "app.runner_main",
        "--runtime-hook",
        str(ROOT / "scripts/sidecar_runtime_hook.py"),
        "--distpath",
        str(distpath),
        "--workpath",
        str(workpath),
        "--specpath",
        str(specpath),
    ]
    if name == "agentoria-backend":
        for module in UVICORN_HIDDEN_IMPORTS:
            cmd += ["--hidden-import", module]
        # Alembic migration scripts are read from disk at startup.
        cmd += ["--add-data", f"{REPO_ROOT / 'alembic'}{os.pathsep}alembic"]
    cmd.append(str(REPO_ROOT / entry))
    return cmd


def build():
    if sys.platform != "linux" or platform.machine() not in ("x86_64", "AMD64"):
        raise SystemExit(f"Linux x86_64 build required, got {sys.platform}/{platform.machine()}")
    if sys.version_info[:2] != (3, 12):
        raise SystemExit(f"Python 3.12 required, got {sys.version}")
    for name, entry in [
        ("agentoria-backend", "app/backend_main.py"),
        ("agentoria-runner", "app/runner_main.py"),
    ]:
        cmd = pyinstaller_args(
            name,
            entry,
            SIDECARS / "dist/onefile",
            SIDECARS / "build/onefile" / name,
            SIDECARS / "build/specs",
        )
        print("+", " ".join(cmd), flush=True)
        subprocess.check_call(cmd)
    print("built:", SIDECARS / "dist/onefile")


if __name__ == "__main__":
    build()
