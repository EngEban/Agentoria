"""Run validation test groups. Usage: python scripts/run_all.py [unit|integration|packaging|all]
unit: source-level spikes. integration: packaged backend security. packaging: Linux bundle.
Windows/native Tauri tests are BLOCKED in this environment and not run."""

import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
GROUPS = {
    "unit": [
        "scripts/test_run_all.py",
        "spikes/runner-isolation/test_isolation.py",
        "spikes/runner-isolation/test_cross_process_runner.py",
        "spikes/reliability/test_reliability.py",
        "spikes/reliability/test_cross_process.py",
        "spikes/model-gateway/test_gateway.py",
        "spikes/python-sidecars/tests/test_backend.py",
        "spikes/langgraph/test_langgraph_spike.py",
    ],
    "integration": ["spikes/local-api-security/test_security.py"],
    "packaging": ["spikes/linux-packaging/test_linux_bundle.py"],
}


def main():
    if len(sys.argv) > 2:
        print(f"unknown arguments {sys.argv[2:]!r}; choose unit|integration|packaging|all")
        return 2
    group = sys.argv[1] if len(sys.argv) > 1 else "all"
    if group != "all" and group not in GROUPS:
        print(f"unknown group {group!r}; choose unit|integration|packaging|all")
        return 2
    names = list(GROUPS) if group == "all" else [group]
    worst = 0
    for name in names:
        print(f"=== {name} ===", flush=True)
        r = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-rs"] + [str(ROOT / p) for p in GROUPS[name]]
        )
        # A signal-killed pytest reports a NEGATIVE returncode (-9);
        # max() with 0 used to turn that into success. Normalize to
        # the shell convention 128+signal so failure can never pass.
        rc = r.returncode if r.returncode >= 0 else 128 + abs(r.returncode)
        worst = max(worst, rc)
    return worst


if __name__ == "__main__":
    raise SystemExit(main())
