import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from isolation import IsolationError, Runner

# Filesystem isolation is implemented on POSIX dir_fd/O_NOFOLLOW only.
# On Windows those primitives do not exist, so the capability is BLOCKED
# there (not silently weakened): Runner operations fail closed, proven by
# test_isolation_fails_closed_without_posix_fd below, and the POSIX-only
# behavior tests skip explicitly instead of erroring.
POSIX_FD = hasattr(os, "O_NOFOLLOW") and os.open in os.supports_dir_fd
SKIP_REASON = "BLOCKED on this platform: dir_fd/O_NOFOLLOW unavailable (Windows filesystem isolation not implemented; Runner fails closed)"


@pytest.fixture
def env(tmp_path):
    if not POSIX_FD:
        pytest.skip(SKIP_REASON)
    orig = tmp_path / "original"
    orig.mkdir()
    (orig / "app.py").write_text('print("hi")\n')
    (orig / "README.md").write_text("desk\n")
    return Runner(tmp_path / "attempts", orig), orig, tmp_path


def test_stale_cannot_write_artifact_or_promote(env):
    r, orig, tmp = env
    a = r.create_attempt("run1")
    r.write(a, "app.py", "a\n")
    r.expire(a)
    b = r.create_attempt("run1")
    r.write(b, "app.py", "b\n")
    with pytest.raises(IsolationError):
        r.write(a, "app.py", "stale\n")
    with pytest.raises(IsolationError):
        r.artifact(a, "app.py")
    with pytest.raises(IsolationError):
        r.promote(a, "target")
    assert (b.workspace / "app.py").read_text() == "b\n"
    assert (orig / "app.py").read_text() == 'print("hi")\n'
    assert any(x.startswith("rejected-stale") for x in r.log)


def test_path_traversal_and_symlink_escape(env):
    r, orig, tmp = env
    a = r.create_attempt("run")
    with pytest.raises(IsolationError):
        r.write(a, "../escape.txt", "x")
    link = a.workspace / "link"
    link.symlink_to(orig, target_is_directory=True)
    with pytest.raises(IsolationError):
        r.write(a, "link/app.py", "x")


def test_parallel_attempts_isolated_and_promotion(env):
    r, orig, tmp = env
    a = r.create_attempt("run")
    r.write(a, "feature.txt", "new\n")
    assert r.diff(a) == ["feature.txt"]
    changed = r.promote(a, "promoted")
    assert changed == ["feature.txt"]
    assert (r.promotion_root / "promoted/feature.txt").read_text() == "new\n"
    assert not (orig / "feature.txt").exists()


def test_cancel_child_prevents_late_write(env):
    r, orig, tmp = env
    a = r.create_attempt("run")
    p = r.spawn_writer(a, "late.txt", delay=0.5)
    r.expire(a)
    time.sleep(0.7)
    assert p.poll() is not None
    assert not (a.workspace / "late.txt").exists()


def test_golden_invalid_not_promoted(env):
    r, orig, tmp = env
    a = r.create_attempt("run")
    r.write(a, "app.py", "broken syntax (\n")
    # Validation gate outside runner: compile must fail, so promotion is withheld by caller.
    with pytest.raises(SyntaxError):
        compile((a.workspace / "app.py").read_text(), "app.py", "exec")
    assert (orig / "app.py").read_text() == 'print("hi")\n'


def test_git_worktree_isolation(tmp_path):
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.check_call(["git", "init", "-q"], cwd=repo)
    subprocess.check_call(["git", "config", "user.email", "validation@example.invalid"], cwd=repo)
    subprocess.check_call(["git", "config", "user.name", "Validation"], cwd=repo)
    (repo / "f.txt").write_text("base\n")
    subprocess.check_call(["git", "add", "."], cwd=repo)
    subprocess.check_call(["git", "commit", "-qm", "base"], cwd=repo)
    wt = tmp_path / "wt"
    subprocess.check_call(["git", "worktree", "add", "-q", str(wt)], cwd=repo)
    (wt / "f.txt").write_text("attempt\n")
    assert (repo / "f.txt").read_text() == "base\n"


def test_independent_runs_do_not_invalidate_each_other(env):
    r, orig, tmp = env
    a = r.create_attempt("run-a")
    b = r.create_attempt("run-b")
    # Creating run-b (and a newer run-b attempt) must not stale run-a.
    r.write(a, "app.py", "a-still-valid\n")
    b2 = r.create_attempt("run-b")
    r.write(a, "feature.txt", "ok\n")
    assert r.artifact(a, "feature.txt")["bytes"] == 3
    with pytest.raises(IsolationError):
        r.write(b, "app.py", "stale\n")
    r.write(b2, "app.py", "b2\n")


def test_secret_files_not_copied(env):
    r, orig, tmp = env
    (orig / ".env").write_text("KEY=do-not-copy\n")
    (orig / "private.key").write_text("k\n")
    (orig / "credentials.json").write_text("{}\n")
    (orig / ".git").mkdir()
    (orig / ".git/config").write_text("x\n")
    a = r.create_attempt("run")
    for name in [".env", "private.key", "credentials.json", ".git/config"]:
        assert not (a.workspace / name).exists(), name
    assert ".env" in a.excluded_files
    with pytest.raises(IsolationError):
        r.write(a, ".env", "x")


def test_symlink_source_rejected(env):
    r, orig, tmp = env
    outside = tmp / "outside.txt"
    outside.write_text("secret\n")
    (orig / "link.txt").symlink_to(outside)
    with pytest.raises(IsolationError):
        r.create_attempt("run")


def test_promote_into_original_or_outside_rejected(env):
    r, orig, tmp = env
    a = r.create_attempt("run")
    r.write(a, "app.py", "changed\n")
    for bad in [str(orig), "../original", "../../etc", "/tmp/evil"]:
        with pytest.raises(IsolationError):
            r.promote(a, bad)
    assert (orig / "app.py").read_text() == 'print("hi")\n'


def test_deleted_files_in_diff_and_promotion(env):
    r, orig, tmp = env
    a = r.create_attempt("run")
    r.promote(a, "stage")  # baseline promotion (no changes)
    target = r.promotion_root / "stage"
    target.mkdir(parents=True, exist_ok=True)
    (target / "README.md").write_text("desk\n")
    (a.workspace / "README.md").unlink()
    assert r.diff_details(a) == {"changed": [], "deleted": ["README.md"]}
    assert r.promote(a, "stage") == ["README.md"]
    assert not (target / "README.md").exists()


# --- Batch 01R.1 recovery: TOCTOU / symlink / hardlink ---
def test_write_through_final_symlink_rejected(env):
    r, orig, tmp = env
    a = r.create_attempt("run")
    outside = tmp / "outside.txt"
    outside.write_text("secret\n")
    (a.workspace / "evil.txt").symlink_to(outside)
    with pytest.raises(IsolationError):
        r.write(a, "evil.txt", "pwned\n")
    assert outside.read_text() == "secret\n"


def test_hardlinked_source_rejected(env):
    r, orig, tmp = env
    outside = tmp / "outside.txt"
    outside.write_text("secret\n")
    os.link(outside, orig / "alias.txt")
    with pytest.raises(IsolationError):
        r.create_attempt("run")


def test_promotion_destination_symlink_component_rejected(env):
    r, orig, tmp = env
    a = r.create_attempt("run")
    r.write(a, "sub/feature.txt", "new\n")
    stage = r.promotion_root / "stage"
    stage.mkdir(parents=True)
    (stage / "sub").symlink_to(orig, target_is_directory=True)
    with pytest.raises(IsolationError):
        r.promote(a, "stage")
    assert not (orig / "feature.txt").exists()


def test_os_isolation_claim_is_blocked_not_pass():
    from os_isolation import capability_report

    rep = capability_report()
    assert rep["os_level_isolation"] == "BLOCKED"
    assert rep["safe_untrusted_code_execution"] == "BLOCKED"
    assert rep["git_worktree_is_sandbox"] is False


def test_hardlink_write_does_not_truncate_outside(env):
    r, orig, tmp = env
    a = r.create_attempt("run")
    outside = tmp / "outside.txt"
    outside.write_text("outside-data")
    import os

    os.link(outside, a.workspace / "link.txt")
    r.write(a, "link.txt", "x")  # 01R.3: atomic rename replaces name, never the outside inode
    assert outside.read_text() == "outside-data"


def test_stale_attempt_cannot_diff(env):
    r, orig, tmp = env
    a = r.create_attempt("run")
    r.expire(a)
    with pytest.raises(IsolationError):
        r.diff(a)


def test_failed_seed_preserves_previous_attempt(env):
    r, orig, tmp = env
    a = r.create_attempt("run")
    (orig / "bad").symlink_to("/etc/hostname")
    with pytest.raises(IsolationError):
        r.create_attempt("run")
    assert a.active and r.write(a, "ok.txt", "still-works")


def test_excluded_symlink_skipped_not_fatal(env):
    r, orig, tmp = env
    (orig / ".env").symlink_to("/etc/hostname")
    a = r.create_attempt("run")
    assert ".env" in a.excluded_files
    assert not (a.workspace / ".env").exists()


def test_root_ancestor_swap_rejected(env):
    r, orig, tmp = env
    a = r.create_attempt("run")
    evil = tmp / "evil"
    evil.mkdir()
    (tmp / "attempts").rename(tmp / "attempts.real")
    (tmp / "attempts").symlink_to(evil)
    with pytest.raises(IsolationError):
        r.write(a, "pwn.txt", "x")
    assert not (evil / a.attempt_id / "pwn.txt").exists()


def test_secret_denylist_bypasses_not_seeded(env):
    r, orig, tmp = env
    for name in [".envrc", ".npmrc", ".git-credentials", "id_ecdsa", "kubeconfig", ".pypirc"]:
        (orig / name).write_text("secret\n")
    (orig / ".kube").mkdir()
    (orig / ".kube/config").write_text("secret\n")
    (orig / ".docker").mkdir()
    (orig / ".docker/config.json").write_text("secret\n")
    a = r.create_attempt("run")
    for name in [
        ".envrc",
        ".npmrc",
        ".git-credentials",
        "id_ecdsa",
        "kubeconfig",
        ".pypirc",
        ".kube/config",
        ".docker/config.json",
    ]:
        assert not (a.workspace / name).exists(), name


# --- Batch 01R.3 Checkpoint 1: atomic write + pinned roots ---
def test_atomic_write_replaces_hardlink_name_without_touching_outside(env):
    r, orig, tmp = env
    a = r.create_attempt("run")
    outside = tmp / "outside.txt"
    outside.write_text("outside-data")
    os.link(outside, a.workspace / "link.txt")
    r.write(a, "link.txt", "new-content")  # rename replaces the name only
    assert outside.read_text() == "outside-data"
    assert (a.workspace / "link.txt").read_text() == "new-content"
    assert os.stat(a.workspace / "link.txt").st_ino != os.stat(outside).st_ino


def test_concurrent_hardlink_creation_cannot_redirect_write(env):
    import threading

    r, orig, tmp = env
    a = r.create_attempt("run")
    outside = tmp / "outside.txt"
    outside.write_text("outside-data")
    stop = False

    def attacker():
        while not stop:
            try:
                os.link(outside, a.workspace / "race.txt")
            except (FileExistsError, FileNotFoundError):
                pass
            try:
                (a.workspace / "race.txt").unlink()
            except FileNotFoundError:
                pass

    t = threading.Thread(target=attacker)
    t.start()
    try:
        for i in range(50):
            r.write(a, "race.txt", f"v{i}")
    finally:
        stop = True
        t.join()
    assert outside.read_text() == "outside-data"


def test_failed_rename_preserves_original_and_leaves_no_temp(env, monkeypatch):
    import isolation as iso

    r, orig, tmp = env
    a = r.create_attempt("run")
    r.write(a, "app.py", "original\n")

    def boom(*a, **k):
        raise OSError("simulated rename failure")

    monkeypatch.setattr(iso.os, "rename", boom)
    with pytest.raises(IsolationError):
        r.write(a, "app.py", "new\n")
    monkeypatch.undo()
    assert (a.workspace / "app.py").read_text() == "original\n"
    assert not [p for p in a.workspace.iterdir() if p.name.startswith(".agentoria-tmp-")]


def test_promotion_ancestor_substitution_cannot_escape(env):
    r, orig, tmp = env
    a = r.create_attempt("run")
    r.write(a, "feature.txt", "new\n")
    evil = tmp / "evil"
    evil.mkdir()
    promo = r.promotion_root
    promo.rename(tmp / "promotion.real")
    promo.symlink_to(evil)
    with pytest.raises(IsolationError):
        r.promote(a, "stage")
    assert not (evil / "stage/feature.txt").exists()


def test_write_preserves_mode_and_content(env):
    r, orig, tmp = env
    a = r.create_attempt("run")
    p = a.workspace / "app.py"
    p.chmod(0o640)
    r.write(a, "app.py", "changed\n")
    assert p.read_text() == "changed\n"
    assert oct(p.stat().st_mode & 0o777) == "0o640"


# --- Batch 01R.6 Checkpoint A / H1: layered secret-seeding policy ---
def test_h1_original_attack_scenario_not_reproducible(env):
    r, orig, tmp = env
    # The exact audit bypasses: ordinary names the old denylist seeded.
    for name in ["prod.env", "config.env", "id_dsa", "auth_token.json", "service-account.json"]:
        (orig / name).write_text("SECRET-VALUE\n")
    (orig / "secrets").mkdir()
    (orig / "secrets/nested.txt").write_text("SECRET-VALUE\n")
    (orig / "credentials").mkdir()
    (orig / "credentials/aws.txt").write_text("SECRET-VALUE\n")
    a = r.create_attempt("run")
    for name in [
        "prod.env",
        "config.env",
        "id_dsa",
        "auth_token.json",
        "service-account.json",
        "secrets/nested.txt",
        "credentials/aws.txt",
    ]:
        assert not (a.workspace / name).exists(), name
        assert name.split("/")[0] in a.excluded_files or name in a.excluded_files, (
            name,
            a.excluded_files,
        )
    # And the agent cannot recreate/read them inside the workspace either.
    for name in ["prod.env", "id_dsa", "auth_token.json", "secrets/x.txt", "credentials/x.txt"]:
        with pytest.raises(IsolationError):
            r.write(a, name, "x")
        with pytest.raises(IsolationError):
            r.read(a, name)
    assert (a.workspace / "app.py").exists()  # legitimate seeding unaffected


def test_h1_adversarial_name_matrix(env):
    r, orig, tmp = env
    rejected = [
        "PROD.ENV",
        "Config.Env",
        "id_rsa",
        "id_ecdsa.pub",
        "id_ed25519",
        "api_key.txt",
        "api-key.json",
        "apikey.txt",
        "client_secret.json",
        "access-token.yaml",
        "refresh_token.txt",
        "private.key",
        "cert.pem",
        "store.p12",
        "keystore.jks",
        "kubeconfig",
        "prod.kubeconfig",
        ".env.local",
        ".envrc",
        ".npmrc",
        ".hidden.txt",
        ".config/settings.json",
        "config.env.bak",
        "prod.env~",
        "aws-credentials",
        "my-password.txt",
        "token.json",
        "auth.json",
        "auth.yaml",
        "deep/nested/secrets/a.py",
        "prod-secrets/a.py",
        "app/credentials/db.txt",
        ".ssh/config",
        "firebase-adminsdk-abc123.json",
        "wallet.dat",
        "backup.keystore",
        "env.production",
    ]
    accepted = [
        "app.py",
        "README.md",
        "config.py",
        "settings.json",
        "auth.py",
        "tokenizer.py",
        "docs/tokenizer.md",
        "environment.py",
        "env_utils.py",
        "identity.py",
        "keyboard.py",
        "monkey.py",
        "account.py",
        "service.py",
        "data.csv",
        "notes.txt",
        ".gitignore",
        ".editorconfig",
        "src/main.rs",
        "Makefile",
        "Dockerfile",
    ]
    for name in rejected:
        p = orig / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("SECRET-VALUE\n")
    for name in accepted:
        p = orig / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("ok\n")
    a = r.create_attempt("run")
    for name in rejected:
        assert not (a.workspace / name).exists(), name
    for name in accepted:
        assert (a.workspace / name).exists(), name


def test_h1_private_key_content_refused_under_any_name(env):
    r, orig, tmp = env
    (orig / "notes.txt").write_text(
        "-----BEGIN OPENSSH PRIVATE KEY-----\nZm9v\n-----END OPENSSH PRIVATE KEY-----\n"
    )
    (orig / "data.bin.txt").write_text("-----BEGIN RSA PRIVATE KEY-----\nZm9v\n")
    a = r.create_attempt("run")
    assert not (a.workspace / "notes.txt").exists() and "notes.txt" in a.excluded_files
    assert not (a.workspace / "data.bin.txt").exists()
    with pytest.raises(IsolationError):
        r.write(a, "innocent.txt", "-----BEGIN PRIVATE KEY-----\nZm9v\n")
    # Planted directly in the workspace (bypassing write): promotion refuses.
    (a.workspace / "planted.txt").write_text("-----BEGIN EC PRIVATE KEY-----\nZm9v\n")
    with pytest.raises(IsolationError):
        r.promote(a, "stage")
    assert not (r.promotion_root / "stage/planted.txt").exists()


def test_h1_excluded_files_recorded_for_owner_review(env):
    r, orig, tmp = env
    (orig / "prod.env").write_text("SECRET-VALUE\n")
    (orig / "secrets").mkdir()
    (orig / "secrets/a.txt").write_text("SECRET-VALUE\n")
    a = r.create_attempt("run")
    assert "prod.env" in a.excluded_files and "secrets" in a.excluded_files


# --- Batch 01R.6 Checkpoint A / H2: atomic fencing ---
def test_h2_supersede_mid_promote_cannot_interleave(env, monkeypatch):
    # Original audit reproduction: superseding after promote's final
    # fencing check, during its write loop, let the stale attempt finish
    # writing into the promotion root. Now the supersede must block until
    # promote linearizes (attempt was still current), and only then win.
    import threading

    import isolation as iso

    r, orig, tmp = env
    a = r.create_attempt("run")
    r.write(a, "app.py", "current\n")
    r.write(a, "b.txt", "current2\n")
    real = iso._safe_write_bytes
    state = {}

    def hooked(root, rel, data):
        if rel in ("app.py", "b.txt") and "t" not in state:
            state["t"] = threading.Thread(
                target=lambda: state.__setitem__("b", r.create_attempt("run"))
            )
            state["t"].start()
            state["t"].join(0.3)
            state["blocked"] = state["t"].is_alive()  # supersede cannot interleave
            state["still_active"] = a.active
        return real(root, rel, data)

    monkeypatch.setattr(iso, "_safe_write_bytes", hooked)
    assert sorted(r.promote(a, "stage")) == ["app.py", "b.txt"]
    assert state["blocked"] and state["still_active"]
    state["t"].join(5)
    assert not state["t"].is_alive()  # no deadlock
    assert (r.promotion_root / "stage/app.py").read_text() == "current\n"
    # After linearization the new attempt owns the run; old worker is stale.
    assert not a.active
    with pytest.raises(IsolationError):
        r.write(a, "app.py", "stale\n")
    with pytest.raises(IsolationError):
        r.promote(a, "stage2")
    r.write(state["b"], "app.py", "new-owner\n")


def test_h2_supersede_wins_first_promote_rejected(env):
    r, orig, tmp = env
    a = r.create_attempt("run")
    r.write(a, "app.py", "old\n")
    b = r.create_attempt("run")  # supersede linearizes first
    with pytest.raises(IsolationError):
        r.promote(a, "stage")
    assert not (r.promotion_root / "stage").exists()
    r.write(b, "app.py", "new\n")
    assert r.promote(b, "stage") == ["app.py"]
    assert (r.promotion_root / "stage/app.py").read_text() == "new\n"


def test_h2_expire_then_reacquire_old_worker_rejected(env):
    r, orig, tmp = env
    a = r.create_attempt("run")
    r.write(a, "app.py", "a\n")
    r.expire(a)
    assert a.lease_status == "expired"
    b = r.create_attempt("run")  # lease reacquired by a newer attempt
    for op in (
        lambda: r.write(a, "app.py", "stale\n"),
        lambda: r.read(a, "app.py"),
        lambda: r.diff(a),
        lambda: r.artifact(a, "app.py"),
        lambda: r.promote(a, "stage"),
        lambda: r.spawn_writer(a, "late.txt"),
    ):
        with pytest.raises(IsolationError):
            op()
    r.write(b, "app.py", "b\n")
    assert r.read(b, "app.py") == "b\n"


def test_h2_concurrent_write_expire_and_promote_supersede_races(env):
    import threading

    r, orig, tmp = env
    for i in range(30):
        a = r.create_attempt(f"race-{i}")
        r.write(a, "app.py", "v0\n")
        errors = []

        def writer():
            try:
                for j in range(20):
                    r.write(a, "app.py", f"v{j}\n")
            except IsolationError:
                errors.append("stale")

        def expirer():
            time.sleep(0.001 * (i % 5))
            r.expire(a)

        ts = [threading.Thread(target=writer), threading.Thread(target=expirer)]
        [t.start() for t in ts]
        [t.join(10) for t in ts]
        assert not any(t.is_alive() for t in ts)  # no deadlock
        # Whatever linearized, content is a whole written version, never torn,
        # and after expiry the attempt can never write again.
        assert (a.workspace / "app.py").read_text() in {f"v{j}\n" for j in range(20)} | {"v0\n"}
        with pytest.raises(IsolationError):
            r.write(a, "app.py", "after\n")
    for i in range(20):
        a = r.create_attempt(f"promo-{i}")
        r.write(a, "app.py", "x\n")
        out = {}

        def promoter():
            try:
                out["promoted"] = r.promote(a, f"stage-{i}")
            except IsolationError:
                out["promoted"] = None

        def superseder():
            out["b"] = r.create_attempt(f"promo-{i}")

        ts = [threading.Thread(target=promoter), threading.Thread(target=superseder)]
        [t.start() for t in ts]
        [t.join(10) for t in ts]
        assert not any(t.is_alive() for t in ts)
        stage = r.promotion_root / f"stage-{i}/app.py"
        # Either promote linearized while current (file present, whole) or
        # supersede won first (no promotion at all). Never a stale partial.
        if out["promoted"] is None:
            assert not stage.exists()
        else:
            assert stage.read_text() == "x\n"
        with pytest.raises(IsolationError):
            r.write(a, "app.py", "stale\n")


def test_h2_expire_blocks_until_write_linearizes(env, monkeypatch):
    import threading

    import isolation as iso

    r, orig, tmp = env
    a = r.create_attempt("run")
    real = iso._safe_write_bytes
    state = {}

    def hooked(root, rel, data):
        if rel == "app.py" and "t" not in state:
            state["t"] = threading.Thread(target=lambda: r.expire(a))
            state["t"].start()
            state["t"].join(0.3)
            state["blocked"] = state["t"].is_alive()
        return real(root, rel, data)

    monkeypatch.setattr(iso, "_safe_write_bytes", hooked)
    r.write(a, "app.py", "written-while-current\n")
    assert state["blocked"]
    state["t"].join(5)
    assert not state["t"].is_alive()
    assert (a.workspace / "app.py").read_text() == "written-while-current\n"
    with pytest.raises(IsolationError):
        r.write(a, "app.py", "stale\n")


# --- Batch 01R.7 Checkpoint B: M9/L3/L4/L5 ---
def test_l3_promotion_target_reuse_refused(env):
    r, orig, tmp = env
    a = r.create_attempt("run")
    r.write(a, "feature.txt", "new\n")
    assert r.promote(a, "stage") == ["feature.txt"]
    assert (r.promotion_root / "stage/.agentoria-promotion.json").exists()
    b = r.create_attempt("run")
    r.write(b, "feature.txt", "other\n")
    with pytest.raises(IsolationError):
        r.promote(b, "stage")  # other attempt's target
    assert (r.promotion_root / "stage/feature.txt").read_text() == "new\n"  # not overwritten
    assert r.promote(b, "stage", allow_reuse=True) == ["feature.txt"]  # explicit reuse
    # Foreign non-empty target without marker is refused too.
    foreign = r.promotion_root / "foreign"
    foreign.mkdir()
    (foreign / "x.txt").write_text("x")
    with pytest.raises(IsolationError):
        r.promote(b, "foreign")
    assert (foreign / "x.txt").read_text() == "x"


def test_l5_attempt_fd_and_reap(env):
    r, orig, tmp = env
    a = r.create_attempt("run")
    r.write(a, "f.txt", "x")
    assert a.attempt_id in r._attempt_fds
    r.expire(a)
    assert a.attempt_id not in r._attempt_fds  # fd released on expire
    b = r.create_attempt("run")
    c = r.create_attempt("run")  # b superseded
    assert b.attempt_id not in r._attempt_fds and c.attempt_id in r._attempt_fds
    reaped = r.reap_inactive(remove_workspaces=True)
    assert set(reaped) == {a.attempt_id, b.attempt_id}
    assert not a.workspace.exists() and c.workspace.exists()
    assert r.write(c, "ok.txt", "still-current")  # fencing unaffected by reap
    assert r.reap_inactive() == []


def test_m9_single_process_boundary_documented():
    import os
    import sys

    import isolation

    assert "SINGLE-PROCESS BOUNDARY" in isolation.Runner.__doc__
    assert "BLOCKED" in isolation.Runner.__doc__
    assert "PATHNAME" in isolation.Runner.spawn_writer.__doc__
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "reliability"))
    from service import ResourceManager

    assert "SINGLE-PROCESS BOUNDARY" in ResourceManager.__doc__


# --- Batch 01R.8 Checkpoint C: N1/N9 ---
def test_n1_double_extension_and_variant_secrets_not_seeded(env):
    r, orig, tmp = env
    rejected = [
        "prod.env.txt",
        "cert.p12.txt",
        "key.pem.txt",
        "token.json.txt",
        "wallet.dat.txt",
        "signing.p12.bak.txt",
        "prod.env.local",
        "config.env.production",
        "kubeconfig.yaml",
        "kube-config.yaml",
        "terraform.tfstate",
        "prod.tfvars",
        "authkey.p8",
        "deploy_key.json",
        "signing-key.json",
        "key.json",
        "ssh_key",
        "access-key.json",
        "shadow",
        "envrc.txt",
        "prod.env/config.txt",
        "id_rsa/config.txt",
    ]
    accepted = [
        "monkey.json",
        "keyboard.json",
        "tokenizer.json",
        "environment.txt",
        "envelope.txt",
        "config.json",
        "hockey.json",
        "token.py",
        "key.py",
    ]
    for name in rejected + accepted:
        p = orig / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x\n")
    a = r.create_attempt("run")
    for name in rejected:
        assert not (a.workspace / name).exists(), name
    for name in accepted:
        assert (a.workspace / name).exists(), name
    for name in ["prod.env.txt", "prod.env/config.txt", "id_rsa/config.txt"]:
        with pytest.raises(IsolationError):
            r.write(a, name, "x")
        with pytest.raises(IsolationError):
            r.read(a, name)


def test_n9_promote_partial_failure_retry_same_attempt(env, monkeypatch):
    import json

    import isolation as iso

    r, orig, tmp = env
    a = r.create_attempt("run")
    r.write(a, "one.txt", "1")
    r.write(a, "two.txt", "2")
    real = iso._safe_write_bytes

    def flaky(root, rel, data):
        if rel == "two.txt":
            raise iso.IsolationError("simulated disk full")
        return real(root, rel, data)

    monkeypatch.setattr(iso, "_safe_write_bytes", flaky)
    with pytest.raises(IsolationError):
        r.promote(a, "stage")
    marker = json.loads((r.promotion_root / "stage/.agentoria-promotion.json").read_text())
    assert marker["attempt_id"] == a.attempt_id and marker["status"] == "in-progress"
    monkeypatch.setattr(iso, "_safe_write_bytes", real)
    # Same attempt completes its partial promotion; content is whole.
    assert sorted(r.promote(a, "stage")) == ["one.txt", "two.txt"]
    assert (r.promotion_root / "stage/two.txt").read_text() == "2"
    marker = json.loads((r.promotion_root / "stage/.agentoria-promotion.json").read_text())
    assert marker["status"] == "complete"
    # Another attempt is still refused.
    b = r.create_attempt("run")
    r.write(b, "one.txt", "other")
    with pytest.raises(IsolationError):
        r.promote(b, "stage")
    # Promote onto an existing file is a typed error, not NotADirectoryError.
    (r.promotion_root / "afile").write_text("z")
    with pytest.raises(IsolationError):
        r.promote(b, "afile")


def test_n9_runner_lifecycle_typed_errors(env, tmp_path):
    import os

    import isolation as iso

    r, orig, tmp = env
    a = r.create_attempt("run")
    with pytest.raises(IsolationError):
        r.write(a, "b.txt", b"bytes")
    (a.workspace / "bin.dat").write_bytes(b"\xff\xfe")
    with pytest.raises(IsolationError):
        r.read(a, "bin.dat")
    assert r.artifact(a, "bin.dat")["bytes"] == 2  # binary via artifact still works
    with pytest.raises(IsolationError):
        r.create_attempt("../escape")
    with pytest.raises(IsolationError):
        r.create_attempt("")
    # Missing original: no directories created, no fd leaked.
    before = len(os.listdir("/proc/self/fd"))
    with pytest.raises(IsolationError):
        iso.Runner(tmp_path / "att", tmp_path / "missing", tmp_path / "promo")
    assert not (tmp_path / "att").exists() and not (tmp_path / "promo").exists()
    assert len(os.listdir("/proc/self/fd")) == before
    # Foreign expire is refused and does not touch the attempt.
    r2 = iso.Runner(tmp_path / "att2", orig, tmp_path / "promo2")
    a2 = r2.create_attempt("run")
    with pytest.raises(IsolationError):
        r.expire(a2)
    assert a2.active
    r2.write(a2, "ok.txt", "still mine")
    # Use after close is typed.
    r2.close()
    with pytest.raises(IsolationError):
        r2.write(a2, "x.txt", "y")
    with pytest.raises(IsolationError):
        r2.create_attempt("run")
    with pytest.raises(IsolationError):
        r2.diff(a2)


def test_n9_file_count_and_depth_caps(env, monkeypatch):
    import isolation as iso

    r, orig, tmp = env
    for i in range(20):
        (orig / f"f{i}.txt").write_text("x")
    monkeypatch.setattr(iso, "MAX_FILES", 10)
    with pytest.raises(IsolationError):
        r.create_attempt("run")
    monkeypatch.setattr(iso, "MAX_FILES", 10000)
    deep = orig
    for _i in range(20):
        deep = deep / "d"
        deep.mkdir()
    (deep / "f.txt").write_text("x")
    monkeypatch.setattr(iso, "MAX_DEPTH", 5)
    with pytest.raises(IsolationError):
        r.create_attempt("run2")


def test_d2_session_cookie_and_datastore_files_not_seeded(env):

    r, orig, tmp = env
    for n in [
        "private.json",
        "auth.txt",
        "cookies.json",
        "session.json",
        "bearer.txt",
        "jwt.json",
        "otp.txt",
        "login.json",
        "keystore.json",
        "export.har",
        "app.db",
        "db.sqlite",
        "dump.sql",
        "dotenv.txt",
        "wp-config.php",
        "local_settings.py",
        "htpasswd",
    ]:
        (orig / n).write_text("secret-ish")
    for n in ["auth.py", "session.py", "schema.sql", "config.json", "settings.py"]:
        (orig / n).write_text("code")
    a = r.create_attempt("run")
    for n in [
        "private.json",
        "cookies.json",
        "session.json",
        "app.db",
        "dump.sql",
        "wp-config.php",
        "local_settings.py",
    ]:
        assert n in a.excluded_files and not (a.workspace / n).exists(), n
    for n in ["auth.py", "session.py", "schema.sql", "config.json", "settings.py"]:
        assert (a.workspace / n).exists(), n
    with pytest.raises(IsolationError):
        r.write(a, "cookies.json", "x")


@pytest.mark.skipif(not POSIX_FD, reason=SKIP_REASON)
def test_01r10_secret_classes_and_content(tmp_path):
    orig = tmp_path / "orig"
    orig.mkdir()
    for n in [
        "wallet.json",
        "oauth.json",
        "npmrc",
        "shadow.txt",
        "totp.txt",
        "key.age",
        "backup.zip",
        "dump.json",
    ]:
        (orig / n).write_text("x\n")
    (orig / "notes.txt").write_text("token ghp_" + "A" * 36 + "\n")
    (orig / "main.py").write_text("print(1)\n")
    r = Runner(tmp_path / "root", orig)
    a = r.create_attempt("run")
    for n in [
        "wallet.json",
        "oauth.json",
        "npmrc",
        "shadow.txt",
        "totp.txt",
        "key.age",
        "backup.zip",
        "dump.json",
        "notes.txt",
    ]:
        assert not (a.workspace / n).exists(), n
    assert (a.workspace / "main.py").exists()


def test_isolation_fails_closed_without_posix_fd(tmp_path, monkeypatch):
    # Runs on every platform: without dir_fd/O_NOFOLLOW the Runner must
    # refuse (IsolationError), never fall back to pathname-based access.

    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    orig = tmp_path / "orig"
    orig.mkdir()
    (orig / "app.py").write_text("print(1)\n")
    with pytest.raises(IsolationError):
        r = Runner(tmp_path / "attempts", orig)
        r.create_attempt("run")


def test_h9_compound_secret_filenames_denied_code_names_allowed():
    """H9: bearer/session/totp/recovery/pwd must deny compound data
    filenames, not only exact bare stems; code files keep seeding."""
    import isolation as iso

    denied = [
        "bearer.txt",
        "my-bearer.txt",
        "bearer-token.json",
        "bearertoken.txt",
        "session.json",
        "my-session.json",
        "session-data.txt",
        "sessiondata.json",
        "totp.json",
        "my-totp.txt",
        "totp-secret.yaml",
        "recovery.txt",
        "recovery-codes.txt",
        "recovery_codes.json",
        "recoverycodes.md",
        "account-recovery.txt",
        "pwd.txt",
        "admin-pwd.json",
        "pwdfile",
        "my_pwd.csv",
    ]
    for name in denied:
        assert iso.ingestion_decision(name)["decision"] == "deny", name
    for name in ["session.py", "bearer.py", "recovery.py", "pwd.py", "totp.py", "notes.txt"]:
        assert iso.ingestion_decision(name)["decision"] == "allow", name
