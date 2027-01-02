import os
import subprocess
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(__file__))
# now= offsets are relative to time.time(): _valid_now rejects past/future time travel
from service import (
    BudgetExceeded,
    IdempotencyConflict,
    LedgerError,
    ResourceManager,
    StaleWorker,
    Store,
)


def test_claim_lease_fencing_stale_rejected(tmp_path):
    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    jid = st.create_job()
    a = st.claim(jid, "w1", lease_s=10, now=time.time())
    assert a
    assert st.claim(jid, "w2", now=time.time() + 1) is None
    st.renew(jid, a[0], a[1], lease_s=10, now=time.time() + 5)
    b = st.claim(jid, "w2", lease_s=10, now=time.time() + 20)
    assert b and b[1] == a[1] + 1
    with pytest.raises(StaleWorker):
        st.register_result(jid, a[0], a[1], "stale", "artifact://old")
    st.register_result(jid, b[0], b[1], "done", "artifact://new", now=time.time() + 25)


def test_crash_recovery_and_tool_persistence(tmp_path):
    url = f"sqlite:///{tmp_path}/db.sqlite"
    st = Store(url)
    jid = st.create_job()
    a = st.claim(jid, "w1", lease_s=5, now=time.time())
    st.save_tool_result(
        jid,
        "tool-1",
        "succeeded",
        "output",
        request_hash="h1",
        aid=a[0],
        token=a[1],
        now=time.time() + 1,
    )
    st.save_tool_result(
        jid,
        "unknown-op",
        "unknown",
        "",
        request_hash="h2",
        aid=a[0],
        token=a[1],
        now=time.time() + 1,
    )
    # Simulate restart with a new Store over same DB; expired lease recovers, tool result not re-run.
    st2 = Store(url)
    assert st2.recover_expired(now=time.time() + 10) == [jid]
    assert st2.tool_result(jid, "tool-1") == ("succeeded", "output")
    assert st2.tool_result(jid, "unknown-op")[0] == "unknown"
    b = st2.claim(jid, "w2", now=time.time() + 11)
    st2.register_result(jid, b[0], b[1], "recovered", now=time.time() + 12)


def test_ledger_reconcile_budget(tmp_path):
    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    jid = st.create_job()
    st.configure_budget(100)
    st.ledger_add("estimated", 100, jid)
    rid = st.reserve(80, jid)
    with pytest.raises(BudgetExceeded):
        st.reserve(30, jid)
    st.settle_reservation(rid, 70)
    st.adjust_reservation(rid, -5, idempotency_key="adj-a")
    st.ledger_add("subscription", 500)
    st.ledger_add("local_resource", 12, jid)
    t = st.ledger_totals()
    assert t == {
        "estimated": 100,
        "reserved": 80,
        "actual": 70,
        "released_reservation": 80,
        "adjustment": -5,
        "subscription": 500,
        "local_resource": 12,
    }
    assert st.committed_cents() == 65


def test_resource_manager_limits():
    rm = ResourceManager(max_concurrent=1, min_available_mb=512)
    snap = rm.snapshot()
    assert snap["ramTotal"] > 0 and snap["cpuCount"] >= 1
    assert rm.can_start(available_mb=1024)
    assert not rm.can_start(available_mb=128)
    tok = rm.acquire("w1", available_mb=4096)
    assert tok and rm.active == 1
    assert not rm.can_start(available_mb=4096)
    assert rm.release(tok)
    assert rm.active == 0


def test_alembic_upgrade(tmp_path):
    env = dict(os.environ, VALIDATION_DB_URL=f"sqlite:///{tmp_path}/migrated.sqlite")
    r = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "alembic.ini", "upgrade", "head"],
        cwd=os.path.dirname(__file__),
        env=env,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert (tmp_path / "migrated.sqlite").exists()


def test_expired_worker_rejected_before_recovery(tmp_path):
    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    jid = st.create_job()
    a = st.claim(jid, "w1", lease_s=5, now=time.time())
    # Lease expired at 1005; recovery has NOT run, yet renewal/result must fail.
    with pytest.raises(StaleWorker):
        st.renew(jid, a[0], a[1], lease_s=5, now=time.time() + 6)
    with pytest.raises(StaleWorker):
        st.register_result(jid, a[0], a[1], "late", now=time.time() + 6)
    assert st.recover_expired(now=time.time() + 6) == [jid]
    b = st.claim(jid, "w2", lease_s=5, now=time.time() + 7)
    with pytest.raises(StaleWorker):
        st.register_result(jid, a[0], a[1], "late", now=time.time() + 8)
    st.register_result(jid, b[0], b[1], "done", now=time.time() + 8)


def test_concurrent_budget_reservations(tmp_path):
    import threading

    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    jid = st.create_job()
    st.configure_budget(100)
    results = []

    def worker():
        try:
            st.reserve(30, jid)
            results.append("ok")
        except BudgetExceeded:
            results.append("exceeded")

    threads = [threading.Thread(target=worker) for _ in range(10)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results.count("ok") == 3 and results.count("exceeded") == 7
    assert st.ledger_totals()["reserved"] == 90


def test_tool_result_scoped_and_conflict(tmp_path):
    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    j1 = st.create_job()
    j2 = st.create_job()
    a1 = st.claim(j1, "w1")
    a2 = st.claim(j2, "w2")
    st.save_tool_result(j1, "tool-1", "succeeded", "one", request_hash="h", aid=a1[0], token=a1[1])
    st.save_tool_result(
        j2, "tool-1", "succeeded", "two", request_hash="h", aid=a2[0], token=a2[1]
    )  # same key, other job: independent
    assert st.tool_result(j1, "tool-1") == ("succeeded", "one")
    assert st.tool_result(j2, "tool-1") == ("succeeded", "two")
    st.save_tool_result(
        j1, "tool-1", "succeeded", "one", request_hash="h", aid=a1[0], token=a1[1]
    )  # idempotent replay
    with pytest.raises(IdempotencyConflict):
        st.save_tool_result(
            j1, "tool-1", "failed", "different", request_hash="h", aid=a1[0], token=a1[1]
        )


# --- Batch 01R.1 recovery tests ---
def test_reservation_lifecycle_and_idempotent_replay(tmp_path):
    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    jid = st.create_job()
    st.configure_budget(100)
    rid = st.reserve(60, jid, idempotency_key="k1")
    assert st.reserve(60, jid, idempotency_key="k1") == rid  # replay, no double hold
    assert st.committed_cents() == 60
    with pytest.raises(IdempotencyConflict):
        st.reserve(61, jid, idempotency_key="k1")
    st.settle_reservation(rid, 50)
    st.settle_reservation(rid, 50)  # idempotent
    with pytest.raises(IdempotencyConflict):
        st.settle_reservation(rid, 51)
    assert st.committed_cents() == 50
    st.refund_reservation(rid, 20, idempotency_key="ref-a")
    assert st.committed_cents() == 30
    with pytest.raises(LedgerError):
        st.refund_reservation(rid, 31, idempotency_key="ref-b")
    rid2 = st.reserve(70, jid)
    st.release_reservation(rid2)
    st.release_reservation(rid2)
    assert st.committed_cents() == 30
    with pytest.raises(LedgerError):
        st.settle_reservation(rid2, 10)
    with pytest.raises(LedgerError):
        st.ledger_add("actual", 10, jid)  # lifecycle kinds gated
    with pytest.raises(LedgerError):
        st.ledger_add("unavailable", 10, jid)
    st.ledger_add("unavailable", 0, jid)


def test_settle_above_hold_respects_budget(tmp_path):
    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    jid = st.create_job()
    st.configure_budget(100)
    rid = st.reserve(90, jid)
    with pytest.raises(BudgetExceeded):
        st.settle_reservation(rid, 101)
    st.settle_reservation(rid, 100)
    assert st.committed_cents() == 100


def test_concurrent_tool_result_recording(tmp_path):
    import threading

    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    jid = st.create_job()
    out = []
    a = st.claim(jid, "w1")

    def w():
        out.append(
            st.save_tool_result(jid, "t", "succeeded", "o", request_hash="r1", aid=a[0], token=a[1])
        )

    ts = [threading.Thread(target=w) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(out) == ["recorded"] + ["replayed"] * 7
    with pytest.raises(IdempotencyConflict):
        st.save_tool_result(
            jid, "t", "succeeded", "o", request_hash="DIFFERENT-REQUEST", aid=a[0], token=a[1]
        )


def test_resource_lease_expiry_reclaim_and_ownership():
    rm = ResourceManager(max_concurrent=1, min_available_mb=1)
    tok = rm.acquire("w1", ttl_s=5, now=time.time(), available_mb=4096)
    assert tok
    assert rm.acquire("w2", now=time.time() + 1, available_mb=4096) is None
    assert rm.heartbeat(tok, ttl_s=5, now=time.time() + 4)
    assert rm.acquire("w2", now=time.time() + 8, available_mb=4096) is None  # heartbeat extended
    tok2 = rm.acquire("w2", now=time.time() + 10, available_mb=4096)
    assert tok2  # expired lease reclaimed
    assert not rm.heartbeat(tok, now=time.time() + 11)  # stale owner cannot revive
    assert rm.acquire("w3", now=time.time() + 11, available_mb=4096) is None  # capacity held by w2
    assert rm.release(tok2)
    with rm.lease("w3", available_mb=4096):
        assert rm.active == 1
    assert rm.active == 0


def test_ledger_adversarial_retries_and_types(tmp_path):
    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    st.configure_budget(100)
    with pytest.raises(LedgerError):
        st.reserve(True)
    with pytest.raises(LedgerError):
        st.configure_budget(0)
    with pytest.raises(LedgerError):
        st.configure_budget(100.5)
    rid = st.reserve(100, idempotency_key="r1")
    st.settle_reservation(rid, 40)
    st.refund_reservation(rid, 10, idempotency_key="refund-1")
    st.refund_reservation(rid, 10, idempotency_key="refund-1")  # retry: no double refund
    assert st.committed_cents() == 30
    st.adjust_reservation(rid, 5, idempotency_key="adj-1")
    st.adjust_reservation(rid, 5, idempotency_key="adj-1")  # retry: no double adjust
    assert st.committed_cents() == 35
    with pytest.raises(IdempotencyConflict):
        st.refund_reservation(rid, 11, idempotency_key="refund-1")
    with pytest.raises(IdempotencyConflict):
        st.reserve(100, idempotency_key="r1")  # settled, not an active hold
    with pytest.raises(LedgerError):
        st.refund_reservation(rid, 1000, idempotency_key="ref-c")


def test_tool_result_identity_no_cross_job_collision(tmp_path):
    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    j1 = st.create_job()
    j2 = st.create_job()
    a1 = st.claim(j1, "w1")
    a2 = st.claim(j2, "w2")
    assert (
        st.save_tool_result(
            j1, "a:b", "succeeded", "one", request_hash="h1", aid=a1[0], token=a1[1]
        )
        == "recorded"
    )
    assert (
        st.save_tool_result(j2, "a", "succeeded", "two", request_hash="h2", aid=a2[0], token=a2[1])
        == "recorded"
    )
    assert st.tool_result(j1, "a:b") == ("succeeded", "one")
    assert st.tool_result(j2, "a") == ("succeeded", "two")
    with pytest.raises(LedgerError):
        st.save_tool_result(
            "no-such-job", "k", "succeeded", "x", request_hash="h", aid=a1[0], token=a1[1]
        )


def test_migration_populated_old_db(tmp_path):
    import sqlite3

    rel = os.path.dirname(__file__)
    db = tmp_path / "old.db"
    env = dict(os.environ, VALIDATION_DB_URL=f"sqlite:///{db}")

    def alembic(*a):
        return subprocess.run(
            [sys.executable, "-m", "alembic", "-c", rel + "/alembic.ini", *a],
            cwd=rel,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    assert alembic("upgrade", "0001_initial").returncode == 0
    c = sqlite3.connect(db)
    c.executemany(
        "insert into tool_results values (?,?,?,?)",
        [("k1", "job1", "ok", "a"), ("k2", "job1", "ok", "b")],
    )
    c.execute("insert into ledger_entries(kind,amount_cents) values('reserved',100)")
    c.commit()
    c.close()
    r = alembic("upgrade", "head")
    assert r.returncode == 0, r.stderr
    c = sqlite3.connect(db)
    assert c.execute("select tool_key from tool_results order by id").fetchall() == [
        ("k1",),
        ("k2",),
    ]
    assert c.execute("select count(*) from ledger_entries").fetchone()[0] == 1
    r = alembic("downgrade", "0001_initial")
    assert r.returncode == 0, r.stderr
    assert c.execute("select count(*) from tool_results").fetchone()[0] == 2


def test_resource_lease_validation():
    with pytest.raises(ValueError):
        ResourceManager(max_concurrent=0)
    rm = ResourceManager(max_concurrent=1)
    with pytest.raises(ValueError):
        rm.acquire("w", ttl_s=-1)
    tok = rm.acquire("w1", ttl_s=60, now=time.time(), available_mb=99999)
    assert tok
    assert rm.acquire("w2", ttl_s=60, now=time.time(), available_mb=99999) is None
    assert not rm.heartbeat(tok, ttl_s=60, now=time.time() + 1, owner="someone-else")
    assert rm.heartbeat(tok, ttl_s=60, now=time.time() + 1, owner="w1")


def test_rid_none_and_key_validation(tmp_path):
    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    st.configure_budget(100)
    rid = st.reserve(80)
    for bad in [None, "", 123]:
        with pytest.raises(LedgerError):
            st.release_reservation(bad)
        with pytest.raises(LedgerError):
            st.settle_reservation(bad, 10)
        with pytest.raises(LedgerError):
            st.refund_reservation(bad, 10, idempotency_key="x")
    assert st.committed_cents() == 80
    with pytest.raises(LedgerError):
        st.reserve(10, idempotency_key="")
    with pytest.raises(LedgerError):
        st.refund_reservation(rid, 10)  # key required
    st.release_reservation(rid)
    assert st.committed_cents() == 0


def test_store_budget_cannot_be_inflated_by_caller(tmp_path):
    st = Store(f"sqlite:///{tmp_path}/db.sqlite", budget_cents=100)
    st.reserve(80)
    with pytest.raises(BudgetExceeded):
        st.reserve(80)  # caller cannot inflate: no budget argument exists


def test_non_sqlite_blocked_and_claim_now_validation(tmp_path):
    with pytest.raises(LedgerError):
        Store("postgresql://localhost/db")
    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    jid = st.create_job()
    a = st.claim(jid, "w1", lease_s=100, now=time.time())
    assert a
    with pytest.raises(ValueError):
        st.claim(jid, "w2", now=float("nan"))
    assert st.claim(jid, "w2", now=time.time() + 1) is None  # live lease not stolen


# --- Batch 01R.3 CP2: persistent trusted budget ---
def test_budget_persists_across_restart_and_cannot_be_inflated(tmp_path):
    url = f"sqlite:///{tmp_path}/db.sqlite"
    st = Store(url)
    st.configure_budget(100, currency="USD")
    rid = st.reserve(80)
    st2 = Store(url)  # restart: budget survives, no constructor budget needed
    assert st2.budget() == {
        "scope": "global",
        "currency": "USD",
        "amount_cents": 100,
        "status": "active",
    }
    with pytest.raises(BudgetExceeded):
        st2.reserve(30)
    with pytest.raises(LedgerError):
        Store(url, budget_cents=1000)  # restart arg cannot inflate
    st2.settle_reservation(rid, 80)
    assert st2.committed_cents() == 80


def test_no_budget_configured_refuses_financial_ops(tmp_path):
    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    with pytest.raises(LedgerError):
        st.reserve(10)


def test_budget_lifecycle_change_and_close(tmp_path):
    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    st.configure_budget(100)
    with pytest.raises(LedgerError):
        st.configure_budget(200)  # already configured
    st.reserve(90)
    with pytest.raises(LedgerError):
        st.change_budget(50)  # below committed
    st.change_budget(200)
    st.reserve(100)
    assert st.committed_cents() == 190
    st.close_budget()
    with pytest.raises(LedgerError):
        st.reserve(1)


def test_concurrent_overspend_against_persistent_budget(tmp_path):
    import threading

    url = f"sqlite:///{tmp_path}/db.sqlite"
    Store(url).configure_budget(100)
    results = []

    def w():
        try:
            Store(url).reserve(30)
            results.append("ok")
        except BudgetExceeded:
            results.append("exceeded")

    ts = [threading.Thread(target=w) for _ in range(10)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert results.count("ok") == 3 and Store(url).committed_cents() == 90


# --- Batch 01R.3 CP3: atomic attempt fencing for tool results ---
def test_tool_result_requires_attempt_identity(tmp_path):
    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    jid = st.create_job()
    a = st.claim(jid, "w1")
    with pytest.raises(StaleWorker):
        st.save_tool_result(jid, "t", "succeeded", "o", request_hash="h")
    with pytest.raises(StaleWorker):
        st.save_tool_result(jid, "t", "succeeded", "o", request_hash="h", aid=a[0])
    with pytest.raises(StaleWorker):
        st.save_tool_result(jid, "t", "succeeded", "o", request_hash="h", aid=a[0], token=a[1] + 99)
    assert st.tool_result(jid, "t") is None


def test_stale_worker_cannot_record_after_reclaim(tmp_path):
    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    jid = st.create_job()
    a = st.claim(jid, "w1", lease_s=5, now=time.time())
    b = st.claim(jid, "w2", lease_s=5, now=time.time() + 10)  # reclaim after expiry
    assert (
        st.save_tool_result(
            jid,
            "t",
            "succeeded",
            "new",
            request_hash="h",
            aid=b[0],
            token=b[1],
            now=time.time() + 11,
        )
        == "recorded"
    )
    with pytest.raises(StaleWorker):
        st.save_tool_result(
            jid,
            "t2",
            "succeeded",
            "stale",
            request_hash="h2",
            aid=a[0],
            token=a[1],
            now=time.time() + 11,
        )
    with pytest.raises(StaleWorker):  # even identical replay by stale worker is refused
        st.save_tool_result(
            jid,
            "t",
            "succeeded",
            "new",
            request_hash="h",
            aid=a[0],
            token=a[1],
            now=time.time() + 11,
        )
    assert st.tool_result(jid, "t") == ("succeeded", "new")
    assert st.tool_result(jid, "t2") is None


def test_concurrent_reclaim_vs_delayed_stale_write(tmp_path):
    import threading

    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    jid = st.create_job()
    a = st.claim(jid, "w1", lease_s=5, now=time.time())
    outcomes = []

    def stale():
        try:
            outcomes.append(
                st.save_tool_result(
                    jid,
                    "t",
                    "succeeded",
                    "stale",
                    request_hash="h",
                    aid=a[0],
                    token=a[1],
                    now=time.time() + 20,
                )
            )
        except StaleWorker:
            outcomes.append("stale-rejected")

    def reclaim():
        b = st.claim(jid, "w2", lease_s=100, now=time.time() + 20)
        outcomes.append(("reclaimed", b is not None))

    ts = [threading.Thread(target=stale), threading.Thread(target=reclaim)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    # Lease already expired at now=time.time()+20, so the stale write can never record.
    assert "stale-rejected" in outcomes and st.tool_result(jid, "t") is None


# --- Batch 01R.3 CP4: legacy ledger migration ---
def test_legacy_ledger_migration_preserves_amounts_and_marks_reconciliation(tmp_path):
    import sqlite3

    rel = os.path.dirname(__file__)
    db = tmp_path / "legacy.db"
    env = dict(os.environ, VALIDATION_DB_URL=f"sqlite:///{db}")

    def alembic(*a):
        return subprocess.run(
            [sys.executable, "-m", "alembic", "-c", rel + "/alembic.ini", *a],
            cwd=rel,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    assert alembic("upgrade", "0001_initial").returncode == 0
    c = sqlite3.connect(db)
    # Populated legacy lifecycle: reserved+settled, reserved+released, refund.
    c.executemany(
        "insert into ledger_entries(kind,amount_cents,job_id,note) values(?,?,?,?)",
        [
            ("reserved", 100, "job1", ""),
            ("actual", 70, "job1", ""),
            ("released_reservation", 100, "job1", ""),
            ("reserved", 50, "job2", ""),
            ("released_reservation", 50, "job2", ""),
            ("refunded", 10, "job1", ""),
            ("estimated", 999, "job1", ""),
        ],
    )
    c.commit()
    c.close()
    r = alembic("upgrade", "head")
    assert r.returncode == 0, r.stderr
    c = sqlite3.connect(db)
    rows = c.execute(
        "select kind,amount_cents,legacy_entry_id,reconciliation_required,reservation_id from ledger_entries order by id"
    ).fetchall()
    assert [x[1] for x in rows] == [100, 70, 100, 50, 50, 10, 999]  # no amount lost/changed
    # 01R.5: separate legacy identity namespace; reservation_id stays NULL.
    assert all(
        x[2] and x[2].startswith("legacy-entry:") and x[3] == 1 and x[4] is None for x in rows[:6]
    )
    assert len({x[2] for x in rows[:6]}) == 6  # per-entry identities unique
    assert rows[6][2] is None and rows[6][3] == 0  # informational untouched
    c.close()
    st = Store(f"sqlite:///{db}")
    # Committed = held(150-150) + actual70 - refunded10 = 60, preserved.
    assert st.committed_cents() == 60
    legacy_rid = rows[0][2]
    with pytest.raises(LedgerError):
        st.release_reservation(legacy_rid)  # ungrouped legacy: immutable
    st.reconcile_reservation(legacy_rid)  # acknowledgement only (01R.4)
    with pytest.raises(LedgerError):
        st.release_reservation(legacy_rid)  # still immutable after ack
    with pytest.raises(LedgerError):
        st.settle_reservation(legacy_rid, 70)
    # Conservative legacy policy (01R.10 O): before owner review of every
    # legacy row, credits do not net -- effective is 100+70+50=220, not 60.
    assert st.effective_committed_cents() == 220
    with pytest.raises(LedgerError):
        st.configure_budget(200)
    for x in rows[:6]:
        st.reconcile_legacy_entry(x[2])
    assert st.effective_committed_cents() == 60  # reviewed: net accepted
    # Post-upgrade lifecycle on a NEW reservation works against preserved totals.
    st.configure_budget(200)
    rid = st.reserve(100)
    st.settle_reservation(rid, 90)
    assert st.committed_cents() == 150
    # Downgrade: amounts lossless, marks/identities intentionally irreversible.
    r = alembic("downgrade", "0004_persistent_budget")
    assert r.returncode == 0, r.stderr
    c = sqlite3.connect(db)
    assert (
        c.execute("select sum(amount_cents) from ledger_entries").fetchone()[0]
        == 100 + 70 + 100 + 50 + 50 + 10 + 999 + 100 + 90 + 100
    )
    assert (
        c.execute(
            "select count(*) from ledger_entries where reservation_id like 'legacy%'"
        ).fetchone()[0]
        == 0
    )


# --- Batch 01R.4 CP1: legacy lifecycle adversarial ---
def _legacy_db(tmp_path, entries, name="adv.db"):
    import sqlite3

    rel = os.path.dirname(__file__)
    db = tmp_path / name
    env = dict(os.environ, VALIDATION_DB_URL=f"sqlite:///{db}")

    def alembic(*a):
        return subprocess.run(
            [sys.executable, "-m", "alembic", "-c", rel + "/alembic.ini", *a],
            cwd=rel,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    assert alembic("upgrade", "0001_initial").returncode == 0
    c = sqlite3.connect(db)
    c.executemany(
        "insert into ledger_entries(kind,amount_cents,job_id,note) values(?,?,?,?)",
        [(k, a, "job", "") for k, a in entries],
    )
    c.commit()
    c.close()
    r = alembic("upgrade", "head")
    assert r.returncode == 0, r.stderr
    c = sqlite3.connect(db)
    rows = c.execute(
        "select id,kind,amount_cents,legacy_entry_id from ledger_entries order by id"
    ).fetchall()
    c.close()
    return db, rows, alembic


def _assert_immutable(st, rows):
    before = st.committed_cents()
    totals = st.ledger_totals()
    for _id, _kind, amt, rid in rows:
        st.reconcile_reservation(rid)
        st.reconcile_reservation(rid)  # repeated ack: idempotent
        for op in (
            lambda: st.release_reservation(rid),
            lambda: st.settle_reservation(rid, 0),
            lambda: st.settle_reservation(rid, amt),
            lambda: st.refund_reservation(rid, 1, idempotency_key=f"r-{rid}"),
            lambda: st.adjust_reservation(rid, 1, idempotency_key=f"a-{rid}"),
            lambda: st.adjust_reservation(rid, -1, idempotency_key=f"b-{rid}"),
        ):
            with pytest.raises(LedgerError):
                op()
        assert (
            st.committed_cents() == before and st.ledger_totals() == totals
        )  # no duplicate entry, ever


def test_legacy_reserved_plus_released_cannot_double_release(tmp_path):
    db, rows, _ = _legacy_db(tmp_path, [("reserved", 100), ("released_reservation", 100)])
    st = Store(f"sqlite:///{db}")
    st.configure_budget(1000)
    assert st.committed_cents() == 0
    _assert_immutable(st, rows)
    assert st.committed_cents() == 0


def test_legacy_settled_lifecycle_cannot_resettle(tmp_path):
    db, rows, _ = _legacy_db(
        tmp_path, [("reserved", 100), ("actual", 70), ("released_reservation", 100)]
    )
    st = Store(f"sqlite:///{db}")
    st.configure_budget(1000)
    assert st.committed_cents() == 70
    _assert_immutable(st, rows)
    assert st.committed_cents() == 70


def test_legacy_refund_adjustment_combinations_immutable(tmp_path):
    db, rows, _ = _legacy_db(
        tmp_path,
        [
            ("reserved", 100),
            ("actual", 80),
            ("released_reservation", 100),
            ("refunded", 30),
            ("adjustment", -10),
            ("adjustment", 5),
        ],
    )
    st = Store(f"sqlite:///{db}")
    st.configure_budget(1000)
    assert st.committed_cents() == 45
    _assert_immutable(st, rows)
    assert st.committed_cents() == 45


def test_legacy_negative_committed_creates_no_budget_headroom(tmp_path):
    # Corrupt-looking history: release without reserve => committed -100.
    db, rows, _ = _legacy_db(tmp_path, [("released_reservation", 100)])
    st = Store(f"sqlite:///{db}")
    st.configure_budget(100)
    assert st.committed_cents() == -100
    _assert_immutable(st, rows)
    rid = st.reserve(100)  # exactly budget, no extra headroom from negative legacy
    with pytest.raises(BudgetExceeded):
        st.reserve(1)
    st.settle_reservation(rid, 100)
    assert st.committed_cents() == 0


def test_new_reservations_after_legacy_migration(tmp_path):
    db, rows, _ = _legacy_db(
        tmp_path, [("reserved", 100), ("released_reservation", 100), ("actual", 40)]
    )
    st = Store(f"sqlite:///{db}")
    st.configure_budget(200)
    assert st.committed_cents() == 40
    # Unreviewed multi-row legacy: effective 140 (release does not net),
    # so a 100 hold does not fit the 200 budget until owner review.
    assert st.effective_committed_cents() == 140
    with pytest.raises(BudgetExceeded):
        st.reserve(100)
    for _id, _k, _a, leid in rows:
        st.reconcile_legacy_entry(leid)
    assert st.effective_committed_cents() == 40
    rid = st.reserve(100)
    st.settle_reservation(rid, 90)
    st.refund_reservation(rid, 10, idempotency_key="new-refund")
    assert st.committed_cents() == 120
    _assert_immutable(st, rows)


# --- Batch 01R.4 CP2: downgrade must not identify legacy rows by prefix ---
def test_legacy_downgrade_preserves_legitimate_legacy_prefix_id(tmp_path):
    import sqlite3

    rel = os.path.dirname(__file__)
    db = tmp_path / "downgrade.db"
    env = dict(os.environ, VALIDATION_DB_URL=f"sqlite:///{db}")

    def alembic(*a):
        return subprocess.run(
            [sys.executable, "-m", "alembic", "-c", rel + "/alembic.ini", *a],
            cwd=rel,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    assert alembic("upgrade", "0004_persistent_budget").returncode == 0
    c = sqlite3.connect(db)
    # Legitimate pre-existing reservation whose id begins with 'legacy:',
    # plus ungrouped historical entries with no identity.
    c.executemany(
        "insert into ledger_entries(kind,amount_cents,job_id,note,reservation_id) values(?,?,?,?,?)",
        [
            ("reserved", 200, "job", "", "legacy:owner-1"),
            ("actual", 150, "job", "", "legacy:owner-1"),
            ("reserved", 100, "job", "", None),
            ("released_reservation", 100, "job", "", None),
        ],
    )
    c.commit()
    c.close()
    r = alembic("upgrade", "head")
    assert r.returncode == 0, r.stderr
    c = sqlite3.connect(db)
    rows = c.execute(
        "select kind,amount_cents,reservation_id,legacy_ungrouped from ledger_entries order by id"
    ).fetchall()
    assert (
        rows[0][2] == "legacy:owner-1" and rows[0][3] == 0 and rows[1][3] == 0
    )  # legit rows untouched by upgrade
    assert rows[2][3] == 1 and rows[3][3] == 1  # migration-owned marker only on migrated rows
    c.close()
    r = alembic("downgrade", "0004_persistent_budget")
    assert r.returncode == 0, r.stderr
    c = sqlite3.connect(db)
    rows = c.execute(
        "select kind,amount_cents,reservation_id from ledger_entries order by id"
    ).fetchall()
    # Identity and every amount of the legitimate reservation preserved;
    # only marker-owned rows lose their generated identity. Amounts lossless.
    assert rows == [
        ("reserved", 200, "legacy:owner-1"),
        ("actual", 150, "legacy:owner-1"),
        ("reserved", 100, None),
        ("released_reservation", 100, None),
    ]
    cols = [x[1] for x in c.execute("pragma table_info(ledger_entries)")]
    assert (
        "legacy_ungrouped" not in cols
        and "reconciliation_required" not in cols
        and "legacy_entry_id" not in cols
    )
    c.close()
    # Re-upgrade after downgrade re-marks only the ungrouped rows.
    r = alembic("upgrade", "head")
    assert r.returncode == 0, r.stderr
    c = sqlite3.connect(db)
    assert (
        c.execute("select count(*) from ledger_entries where legacy_ungrouped=1").fetchone()[0] == 2
    )
    assert (
        c.execute(
            "select count(*) from ledger_entries where reservation_id='legacy:owner-1'"
        ).fetchone()[0]
        == 2
    )


# --- Batch 01R.5: legacy identity collision elimination ---
def _collision_db(tmp_path, name="collision.db"):
    import sqlite3

    rel = os.path.dirname(__file__)
    db = tmp_path / name
    env = dict(os.environ, VALIDATION_DB_URL=f"sqlite:///{db}")

    def alembic(*a):
        return subprocess.run(
            [sys.executable, "-m", "alembic", "-c", rel + "/alembic.ini", *a],
            cwd=rel,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    assert alembic("upgrade", "0004_persistent_budget").returncode == 0
    c = sqlite3.connect(db)
    # Ungrouped legacy rows take ids 1..3; legitimate reservations then use
    # EXACTLY the ids the old migration would have generated for them
    # ('legacy:1','legacy:2','legacy:3'), plus one equal to the new
    # legacy-entry identity text ('legacy-entry:1') in reservation_id.
    c.executemany(
        "insert into ledger_entries(kind,amount_cents,job_id,note,reservation_id) values(?,?,?,?,?)",
        [
            ("reserved", 100, "job", "", None),  # id1 legacy ungrouped
            ("released_reservation", 100, "job", "", None),  # id2 legacy ungrouped
            ("actual", 40, "job", "", None),  # id3 legacy ungrouped
            ("reserved", 200, "job", "", "legacy:1"),  # legit, old-collision id
            ("reserved", 300, "job", "", "legacy:2"),  # legit, old-collision id
            ("reserved", 50, "job", "", "legacy-entry:1"),  # legit, new-text id
        ],
    )
    c.commit()
    c.close()
    r = alembic("upgrade", "head")
    assert r.returncode == 0, r.stderr
    return db, alembic


def test_legacy_identity_collision_legitimate_reservation_unaffected(tmp_path):
    import sqlite3

    db, alembic = _collision_db(tmp_path)
    c = sqlite3.connect(db)
    legacy = c.execute(
        "select id,legacy_entry_id,reservation_id from ledger_entries where legacy_ungrouped=1 order by id"
    ).fetchall()
    assert [x[0] for x in legacy] == [1, 2, 3]
    assert all(x[2] is None for x in legacy)  # never written into reservation namespace
    assert len({x[1] for x in legacy}) == 3
    legit = c.execute(
        "select reservation_id,legacy_ungrouped,reconciliation_required,legacy_entry_id from ledger_entries where reservation_id is not null order by id"
    ).fetchall()
    assert legit == [
        ("legacy:1", 0, 0, None),
        ("legacy:2", 0, 0, None),
        ("legacy-entry:1", 0, 0, None),
    ]
    c.close()
    st = Store(f"sqlite:///{db}")
    st.configure_budget(10000)
    # committed = legacy(100-100+40) + legit holds(200+300+50) = 590
    assert st.committed_cents() == 590
    # Acknowledging every legacy entry must not touch legitimate rows.
    for _id, leid, _r in legacy:
        st.reconcile_legacy_entry(leid)
        st.reconcile_legacy_entry(leid)  # idempotent
    c = sqlite3.connect(db)
    assert (
        c.execute(
            "select count(*) from ledger_entries where reservation_id is not null and (reconciliation_required=1 or legacy_ungrouped=1)"
        ).fetchone()[0]
        == 0
    )
    assert (
        c.execute(
            "select count(*) from ledger_entries where legacy_ungrouped=1 and reconciliation_required=1"
        ).fetchone()[0]
        == 0
    )
    c.close()
    assert st.committed_cents() == 590
    # Legacy entries stay immutable through lifecycle APIs. (leid of id1
    # textually equals a legitimate reservation_id; reservation namespace
    # wins there by design and is proven below, legacy row untouched.)
    for _id, leid, _r in legacy[1:]:
        for op in (
            lambda: st.release_reservation(leid),
            lambda: st.settle_reservation(leid, 10),
            lambda: st.refund_reservation(leid, 1, idempotency_key=f"c-{leid}"),
            lambda: st.adjust_reservation(leid, 1, idempotency_key=f"d-{leid}"),
        ):
            with pytest.raises(LedgerError):
                op()
    assert st.committed_cents() == 590
    # Legitimate reservations keep full independent lifecycle + idempotency.
    st.settle_reservation("legacy:1", 150)
    st.settle_reservation("legacy:1", 150)  # replay ok
    with pytest.raises(IdempotencyConflict):
        st.settle_reservation("legacy:1", 151)
    st.refund_reservation("legacy:1", 20, idempotency_key="legit-refund")
    st.refund_reservation("legacy:1", 20, idempotency_key="legit-refund")  # replay, no duplicate
    st.release_reservation("legacy:2")
    st.release_reservation("legacy:2")  # idempotent
    st.settle_reservation("legacy-entry:1", 50)
    # committed = 40 legacy + (150-20) + 0 + 50 = 220; no duplicates created.
    assert st.committed_cents() == 220
    c = sqlite3.connect(db)
    assert (
        c.execute("select count(*) from ledger_entries where reservation_id='legacy:1'").fetchone()[
            0
        ]
        == 4
    )
    assert (
        c.execute(
            "select sum(amount_cents) from ledger_entries where legacy_ungrouped=1"
        ).fetchone()[0]
        == 240
    )
    c.close()


def test_legacy_identity_collision_downgrade_reupgrade_cycles(tmp_path):
    import sqlite3

    db, alembic = _collision_db(tmp_path, "cycles.db")

    def snapshot():
        c = sqlite3.connect(db)
        rows = c.execute(
            "select id,kind,amount_cents,reservation_id from ledger_entries order by id"
        ).fetchall()
        c.close()
        return rows

    before = snapshot()
    for _ in range(2):  # repeated downgrade/re-upgrade
        r = alembic("downgrade", "0004_persistent_budget")
        assert r.returncode == 0, r.stderr
        assert snapshot() == before  # amounts AND legitimate identities exact
        c = sqlite3.connect(db)
        cols = [x[1] for x in c.execute("pragma table_info(ledger_entries)")]
        c.close()
        assert "legacy_entry_id" not in cols and "legacy_ungrouped" not in cols
        r = alembic("upgrade", "head")
        assert r.returncode == 0, r.stderr
        assert snapshot() == before
        c = sqlite3.connect(db)
        assert (
            c.execute(
                "select count(*) from ledger_entries where legacy_ungrouped=1 and reservation_id is null and legacy_entry_id is not null"
            ).fetchone()[0]
            == 3
        )
        assert (
            c.execute(
                "select count(distinct legacy_entry_id) from ledger_entries where legacy_entry_id is not null"
            ).fetchone()[0]
            == 3
        )
        assert (
            c.execute(
                "select count(*) from ledger_entries where reservation_id like 'legacy%' and legacy_ungrouped=1"
            ).fetchone()[0]
            == 0
        )
        c.close()
    # After cycles, legitimate lifecycle still works, legacy still immutable.
    st = Store(f"sqlite:///{db}")
    st.configure_budget(10000)
    st.release_reservation("legacy:1")
    with pytest.raises(LedgerError):
        st.release_reservation("legacy-entry:2")
    assert st.committed_cents() == 590 - 200


# --- Batch 01R.7 Checkpoint B: M1/M2/M6/L1/L2 ---
def test_m1_change_and_configure_use_effective_committed(tmp_path):
    # Negative legacy history: raw committed -100, effective 0.
    db, rows, _ = _legacy_db(tmp_path, [("released_reservation", 100)], "m1.db")
    st = Store(f"sqlite:///{db}")
    with pytest.raises(LedgerError):
        st.configure_budget(0)
    st.configure_budget(100)
    rid = st.reserve(100)  # effective committed now 100, raw 0
    with pytest.raises(LedgerError):
        st.change_budget(50)  # below effective (raw check would allow)
    st.change_budget(100)  # exactly effective: allowed, zero headroom
    st.settle_reservation(rid, 100)  # pre-existing hold still settles in full
    assert st.committed_cents() == 0
    # Configure below already-committed legacy amount is refused.
    db2, rows2, _ = _legacy_db(
        tmp_path, [("reserved", 100), ("actual", 70), ("released_reservation", 100)], "m1b.db"
    )
    st2 = Store(f"sqlite:///{db2}")
    # Unreviewed: conservative effective is 170 (100 reserved + 70 actual).
    with pytest.raises(LedgerError):
        st2.configure_budget(169)
    for _id, _k, _a, leid in rows2:
        st2.reconcile_legacy_entry(leid)
    with pytest.raises(LedgerError):
        st2.configure_budget(69)
    st2.configure_budget(70)


def test_m2_closed_budget_records_real_costs_but_no_new_holds(tmp_path):
    import sqlite3

    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    st.configure_budget(100)
    rid = st.reserve(80)
    rid2 = st.reserve(20)
    st.close_budget()
    with pytest.raises(LedgerError):
        st.reserve(1)  # new holds refused
    st.settle_reservation(rid, 90)  # above hold, after close: recorded
    st.settle_reservation(rid2, 30)  # pushes committed to 120 > budget 100
    assert st.committed_cents() == 120  # real cost never dropped
    c = sqlite3.connect(tmp_path / "db.sqlite")
    notes = [
        x[0] for x in c.execute("select note from ledger_entries where kind='actual' order by id")
    ]
    assert notes[1] == "overage:closed-budget"  # overage flagged, not silent
    st.adjust_reservation(rid, 5, idempotency_key="post-close-adj")  # adjust after close
    assert st.committed_cents() == 125
    st.adjust_reservation(rid, -25, idempotency_key="post-close-adj2")
    st.refund_reservation(rid2, 10, idempotency_key="post-close-refund")
    assert st.committed_cents() == 90
    with pytest.raises(LedgerError):
        st.reserve(1)  # still closed


def test_m6_unknown_result_resolution(tmp_path):
    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    jid = st.create_job()
    a = st.claim(jid, "w1")
    st.save_tool_result(jid, "op", "unknown", "", request_hash="h", aid=a[0], token=a[1])
    assert st.tool_result(jid, "op") == ("unknown", "")
    with pytest.raises(LedgerError):
        st.resolve_tool_result(jid, "op", "unknown", evidence="x")
    with pytest.raises(LedgerError):
        st.resolve_tool_result(jid, "op", "succeeded", evidence="  ")
    with pytest.raises(LedgerError):
        st.resolve_tool_result(jid, "missing", "failed", evidence="receipt")
    assert (
        st.resolve_tool_result(jid, "op", "succeeded", "done", evidence="provider receipt 42")
        == "resolved"
    )
    assert st.tool_result(jid, "op") == ("succeeded", "done")
    assert (
        st.resolve_tool_result(jid, "op", "succeeded", "done", evidence="provider receipt 42")
        == "replayed"
    )
    with pytest.raises(IdempotencyConflict):
        st.resolve_tool_result(jid, "op", "failed", "", evidence="other evidence")
    # Original recording preserved. Re-beginning (unknown intent) after
    # resolution is refused (audit 3 L1): 'replayed' would invite the
    # caller to re-execute the side effect.
    with pytest.raises(IdempotencyConflict):
        st.save_tool_result(jid, "op", "unknown", "", request_hash="h", aid=a[0], token=a[1])
    # A non-unknown result cannot be "resolved".
    st.save_tool_result(jid, "op2", "succeeded", "ok", request_hash="h2", aid=a[0], token=a[1])
    with pytest.raises(LedgerError):
        st.resolve_tool_result(jid, "op2", "failed", evidence="x")


def test_m6_reservation_ttl_expiry_frees_headroom_once(tmp_path):
    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    st.configure_budget(100)
    rid = st.reserve(100, ttl_s=10, now=time.time())
    with pytest.raises(BudgetExceeded):
        st.reserve(1, now=time.time() + 5)
    assert st.expire_reservations(now=time.time() + 9) == []
    assert st.expire_reservations(now=time.time() + 10) == [rid]
    assert st.expire_reservations(now=time.time() + 11) == []  # exactly once
    assert st.committed_cents() == 0
    with pytest.raises(LedgerError):
        st.settle_reservation(rid, 50)  # after sweep: refused
    rid2 = st.reserve(100, now=time.time() + 12)  # headroom freed
    # Settle before sweep linearizes even past the deadline.
    rid3 = None
    st.release_reservation(rid2)
    rid3 = st.reserve(60, ttl_s=5, now=time.time() + 20)
    st.settle_reservation(rid3, 60)
    assert st.expire_reservations(now=time.time() + 100) == [] and st.committed_cents() == 60
    # Opportunistic sweep inside reserve.
    st.reserve(40, ttl_s=5, now=time.time() + 110)
    st.reserve(40, now=time.time() + 120)  # sweeps rid4, then fits
    assert st.committed_cents() == 100
    with pytest.raises(ValueError):
        st.reserve(1, ttl_s=10**9)


def test_l1_lease_ceilings(tmp_path):
    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    jid = st.create_job()
    with pytest.raises(ValueError):
        st.claim(jid, "w1", lease_s=10**9)
    a = st.claim(jid, "w1", lease_s=3600, now=time.time())
    assert a
    with pytest.raises(ValueError):
        st.renew(jid, a[0], a[1], lease_s=3601, now=time.time() + 1)
    rm = ResourceManager(max_concurrent=1)
    with pytest.raises(ValueError):
        rm.acquire("w", ttl_s=10**9, available_mb=99999)


def test_l2_budget_scope_enforced(tmp_path):
    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    st.configure_budget(100)  # global
    st.configure_budget(50, scope="project-a")
    rid_a = st.reserve(50, scope="project-a")
    with pytest.raises(BudgetExceeded):
        st.reserve(1, scope="project-a")
    rid_g = st.reserve(100)  # global unaffected by project-a hold
    assert st.committed_cents(scope="project-a") == 50
    assert st.committed_cents(scope="global") == 100
    st.settle_reservation(rid_a, 40)  # settles against its own scope
    assert st.committed_cents(scope="project-a") == 40
    with pytest.raises(LedgerError):
        st.reserve(1, scope="unconfigured")
    st.close_budget(scope="project-a")
    with pytest.raises(LedgerError):
        st.reserve(1, scope="project-a")
    st.release_reservation(rid_g)  # global still open
    assert st.reserve(10) is not None


# --- Batch 01R.7 Checkpoint B: M3/M4/M5 ---
def _alembic_env(db):
    rel = os.path.dirname(__file__)
    env = dict(os.environ, VALIDATION_DB_URL=f"sqlite:///{db}")

    def alembic(*a):
        return subprocess.run(
            [sys.executable, "-m", "alembic", "-c", rel + "/alembic.ini", *a],
            cwd=rel,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    return alembic


def test_m3_migration_0004_quarantines_dirty_legacy_rows(tmp_path):
    import sqlite3

    db = tmp_path / "dirty.db"
    alembic = _alembic_env(db)
    assert alembic("upgrade", "0003_ledger_reservation").returncode == 0
    c = sqlite3.connect(db)
    c.executemany(
        "insert into ledger_entries(kind,amount_cents,job_id,note,reservation_id) values(?,?,?,?,?)",
        [
            ("reserved", 100, "job", "", "r-ok"),
            ("actual", 70, "job", "", "r-ok"),
            ("reserved", 0, "job", "", None),
            ("refunded", -5, "job", "", None),
            ("actual", -1, "job", "", None),
            ("adjustment", 0, "job", "", None),
            ("mystery", 10, "job", "", None),
            ("estimated", None, "job", "", None),
        ],
    )
    c.commit()
    c.close()
    r = alembic("upgrade", "head")
    assert r.returncode == 0, r.stderr  # no raw constraint failure
    c = sqlite3.connect(db)
    q = c.execute("select kind,amount_cents,reason from ledger_quarantine order by id").fetchall()
    assert [(x[0], x[1]) for x in q] == [
        ("reserved", 0),
        ("refunded", -5),
        ("actual", -1),
        ("adjustment", 0),
        ("mystery", 10),
        ("estimated", None),
    ]
    assert all(x[2] for x in q)  # every quarantined row explained
    assert c.execute("select count(*) from ledger_entries").fetchone()[0] == 2
    c.close()
    st = Store(f"sqlite:///{db}")
    assert st.committed_cents() == 170  # quarantined excluded
    # Downgrade restores quarantined rows verbatim (amount-lossless).
    r = alembic("downgrade", "0003_ledger_reservation")
    assert r.returncode == 0, r.stderr
    c = sqlite3.connect(db)
    assert c.execute("select count(*) from ledger_entries").fetchone()[0] == 8
    assert (
        c.execute("select sum(amount_cents) from ledger_entries").fetchone()[0]
        == 100 + 70 + 0 - 5 - 1 + 0 + 10
    )
    c.close()
    r = alembic("upgrade", "head")
    assert r.returncode == 0, r.stderr  # resumable/repeatable
    c = sqlite3.connect(db)
    assert c.execute("select count(*) from ledger_quarantine").fetchone()[0] == 6
    c.close()


def test_m4_old_form_0005_rows_converted_and_immutable(tmp_path):
    import sqlite3

    db = tmp_path / "oldform.db"
    alembic = _alembic_env(db)
    assert alembic("upgrade", "0004_persistent_budget").returncode == 0
    c = sqlite3.connect(db)
    # Old-form output: singleton rows carrying legacy:<own id> (an already
    # released hold pair, as two ungrouped entries), plus a legitimate
    # reservation named legacy:owner-1.
    c.executemany(
        "insert into ledger_entries(kind,amount_cents,job_id,note,reservation_id) values(?,?,?,?,?)",
        [
            ("reserved", 100, "job", "", None),
            ("released_reservation", 100, "job", "", None),
            ("reserved", 200, "job", "", "legacy:owner-1"),
        ],
    )
    c.execute("update ledger_entries set reservation_id='legacy:'||id where reservation_id is null")
    c.commit()
    c.close()
    r = alembic("upgrade", "head")
    assert r.returncode == 0, r.stderr
    c = sqlite3.connect(db)
    rows = c.execute(
        "select id,reservation_id,legacy_ungrouped,legacy_entry_id from ledger_entries order by id"
    ).fetchall()
    assert rows[0][1] is None and rows[0][2] == 1 and rows[0][3] == "legacy-entry:1"
    assert rows[1][1] is None and rows[1][2] == 1
    assert rows[2][1] == "legacy:owner-1" and rows[2][2] == 0  # legit untouched
    c.close()
    st = Store(f"sqlite:///{db}")
    st.configure_budget(10000)
    assert st.committed_cents() == 200
    with pytest.raises(LedgerError):
        st.release_reservation("legacy:1")  # no double-release
    with pytest.raises(LedgerError):
        st.release_reservation("legacy-entry:1")
    st.release_reservation("legacy:owner-1")  # legit lifecycle intact
    assert st.committed_cents() == 0


def test_m4_service_guard_for_already_migrated_old_form_db(tmp_path):
    import sqlite3

    url = f"sqlite:///{tmp_path}/db.sqlite"
    st = Store(url)
    st.configure_budget(1000)
    c = sqlite3.connect(tmp_path / "db.sqlite")
    c.execute(
        "insert into ledger_entries(kind,amount_cents,note,reservation_id,scope) values('reserved',100,'','legacy:999','global')"
    )
    rid_row = c.execute("select last_insert_rowid()").fetchone()[0]
    c.execute("update ledger_entries set reservation_id='legacy:'||id where id=?", (rid_row,))
    c.commit()
    c.close()
    with pytest.raises(LedgerError):
        st.release_reservation(f"legacy:{rid_row}")
    assert st.committed_cents() == 100  # amount preserved, not released


def test_m5_store_schema_verification_no_silent_mutation(tmp_path):
    import sqlite3

    from service import SchemaError

    # Fresh DB bootstraps; bootstrap_schema=False refuses and creates nothing.
    fresh = tmp_path / "fresh.db"
    with pytest.raises(SchemaError):
        Store(f"sqlite:///{fresh}", bootstrap_schema=False)
    assert (
        not fresh.exists()
        or sqlite3.connect(fresh)
        .execute("select count(*) from sqlite_master where type='table'")
        .fetchone()[0]
        == 0
    )
    st = Store(f"sqlite:///{fresh}")
    st.configure_budget(10)
    assert st.reserve(5)
    # Partially migrated DB: refused, schema untouched.
    partial = tmp_path / "partial.db"
    c = sqlite3.connect(partial)
    c.execute("create table jobs (id varchar primary key)")
    c.commit()
    c.close()
    before = (
        sqlite3.connect(partial)
        .execute("select name from sqlite_master where type='table' order by name")
        .fetchall()
    )
    with pytest.raises(SchemaError) as e:
        Store(f"sqlite:///{partial}")
    assert "Alembic" in str(e.value)
    after = (
        sqlite3.connect(partial)
        .execute("select name from sqlite_master where type='table' order by name")
        .fetchall()
    )
    assert before == after  # no create_all mutation on open
    # Unmigrated legacy DB (0001 shape): typed actionable error, not raw SQLAlchemy.
    legacy = tmp_path / "legacy1.db"
    alembic = _alembic_env(legacy)
    assert alembic("upgrade", "0001_initial").returncode == 0
    with pytest.raises(SchemaError):
        Store(f"sqlite:///{legacy}")
    # Fully migrated DB opens normally.
    assert alembic("upgrade", "head").returncode == 0
    Store(f"sqlite:///{legacy}").configure_budget(100)


# --- Batch 01R.8 Checkpoint C: N2/N5/N6 ---
def test_n2_expire_key_namespace_cannot_block_ttl(tmp_path):
    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    st.configure_budget(10000)
    rid = st.reserve(500, ttl_s=10, now=time.time())
    rid2 = st.reserve(100, now=time.time())
    st.settle_reservation(rid2, 100)
    # User keys in the sweeper namespace are refused outright now.
    with pytest.raises(LedgerError):
        st.adjust_reservation(rid2, 1, idempotency_key=f"expire:{rid}")
    with pytest.raises(LedgerError):
        st.reserve(50, now=time.time(), idempotency_key=f"expire:{rid}")
    # A pre-N2 row that already claimed the key must not block expiry.
    from sqlalchemy import text

    with st.engine.begin() as c:
        c.execute(
            text(
                "INSERT INTO ledger_entries(kind,amount_cents,note,reservation_id,idempotency_key,scope) "
                "VALUES('adjustment',1,'',:r,:k,'global')"
            ),
            {"r": rid2, "k": f"expire:{rid}"},
        )
    assert st.expire_reservations(now=time.time() + 20) == [rid]
    assert st.expire_reservations(now=time.time() + 20) == []  # exactly once
    assert st.committed_cents() == 101


def test_n2_reserve_replay_scope_mismatch_conflicts(tmp_path):
    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    st.configure_budget(10000)
    st.configure_budget(10000, scope="team")
    rid = st.reserve(100, idempotency_key="k1", scope="global")
    assert st.reserve(100, idempotency_key="k1", scope="global") == rid  # true replay
    with pytest.raises(IdempotencyConflict):
        st.reserve(100, idempotency_key="k1", scope="team")


def test_n5_amounts_beyond_int64_typed_errors(tmp_path):
    with pytest.raises(LedgerError):
        Store(f"sqlite:///{tmp_path}/a.db", budget_cents=10**30)
    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    st.configure_budget(10000)
    with pytest.raises(LedgerError):
        st.change_budget(10**30)
    with pytest.raises(LedgerError):
        st.ledger_add("estimated", 10**30)
    with pytest.raises(LedgerError):
        st.reserve(10**30)
    rid = st.reserve(100)
    with pytest.raises(LedgerError):
        st.settle_reservation(rid, 10**30)
    st.settle_reservation(rid, 100)
    with pytest.raises(LedgerError):
        st.refund_reservation(rid, 10**30, idempotency_key="r1")
    with pytest.raises(LedgerError):
        st.adjust_reservation(rid, -(10**30), idempotency_key="a1")


def test_n6_clock_token_and_null_lease_recovery(tmp_path):
    import math

    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    jid = st.create_job()
    aid, tok = st.claim(jid, "w", lease_s=30, now=time.time())
    with pytest.raises(ValueError):
        st.renew(jid, aid, tok, now="x")
    with pytest.raises(ValueError):
        st.renew(jid, aid, tok, now=math.nan)
    with pytest.raises(ValueError):
        st.register_result(jid, aid, tok, "done", now=math.inf)
    with pytest.raises(ValueError):
        st.recover_expired(now=math.nan)
    with pytest.raises(StaleWorker):
        st.renew(jid, aid, True, now=time.time() + 1)
    with pytest.raises(StaleWorker):
        st.renew(jid, aid, 1.0, now=time.time() + 1)
    st.renew(jid, aid, tok, now=time.time() + 1)  # legitimate renew still works
    # Running job with NULL lease expiry is recoverable and claimable.
    from sqlalchemy import text

    with st.engine.begin() as c:
        c.execute(text("UPDATE jobs SET lease_expires=NULL WHERE id=:j"), {"j": jid})
    assert st.recover_expired(now=time.time() + 20) == [jid]
    assert st.claim(jid, "w2", now=time.time() + 21) is not None
    # ResourceManager memory parameters validated.
    with pytest.raises(ValueError):
        ResourceManager(min_available_mb=-5)
    with pytest.raises(ValueError):
        ResourceManager(min_available_mb=math.nan)
    with pytest.raises(ValueError):
        ResourceManager().acquire("o", available_mb="lots")
    with pytest.raises(ValueError):
        ResourceManager().acquire("o", available_mb=math.nan)


# --- Batch 01R.8 Checkpoint C: N3/N4 ---
def test_n3_quarantine_downgrade_id_reuse_preserves_amount(tmp_path):
    import sqlite3

    db = tmp_path / "q.db"
    alembic = _alembic_env(db)
    assert alembic("upgrade", "0003_ledger_reservation").returncode == 0
    c = sqlite3.connect(db)
    c.execute("insert into ledger_entries(kind,amount_cents,note) values('reserved',100,'')")
    c.execute("insert into ledger_entries(kind,amount_cents,note) values('reserved',-777,'')")
    c.commit()
    c.close()
    assert alembic("upgrade", "0004_persistent_budget").returncode == 0
    c = sqlite3.connect(db)
    assert c.execute("select id,amount_cents from ledger_quarantine").fetchall() == [(2, -777)]
    cur = c.execute("insert into ledger_entries(kind,amount_cents,note) values('estimated',5,'')")
    assert cur.lastrowid == 2  # SQLite reused the quarantined id
    c.commit()
    c.close()
    r = alembic("downgrade", "0003_ledger_reservation")
    assert r.returncode == 0, r.stderr
    c = sqlite3.connect(db)
    rows = c.execute(
        "select kind,amount_cents from ledger_entries order by amount_cents"
    ).fetchall()
    assert ("reserved", -777) in rows and ("estimated", 5) in rows and ("reserved", 100) in rows
    c.close()


def test_n3_partial_0006_upgrade_resumable(tmp_path):
    import sqlite3

    db = tmp_path / "m6.db"
    alembic = _alembic_env(db)
    assert alembic("upgrade", "0005_legacy_recon").returncode == 0
    c = sqlite3.connect(db)
    # Simulate a crash mid-0006: one column added, version unstamped.
    c.execute("alter table ledger_entries add column scope varchar not null default 'global'")
    c.execute("alter table tool_results add column resolved_status varchar")
    c.commit()
    c.close()
    r = alembic("upgrade", "head")
    assert r.returncode == 0, r.stderr
    Store(f"sqlite:///{db}").configure_budget(100)


def test_n4_shape_only_db_without_constraints_refused(tmp_path):
    import sqlite3

    from models import Base
    from service import SchemaError

    db = tmp_path / "shape.db"
    c = sqlite3.connect(db)
    for t in Base.metadata.sorted_tables:
        cols = ", ".join(f'"{col.name}"' for col in t.columns)
        c.execute(f'create table "{t.name}" ({cols})')
    c.execute("create table alembic_version (version_num varchar(32) not null)")
    c.execute("insert into alembic_version values ('0006_scope_ttl_resolution')")
    c.commit()
    c.close()
    with pytest.raises(SchemaError) as e:
        Store(f"sqlite:///{db}")
    assert "fingerprint mismatch" in str(e.value)  # 01R.10 O: whole-schema fingerprint


def test_n4_foreign_keys_enforced(tmp_path):
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    with pytest.raises(IntegrityError):
        with st.engine.begin() as c:
            c.execute(
                text(
                    "insert into attempts(id,job_id,worker,fencing_token,status) "
                    "values('a1','no-such-job','w',1,'running')"
                )
            )
    jid = st.create_job()
    assert st.claim(jid, "w", now=time.time())  # legit path intact


# --- Batch 01R.9 Checkpoint D audit: D1/D4 ---
def test_d1_cumulative_ledger_sums_do_not_overflow(tmp_path):
    from service import MAX_CENTS

    st = Store(f"sqlite:///{tmp_path}/db.sqlite", budget_cents=1000)
    st.ledger_add("estimated", MAX_CENTS)
    st.ledger_add("estimated", MAX_CENTS)
    # Exact totals beyond int64; informational history must not break reserve.
    assert st.ledger_totals()["estimated"] == 2 * MAX_CENTS
    assert st.committed_cents() == 0
    rid = st.reserve(10)
    st.release_reservation(rid)
    # Repeated reserve/release at the ceiling: cumulative reserved sum
    # exceeds int64 while net committed stays 0.
    st2 = Store(f"sqlite:///{tmp_path}/db2.sqlite", budget_cents=MAX_CENTS)
    for _ in range(3):
        r = st2.reserve(MAX_CENTS)
        st2.release_reservation(r)
    assert st2.committed_cents() == 0
    assert st2.ledger_totals()["reserved"] == 3 * MAX_CENTS


def test_d4_scope_and_id_types_are_typed_errors(tmp_path):
    st = Store(f"sqlite:///{tmp_path}/db.sqlite", budget_cents=1000)
    for fn in [
        lambda: st.change_budget(10, scope=["x"]),
        lambda: st.close_budget(scope=["x"]),
        lambda: st.budget(scope=["x"]),
        lambda: st.reserve(1, jid=["x"]),
        lambda: st.ledger_add("estimated", 1, note=123),
        lambda: st.committed_cents(scope=["x"]),
    ]:
        with pytest.raises(LedgerError):
            fn()


# --- Batch 01R.10 Checkpoint O: conservative legacy/quarantine + fingerprint ---
def test_o_quarantine_finite_amount_reserves_budget_uncertainty(tmp_path):
    import sqlite3

    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    c = sqlite3.connect(tmp_path / "db.sqlite")
    c.executemany(
        "insert into ledger_quarantine(id,kind,amount_cents,reason,quarantined_at) values(?,?,?,?,0)",
        [
            (1, "reserved", -777, "dirty"),
            (2, "mystery", 10, "dirty"),
            (3, "adjustment", 0, "dirty"),
        ],
    )
    c.commit()
    c.close()
    assert st.committed_cents() == 0  # raw accounting unchanged
    # Conservative: quarantined rows reserve abs(amount) of headroom.
    assert st.budget_uncertainty() == {
        "legacy_conservative_cents": 0,
        "quarantine_reserve_cents": 787,
        "quarantine_unbounded_rows": 0,
    }
    assert st.effective_committed_cents() == 787
    with pytest.raises(LedgerError):
        st.configure_budget(786)
    st.configure_budget(800)
    rid = st.reserve(13)  # 787 + 13 = 800 exactly
    with pytest.raises(BudgetExceeded):
        st.reserve(1)
    st.settle_reservation(rid, 13)
    assert st.committed_cents() == 13


def test_o_quarantine_unbounded_fails_closed_but_records_real_costs(tmp_path):
    import sqlite3

    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    st.configure_budget(1000)
    rid = st.reserve(100)
    c = sqlite3.connect(tmp_path / "db.sqlite")
    c.execute(
        "insert into ledger_quarantine(id,kind,amount_cents,reason,quarantined_at) "
        "values(1,'estimated',NULL,'amount unknown',0)"
    )
    c.commit()
    c.close()
    assert st.budget_uncertainty()["quarantine_unbounded_rows"] == 1
    with pytest.raises(LedgerError):
        st.effective_committed_cents()
    with pytest.raises(LedgerError):
        st.reserve(1)  # new spending: closed
    with pytest.raises(LedgerError):
        st.change_budget(2000)
    # Pre-existing hold still settles: real cost recorded and flagged.
    st.settle_reservation(rid, 90)
    assert st.committed_cents() == 90
    c = sqlite3.connect(tmp_path / "db.sqlite")
    assert (
        c.execute("select note from ledger_entries where kind='actual'").fetchone()[0]
        == "quarantine-unresolved"
    )
    c.close()
    st.adjust_reservation(rid, 5, idempotency_key="o-adj")
    st.refund_reservation(rid, 5, idempotency_key="o-refund")
    assert st.committed_cents() == 90


def test_o_legacy_partial_ack_stays_conservative(tmp_path):
    db, rows, _ = _legacy_db(
        tmp_path,
        [("reserved", 100), ("released_reservation", 100), ("actual", 40), ("refunded", 40)],
        "o-legacy.db",
    )
    st = Store(f"sqlite:///{db}")
    assert st.committed_cents() == 0
    assert st.effective_committed_cents() == 140  # no credit netting pre-review
    for _id, _k, _a, leid in rows[:-1]:
        st.reconcile_legacy_entry(leid)
    assert st.effective_committed_cents() == 140  # partial review: still conservative
    st.reconcile_legacy_entry(rows[-1][3])
    assert st.effective_committed_cents() == 0  # full review: net accepted, floored


def test_o_schema_fingerprint_provenances_and_readonly(tmp_path):
    import hashlib
    import shutil
    import sqlite3

    from service import EXPECTED_SCHEMA_FINGERPRINTS, SchemaError, compute_schema_fingerprint

    # create_all provenance
    fresh = tmp_path / "fresh.db"
    st = Store(f"sqlite:///{fresh}")
    assert st.schema_fingerprint == EXPECTED_SCHEMA_FINGERPRINTS["create_all"]
    # migrated provenance: different fingerprint, also accepted
    mig = tmp_path / "mig.db"
    alembic = _alembic_env(mig)
    assert alembic("upgrade", "head").returncode == 0
    assert compute_schema_fingerprint(mig) == EXPECTED_SCHEMA_FINGERPRINTS["migrated"]
    assert EXPECTED_SCHEMA_FINGERPRINTS["migrated"] != EXPECTED_SCHEMA_FINGERPRINTS["create_all"]
    assert Store(f"sqlite:///{mig}").schema_fingerprint == EXPECTED_SCHEMA_FINGERPRINTS["migrated"]

    def digest(p):
        return hashlib.sha256(p.read_bytes()).hexdigest()

    # Successful verification is read-only: bytes unchanged, no sidecars.
    before = digest(mig)
    Store(f"sqlite:///{mig}", bootstrap_schema=False)
    assert digest(mig) == before
    assert not (tmp_path / "mig.db-journal").exists()
    assert not (tmp_path / "mig.db-wal").exists()
    # bootstrap_schema=False on a missing file creates nothing.
    missing = tmp_path / "missing.db"
    with pytest.raises(SchemaError):
        Store(f"sqlite:///{missing}", bootstrap_schema=False)
    assert not missing.exists()
    # Tamper classes are each refused and leave the file byte-identical.
    tampers = {
        "extra-table": "create table evil (x integer)",
        "extra-column": "alter table jobs add column evil text",
        "trigger": "create trigger evil after insert on jobs begin select 1; end",
        "view": "create view evil as select id from jobs",
        "dropped-index": "drop index ix_ledger_entries_reservation_id",
        "extra-index": "create index evil_idx on jobs(status)",
    }
    for label, sql in tampers.items():
        db = tmp_path / f"{label}.db"
        shutil.copy(fresh, db)
        c = sqlite3.connect(db)
        c.execute(sql)
        c.commit()
        c.close()
        before = digest(db)
        with pytest.raises(SchemaError) as e:
            Store(f"sqlite:///{db}")
        assert "fingerprint mismatch" in str(e.value), label
        assert digest(db) == before, label  # refused read-only, never repaired in place
    # Check constraint weakened to CHECK(1) under the right name: refused.
    db = tmp_path / "weak-check.db"
    shutil.copy(fresh, db)
    c = sqlite3.connect(db)
    c.executescript("""
  drop table budget_config;
  create table budget_config (
   scope varchar not null, currency varchar not null,
   amount_cents integer not null, status varchar not null,
   updated_at float not null, primary key (scope),
   constraint ck_budget_positive check (1),
   constraint ck_budget_status check (status in ('active','closed')),
   constraint ck_budget_currency check (length(currency) = 3));""")
    c.commit()
    c.close()
    with pytest.raises(SchemaError) as e:
        Store(f"sqlite:///{db}")
    assert "checks differ" in str(e.value)
    # Alembic head mismatch: refused, file untouched by verification.
    db = tmp_path / "head.db"
    shutil.copy(mig, db)
    c = sqlite3.connect(db)
    c.execute("update alembic_version set version_num='0005_legacy_recon'")
    c.commit()
    c.close()
    before = digest(db)
    with pytest.raises(SchemaError):
        Store(f"sqlite:///{db}")
    assert digest(db) == before


def test_begin_tool_operation_then_complete_same_request(tmp_path):
    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    jid = st.create_job()
    aid, tok = st.claim(jid, "w", lease_s=60)
    assert st.begin_tool_operation(jid, "op", "h1", aid, tok) == "recorded"
    assert st.begin_tool_operation(jid, "op", "h1", aid, tok) == "replayed"
    # Completing the intent with the same request_hash must record, not conflict.
    assert (
        st.save_tool_result(jid, "op", "succeeded", "done", request_hash="h1", aid=aid, token=tok)
        == "recorded"
    )
    assert st.tool_result(jid, "op") == ("succeeded", "done")
    # Replay of the same completion is idempotent; a different one conflicts.
    assert (
        st.save_tool_result(jid, "op", "succeeded", "done", request_hash="h1", aid=aid, token=tok)
        == "replayed"
    )
    with pytest.raises(IdempotencyConflict):
        st.save_tool_result(jid, "op", "failed", "no", request_hash="h1", aid=aid, token=tok)
    # A different request cannot complete another intent.
    st.begin_tool_operation(jid, "op2", "h2", aid, tok)
    with pytest.raises(IdempotencyConflict):
        st.save_tool_result(
            jid, "op2", "succeeded", "done", request_hash="other", aid=aid, token=tok
        )


def test_past_clock_cannot_resurrect_expired_lease(tmp_path):
    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    jid = st.create_job()
    aid, tok = st.claim(jid, "w", lease_s=60)
    past = time.time() - 10000
    with pytest.raises(ValueError):
        st.renew(jid, aid, tok, now=past)
    with pytest.raises(ValueError):
        st.save_tool_result(
            jid, "op", "succeeded", "x", request_hash="h", aid=aid, token=tok, now=past
        )
    with pytest.raises(ValueError):
        st.claim(jid, "w2", now=time.time() + 10000)


def test_begin_after_completion_refused(tmp_path):
    """Audit 3 L1: begin after completion must not return 'replayed'
    (caller would re-execute the side effect)."""
    st = Store(f"sqlite:///{tmp_path}/db.sqlite")
    jid = st.create_job()
    aid, tok = st.claim(jid, "w", lease_s=60)
    assert st.begin_tool_operation(jid, "op", "h1", aid, tok) == "recorded"
    assert (
        st.save_tool_result(jid, "op", "succeeded", "done", request_hash="h1", aid=aid, token=tok)
        == "recorded"
    )
    with pytest.raises(IdempotencyConflict):
        st.begin_tool_operation(jid, "op", "h1", aid, tok)


def test_settle_after_ttl_expiry_refused(tmp_path):
    """Audit 3 L2: reservation TTL is enforced at settle time."""
    st = Store(f"sqlite:///{tmp_path}/db.sqlite", budget_cents=1000)
    rid = st.reserve(100, ttl_s=0.05)
    time.sleep(0.1)
    with pytest.raises(LedgerError):
        st.settle_reservation(rid, 50)
