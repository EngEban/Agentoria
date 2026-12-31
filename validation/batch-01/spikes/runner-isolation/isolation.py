"""Attempt workspace isolation spike.

IMPORTANT: this is filesystem-level validation only. It is NOT an OS-level
sandbox: a process running with the user's privileges can still read/write
outside its workspace unless a real OS isolation mechanism (separate user,
container, Windows Job Object + ACLs, etc.) is added. Git worktrees are
likewise not a sandbox.
"""
from dataclasses import dataclass, field
import fnmatch, hashlib, os, pathlib, shutil, subprocess, time, uuid

class IsolationError(Exception):
    pass

# Explicit source-workspace copy policy: never seeded into an attempt.
EXCLUDED_COMPONENTS = {".git", ".ssh", ".aws", ".gnupg", "__pycache__", "node_modules", ".venv"}
EXCLUDED_NAME_PATTERNS = [".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx",
                          "id_rsa*", "id_ed25519*", "credentials*", "*secret*",
                          "*.token", ".netrc"]

def _is_excluded(rel: pathlib.Path) -> bool:
    if any(p.lower() in EXCLUDED_COMPONENTS for p in rel.parts):
        return True
    return any(fnmatch.fnmatch(rel.name.lower(), pat) for pat in EXCLUDED_NAME_PATTERNS)

@dataclass
class Attempt:
    attempt_id: str; run_id: str; workspace: pathlib.Path; fencing_token: int
    created_at: float; active: bool = True; lease_status: str = "active"
    processes: list = field(default_factory=list)
    baseline: dict = field(default_factory=dict)
    excluded_files: list = field(default_factory=list)

class Runner:
    """Per-run fencing: a newer attempt invalidates older attempts of the
    SAME run only; unrelated runs keep independent fencing tokens."""
    def __init__(self, root, original, promotion_root=None):
        self.root = pathlib.Path(root).resolve()
        self.original = pathlib.Path(original).resolve()
        self.promotion_root = (pathlib.Path(promotion_root).resolve()
                               if promotion_root else self.root.parent / "promotion")
        if self._overlaps(self.promotion_root, self.original):
            raise IsolationError("promotion root must not overlap the original project")
        self.root.mkdir(parents=True, exist_ok=True)
        self.promotion_root.mkdir(parents=True, exist_ok=True)
        self.attempts = {}; self.latest_token_by_run = {}; self.log = []

    @staticmethod
    def _overlaps(a, b):
        return a == b or a in b.parents or b in a.parents

    def create_attempt(self, run_id):
        token = self.latest_token_by_run.get(run_id, 0) + 1
        self.latest_token_by_run[run_id] = token
        for other in self.attempts.values():
            if other.run_id == run_id and other.active:
                other.active = False; other.lease_status = "superseded"
                self.cancel_processes(other)
        aid = str(uuid.uuid4()); ws = self.root / aid; ws.mkdir(parents=True)
        baseline, excluded = {}, []
        for p in sorted(self.original.rglob("*")):
            rel = p.relative_to(self.original)
            if p.is_symlink():
                raise IsolationError(f"symbolic link in source workspace rejected: {rel}")
            if _is_excluded(rel):
                if p.is_file(): excluded.append(str(rel))
                continue
            if p.is_file():
                dest = ws / rel; dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, dest)
                baseline[str(rel)] = hashlib.sha256(dest.read_bytes()).hexdigest()
        a = Attempt(aid, run_id, ws, token, time.time(), baseline=baseline, excluded_files=excluded)
        self.attempts[aid] = a; return a

    def expire(self, a):
        a.active = False; a.lease_status = "expired"; self.cancel_processes(a)
        self.log.append(f"expired:{a.attempt_id}")

    def _validate(self, a):
        if not a.active or a.fencing_token != self.latest_token_by_run.get(a.run_id):
            self.log.append(f"rejected-stale:{a.attempt_id}")
            raise IsolationError("stale attempt")

    def _path(self, a, rel):
        rel_path = pathlib.Path(rel)
        if rel_path.is_absolute(): raise IsolationError("path escape")
        if _is_excluded(rel_path): raise IsolationError("excluded sensitive path")
        p = (a.workspace / rel_path).resolve(); ws = a.workspace.resolve()
        if ws not in p.parents and p != ws: raise IsolationError("path escape")
        return p

    def write(self, a, rel, content):
        self._validate(a); p = self._path(a, rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        if a.workspace.resolve() not in p.resolve().parents:
            raise IsolationError("path escape")
        p.write_text(content); return p

    def read(self, a, rel):
        self._validate(a); return self._path(a, rel).read_text()

    def diff_details(self, a):
        current = {}
        for p in sorted(a.workspace.rglob("*")):
            if p.is_symlink():
                raise IsolationError(f"symbolic link in attempt workspace: {p}")
            if p.is_file():
                rel = str(p.relative_to(a.workspace))
                current[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
        return {"changed": sorted(r for r, h in current.items() if a.baseline.get(r) != h),
                "deleted": sorted(r for r in a.baseline if r not in current)}

    def diff(self, a):
        d = self.diff_details(a); return d["changed"] + d["deleted"]

    def artifact(self, a, rel):
        self._validate(a); p = self._path(a, rel); data = p.read_bytes()
        return {"attempt_id": a.attempt_id, "path": rel,
                "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}

    def _promotion_target(self, a, name):
        name = name or f"{a.run_id}-{a.attempt_id[:8]}"
        rel = pathlib.Path(name)
        if rel.is_absolute() or ".." in rel.parts or not rel.parts:
            raise IsolationError("promotion target must be a relative name under the promotion root")
        target = (self.promotion_root / rel).resolve()
        if self.promotion_root not in target.parents and target != self.promotion_root:
            raise IsolationError("promotion escape")
        if self._overlaps(target, self.original) or self._overlaps(target, a.workspace.resolve()):
            raise IsolationError("promotion target overlaps original/attempt workspace")
        probe = self.promotion_root
        for part in rel.parts:
            probe = probe / part
            if probe.is_symlink():
                raise IsolationError("promotion target contains a symbolic link")
        return target

    def promote(self, a, name=None):
        """Promote changed/deleted files into promotion_root/<name> only.
        The caller cannot choose an arbitrary destination directory."""
        self._validate(a); target = self._promotion_target(a, name)
        target.mkdir(parents=True, exist_ok=True)
        d = self.diff_details(a)
        for rel in d["changed"]:
            if _is_excluded(pathlib.Path(rel)):
                raise IsolationError(f"refusing to promote excluded file: {rel}")
            src = a.workspace / rel
            if src.is_symlink():
                raise IsolationError(f"refusing to promote symbolic link: {rel}")
            dest = target / rel; dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.is_symlink() or target.resolve() not in dest.resolve().parents:
                raise IsolationError("promotion destination escape")
            shutil.copy2(src, dest)
        for rel in d["deleted"]:
            dest = target / rel
            if dest.is_symlink(): dest.unlink()
            elif dest.is_file() and target.resolve() in dest.resolve().parents: dest.unlink()
        changed = d["changed"] + d["deleted"]
        self.log.append(f"promoted:{a.attempt_id}:{changed}")
        return changed

    def spawn_writer(self, a, rel, delay=0.2):
        self._validate(a); target = self._path(a, rel)
        code = f"import time,pathlib;time.sleep({delay});pathlib.Path({str(target)!r}).write_text('late-write')"
        p = subprocess.Popen(["python3", "-c", code], start_new_session=True)
        a.processes.append(p); return p

    def cancel_processes(self, a):
        for p in a.processes:
            if p.poll() is None:
                try: os.killpg(p.pid, 15)
                except Exception: p.terminate()
                try: p.wait(timeout=3)
                except Exception:
                    try: os.killpg(p.pid, 9)
                    except Exception: p.kill()
