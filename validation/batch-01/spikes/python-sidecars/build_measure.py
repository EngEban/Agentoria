import json
import pathlib
import subprocess
import sys
import time

root = pathlib.Path(__file__).resolve().parent
py = sys.executable
results = []
for name, src in [("agentoria-backend", "src/backend.py"), ("agentoria-runner", "src/runner.py")]:
    for mode in ["onefile", "onedir"]:
        dist = root / "dist" / mode
        work = root / "build" / mode / name
        cmd = [
            py,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--clean",
            f"--{mode}",
            "--name",
            name,
            "--distpath",
            str(dist),
            "--workpath",
            str(work),
            "--specpath",
            str(root / "build" / "specs"),
            str(root / src),
        ]
        t = time.time()
        r = subprocess.run(cmd, capture_output=True, text=True)
        elapsed = time.time() - t
        (root.parents[1] / "evidence" / f"04-pyinstaller-{name}-{mode}.log").write_text(
            r.stdout + r.stderr
        )
        exe = dist / name if mode == "onefile" else dist / name / name
        total = (
            sum(p.stat().st_size for p in (dist / name).rglob("*") if p.is_file())
            if mode == "onedir" and (dist / name).exists()
            else (exe.stat().st_size if exe.exists() else 0)
        )
        results.append(
            {
                "name": name,
                "mode": mode,
                "exit": r.returncode,
                "buildSeconds": round(elapsed, 2),
                "exe": str(exe),
                "exeBytes": exe.stat().st_size if exe.exists() else None,
                "totalBytes": total,
            }
        )
        print(results[-1], flush=True)
(root.parents[1] / "evidence" / "04-packaging-measurements.json").write_text(
    json.dumps(results, indent=2)
)
