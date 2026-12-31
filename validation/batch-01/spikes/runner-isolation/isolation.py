"""Attempt workspace isolation spike.

IMPORTANT: this is filesystem-level validation only. It is NOT an OS-level
sandbox: a process running with the user's privileges can still read/write
outside its workspace unless a real OS isolation mechanism (separate user,
container, Windows Job Object + ACLs, etc.) is added. Git worktrees are
likewise not a sandbox.

TOCTOU posture (Batch 01R.1 recovery): on POSIX, file access is performed
relative to directory file descriptors opened component-by-component with
O_NOFOLLOW, so a path component swapped for a symlink after validation is
rejected at open time rather than followed. This closes the check-then-use
race for the operations implemented here on POSIX. It does NOT constrain a
child process that receives a pathname, and it is NOT proven on Windows
(no dir_fd/O_NOFOLLOW equivalent is used there) -- Windows filesystem
isolation remains BLOCKED pending native proof. Multi-link (hardlinked)
source files are rejected during seeding/promotion because a hardlink can
alias content outside the workspace under an innocuous name.
"""
from dataclasses import dataclass, field
import fnmatch, hashlib, math, os, pathlib, shutil, stat as _stat, subprocess, threading, time, uuid

class IsolationError(Exception):
    pass

# Explicit source-workspace copy policy: never seeded into an attempt.
EXCLUDED_COMPONENTS = {".git", ".ssh", ".aws", ".gnupg", "__pycache__", "node_modules", ".venv", ".kube", ".docker", ".azure", "gcloud"}
EXCLUDED_NAME_PATTERNS = [".env", ".env.*", ".envrc", ".npmrc", ".pypirc",
                          ".git-credentials", "kubeconfig", "auth.json",
                          "*.pem", "*.key", "*.p12", "*.pfx", "*.ppk", "*.keystore",
                          "id_rsa*", "id_ed25519*", "id_ecdsa*", "credentials*",
                          "*secret*", "*.token", ".netrc"]

def _is_excluded(rel: pathlib.Path) -> bool:
    if any(p.lower() in EXCLUDED_COMPONENTS for p in rel.parts):
        return True
    return any(fnmatch.fnmatch(rel.name.lower(), pat) for pat in EXCLUDED_NAME_PATTERNS)

# --- dir_fd based, symlink-safe filesystem primitives (POSIX) ---
def _require_posix_fd():
    if not hasattr(os, "O_NOFOLLOW") or os.open not in os.supports_dir_fd:
        raise IsolationError("dir_fd/O_NOFOLLOW unavailable: filesystem isolation BLOCKED on this platform")

def _open_root(root):
    _require_posix_fd()
    return os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)

def _open_chain(root, parts, create=False):
    """Open root/parts as a directory fd, never following symlinks."""
    fd = _open_root(root)
    try:
        for part in parts:
            if part in ("", ".", ".."):
                raise IsolationError("path escape")
            if create:
                try: os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError: pass
            try:
                nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except OSError as e:
                raise IsolationError(f"unsafe path component {part!r}: {e.strerror}") from e
            os.close(fd); fd = nxt
        return fd
    except BaseException:
        os.close(fd); raise

def _split(rel):
    parts = pathlib.Path(rel).parts
    if not parts or pathlib.Path(rel).is_absolute() or ".." in parts:
        raise IsolationError("path escape")
    return parts

MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_SEED_BYTES = 64 * 1024 * 1024

def _safe_read_bytes(root, rel):
    parts = _split(rel); parent = _open_chain(root, parts[:-1])
    try:
        try:
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        except OSError as e:
            raise IsolationError(f"unsafe file {parts[-1]!r}: {e.strerror}") from e
        try:
            st = os.fstat(fd)
            if not os.path.isfile(fd) or st.st_nlink > 1:
                raise IsolationError("refusing non-regular or multi-link file")
            if st.st_size > MAX_FILE_BYTES:
                raise IsolationError("file exceeds size limit")
            chunks = []; total = 0
            while True:
                b = os.read(fd, 65536)
                if not b: break
                total += len(b)
                if total > MAX_FILE_BYTES:
                    raise IsolationError("file exceeds size limit")
                chunks.append(b)
            return b"".join(chunks)
        finally: os.close(fd)
    finally: os.close(parent)

def _safe_write_bytes(root, rel, data):
    if len(data) > MAX_FILE_BYTES:
        raise IsolationError("file exceeds size limit")
    parts = _split(rel); parent = _open_chain(root, parts[:-1], create=True)
    try:
        try:
            # No O_TRUNC yet: truncating before the hardlink/regular checks
            # would destroy an outside file aliased by a hardlink.
            fd = os.open(parts[-1], os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent)
        except OSError as e:
            raise IsolationError(f"unsafe file {parts[-1]!r}: {e.strerror}") from e
        try:
            st = os.fstat(fd)
            if not _stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
                raise IsolationError("refusing to write non-regular or multi-link file")
            os.ftruncate(fd, 0)
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
        finally: os.close(fd)
    finally: os.close(parent)

def _safe_unlink(root, rel):
    parts = _split(rel)
    try: parent = _open_chain(root, parts[:-1])
    except FileNotFoundError: return False
    try:
        st = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
        if _stat.S_ISDIR(st.st_mode):
            raise IsolationError("refusing to unlink directory")
        os.unlink(parts[-1], dir_fd=parent)  # unlinks the link itself, never follows
        return True
    except FileNotFoundError:
        return False
    finally: os.close(parent)

def _walk_files(root, skip_excluded=False, excluded_out=None):
    """Yield relative paths of regular files under root without following
    symlinks; raise on any symlink or multi-link file encountered."""
    out = []
    def rec(fd, prefix):
        for entry in sorted(os.scandir(fd), key=lambda e: e.name):
            rel = f"{prefix}{entry.name}"
            if skip_excluded and _is_excluded(pathlib.Path(rel)):
                if excluded_out is not None: excluded_out.append(rel)
                continue
            st = entry.stat(follow_symlinks=False)
            if _stat.S_ISLNK(st.st_mode):
                raise IsolationError(f"symbolic link rejected: {rel}")
            if _stat.S_ISDIR(st.st_mode):
                sub = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try: rec(sub, rel + "/")
                finally: os.close(sub)
            elif _stat.S_ISREG(st.st_mode):
                if st.st_nlink > 1:
                    raise IsolationError(f"multi-link file rejected: {rel}")
                out.append(rel)
            else:
                raise IsolationError(f"non-regular file rejected: {rel}")
    fd = _open_root(root)
    try: rec(fd, "")
    finally: os.close(fd)
    return out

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
        if self._overlaps(self.root, self.original) or self._overlaps(self.root, self.promotion_root):
            raise IsolationError("attempt root must not overlap original/promotion roots")
        self._lock = threading.Lock()
        self.root.mkdir(parents=True, exist_ok=True)
        self.promotion_root.mkdir(parents=True, exist_ok=True)
        # Pin root identities: an ancestor swapped for a symlink after
        # construction changes the inode and is rejected on every use.
        self._pinned = {}
        for label, path in (('root',self.root),('original',self.original),
                            ('promotion',self.promotion_root)):
            st = os.stat(path)
            self._pinned[label] = (st.st_dev, st.st_ino)
        self.attempts = {}; self.latest_token_by_run = {}; self.log = []

    @staticmethod
    def _overlaps(a, b):
        return a == b or a in b.parents or b in a.parents

    def create_attempt(self, run_id):
        self._verify_roots()
        with self._lock:
            aid = str(uuid.uuid4()); ws = self.root / aid; ws.mkdir(parents=True)
            baseline, excluded = {}, []
            try:
                total = 0
                for rel in _walk_files(self.original, skip_excluded=True, excluded_out=excluded):
                    data = _safe_read_bytes(self.original, rel)
                    total += len(data)
                    if total > MAX_SEED_BYTES:
                        raise IsolationError("source workspace exceeds seed size limit")
                    _safe_write_bytes(ws, rel, data)
                    baseline[rel] = hashlib.sha256(data).hexdigest()
            except BaseException:
                shutil.rmtree(ws, ignore_errors=True)
                raise
            # Only after seeding succeeds does the new attempt supersede the
            # old one; a failed seed must not invalidate a working attempt.
            token = self.latest_token_by_run.get(run_id, 0) + 1
            self.latest_token_by_run[run_id] = token
            for other in self.attempts.values():
                if other.run_id == run_id and other.active:
                    other.active = False; other.lease_status = "superseded"
                    self.cancel_processes(other)
            a = Attempt(aid, run_id, ws, token, time.time(), baseline=baseline, excluded_files=excluded)
            self.attempts[aid] = a; return a

    def _verify_roots(self):
        for label, path in (('root',self.root),('original',self.original),
                            ('promotion',self.promotion_root)):
            st = os.stat(path)
            if (st.st_dev, st.st_ino) != self._pinned[label]:
                raise IsolationError(f"{label} root identity changed (possible ancestor swap)")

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
        self._verify_roots(); self._validate(a)
        if _is_excluded(pathlib.Path(rel)): raise IsolationError("excluded sensitive path")
        _safe_write_bytes(a.workspace, rel, content.encode())
        return a.workspace / rel

    def read(self, a, rel):
        self._verify_roots(); self._validate(a)
        if _is_excluded(pathlib.Path(rel)): raise IsolationError("excluded sensitive path")
        return _safe_read_bytes(a.workspace, rel).decode()

    def diff_details(self, a):
        self._validate(a)
        current = {rel: hashlib.sha256(_safe_read_bytes(a.workspace, rel)).hexdigest()
                   for rel in _walk_files(a.workspace)}
        return {"changed": sorted(r for r, h in current.items() if a.baseline.get(r) != h),
                "deleted": sorted(r for r in a.baseline if r not in current)}

    def diff(self, a):
        d = self.diff_details(a); return d["changed"] + d["deleted"]

    def artifact(self, a, rel):
        self._verify_roots(); self._validate(a)
        if _is_excluded(pathlib.Path(rel)): raise IsolationError("excluded sensitive path")
        data = _safe_read_bytes(a.workspace, rel)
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
        self._verify_roots(); self._validate(a); target = self._promotion_target(a, name)
        d = self.diff_details(a)
        # Snapshot first: content that changes between diff and promotion
        # must not be promoted unreviewed.
        snapshot = {}
        for rel in d["changed"]:
            if _is_excluded(pathlib.Path(rel)):
                raise IsolationError(f"refusing to promote excluded file: {rel}")
            data = _safe_read_bytes(a.workspace, rel)
            snapshot[rel] = data
        if self.diff_details(a) != d:
            raise IsolationError("workspace changed during promotion; retry")
        self._validate(a)  # fencing re-checked immediately before writing
        rel_parts = pathlib.Path(name).parts if name else (f"{a.run_id}-{a.attempt_id[:8]}",)
        fd = _open_chain(self.promotion_root, rel_parts, create=True); os.close(fd)
        for rel, data in snapshot.items():
            _safe_write_bytes(target, rel, data)
        for rel in d["deleted"]:
            _safe_unlink(target, rel)
        changed = d["changed"] + d["deleted"]
        self.log.append(f"promoted:{a.attempt_id}:{changed}")
        return changed

    def spawn_writer(self, a, rel, delay=0.2):
        self._validate(a); target = self._path(a, rel)
        if isinstance(delay, bool) or not isinstance(delay, (int, float)) or not math.isfinite(delay) or not 0 <= delay <= 60:
            raise IsolationError("invalid delay")
        code = f"import time,pathlib;time.sleep({float(delay)!r});pathlib.Path({str(target)!r}).write_text('late-write')"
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
                    try: p.wait(timeout=3)
                    except Exception: pass
