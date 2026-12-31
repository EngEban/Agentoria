"""Assemble the minimal Linux validation bundle from source:
binaries (built here), frontend dist (npm build), and a data dir.
Output: spikes/linux-packaging/agentoria-validation-linux-x86_64.tar.gz
The archive is a build artifact and is never committed."""
import pathlib, shutil, subprocess, sys, tarfile
ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from build_linux_binaries import build as build_binaries

def build_bundle():
    build_binaries()
    shell = ROOT / 'spikes/desktop-shell'
    if not (shell / 'dist/index.html').exists():
        subprocess.check_call(['npm', 'ci'], cwd=shell)
        subprocess.check_call(['npm', 'run', 'build'], cwd=shell)
    stage = ROOT / 'spikes/linux-packaging/bundle-stage/agentoria-validation'
    if stage.parent.exists():
        shutil.rmtree(stage.parent)
    (stage / 'bin').mkdir(parents=True)
    (stage / 'data').mkdir(parents=True)
    src = ROOT / 'spikes/python-sidecars/dist/onefile'
    for name in ['agentoria-backend', 'agentoria-runner']:
        dest = stage / 'bin' / f'{name}-x86_64-unknown-linux-gnu'
        shutil.copy2(src / name, dest); dest.chmod(0o755)
    shutil.copytree(shell / 'dist', stage / 'frontend')
    out = ROOT / 'spikes/linux-packaging/agentoria-validation-linux-x86_64.tar.gz'
    with tarfile.open(out, 'w:gz') as tar:
        tar.add(stage, arcname='agentoria-validation')
    print('bundle:', out, out.stat().st_size, 'bytes')
    return out

if __name__ == '__main__':
    build_bundle()
