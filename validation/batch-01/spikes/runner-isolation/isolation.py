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

import hashlib
import math
import os
import pathlib
import shutil
import stat as _stat
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field


class IsolationError(Exception):
    pass


# --- Source-workspace seeding policy (Batch 01R.6, H1) ---
# Layered, default-deny-sensitive policy. A plain denylist of exact names
# was bypassable by ordinary names (prod.env, id_dsa, auth_token.json,
# service-account.json, anything under secrets/ or credentials/), so
# exclusion is decided by *classes* after normalization, in layers:
#   1. normalization: Unicode NFC, casefold, both separators, trailing
#      dots/spaces (Windows), backup/temp suffix stripping;
#   2. sensitive directories at ANY depth (secrets/, credentials/, .ssh/,
#      ...), including compound names like prod-secrets/;
#   3. hidden files/directories denied by default, with a small explicit
#      allowlist of known-safe dotfiles (.gitignore, .editorconfig, ...);
#   4. env-file class: *.env, env.*, *envrc (any prefix, any case);
#   5. key material: key/cert-store extensions and SSH id_* identities;
#   6. credential phrases on the separator-compacted name (authtoken,
#      serviceaccount, apikey, clientsecret, ...);
#   7. known credential files (kubeconfig, .netrc/_netrc, pgpass, ...);
#   8. content layer (separate check below): PEM/OpenSSH private-key
#      material is refused under ANY name at seed/write/promote time.
# The same predicate guards seeding, write, read, artifact and promote.
# Residual limit, stated plainly: a plaintext secret typed into an
# innocuously named ordinary file (notes.txt) cannot be detected by name
# policy, and this is filesystem seeding hygiene -- NOT an OS sandbox.
# False positives are preferred over leaks: excluded paths are recorded
# in Attempt.excluded_files so the owner can review what was withheld.
import re as _re
import unicodedata as _ud

SAFE_DOTFILES = {
    ".gitignore",
    ".gitattributes",
    ".editorconfig",
    ".dockerignore",
    ".python-version",
    ".nvmrc",
    ".tool-versions",
}
SENSITIVE_DIRS = {
    ".git",
    ".ssh",
    ".aws",
    ".gnupg",
    ".kube",
    ".docker",
    ".azure",
    "gcloud",
    ".gcloud",
    "__pycache__",
    "node_modules",
    ".venv",
    "venv",
    "secrets",
    "secret",
    ".secrets",
    "credentials",
    "credential",
    ".credentials",
    "private",
    ".private",
    "keys",
    ".keys",
    "vault",
    ".vault",
    "tokens",
    ".tokens",
    "keystore",
    ".keystore",
}
KEY_EXTENSIONS = {
    "pem",
    "key",
    "p12",
    "pfx",
    "ppk",
    "keystore",
    "jks",
    "der",
    "asc",
    "gpg",
    "pgp",
    "kdbx",
    "keytab",
    "ovpn",
    "wallet",
    "seed",
    "mnemonic",
    "p8",
    "jceks",
    # Local data stores / network captures routinely embed
    # session cookies and credentials (01R.9 D2).
    "db",
    "sqlite",
    "sqlite3",
    "har",
    # Terraform state/vars routinely embed plaintext secrets.
    "tfstate",
    "tfvars",
    "age",
    # Archives evade content scanning; excluded wholesale (01R.10 CP-E).
    "zip",
    "tar",
    "gz",
    "tgz",
    "bz2",
    "xz",
    "7z",
    "rar",
}
KNOWN_CREDENTIAL_FILES = {
    "kubeconfig",
    ".kubeconfig",
    "netrc",
    "_netrc",
    ".netrc",
    "pgpass",
    ".pgpass",
    "auth.json",
    "auth.yaml",
    "auth.yml",
    "wallet.dat",
    "application_default_credentials.json",
    ".git-credentials",
    "credentials.json",
    "service-account.json",
    "service_account.json",
    "shadow",
    "gshadow",
    "wp-config.php",
    "local_settings.py",
    "settings_local.py",
    "dotenv",
    "htpasswd",
    "wallet.json",
    "oauth.json",
    "npmrc",
    "pypirc",
    "shadow.txt",
    "gshadow.txt",
    "totp.txt",
    "environment.json",
    "full-backup.sql",
    "dump.json",
}
# Phrases matched against the name with all separators removed, so
# auth_token / auth-token / authToken / auth.token all collapse alike.
CREDENTIAL_PHRASES = (
    "secret",
    "credential",
    "password",
    "passwd",
    "apikey",
    "accesstoken",
    "refreshtoken",
    "authtoken",
    "idtoken",
    "sessiontoken",
    "privatekey",
    "serviceaccount",
    "clientsecret",
    "adminsdk",
    "dotenv",
    "firebaseadminsdk",
    "seedphrase",
    "mnemonic",
)
BACKUP_SUFFIXES = (
    ".bak",
    ".backup",
    ".old",
    ".orig",
    ".save",
    ".swp",
    ".swo",
    ".tmp",
    ".temp",
    "~",
)


# Unicode confusable skeleton: Cyrillic/Greek lookalikes that render
# like Latin letters (ѕecret, раssword, tоken) must not slip past the
# credential-phrase check just because _compact drops non-[a-z0-9].
# Combining marks and zero-width/format characters are stripped too
# (se\u0301cret, sec\u200bret), and accented Latin folds to its base.
_CONFUSABLES = {
    "а": "a",
    "е": "e",
    "о": "o",
    "р": "p",
    "с": "c",
    "у": "y",
    "х": "x",
    "к": "k",
    "м": "m",
    "н": "h",
    "т": "t",
    "в": "b",
    "ѕ": "s",
    "і": "i",
    "ј": "j",
    "һ": "h",
    "ԁ": "d",
    "ɡ": "g",
    "ο": "o",
    "α": "a",
    "ε": "e",
    "ι": "i",
    "κ": "k",
    "ν": "v",
    "ρ": "p",
    "τ": "t",
    "υ": "u",
    "χ": "x",
    "ω": "w",
    "ß": "ss",
    "ı": "i",
    "ł": "l",
    "ø": "o",
    "đ": "d",
}


def _skeleton(name: str) -> str:
    name = _ud.normalize("NFKC", name).casefold()
    name = "".join(_CONFUSABLES.get(c, c) for c in name)
    # NFKD then drop combining marks (accents) and format/zero-width chars.
    name = _ud.normalize("NFKD", name)
    return "".join(c for c in name if not _ud.combining(c) and _ud.category(c) != "Cf")


def _normalize_component(name: str) -> str:
    name = _skeleton(name).strip()
    return name.rstrip(". ")  # Windows trailing dot/space equivalence


def _strip_backup_suffixes(name: str) -> str:
    changed = True
    while changed:
        changed = False
        for suf in BACKUP_SUFFIXES:
            if name.endswith(suf) and len(name) > len(suf):
                name = name[: -len(suf)].rstrip(". ")
                changed = True
    return name


def _compact(name: str) -> str:
    return _re.sub(r"[^a-z0-9]", "", name)


def _component_is_sensitive_dir(comp: str) -> bool:
    if comp in SENSITIVE_DIRS:
        return True
    compact = _compact(comp)
    return any(p in compact for p in ("secret", "credential"))


def _core_name_is_excluded(name: str, from_strip: bool = False) -> bool:
    if not name:
        return True
    if name in KNOWN_CREDENTIAL_FILES or "kubeconfig" in _compact(name):
        return True
    # Env-file class, any prefix/case/position: prod.env, config.env,
    # env.local, prod.env.local, .env, .env.production, .envrc, envrc.txt.
    segments = name.split(".")
    if "env" in segments or "envrc" in segments or name.endswith("envrc"):
        return True
    # Hidden by default-deny, small safe allowlist.
    if name.startswith(".") and name not in SAFE_DOTFILES:
        return True
    stem, dot, ext = name.rpartition(".")
    if not dot:
        ext = ""  # rpartition puts the whole name in ext when no dot
    if dot and ext in KEY_EXTENSIONS:
        return True
    # SSH identities: id_rsa, id_dsa, id_ecdsa, id_ed25519, id_*.pub ...
    base = stem if dot else name
    if base.startswith("id_") or name.startswith("id_"):
        return True
    if _compact(name).startswith("idrsa") or _compact(name).startswith("ided25519"):
        return True
    # Credential phrases anywhere in the compacted name.
    compact = _compact(name)
    if any(p in compact for p in CREDENTIAL_PHRASES):
        return True
    # Bare token/key-bearing data names: token.json, deploy_key.json,
    # signing-key.yaml, key.json, ssh_key (but not tokenizer.py,
    # keyboard.py, monkey.json, or code files like token.py/key.py --
    # when reached by stripping an extension, a bare stem with no data
    # extension of its own does not count).
    data_ext = ext in (
        "json",
        "yaml",
        "yml",
        "txt",
        "toml",
        "ini",
        "dat",
        "sql",
        "md",
        "csv",
        "log",
        "",
    )
    if data_ext and not (from_strip and not dot):
        # Compound credential-bearing data names (H9): the bare-stem
        # list below only caught exact stems (bearer.txt, session.json,
        # totp.txt), so my-bearer.txt / session-data.json /
        # recovery-codes.txt / admin-pwd.txt seeded. Match whole
        # separator-delimited segments of the stem, plus the compacted
        # phrases that survive separator removal (bearertoken,
        # recoverycodes, pwdfile). Data extensions only: same-named
        # code files (session.py, recovery.py, pwd.py) still seed.
        segments = [s for s in _re.split(r"[^a-z0-9]+", base) if s]
        if any(s in ("bearer", "session", "sessions", "totp", "recovery", "pwd") for s in segments):
            return True
        compact_base = _compact(base)
        if any(
            p in compact_base
            for p in (
                "bearertoken",
                "sessiondata",
                "totp",
                "recoverycode",
                "recoverycodes",
                "pwdfile",
            )
        ):
            return True
        if base in (
            "token",
            "tokens",
            "key",
            # Credential-bearing data files (01R.9 D2): session/
            # cookie/auth exports are secrets in data form, while
            # same-named CODE files (auth.py, session.py) seed.
            "private",
            "auth",
            "cookie",
            "cookies",
            "session",
            "sessions",
            "bearer",
            "jwt",
            "otp",
            "login",
            "keystore",
            "htpasswd",
            "har",
        ):
            return True
        if ext == "sql" and base in ("dump", "backup", "db-dump", "database-dump", "mysqldump"):
            return True  # database dump, unlike schema.sql source
        if base.endswith(("_key", "-key")) or _compact(base) in (
            "authkey",
            "masterkey",
            "signingkey",
            "deploykey",
            "sshkey",
            "accesskey",
        ):
            return True
    return False


def _name_is_excluded(name: str) -> bool:
    name = _strip_backup_suffixes(_normalize_component(name))
    if _core_name_is_excluded(name):
        return True
    # Double extensions (01R.8 N1): prod.env.txt, cert.p12.txt,
    # token.json.txt, wallet.dat.txt, envrc.txt, kubeconfig.yaml are
    # the same sensitive file with a trailing extension appended, so
    # examine the name with trailing extensions stripped, recursively.
    stem, dot, _ext = name.rpartition(".")
    if dot and stem:
        stem = _strip_backup_suffixes(stem)
        if _core_name_is_excluded(stem, from_strip=True):
            return True
        return _name_is_excluded(stem) if "." in stem else False
    return False


def _is_excluded(rel: pathlib.Path) -> bool:
    # Split on both separators so a Windows-style path cannot smuggle a
    # sensitive component past the check on POSIX (and vice versa).
    raw = str(rel).replace("\\", "/")
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if not parts:
        return True
    for comp in parts[:-1]:
        c = _normalize_component(comp)
        if _component_is_sensitive_dir(c):
            return True
        if c.startswith(".") and c not in SAFE_DOTFILES:
            return True  # hidden directory at any depth
        # A directory component that is itself a sensitive file name
        # (prod.env/config.txt, id_rsa/config.txt) is excluded too (N1),
        # so write/read agree with what seeding would have withheld.
        if _name_is_excluded(comp):
            return True
    return _name_is_excluded(parts[-1])


_PRIVATE_KEY_RE = _re.compile(
    rb"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"
    rb"|-----BEGIN OPENSSH PRIVATE KEY-----"
    rb"|---- BEGIN SSH2 ENCRYPTED PRIVATE KEY ----"
    rb"|PuTTY-User-Key-File-"
    rb"|AGE-SECRET-KEY-[A-Z0-9]{20,}"
    rb"|\bgh[pousr]_[A-Za-z0-9]{30,}\b"
    rb"|\bgithub_pat_[A-Za-z0-9_]{30,}\b"
    rb"|\bglpat-[A-Za-z0-9_-]{20,}\b"
    rb"|\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{30,}\b"
    rb"|\b(?:sk|rk)_live_[A-Za-z0-9]{20,}\b"
    rb"|\b(?:AKIA|ASIA|ABIA|ACCA)[0-9A-Z]{16}\b"
    rb"|\bAIza[0-9A-Za-z_-]{35}\b"
    rb"|\bxox[baprs]-[A-Za-z0-9-]{20,}\b"
    rb"|\bnpm_[A-Za-z0-9]{36}\b"
    rb"|\bpypi-AgEI[A-Za-z0-9_-]{30,}\b"
    rb"|\bSG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}\b"
    rb"|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b",
    _re.IGNORECASE,
)


def _contains_private_key_material(data: bytes) -> bool:
    """Content layer: private-key / known-token material is refused
    under any name. Also scans UTF-16LE/BE decodings (a token saved by
    a Windows editor as UTF-16 contains a NUL between every byte and
    evaded the byte regex) and a Unicode-normalized view (zero-width
    chars / unicode dashes inside a PEM header or token prefix)."""
    if _PRIVATE_KEY_RE.search(data):
        return True
    candidates = []
    if b"\x00" in data:
        for encoding in ("utf-16-le", "utf-16-be"):
            try:
                candidates.append(data.decode(encoding))
            except UnicodeDecodeError:
                pass
    try:
        candidates.append(data.decode("utf-8"))
    except UnicodeDecodeError:
        candidates.append(data.decode("utf-8", "ignore"))
    for text in candidates:
        normalized = _skeleton(text)
        normalized = _re.sub(r"[\u2010-\u2015\u2212]", "-", normalized)
        if _PRIVATE_KEY_RE.search(normalized.encode("utf-8", "ignore")):
            return True
    return False


# --- Explicit secret-ingestion policy (01R.10 Checkpoint O) ---
# The policy is a deliberate, enumerated decision table -- not an
# accidental denylist -- and the test suite encodes every row, including
# the deliberate ALLOW rows. Summary of the decisions:
#   DENY  sensitive directories at any depth, hidden files/dirs (small
#         safe-dotfile allowlist), env-file class in any position,
#         key/cert-store extensions, SSH identities, credential phrases
#         and credential-bearing data-file names, known credential
#         files, local data stores / captures / dumps, archives
#         wholesale (they evade content scanning), and private-key /
#         token material by CONTENT under any name.
#   ALLOW ordinary source/docs/config code (auth.py, session.py,
#         settings.py, tokenizer.json, monkey.json, schema.sql,
#         .gitignore, ...). config.json / settings.json / database.yml
#         are deliberately allowed: generic config names are too common
#         in legitimate projects to deny by name, so they rely on the
#         content layer. That is a stated false-negative tradeoff, not
#         an oversight: a plaintext secret inside generically named
#         config is NOT detectable by this policy and no exhaustive
#         secret-detection claim is made. False positives (withheld
#         files, recorded in Attempt.excluded_files for owner review)
#         are preferred over leaks.
INGESTION_POLICY = (
    (
        "sensitive-directory",
        "deny",
        "secrets/, credentials/, .ssh/, .aws/, vault/, keys/ at any depth",
    ),
    ("hidden", "deny", "hidden files/directories except SAFE_DOTFILES"),
    ("env-file", "deny", "*.env, env.*, *envrc in any position/case, incl. double extensions"),
    ("key-material", "deny", "pem/key/p12/pfx/ppk/p8/jks/kdbx/age/... and SSH id_* identities"),
    (
        "credential-name",
        "deny",
        "secret/password/apikey/*token/serviceaccount phrases; token/key/auth/session/cookie/bearer/totp/recovery/pwd data files (bare and compound names)",
    ),
    (
        "known-credential-file",
        "deny",
        "kubeconfig, netrc, pgpass, wallet/oauth/npmrc/shadow/totp, wp-config.php, local_settings.py, ...",
    ),
    (
        "data-store",
        "deny",
        "db/sqlite/sqlite3/har files and database dumps (dump.sql); schema.sql source allowed",
    ),
    ("archive", "deny", "zip/tar/gz/tgz/bz2/xz/7z/rar wholesale: archives evade content scanning"),
    (
        "private-key-content",
        "deny",
        "PEM/OpenSSH/SSH2/PuTTY/age key material and known token shapes under ANY name",
    ),
    (
        "ordinary-source",
        "allow",
        "source, docs and code files incl. auth.py/session.py/settings.py/tokenizer.json",
    ),
    (
        "generic-config",
        "allow",
        "config.json/settings.json/database.yml by name; content layer still applies (stated tradeoff)",
    ),
    (
        "safe-dotfile",
        "allow",
        ".gitignore/.gitattributes/.editorconfig/.dockerignore/.python-version/.nvmrc/.tool-versions",
    ),
)


def ingestion_decision(rel, data=None):
    """Explicit ingestion decision for a workspace-relative path.

    Returns {'decision': 'deny'|'allow', 'reason': <policy class>}.
    This is the same predicate that guards seed/write/read/artifact/
    promote, exposed so the policy is inspectable and testable as a
    table rather than inferred from side effects. `data`, when given,
    applies the content layer as well."""
    if data is not None and _contains_private_key_material(data):
        return {"decision": "deny", "reason": "private-key-content"}
    rel_path = pathlib.Path(rel)
    if not _is_excluded(rel_path):
        name = _normalize_component(rel_path.name)
        if name in SAFE_DOTFILES:
            return {"decision": "allow", "reason": "safe-dotfile"}
        if name in (
            "config.json",
            "settings.json",
            "database.yml",
            "database.yaml",
            "config.yaml",
            "config.yml",
        ):
            return {"decision": "allow", "reason": "generic-config"}
        return {"decision": "allow", "reason": "ordinary-source"}
    raw = str(rel).replace("\\", "/")
    parts = [x for x in raw.split("/") if x not in ("", ".")]
    if not parts:
        return {"decision": "deny", "reason": "empty-path"}
    for comp in parts[:-1]:
        c = _normalize_component(comp)
        if _component_is_sensitive_dir(c):
            return {"decision": "deny", "reason": "sensitive-directory"}
        if c.startswith(".") and c not in SAFE_DOTFILES:
            return {"decision": "deny", "reason": "hidden"}
    name = _strip_backup_suffixes(_normalize_component(parts[-1]))
    stem = name
    while "." in stem:
        stem = _strip_backup_suffixes(stem.rpartition(".")[0])
        if _core_name_is_excluded(stem, from_strip=True):
            break
    exts = name.split(".")[1:]
    if any(e in ("zip", "tar", "gz", "tgz", "bz2", "xz", "7z", "rar") for e in exts):
        return {"decision": "deny", "reason": "archive"}
    if any(e in ("db", "sqlite", "sqlite3", "har") for e in exts) or (
        name.endswith(".sql")
        and name.rpartition(".")[0] in ("dump", "backup", "db-dump", "database-dump", "mysqldump")
    ):
        return {"decision": "deny", "reason": "data-store"}
    if "env" in name.split(".") or "envrc" in name.split(".") or name.endswith("envrc"):
        return {"decision": "deny", "reason": "env-file"}
    if (
        name in KNOWN_CREDENTIAL_FILES
        or name.lstrip(".") in KNOWN_CREDENTIAL_FILES
        or "kubeconfig" in _compact(name)
    ):
        return {"decision": "deny", "reason": "known-credential-file"}
    if name.startswith(".") and name not in SAFE_DOTFILES:
        return {"decision": "deny", "reason": "hidden"}
    if any(e in KEY_EXTENSIONS for e in exts) or name.startswith("id_"):
        return {"decision": "deny", "reason": "key-material"}
    return {"decision": "deny", "reason": "credential-name"}


# --- dir_fd based, symlink-safe filesystem primitives (POSIX) ---
def _require_posix_fd():
    if not hasattr(os, "O_NOFOLLOW") or os.open not in os.supports_dir_fd:
        raise IsolationError(
            "dir_fd/O_NOFOLLOW unavailable: filesystem isolation BLOCKED on this platform"
        )


def _open_root(root):
    _require_posix_fd()
    return os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)


def _open_chain(root, parts, create=False):
    """Open root/parts as a directory fd, never following symlinks.

    `root` may be a path or an already-pinned directory fd (Batch 01R.3):
    with a pinned fd, an ancestor swapped after pinning cannot redirect
    the operation, because traversal starts from the pinned inode."""
    _require_posix_fd()
    fd = os.dup(root) if isinstance(root, int) else _open_root(root)
    try:
        for part in parts:
            if part in ("", ".", ".."):
                raise IsolationError("path escape")
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            try:
                nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except OSError as e:
                raise IsolationError(f"unsafe path component {part!r}: {e.strerror}") from e
            os.close(fd)
            fd = nxt
        return fd
    except BaseException:
        os.close(fd)
        raise


def _split(rel):
    parts = pathlib.Path(rel).parts
    if not parts or pathlib.Path(rel).is_absolute() or ".." in parts:
        raise IsolationError("path escape")
    return parts


MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_SEED_BYTES = 64 * 1024 * 1024
# Resource bounds (01R.8 N9): file count/depth and promote snapshot size
# are capped so seeding/diff/promote cannot scale unboundedly in memory,
# fds or disk. Exceeding a cap is a typed refusal, never silent truncation.
MAX_FILES = 10000
MAX_DEPTH = 128
MAX_PROMOTE_BYTES = 64 * 1024 * 1024


def _safe_read_bytes(root, rel):
    parts = _split(rel)
    parent = _open_chain(root, parts[:-1])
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
            chunks = []
            total = 0
            while True:
                b = os.read(fd, 65536)
                if not b:
                    break
                total += len(b)
                if total > MAX_FILE_BYTES:
                    raise IsolationError("file exceeds size limit")
                chunks.append(b)
            return b"".join(chunks)
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def _safe_write_bytes(root, rel, data):
    """Atomically replace root/rel with `data` (Batch 01R.3).

    Never truncates or modifies an existing inode: content goes to a
    fresh O_EXCL temp file in the same pinned directory, is fsynced,
    then renameat()s over the destination name, and the directory is
    fsynced. A hardlink at the destination (pre-existing or created
    concurrently) aliases an inode that is never touched -- only the
    directory entry inside the pinned root is replaced. A symlink or
    non-regular destination is rejected; if one is swapped in after
    the check, rename replaces the link itself, never its target.
    Remaining limit: a same-user hostile process can still race names
    inside the workspace (e.g. replace the result afterwards); this is
    not an OS sandbox."""
    if len(data) > MAX_FILE_BYTES:
        raise IsolationError("file exceeds size limit")
    parts = _split(rel)
    parent = _open_chain(root, parts[:-1], create=True)
    tmp_name = None
    try:
        mode = 0o600
        try:
            st = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            st = None
        if st is not None:
            if not _stat.S_ISREG(st.st_mode):
                raise IsolationError("refusing to replace non-regular file")
            mode = 0o777 & _stat.S_IMODE(st.st_mode)  # strip setuid/setgid/sticky (01R.10 CP-E)
        for _ in range(16):
            tmp_name = f".agentoria-tmp-{uuid.uuid4().hex}"
            try:
                fd = os.open(
                    tmp_name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=parent,
                )
                break
            except FileExistsError:
                continue
        else:
            raise IsolationError("could not create temporary file")
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view) :]
            os.fchmod(fd, mode)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.rename(tmp_name, parts[-1], src_dir_fd=parent, dst_dir_fd=parent)
        tmp_name = None
        os.fsync(parent)
    except OSError as e:
        raise IsolationError(f"unsafe write {parts[-1]!r}: {e.strerror}") from e
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name, dir_fd=parent)
            except OSError:
                pass
        os.close(parent)


def _safe_unlink(root, rel):
    parts = _split(rel)
    try:
        parent = _open_chain(root, parts[:-1])
    except FileNotFoundError:
        return False
    try:
        st = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
        if _stat.S_ISDIR(st.st_mode):
            raise IsolationError("refusing to unlink directory")
        os.unlink(parts[-1], dir_fd=parent)  # unlinks the link itself, never follows
        return True
    except FileNotFoundError:
        return False
    finally:
        os.close(parent)


def _walk_files(root, skip_excluded=False, excluded_out=None):
    """Return relative paths of regular files under root without following
    symlinks; raise on any symlink or multi-link file encountered.
    Iterative (no recursion-depth crash on deep trees) with file-count
    and depth caps (N9)."""
    _require_posix_fd()
    out = []
    root_fd = os.dup(root) if isinstance(root, int) else _open_root(root)
    # Stack of (fd, prefix, depth); fds are owned by the stack and closed
    # when their directory is exhausted.
    stack = [(root_fd, "", 0)]
    try:
        while stack:
            fd, prefix, depth = stack.pop()
            subdirs = []
            try:
                entries = sorted(os.scandir(fd), key=lambda e: e.name)
                for entry in entries:
                    rel = f"{prefix}{entry.name}"
                    if skip_excluded and _is_excluded(pathlib.Path(rel)):
                        if excluded_out is not None:
                            excluded_out.append(rel)
                        continue
                    st = entry.stat(follow_symlinks=False)
                    if _stat.S_ISLNK(st.st_mode):
                        raise IsolationError(f"symbolic link rejected: {rel}")
                    if _stat.S_ISDIR(st.st_mode):
                        if depth + 1 > MAX_DEPTH:
                            raise IsolationError(f"directory depth exceeds limit: {rel}")
                        sub = os.open(
                            entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
                        )
                        subdirs.append((sub, rel + "/", depth + 1))
                    elif _stat.S_ISREG(st.st_mode):
                        if st.st_nlink > 1:
                            raise IsolationError(f"multi-link file rejected: {rel}")
                        out.append(rel)
                        if len(out) > MAX_FILES:
                            raise IsolationError("file count exceeds limit")
                    else:
                        raise IsolationError(f"non-regular file rejected: {rel}")
                stack.extend(reversed(subdirs))
            except BaseException:
                for sub, _rel, _d in subdirs:
                    try:
                        os.close(sub)
                    except OSError:
                        pass
                raise
            finally:
                os.close(fd)
    finally:
        for fd, _prefix, _depth in stack:
            try:
                os.close(fd)
            except OSError:
                pass
    return sorted(out)


@dataclass
class Attempt:
    attempt_id: str
    run_id: str
    workspace: pathlib.Path
    fencing_token: int
    created_at: float
    active: bool = True
    lease_status: str = "active"
    processes: list = field(default_factory=list)
    baseline: dict = field(default_factory=dict)
    excluded_files: list = field(default_factory=list)
    # Cross-process ownership (01R.10 N): set only when the Runner was
    # constructed with ownership_db; fencing_token is then the
    # persistent monotonic generation, not a per-process counter.
    owner: str | None = None
    lease_expires: float | None = None


class Runner:
    """Per-run fencing: a newer attempt invalidates older attempts of the
    SAME run only; unrelated runs keep independent fencing tokens.

    Atomic fencing (Batch 01R.6, H2): ONE re-entrant lock serializes
    every fencing transition (create/supersede, expire, cancel) and every
    protected operation (write, read, diff, artifact, promote, spawn),
    and _validate runs inside the same critical section as the mutation
    it protects. Linearization: a protected operation either completes
    entirely while its attempt is still current, or the supersede/expire
    wins first and the operation is rejected as stale before mutating.
    There is no check-then-act window. Re-entrancy is required because
    promote calls diff_details and create/expire call cancel_processes.
    Limits, stated plainly: this is in-process mutual exclusion only --
    it does not fence another process or a child holding a pathname
    (see M9), is NOT an OS sandbox, and does NOT provide exactly-once
    execution of anything.
    SINGLE-PROCESS BOUNDARY (01R.7 M9), without ownership_db: attempts,
    fencing tokens and leases live in THIS process's memory only. Two
    Runner processes over the same roots do NOT fence each other, and
    a restart loses all attempt state.
    CROSS-PROCESS MODE (01R.10 Checkpoint N): with ownership_db=<path>,
    fencing state is persistent SQLite shared by every Runner process
    using that database (see fencing.py): claim advances a monotonic
    per-run generation atomically, renew/expire are CAS transitions,
    _validate reads the persistent ownership row (so supersede/expire
    by ANY process fences this one), and promote() publishes through
    immutable staging + a transactional publication pointer instead of
    writing a mutable target. Proven scope is cooperative processes on
    one host sharing the roots and the ownership DB; it is still NOT
    an OS sandbox (OS isolation remains BLOCKED) and does not
    constrain pathname-holding children."""

    def __init__(
        self, root, original, promotion_root=None, ownership_db=None, owner_id=None, lease_s=300
    ):
        self.ownership_db = ownership_db
        self.owner_id = owner_id or f"runner-{uuid.uuid4().hex}"
        self.lease_s = lease_s
        self._ownership = None
        if ownership_db is not None:
            try:
                from fencing import FencingError, OwnershipStore
            except ImportError:  # imported as a file, not via sys.path
                import importlib.util as _ilu

                _spec = _ilu.spec_from_file_location(
                    "agentoria_fencing", pathlib.Path(__file__).with_name("fencing.py")
                )
                _mod = _ilu.module_from_spec(_spec)
                _spec.loader.exec_module(_mod)
                OwnershipStore, FencingError = _mod.OwnershipStore, _mod.FencingError
            self._FencingError = FencingError
            try:
                self._ownership = OwnershipStore(ownership_db)
            except FencingError as e:
                raise IsolationError(str(e)) from e
        self.root = pathlib.Path(root).resolve()
        self.original = pathlib.Path(original).resolve()
        self.promotion_root = (
            pathlib.Path(promotion_root).resolve()
            if promotion_root
            else self.root.parent / "promotion"
        )
        if self._overlaps(self.promotion_root, self.original):
            raise IsolationError("promotion root must not overlap the original project")
        if self._overlaps(self.root, self.original) or self._overlaps(
            self.root, self.promotion_root
        ):
            raise IsolationError("attempt root must not overlap original/promotion roots")
        # RLock, not Lock: promote->diff_details and create/expire->
        # cancel_processes re-enter on the same thread (H2).
        self._lock = threading.RLock()
        self._closed = False
        # Validate/pin the original BEFORE creating anything (N9): a
        # missing original must not create root/promotion directories
        # or leak the fds opened before the failure.
        self._root_fds = {}
        try:
            try:
                self._root_fds["original"] = _open_root(self.original)
            except OSError as e:
                raise IsolationError(f"original workspace unavailable: {e.strerror}") from e
            self.root.mkdir(parents=True, exist_ok=True)
            self.promotion_root.mkdir(parents=True, exist_ok=True)
            # Pin trusted root directory descriptors (Batch 01R.3): every
            # filesystem operation traverses from these fds, so an ancestor
            # swapped after construction cannot redirect reads/writes.
            # _verify_roots additionally rejects use if the path no longer
            # resolves to the pinned inode.
            for label, path in (("root", self.root), ("promotion", self.promotion_root)):
                self._root_fds[label] = _open_root(path)
        except BaseException:
            for fd in self._root_fds.values():
                try:
                    os.close(fd)
                except OSError:
                    pass
            self._root_fds.clear()
            raise
        self._attempt_fds = {}
        self.attempts = {}
        self.latest_token_by_run = {}
        self.log = []

    def close(self):
        with self._lock:
            for a in list(self.attempts.values()):
                if self._ownership is not None and a.active:
                    # CAS: only our exact generation transitions; a
                    # successor claimed by another process is untouched.
                    try:
                        self._ownership.expire(
                            a.run_id, a.fencing_token, self.owner_id, a.attempt_id, status="closed"
                        )
                    except Exception:
                        pass
                a.active = False
                for proc in list(getattr(a, "processes", [])):
                    try:
                        if proc.poll() is None:
                            os.killpg(proc.pid, 9)
                    except (ProcessLookupError, PermissionError, OSError):
                        pass
            self._closed = True
            for fd in list(self._attempt_fds.values()) + list(self._root_fds.values()):
                try:
                    os.close(fd)
                except OSError:
                    pass
            self._attempt_fds.clear()
            self._root_fds.clear()

    def _ensure_open(self):
        if self._closed:
            raise IsolationError("runner is closed")

    def _own_attempt(self, a):
        if self.attempts.get(getattr(a, "attempt_id", None)) is not a:
            raise IsolationError("attempt does not belong to this runner")

    @staticmethod
    def _overlaps(a, b):
        return a == b or a in b.parents or b in a.parents

    def create_attempt(self, run_id, lease_s=None, now=None):
        with self._lock:
            self._ensure_open()
            if (
                not isinstance(run_id, str)
                or not run_id.strip()
                or len(run_id) > 128
                or "/" in run_id
                or "\\" in run_id
                or any(ord(c) < 32 for c in run_id)
            ):
                raise IsolationError("run_id must be a bounded name without path separators")
            self._verify_roots()
            aid = str(uuid.uuid4())
            ws = self.root / aid
            os.mkdir(aid, 0o700, dir_fd=self._root_fds["root"])
            ws_fd = _open_chain(self._root_fds["root"], (aid,))
            baseline, excluded = {}, []
            try:
                total = 0
                for rel in _walk_files(
                    self._root_fds["original"], skip_excluded=True, excluded_out=excluded
                ):
                    data = _safe_read_bytes(self._root_fds["original"], rel)
                    if _contains_private_key_material(data):
                        # Content layer (H1): key material under an
                        # innocuous name is withheld and recorded.
                        excluded.append(rel)
                        continue
                    total += len(data)
                    if total > MAX_SEED_BYTES:
                        raise IsolationError("source workspace exceeds seed size limit")
                    _safe_write_bytes(ws_fd, rel, data)
                    baseline[rel] = hashlib.sha256(data).hexdigest()
            except BaseException:
                os.close(ws_fd)
                shutil.rmtree(ws, ignore_errors=True)
                raise
            # Only after seeding succeeds does the new attempt supersede the
            # old one; a failed seed must not invalidate a working attempt.
            # Cross-process: the claim itself is the supersede -- it
            # atomically advances the persistent generation, fencing
            # every previous owner in every process (01R.10 N).
            lease_expires = None
            if self._ownership is not None:
                effective_lease = self.lease_s if lease_s is None else lease_s
                try:
                    token = self._ownership.claim(
                        run_id, self.owner_id, aid, lease_s=effective_lease, now=now
                    )
                except self._FencingError as e:
                    os.close(ws_fd)
                    shutil.rmtree(ws, ignore_errors=True)
                    raise IsolationError(str(e)) from e
                lease_expires = (time.time() if now is None else now) + effective_lease
            else:
                token = self.latest_token_by_run.get(run_id, 0) + 1
            self._attempt_fds[aid] = ws_fd
            self.latest_token_by_run[run_id] = token
            for other in self.attempts.values():
                if other.run_id == run_id and other.active:
                    other.active = False
                    other.lease_status = "superseded"
                    self.cancel_processes(other)
                    self._close_attempt_fd(other)
            a = Attempt(
                aid,
                run_id,
                ws,
                token,
                time.time(),
                baseline=baseline,
                excluded_files=excluded,
                owner=self.owner_id if self._ownership is not None else None,
                lease_expires=lease_expires,
            )
            self.attempts[aid] = a
            return a

    def _verify_roots(self):
        self._ensure_open()
        for label, path in (
            ("root", self.root),
            ("original", self.original),
            ("promotion", self.promotion_root),
        ):
            pinned = os.fstat(self._root_fds[label])
            try:
                st = os.stat(path)
            except OSError as e:
                raise IsolationError(f"{label} root unavailable: {e.strerror}") from e
            if (st.st_dev, st.st_ino) != (pinned.st_dev, pinned.st_ino):
                raise IsolationError(f"{label} root identity changed (possible ancestor swap)")

    def _close_attempt_fd(self, a):
        # L5: an inactive attempt must not pin its workspace fd forever.
        fd = self._attempt_fds.pop(a.attempt_id, None)
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def expire(self, a, now=None):
        with self._lock:
            self._own_attempt(a)
            if self._ownership is not None:
                # CAS on the exact generation: expiring a superseded
                # attempt must not expire its successor (01R.10 N).
                self._ownership.expire(
                    a.run_id, a.fencing_token, self.owner_id, a.attempt_id, now=now
                )
            a.active = False
            a.lease_status = "expired"
            self.cancel_processes(a)
            self._close_attempt_fd(a)
            self.log.append(f"expired:{a.attempt_id}")

    def renew_attempt(self, a, lease_s=None, now=None):
        """Extend a cross-process attempt lease (CAS). Fails if the
        generation was superseded or the lease already expired -- an
        expired owner must claim a new generation, never revive."""
        with self._lock:
            self._ensure_open()
            self._own_attempt(a)
            if self._ownership is None:
                raise IsolationError("renew_attempt requires ownership_db (cross-process mode)")
            try:
                a.lease_expires = self._ownership.renew(
                    a.run_id,
                    a.fencing_token,
                    self.owner_id,
                    a.attempt_id,
                    lease_s=self.lease_s if lease_s is None else lease_s,
                    now=now,
                )
            except self._FencingError as e:
                raise IsolationError(str(e)) from e
            return a.lease_expires

    def reap_inactive(self, remove_workspaces=False):
        """Drop superseded/expired attempts (01R.7 L5): closes any
        remaining fds and forgets the attempt records so a long-lived
        Runner does not leak fds/memory. Workspace directories are kept
        for audit unless remove_workspaces=True (then removed, verified
        under the attempt root). Fencing tokens are NOT reset, so a
        reaped attempt can never become current again. Returns the
        reaped attempt ids."""
        with self._lock:
            self._verify_roots()
            reaped = []
            for aid, a in list(self.attempts.items()):
                if a.active:
                    continue
                self.cancel_processes(a)
                self._close_attempt_fd(a)
                if remove_workspaces:
                    ws = a.workspace.resolve()
                    if self.root in ws.parents:
                        shutil.rmtree(ws, ignore_errors=True)
                del self.attempts[aid]
                reaped.append(aid)
            return reaped

    def _validate(self, a):
        self._ensure_open()
        self._own_attempt(a)
        if not a.active or a.fencing_token != self.latest_token_by_run.get(a.run_id):
            self.log.append(f"rejected-stale:{a.attempt_id}")
            raise IsolationError("stale attempt")
        if self._ownership is not None and not self._ownership.validate(
            a.run_id, a.fencing_token, self.owner_id, a.attempt_id
        ):
            # Superseded/expired/closed by another process (or lease
            # lapsed): persistent state, not local memory, decides.
            a.active = False
            a.lease_status = "superseded"
            self.log.append(f"rejected-stale:{a.attempt_id}")
            raise IsolationError("stale attempt")

    def _path(self, a, rel):
        if not isinstance(rel, (str, os.PathLike)):
            raise IsolationError("path must be a string")
        rel_path = pathlib.Path(rel)
        if rel_path.is_absolute():
            raise IsolationError("path escape")
        if _is_excluded(rel_path):
            raise IsolationError("excluded sensitive path")
        p = (a.workspace / rel_path).resolve()
        ws = a.workspace.resolve()
        if ws not in p.parents and p != ws:
            raise IsolationError("path escape")
        return p

    def write(self, a, rel, content):
        with self._lock:
            self._verify_roots()
            self._validate(a)
            if not isinstance(rel, (str, os.PathLike)):
                raise IsolationError("path must be a string")
            if not isinstance(content, str):
                raise IsolationError("content must be text (str)")
            if _is_excluded(pathlib.Path(rel)):
                raise IsolationError("excluded sensitive path")
            try:
                data = content.encode()
            except UnicodeEncodeError as e:
                raise IsolationError("content is not encodable as UTF-8") from e
            if _contains_private_key_material(data):
                raise IsolationError("refusing to write private-key material")
            _safe_write_bytes(self._attempt_fds[a.attempt_id], rel, data)
            return a.workspace / rel

    def read(self, a, rel):
        with self._lock:
            self._verify_roots()
            self._validate(a)
            if not isinstance(rel, (str, os.PathLike)):
                raise IsolationError("path must be a string")
            if _is_excluded(pathlib.Path(rel)):
                raise IsolationError("excluded sensitive path")
            try:
                return _safe_read_bytes(self._attempt_fds[a.attempt_id], rel).decode()
            except UnicodeDecodeError as e:
                raise IsolationError(
                    "file is not UTF-8 text; use artifact() for binary files"
                ) from e

    def diff_details(self, a):
        with self._lock:
            self._verify_roots()
            self._validate(a)
            ws_fd = self._attempt_fds[a.attempt_id]
            current = {
                rel: hashlib.sha256(_safe_read_bytes(ws_fd, rel)).hexdigest()
                for rel in _walk_files(ws_fd)
            }
            return {
                "changed": sorted(r for r, h in current.items() if a.baseline.get(r) != h),
                "deleted": sorted(r for r in a.baseline if r not in current),
            }

    def diff(self, a):
        d = self.diff_details(a)
        return d["changed"] + d["deleted"]

    def artifact(self, a, rel):
        with self._lock:
            self._verify_roots()
            self._validate(a)
            if not isinstance(rel, (str, os.PathLike)):
                raise IsolationError("path must be a string")
            if _is_excluded(pathlib.Path(rel)):
                raise IsolationError("excluded sensitive path")
            data = _safe_read_bytes(self._attempt_fds[a.attempt_id], rel)
            return {
                "attempt_id": a.attempt_id,
                "path": rel,
                "sha256": hashlib.sha256(data).hexdigest(),
                "bytes": len(data),
            }

    def _promotion_target(self, a, name):
        name = name or f"{a.run_id}-{a.attempt_id[:8]}"
        rel = pathlib.Path(name)
        if rel.is_absolute() or ".." in rel.parts or not rel.parts:
            raise IsolationError(
                "promotion target must be a relative name under the promotion root"
            )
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

    def _promote_cross_process(self, a, name=None, allow_reuse=False):
        """Immutable staging + transactional publication pointer (N).

        The complete current workspace tree is snapshotted into a
        unique staging directory that is never reused and is made
        read-only before publication; then ONE SQLite transaction
        re-checks ownership and swaps the pointer for `name`. The
        pointer transaction is the linearization point: a publisher
        superseded/expired while staging is rejected there and the
        pointer does not move (its staging tree stays orphaned and
        unreferenced); readers resolving the pointer see the whole old
        tree or the whole new tree, never a torn mix. Returns the
        changed+deleted list, like the in-process promote."""
        import json as _json

        self._verify_roots()
        self._validate(a)
        name = name or f"{a.run_id}-{a.attempt_id[:8]}"
        rel = pathlib.Path(name)
        if rel.is_absolute() or ".." in rel.parts or not rel.parts:
            raise IsolationError(
                "promotion target must be a relative name under the promotion root"
            )
        pointer_name = "/".join(rel.parts)
        d = self.diff_details(a)
        # Snapshot the COMPLETE tree (not only changed files): the
        # pointer must reference a self-contained publication.
        ws_fd = self._attempt_fds[a.attempt_id]
        snapshot = {}
        snapshot_bytes = 0
        for rel_file in _walk_files(ws_fd):
            if _is_excluded(pathlib.Path(rel_file)):
                raise IsolationError(f"refusing to promote excluded file: {rel_file}")
            data = _safe_read_bytes(ws_fd, rel_file)
            if _contains_private_key_material(data):
                raise IsolationError(f"refusing to promote private-key material: {rel_file}")
            snapshot_bytes += len(data)
            if snapshot_bytes > MAX_PROMOTE_BYTES:
                raise IsolationError("promotion exceeds snapshot size limit")
            snapshot[rel_file] = data
        if self.diff_details(a) != d:
            raise IsolationError("workspace changed during promotion; retry")
        self._validate(a)
        run_key = hashlib.sha256(a.run_id.encode()).hexdigest()[:16]
        staging_rel = f".staging/{run_key}/g{a.fencing_token}-{a.attempt_id}-{uuid.uuid4().hex}"
        staging_parts = tuple(staging_rel.split("/"))
        files_manifest = {
            rel_file: hashlib.sha256(data).hexdigest()
            for rel_file, data in sorted(snapshot.items())
        }
        manifest_sha256 = hashlib.sha256(
            _json.dumps(files_manifest, sort_keys=True).encode()
        ).hexdigest()
        target_fd = _open_chain(self._root_fds["promotion"], staging_parts, create=True)
        try:
            for rel_file, data in snapshot.items():
                _safe_write_bytes(target_fd, rel_file, data)
            _safe_write_bytes(
                target_fd,
                ".agentoria-promotion.json",
                _json.dumps(
                    {
                        "attempt_id": a.attempt_id,
                        "run_id": a.run_id,
                        "generation": a.fencing_token,
                        "owner": self.owner_id,
                        "status": "complete",
                        "files": files_manifest,
                        "manifest_sha256": manifest_sha256,
                        "promoted_at": time.time(),
                    },
                    sort_keys=True,
                ).encode(),
            )
        finally:
            os.close(target_fd)
        staging_path = self.promotion_root.joinpath(*staging_parts)
        # Immutable by construction (unique name, never written again)
        # and read-only on disk as defense in depth. A same-user
        # process can still chmod; this is not OS immutability.
        for dirpath, _dirnames, filenames in os.walk(staging_path):
            for filename in filenames:
                os.chmod(pathlib.Path(dirpath) / filename, 0o444)
        for dirpath, _dirnames, _filenames in os.walk(staging_path, topdown=False):
            os.chmod(dirpath, 0o555)
        try:
            self._ownership.publish(
                pointer_name,
                a.run_id,
                a.fencing_token,
                self.owner_id,
                a.attempt_id,
                staging_rel,
                manifest_sha256,
                allow_reuse=allow_reuse,
            )
        except self._FencingError as e:
            self.log.append(f"rejected-stale:{a.attempt_id}")
            raise IsolationError(str(e)) from e
        changed = d["changed"] + d["deleted"]
        self.log.append(f"promoted:{a.attempt_id}:{changed}")
        return changed

    def publication(self, name):
        """Current publication pointer metadata for `name`, or None."""
        if self._ownership is None:
            raise IsolationError("publication requires ownership_db (cross-process mode)")
        return self._ownership.publication("/".join(pathlib.Path(name).parts))

    def resolve_publication(self, name, verify=True):
        """Resolve `name` through the publication pointer to its
        immutable staging tree. With verify=True the marker manifest
        is recomputed against the files on disk, so a tampered or
        torn staging tree is refused instead of served."""
        import json as _json

        pointer = self.publication(name)
        if pointer is None:
            return None
        staging = (self.promotion_root / pointer["staging"]).resolve()
        if self.promotion_root not in staging.parents:
            raise IsolationError("publication staging escapes promotion root")
        if verify:
            try:
                marker = _json.loads((staging / ".agentoria-promotion.json").read_text())
            except Exception as e:
                raise IsolationError(f"publication marker unreadable: {e}") from e
            if marker.get("manifest_sha256") != pointer["manifest_sha256"]:
                raise IsolationError("publication manifest mismatch (pointer)")
            files = marker.get("files") or {}
            digest = hashlib.sha256(_json.dumps(files, sort_keys=True).encode()).hexdigest()
            if digest != pointer["manifest_sha256"]:
                raise IsolationError("publication manifest mismatch (marker)")
            for rel_file, expected in files.items():
                data = _safe_read_bytes(staging, rel_file)
                if hashlib.sha256(data).hexdigest() != expected:
                    raise IsolationError(f"publication file tampered or torn: {rel_file}")
        return staging

    def promote(self, a, name=None, allow_reuse=False):
        if self._ownership is not None:
            with self._lock:
                return self._promote_cross_process(a, name, allow_reuse)
        with self._lock:
            """Promote changed/deleted files into promotion_root/<name> only.
            The caller cannot choose an arbitrary destination directory.
            Target freshness (01R.7 L3): a promotion writes an ownership
            marker (.agentoria-promotion.json: attempt/run/time). Writing
            into a non-empty target with no marker (foreign content) or
            another attempt's marker is refused unless allow_reuse=True
            is passed explicitly, so promotions cannot silently merge
            into/overwrite an earlier promotion. Re-promoting by the SAME
            attempt (e.g. applying deletions, or completing a partial
            promotion after a mid-write failure -- marker status
            in-progress) remains allowed."""
            self._verify_roots()
            self._validate(a)
            target = self._promotion_target(a, name)
            d = self.diff_details(a)
            # Snapshot first: content that changes between diff and promotion
            # must not be promoted unreviewed.
            snapshot = {}
            snapshot_bytes = 0
            for rel in d["changed"]:
                if _is_excluded(pathlib.Path(rel)):
                    raise IsolationError(f"refusing to promote excluded file: {rel}")
                data = _safe_read_bytes(self._attempt_fds[a.attempt_id], rel)
                if _contains_private_key_material(data):
                    raise IsolationError(f"refusing to promote private-key material: {rel}")
                snapshot_bytes += len(data)
                if snapshot_bytes > MAX_PROMOTE_BYTES:
                    raise IsolationError("promotion exceeds snapshot size limit")
                snapshot[rel] = data
            if self.diff_details(a) != d:
                raise IsolationError("workspace changed during promotion; retry")
            self._validate(a)  # still current: whole promote is one critical section (H2)
            rel_parts = pathlib.Path(name).parts if name else (f"{a.run_id}-{a.attempt_id[:8]}",)
            if target.exists() and not target.is_dir():
                raise IsolationError("promotion target exists and is not a directory")
            if target.exists() and any(target.iterdir()) and not allow_reuse:
                marker = target / ".agentoria-promotion.json"
                owner = None
                try:
                    import json as _json

                    owner = _json.loads(marker.read_text()).get("attempt_id")
                except Exception:
                    owner = None
                if owner != a.attempt_id:
                    raise IsolationError(
                        "promotion target already contains another promotion or "
                        "foreign content; choose a fresh name or pass allow_reuse=True"
                    )
            # Promotion writes traverse only from the pinned promotion fd,
            # so they cannot land outside the pinned promotion root even if
            # an ancestor of the promotion path was substituted meanwhile.
            target_fd = _open_chain(self._root_fds["promotion"], rel_parts, create=True)
            try:
                import json as _json

                # Ownership marker FIRST, status in-progress (N9): if the
                # write loop fails part-way (disk full, crash), the target
                # is recognizably this attempt's partial promotion and a
                # retry by the same attempt can complete it, instead of
                # being refused as foreign content. Other attempts remain
                # refused. The final marker flips status to complete.
                _safe_write_bytes(
                    target_fd,
                    ".agentoria-promotion.json",
                    _json.dumps(
                        {
                            "attempt_id": a.attempt_id,
                            "run_id": a.run_id,
                            "status": "in-progress",
                            "promoted_at": time.time(),
                        }
                    ).encode(),
                )
                for rel, data in snapshot.items():
                    _safe_write_bytes(target_fd, rel, data)
                for rel in d["deleted"]:
                    _safe_unlink(target_fd, rel)
                _safe_write_bytes(
                    target_fd,
                    ".agentoria-promotion.json",
                    _json.dumps(
                        {
                            "attempt_id": a.attempt_id,
                            "run_id": a.run_id,
                            "status": "complete",
                            "promoted_at": time.time(),
                        }
                    ).encode(),
                )
            finally:
                os.close(target_fd)
            changed = d["changed"] + d["deleted"]
            self.log.append(f"promoted:{a.attempt_id}:{changed}")
            return changed

    def spawn_writer(self, a, rel, delay=0.2):
        """Spawn a child that writes by PATHNAME (01R.7 L4, spike limit).

        The child receives an absolute path and runs with the user's
        privileges: it is NOT capability-confined, fencing does not apply
        to it once running, and cancellation is best-effort process-group
        kill (a child that ignores signals or double-forks can still
        write late; the killpg path also carries a pid-reuse race if the
        leader exits between poll and kill). This models an untrusted writer for cancellation
        tests only; it is not an execution sandbox (see module docstring
        and os_isolation.py -- OS isolation remains BLOCKED)."""
        with self._lock:
            self._validate(a)
            self._verify_roots()
            _ws = os.stat(a.workspace, follow_symlinks=False)
            _pinned = os.fstat(self._attempt_fds[a.attempt_id])
            if (_ws.st_dev, _ws.st_ino) != (_pinned.st_dev, _pinned.st_ino):
                raise IsolationError("workspace identity changed; refusing spawn")
            target = self._path(a, rel)
            if (
                isinstance(delay, bool)
                or not isinstance(delay, (int, float))
                or not math.isfinite(delay)
                or not 0 <= delay <= 60
            ):
                raise IsolationError("invalid delay")
            a.processes = [q for q in a.processes if q.poll() is None]
            code = f"import time,pathlib;time.sleep({float(delay)!r});pathlib.Path({str(target)!r}).write_text('late-write')"
            p = subprocess.Popen(["python3", "-c", code], start_new_session=True)
            a.processes.append(p)
            return p

    def cancel_processes(self, a):
        with self._lock:
            self._own_attempt(a)
            for p in a.processes:
                if p.poll() is None:
                    try:
                        os.killpg(p.pid, 15)
                    except Exception:
                        p.terminate()
                    try:
                        p.wait(timeout=3)
                    except Exception:
                        try:
                            os.killpg(p.pid, 9)
                        except Exception:
                            p.kill()
                        try:
                            p.wait(timeout=3)
                        except Exception:
                            pass
            a.processes = [p for p in a.processes if p.poll() is None]
