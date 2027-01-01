"""Cross-process adversarial tests (01R.10 CP-D): real OS processes
against shared SQLite state, barrier-synchronized."""

import multiprocessing as mp
import os
import sys
import time

sys.path.insert(0, os.path.dirname(__file__))
from service import SharedResourceManager, StaleWorker, Store


def _claim(db, jid, worker, barrier, q):
    s = Store(f"sqlite:///{db}")
    barrier.wait(timeout=30)
    q.put(s.claim(jid, worker, lease_s=30))


def _reserve(db, amount, key, barrier, q):
    s = Store(f"sqlite:///{db}")
    barrier.wait(timeout=30)
    try:
        q.put(("ok", s.reserve(amount, idempotency_key=key)))
    except Exception as e:
        q.put(("err", type(e).__name__))


def _acquire(db, owner, barrier, q):
    m = SharedResourceManager(db, max_concurrent=2)
    barrier.wait(timeout=30)
    q.put(m.acquire(owner, ttl_s=30))


def _tool(db, jid, aid, token, barrier, q):
    s = Store(f"sqlite:///{db}")
    barrier.wait(timeout=30)
    try:
        q.put(
            s.save_tool_result(
                jid, "k1", "succeeded", output="r", request_hash="h", aid=aid, token=token
            )
        )
    except Exception as e:
        q.put(("err", type(e).__name__))


def _run(target, args_list):
    # spawn, not fork: fork does not exist on Windows. Workers are
    # module-level and args picklable, so these genuinely run everywhere.
    ctx = mp.get_context("spawn")
    barrier = ctx.Barrier(len(args_list))
    q = ctx.Queue()
    ps = [ctx.Process(target=target, args=(*a, barrier, q)) for a in args_list]
    [p.start() for p in ps]
    out = [q.get(timeout=60) for _ in ps]
    [p.join(timeout=60) for p in ps]
    assert all(p.exitcode == 0 for p in ps), [p.exitcode for p in ps]
    return out


def test_two_processes_claim_same_job_one_wins(tmp_path):
    db = str(tmp_path / "s.db")
    s = Store(f"sqlite:///{db}")
    jid = s.create_job()
    out = _run(_claim, [(db, jid, f"w{i}") for i in range(4)])
    assert sum(1 for o in out if o) == 1


def test_cross_process_budget_never_exceeded(tmp_path):
    db = str(tmp_path / "s.db")
    Store(f"sqlite:///{db}", budget_cents=100)
    out = _run(_reserve, [(db, 30, f"k{i}") for i in range(10)])
    assert sum(1 for o in out if o[0] == "ok") == 3


def test_cross_process_capacity_enforced(tmp_path):
    db = str(tmp_path / "r.db")
    SharedResourceManager(db, max_concurrent=2)
    out = _run(_acquire, [(db, f"o{i}") for i in range(6)])
    assert sum(1 for o in out if o) == 2
    gens = [o[1] for o in out if o]
    assert len(set(gens)) == 2


def test_cross_process_tool_result_recorded_once(tmp_path):
    db = str(tmp_path / "s.db")
    s = Store(f"sqlite:///{db}")
    jid = s.create_job()
    aid, token = s.claim(jid, "w1", lease_s=60)
    out = _run(_tool, [(db, jid, aid, token) for _ in range(6)])
    recorded = [o for o in out if o == "recorded"]
    assert len(recorded) == 1, out


def test_stale_process_rejected_after_reclaim(tmp_path):
    db = str(tmp_path / "s.db")
    s = Store(f"sqlite:///{db}")
    jid = s.create_job()
    aid, token = s.claim(jid, "old", lease_s=0.05)
    time.sleep(0.1)
    aid2, token2 = s.claim(jid, "new", lease_s=60)
    assert token2 > token
    try:
        s.register_result(jid, aid, token, "stale")
        raise AssertionError
    except StaleWorker:
        pass
