"""Build Linux one-file backend/runner binaries from source with PyInstaller.
Output: spikes/python-sidecars/dist/onefile/agentoria-{backend,runner}
No prebuilt binaries are committed; reviewers build them with this script."""

import pathlib
import platform
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
SIDECARS = ROOT / "spikes/python-sidecars"


def build():
    if sys.platform != "linux" or platform.machine() not in ("x86_64", "AMD64"):
        raise SystemExit(f"Linux x86_64 build required, got {sys.platform}/{platform.machine()}")
    if sys.version_info[:2] != (3, 12):
        raise SystemExit(f"Python 3.12 required, got {sys.version}")
    for name, src in [
        ("agentoria-backend", "src/backend.py"),
        ("agentoria-runner", "src/runner.py"),
    ]:
        cmd = [
            sys.executable,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--clean",
            "--onefile",
            "--name",
            name,
            "--distpath",
            str(SIDECARS / "dist/onefile"),
            "--workpath",
            str(SIDECARS / "build/onefile" / name),
            "--specpath",
            str(SIDECARS / "build/specs"),
            str(SIDECARS / src),
        ]
        print("+", " ".join(cmd), flush=True)
        subprocess.check_call(cmd)
    print("built:", SIDECARS / "dist/onefile")


if __name__ == "__main__":
    build()
