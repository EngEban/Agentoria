"""Assemble the minimal Linux validation bundle from source:
binaries (built here), frontend dist (npm build), and a data dir.
Output: spikes/linux-packaging/agentoria-validation-linux-x86_64.tar.gz
The archive is a build artifact and is never committed."""

import hashlib
import pathlib
import shutil
import subprocess
import sys
import tarfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from build_linux_binaries import build as build_binaries


def build_bundle():
    build_binaries()
    shell = ROOT / "spikes/desktop-shell"
    # Always rebuild: a stale dist/ must never silently enter the bundle.
    subprocess.check_call(["npm", "ci"], cwd=shell)
    subprocess.check_call(["npm", "run", "build"], cwd=shell)
    stage = ROOT / "spikes/linux-packaging/bundle-stage/agentoria-validation"
    if stage.parent.is_symlink():
        raise SystemExit("refusing to delete through a symlinked bundle-stage")
    if stage.parent.exists():
        shutil.rmtree(stage.parent)
    (stage / "bin").mkdir(parents=True)
    (stage / "data").mkdir(parents=True)
    src = ROOT / "spikes/python-sidecars/dist/onefile"
    for name in ["agentoria-backend", "agentoria-runner"]:
        dest = stage / "bin" / f"{name}-x86_64-unknown-linux-gnu"
        shutil.copy2(src / name, dest)
        dest.chmod(0o755)
    if any(p.is_symlink() for p in (shell / "dist").rglob("*")):
        raise SystemExit("frontend dist contains symlinks; refusing to bundle")
    shutil.copytree(shell / "dist", stage / "frontend")
    sums = []
    for f in sorted(stage.rglob("*")):
        if f.is_file():
            sums.append(f"{hashlib.sha256(f.read_bytes()).hexdigest()}  {f.relative_to(stage)}")
    (stage / "SHA256SUMS").write_text("\n".join(sums) + "\n")
    out = ROOT / "spikes/linux-packaging/agentoria-validation-linux-x86_64.tar.gz"
    with tarfile.open(out, "w:gz") as tar:
        tar.add(stage, arcname="agentoria-validation")
    print(
        "bundle:",
        out,
        out.stat().st_size,
        "bytes",
        "sha256",
        hashlib.sha256(out.read_bytes()).hexdigest(),
    )
    return out


if __name__ == "__main__":
    build_bundle()
