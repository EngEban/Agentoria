"""Checkpoint N+O tests: persistent cross-process Runner fencing and
promotion (spawn workers, shared SQLite ownership), plus the explicit
secret-ingestion policy table."""

import multiprocessing as mp
import os
import stat
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from isolation import INGESTION_POLICY, IsolationError, Runner, ingestion_decision

POSIX_FD = hasattr(os, "O_NOFOLLOW") and os.open in os.supports_dir_fd
SKIP_REASON = (
    "BLOCKED on this platform: dir_fd/O_NOFOLLOW unavailable "
    "(Windows filesystem isolation not implemented; Runner fails closed)"
)


@pytest.fixture(autouse=True)
def _restore_modes(tmp_path):
    yield
    # Published staging trees are read-only by design; restore modes so
    # pytest can clean the tmp tree.
    for dirpath, _dirnames, filenames in os.walk(tmp_path):
        try:
            os.chmod(dirpath, 0o755)
        except OSError:
            pass
        for name in filenames:
            try:
                os.chmod(os.path.join(dirpath, name), 0o644)
            except OSError:
                pass


def _env(tmp_path):
    if not POSIX_FD:
        pytest.skip(SKIP_REASON)
    orig = tmp_path / "original"
    orig.mkdir(exist_ok=True)
    (orig / "app.py").write_text("base\n")
    (orig / "README.md").write_text("desk\n")
    return orig, tmp_path / "ownership.db"


def _runner(tmp_path, orig, db, owner, **kw):
    return Runner(tmp_path / "attempts", orig, ownership_db=db, owner_id=owner, **kw)


# --- spawn workers (module-level, picklable args) ---
def _claim_then_race(root, orig, db, owner, run_id, claimed_q, go, result_q):
    r = Runner(root, orig, ownership_db=db, owner_id=owner)
    a = r.create_attempt(run_id)
    claimed_q.put((owner, a.fencing_token))
    go.wait(timeout=30)
    try:
        r.write(a, "app.py", f"{owner}\n")
        r.promote(a, "stage")
        result_q.put((owner, a.fencing_token, "ok"))
    except Exception as e:
        result_q.put((owner, a.fencing_token, type(e).__name__))


def _claim_hold(root, orig, db, owner, lease_s, claimed_q, go, result_q):
    r = Runner(root, orig, ownership_db=db, owner_id=owner)
    a = r.create_attempt("run", lease_s=lease_s)
    r.write(a, "app.py", f"{owner}\n")
    claimed_q.put((owner, a.fencing_token))
    go.wait(timeout=30)
    try:
        r.promote(a, "stage")
        result_q.put((owner, a.fencing_token, "ok"))
    except Exception as e:
        result_q.put((owner, a.fencing_token, type(e).__name__))


def _publish_race(root, orig, db, owner, run_id, claimed_q, go, result_q):
    r = Runner(root, orig, ownership_db=db, owner_id=owner)
    a = r.create_attempt(run_id)
    r.write(a, "app.py", f"{run_id}\n")
    claimed_q.put((owner, a.fencing_token))
    go.wait(timeout=30)
    try:
        r.promote(a, "shared-name")
        result_q.put((run_id, "ok"))
    except Exception as e:
        result_q.put((run_id, type(e).__name__))


def _spawn(target, args_list):
    ctx = mp.get_context("spawn")
    claimed_q, result_q, go = ctx.Queue(), ctx.Queue(), ctx.Event()
    ps = [ctx.Process(target=target, args=(*a, claimed_q, go, result_q)) for a in args_list]
    [p.start() for p in ps]
    claimed = [claimed_q.get(timeout=120) for _ in ps]
    go.set()
    results = [result_q.get(timeout=120) for _ in ps]
    [p.join(timeout=120) for p in ps]
    assert all(p.exitcode == 0 for p in ps), [p.exitcode for p in ps]
    return claimed, results


def test_spawn_claim_race_exactly_one_current_publishes(tmp_path):
    orig, db = _env(tmp_path)
    args = [(str(tmp_path / "attempts"), str(orig), str(db), f"p{i}", "run") for i in range(4)]
    claimed, results = _spawn(_claim_then_race, args)
    generations = sorted(g for _o, g in claimed)
    assert generations == [1, 2, 3, 4]  # monotonic, never reused
    winners = [r for r in results if r[2] == "ok"]
    assert len(winners) == 1 and winners[0][1] == 4  # only max generation
    assert sum(1 for r in results if r[2] == "IsolationError") == 3
    r = _runner(tmp_path, orig, db, "reader")
    pointer = r.publication("stage")
    assert pointer["generation"] == 4 and pointer["owner"] == winners[0][0]
    resolved = r.resolve_publication("stage")
    assert (resolved / "app.py").read_text() == f"{winners[0][0]}\n"
    assert (resolved / "README.md").read_text() == "desk\n"  # complete tree


def test_spawn_lease_expiry_then_reclaim_fences_old_process(tmp_path):
    orig, db = _env(tmp_path)
    ctx = mp.get_context("spawn")
    claimed_q, result_q, go = ctx.Queue(), ctx.Queue(), ctx.Event()
    p = ctx.Process(
        target=_claim_hold,
        args=(
            str(tmp_path / "attempts"),
            str(orig),
            str(db),
            "old-process",
            0.3,
            claimed_q,
            go,
            result_q,
        ),
    )
    p.start()
    owner, generation = claimed_q.get(timeout=120)
    assert generation == 1
    time.sleep(0.5)  # lease lapses while the old process still holds it
    r = _runner(tmp_path, orig, db, "new-process")
    b = r.create_attempt("run")
    assert b.fencing_token == 2
    r.write(b, "app.py", "new\n")
    r.promote(b, "stage")
    go.set()  # old process now tries to publish over the new owner
    result = result_q.get(timeout=120)
    p.join(timeout=60)
    assert p.exitcode == 0
    assert result == ("old-process", 1, "IsolationError")
    assert r.publication("stage")["generation"] == 2
    assert (r.resolve_publication("stage") / "app.py").read_text() == "new\n"


def test_spawn_publication_name_race_one_run_wins(tmp_path):
    orig, db = _env(tmp_path)
    args = [(str(tmp_path / "attempts"), str(orig), str(db), f"p{i}", f"run-{i}") for i in range(3)]
    _claimed, results = _spawn(_publish_race, args)
    winners = [r for r in results if r[1] == "ok"]
    assert len(winners) == 1, results
    r = _runner(tmp_path, orig, db, "reader")
    assert r.publication("shared-name")["run_id"] == winners[0][0]
    assert (r.resolve_publication("shared-name") / "app.py").read_text() == f"{winners[0][0]}\n"


def test_generation_monotonic_across_restart_and_close(tmp_path):
    orig, db = _env(tmp_path)
    r1 = _runner(tmp_path, orig, db, "p1")
    a = r1.create_attempt("run")
    assert a.fencing_token == 1
    r1.close()
    r2 = _runner(tmp_path, orig, db, "p2")
    b = r2.create_attempt("run")
    assert b.fencing_token == 2  # not reset
    r2.expire(b)
    c = r2.create_attempt("run")
    assert c.fencing_token == 3
    # Independent run has its own generation space.
    d = r2.create_attempt("other")
    assert d.fencing_token == 1


def test_renew_expire_cas_and_lease_lapse(tmp_path):
    orig, db = _env(tmp_path)
    r1 = _runner(tmp_path, orig, db, "p1", lease_s=0.4)
    r2 = _runner(tmp_path, orig, db, "p2")
    a = r1.create_attempt("run")
    expiry = r1.renew_attempt(a, lease_s=30)
    assert expiry > time.time() + 10
    b = r2.create_attempt("run")  # supersedes generation 1
    with pytest.raises(IsolationError):
        r1.renew_attempt(a)  # stale generation cannot renew
    r1.expire(a)  # CAS: must not expire the successor
    r2.write(b, "app.py", "b\n")
    with pytest.raises(IsolationError):
        r1.write(a, "app.py", "stale\n")
    # Lease lapse without supersede also fences, and cannot be renewed.
    c = r2.create_attempt("short", lease_s=0.2)
    time.sleep(0.35)
    with pytest.raises(IsolationError):
        r2.write(c, "app.py", "late\n")
    with pytest.raises(IsolationError):
        r2.renew_attempt(c, lease_s=30)
    d = r2.create_attempt("short")
    assert d.fencing_token == c.fencing_token + 1
    r2.write(d, "app.py", "fresh\n")


def test_publication_pointer_immutable_staging_and_tamper(tmp_path):
    orig, db = _env(tmp_path)
    r = _runner(tmp_path, orig, db, "p1")
    a = r.create_attempt("run")
    r.write(a, "app.py", "v1\n")
    (a.workspace / "README.md").unlink()
    assert r.promote(a, "stage") == ["app.py", "README.md"]
    first = r.resolve_publication("stage")
    assert (first / "app.py").read_text() == "v1\n"
    assert not (first / "README.md").exists()  # deletion in complete tree
    mode = stat.S_IMODE(os.stat(first / "app.py").st_mode)
    assert mode == 0o444  # read-only staging
    if os.geteuid() != 0:  # root bypasses mode bits; mode asserted above
        with pytest.raises(PermissionError):
            (first / "app.py").write_text("tamper\n")
    b = r.create_attempt("run")
    r.write(b, "app.py", "v2\n")
    r.promote(b, "stage")
    second = r.resolve_publication("stage")
    assert second != first
    assert (second / "app.py").read_text() == "v2\n"
    assert (first / "app.py").read_text() == "v1\n"  # old tree untouched
    assert [h["generation"] for h in r._ownership.publication_history("stage")] == [1, 2]
    # Tamper detection: chmod back and modify -> verification refuses.
    os.chmod(second, 0o755)
    os.chmod(second / "app.py", 0o644)
    (second / "app.py").write_text("tampered\n")
    with pytest.raises(IsolationError):
        r.resolve_publication("stage")


def test_publication_name_ownership_and_allow_reuse(tmp_path):
    orig, db = _env(tmp_path)
    r = _runner(tmp_path, orig, db, "p1")
    a = r.create_attempt("run-a")
    r.write(a, "app.py", "a\n")
    r.promote(a, "stage")
    b = r.create_attempt("run-b")
    r.write(b, "app.py", "b\n")
    with pytest.raises(IsolationError):
        r.promote(b, "stage")  # name belongs to run-a
    assert (r.resolve_publication("stage") / "app.py").read_text() == "a\n"
    r.promote(b, "stage", allow_reuse=True)
    assert (r.resolve_publication("stage") / "app.py").read_text() == "b\n"
    assert r.publication("missing") is None
    assert r.resolve_publication("missing") is None


def test_ownership_db_foreign_shape_refused(tmp_path):
    orig, db = _env(tmp_path)
    import sqlite3

    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE runner_ownership (run_id TEXT)")
    conn.commit()
    conn.close()
    with pytest.raises(IsolationError):
        _runner(tmp_path, orig, db, "p1")


def test_in_process_mode_unchanged_without_ownership_db(tmp_path):
    orig, _db = _env(tmp_path)
    r = Runner(tmp_path / "attempts", orig)
    a = r.create_attempt("run")
    assert a.fencing_token == 1 and a.owner is None
    r.write(a, "app.py", "x\n")
    assert r.promote(a, "stage") == ["app.py"]
    with pytest.raises(IsolationError):
        r.renew_attempt(a)
    with pytest.raises(IsolationError):
        r.publication("stage")


# --- Checkpoint O: explicit secret-ingestion policy ---
POLICY_MATRIX = [
    # (path, decision, reason)
    ("secrets/prod.txt", "deny", "sensitive-directory"),
    ("config/credentials/x.json", "deny", "sensitive-directory"),
    (".ssh/config", "deny", "sensitive-directory"),
    (".hidden-file", "deny", "hidden"),
    (".config/app.json", "deny", "hidden"),
    ("prod.env", "deny", "env-file"),
    ("config.env.production", "deny", "env-file"),
    (".envrc", "deny", "env-file"),
    ("prod.env.txt", "deny", "env-file"),
    ("cert.p12", "deny", "key-material"),
    ("id_rsa", "deny", "key-material"),
    ("id_ed25519.pub", "deny", "key-material"),
    ("signing.p8", "deny", "key-material"),
    ("auth_token.json", "deny", "credential-name"),
    ("service-account.json", "deny", "known-credential-file"),
    ("token.json", "deny", "credential-name"),
    ("session.json", "deny", "credential-name"),
    ("cookies.json", "deny", "credential-name"),
    ("kubeconfig.yaml", "deny", "known-credential-file"),
    ("wallet.json", "deny", "known-credential-file"),
    ("oauth.json", "deny", "known-credential-file"),
    (".npmrc", "deny", "known-credential-file"),
    ("shadow.txt", "deny", "known-credential-file"),
    ("wp-config.php", "deny", "known-credential-file"),
    ("app.db", "deny", "data-store"),
    ("dump.sql", "deny", "data-store"),
    ("export.har", "deny", "data-store"),
    ("backup.zip", "deny", "archive"),
    ("src.tar.gz", "deny", "archive"),
    ("app.py", "allow", "ordinary-source"),
    ("auth.py", "allow", "ordinary-source"),
    ("session.py", "allow", "ordinary-source"),
    ("settings.py", "allow", "ordinary-source"),
    ("tokenizer.json", "allow", "ordinary-source"),
    ("monkey.json", "allow", "ordinary-source"),
    ("schema.sql", "allow", "ordinary-source"),
    ("config.json", "allow", "generic-config"),
    ("settings.json", "allow", "generic-config"),
    ("database.yml", "allow", "generic-config"),
    (".gitignore", "allow", "safe-dotfile"),
    (".editorconfig", "allow", "safe-dotfile"),
]


def test_secret_ingestion_policy_table_is_explicit():
    for path, decision, reason in POLICY_MATRIX:
        got = ingestion_decision(path)
        assert got == {"decision": decision, "reason": reason}, (path, got)
    # Every policy-table row is exercised by the matrix or content layer.
    covered = {reason for _p, _d, reason in POLICY_MATRIX}
    covered.add(ingestion_decision("notes.txt", b"-----BEGIN PRIVATE KEY-----\n")["reason"])
    assert covered == {row[0] for row in INGESTION_POLICY}
    # Content layer denies under an innocuous name; clean content allows.
    assert ingestion_decision("notes.txt", b"hello\n")["decision"] == "allow"
    assert ingestion_decision("config.json", b"-----BEGIN OPENSSH PRIVATE KEY-----\n") == {
        "decision": "deny",
        "reason": "private-key-content",
    }


def test_secret_ingestion_policy_applied_at_seed_write_promote(tmp_path):
    orig, db = _env(tmp_path)
    denied = ["prod.env", "auth_token.json", "backup.zip", "app.db"]
    allowed = ["config.json", "settings.py", "tokenizer.json"]
    for name in denied + allowed:
        (orig / name).write_text("content\n")
    (orig / "notes.txt").write_text("-----BEGIN PRIVATE KEY-----\n")
    r = _runner(tmp_path, orig, db, "p1")
    a = r.create_attempt("run")
    for name in denied + ["notes.txt"]:
        assert not (a.workspace / name).exists(), name
        assert name in a.excluded_files, name
    for name in allowed:
        assert (a.workspace / name).exists(), name
    for name in denied:
        with pytest.raises(IsolationError):
            r.write(a, name, "x\n")
        with pytest.raises(IsolationError):
            r.read(a, name)
        with pytest.raises(IsolationError):
            r.artifact(a, name)
    with pytest.raises(IsolationError):
        r.write(a, "innocent.txt", "-----BEGIN PRIVATE KEY-----\n")
    # A denied file smuggled directly into the workspace cannot promote.
    (a.workspace / "prod.env").write_text("SECRET=1\n")
    with pytest.raises(IsolationError):
        r.promote(a, "stage")
    assert r.publication("stage") is None


def test_secret_policy_unicode_confusables_and_token_shapes():
    # Cyrillic/Greek lookalikes, combining marks, zero-width chars.
    for path in (
        "ѕecret.txt",  # Cyrillic ѕ
        "раssword.json",  # Cyrillic р, а
        "tоken.json",  # Cyrillic о
        "se\u0301cret.txt",  # combining acute
        "sec\u200bret.txt",  # zero-width space
        "ａｐｉｋｅｙ.json",  # fullwidth
        "credentials/notes.txt",
        "сredentials/notes.txt",  # Cyrillic с in dir
    ):
        assert ingestion_decision(path)["decision"] == "deny", path
    # Known token shapes by content, incl. UTF-16 and zero-width evasion.
    tokens = [
        b"AKIA" + b"A" * 16,
        b"AIza" + b"B" * 35,
        b"xoxb-" + b"1234567890-abcdefghij",
        b"github_pat_" + b"C" * 40,
        b"glpat-" + b"D" * 24,
        b"sk_live_" + b"E" * 24,
        b"npm_" + b"F" * 36,
    ]
    for token in tokens:
        assert ingestion_decision("notes.txt", b"key=" + token)["decision"] == "deny", token
        assert (
            ingestion_decision("notes.txt", ("key=" + token.decode()).encode("utf-16-le"))[
                "decision"
            ]
            == "deny"
        ), token
    assert (
        ingestion_decision("notes.txt", "-----BEGIN\u200b PRIVATE KEY-----".encode())["decision"]
        == "deny"
    )
    # Ordinary content still allowed.
    assert ingestion_decision("notes.txt", b"hello world\n")["decision"] == "allow"


def test_fencing_past_clock_rejected(tmp_path):
    import time

    from fencing import FencingError, OwnershipStore

    store = OwnershipStore(tmp_path / "own.db")
    gen = store.claim("run", "owner", "att", lease_s=60)
    assert store.validate("run", gen, "owner", "att")
    # A past `now` must not validate an expired lease / publish stale.
    with pytest.raises(FencingError):
        store.validate("run", gen, "owner", "att", now=time.time() - 10000)
    with pytest.raises(FencingError):
        store.publish(
            "pub", "run", gen, "owner", "att", "staging", "a" * 64, now=time.time() - 10000
        )
    with pytest.raises(FencingError):
        store.claim("run", "other", "att2", now=time.time() + 10000)
