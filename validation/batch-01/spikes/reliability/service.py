"""Reliability spike: leases, fencing, idempotent tool results, ledger.

Guarantee boundary: this provides at-most-once *recording* of a tool result
per (job, tool key) and rejects stale/expired workers. It does NOT provide
exactly-once external execution: a crash after an external side effect but
before recording leaves the operation in 'unknown' state for reconciliation.
"""
import hashlib, threading, time, uuid
import psutil
from sqlalchemy import create_engine, select, update, func, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from models import Base, Job, Attempt, Event, ToolResult, LedgerEntry

class StaleWorker(Exception): pass
class BudgetExceeded(Exception): pass
class IdempotencyConflict(Exception): pass
class LedgerError(Exception): pass

class Store:
    def __init__(self, url):
        # timeout lets concurrent writers queue instead of erroring on SQLite locks.
        connect_args = {'timeout': 30} if url.startswith('sqlite') else {}
        self.engine = create_engine(url, connect_args=connect_args)
        Base.metadata.create_all(self.engine)
        self.S = sessionmaker(bind=self.engine, expire_on_commit=False)
        self._reserve_lock = threading.Lock()

    def create_job(self):
        jid = str(uuid.uuid4())
        with self.S() as s:
            s.add(Job(id=jid)); s.add(Event(job_id=jid, kind='created')); s.commit()
        return jid

    def claim(self, jid, worker, lease_s=30, now=None):
        now = time.time() if now is None else now
        with self.S() as s:
            job = s.get(Job, jid)
            if job is None or job.status == 'completed':
                return None
            if job.status == 'running' and job.lease_expires and job.lease_expires > now:
                return None
            old_token = job.fencing_token; token = old_token + 1
            # Conditional update: only one concurrent claimant wins.
            r = s.execute(update(Job).where(
                Job.id == jid, Job.fencing_token == old_token,
                Job.status != 'completed').values(
                status='running', fencing_token=token, lease_owner=worker,
                lease_expires=now + lease_s))
            if r.rowcount != 1:
                s.rollback(); return None
            # Any previous running attempt is now superseded/expired.
            s.execute(update(Attempt).where(
                Attempt.job_id == jid, Attempt.status == 'running')
                .values(status='expired'))
            aid = str(uuid.uuid4())
            s.add(Attempt(id=aid, job_id=jid, worker=worker, fencing_token=token))
            s.add(Event(job_id=jid, kind='claimed', detail=worker)); s.commit()
            return aid, token

    def _check(self, s, jid, aid, token, now):
        job = s.get(Job, jid); att = s.get(Attempt, aid)
        if (not job or not att or att.job_id != jid
                or job.fencing_token != token or att.fencing_token != token
                or att.status != 'running' or job.status != 'running'
                or job.lease_owner != att.worker
                or not job.lease_expires or job.lease_expires <= now):
            raise StaleWorker('stale, expired, or non-owning worker')
        return job, att

    def _guarded_job_update(self, s, jid, token, worker, now, values):
        """Atomic compare-and-swap on (token, owner, running, unexpired lease)
        so a concurrent reclaim/expiry cannot race past the check."""
        r = s.execute(update(Job).where(
            Job.id == jid, Job.fencing_token == token, Job.status == 'running',
            Job.lease_owner == worker, Job.lease_expires > now).values(**values))
        if r.rowcount != 1:
            s.rollback(); raise StaleWorker('lease lost concurrently')

    def renew(self, jid, aid, token, lease_s=30, now=None):
        now = time.time() if now is None else now
        with self.S() as s:
            job, att = self._check(s, jid, aid, token, now)  # expired -> rejected
            self._guarded_job_update(s, jid, token, att.worker, now,
                                     {'lease_expires': now + lease_s})
            s.commit()

    def register_result(self, jid, aid, token, result, artifact_ref=None, now=None):
        now = time.time() if now is None else now
        with self.S() as s:
            job, att = self._check(s, jid, aid, token, now)  # expired -> rejected
            self._guarded_job_update(s, jid, token, att.worker, now,
                                     {'status': 'completed', 'result': result,
                                      'lease_owner': None, 'lease_expires': None})
            r = s.execute(update(Attempt).where(
                Attempt.id == aid, Attempt.status == 'running',
                Attempt.fencing_token == token).values(status='completed'))
            if r.rowcount != 1:
                s.rollback(); raise StaleWorker('attempt no longer running')
            s.add(Event(job_id=jid, kind='completed', detail=artifact_ref or ''))
            s.commit()

    def save_tool_result(self, jid, tool_key, status, output='', request_hash=''):
        """Atomically record a tool result per (job, key).

        Insert-first against the unique constraint (not check-then-insert),
        so genuinely concurrent duplicates cannot both record: the loser
        re-reads the winner and either replays (identical request+result)
        or raises IdempotencyConflict. Guarantee: at-most-once *recording*;
        external execution may still have happened more than once / be
        unknown after a crash -- never exactly-once."""
        scoped_id = f'{jid}:{tool_key}'
        payload_hash = hashlib.sha256(f'{request_hash}\0{status}\0{output}'.encode()).hexdigest()
        with self.S() as s:
            s.add(ToolResult(id=scoped_id, job_id=jid, tool_key=tool_key,
                             payload_hash=payload_hash, status=status, output=output))
            try:
                s.commit(); return 'recorded'
            except IntegrityError:
                s.rollback()
        with self.S() as s:
            existing = s.get(ToolResult, scoped_id)
            if existing is None:
                raise IdempotencyConflict('concurrent record vanished; retry required')
            if existing.payload_hash != payload_hash:
                raise IdempotencyConflict(
                    f'tool key {tool_key!r} for job {jid} reused with different request/result')
            return 'replayed'

    def tool_result(self, jid, tool_key):
        with self.S() as s:
            r = s.get(ToolResult, f'{jid}:{tool_key}')
            return None if not r else (r.status, r.output)

    def recover_expired(self, now=None):
        now = time.time() if now is None else now
        recovered = []
        with self.S() as s:
            for job in s.scalars(select(Job).where(
                    Job.status == 'running', Job.lease_expires <= now)):
                job.status = 'queued'; job.lease_owner = None; job.lease_expires = None
                s.execute(update(Attempt).where(
                    Attempt.job_id == job.id, Attempt.status == 'running')
                    .values(status='expired'))
                recovered.append(job.id)
                s.add(Event(job_id=job.id, kind='recovered'))
            s.commit()
        return recovered

    # Ledger: append-only financial lifecycle. Kinds are NOT interchangeable
    # counters: estimated/unavailable/subscription/local_resource are
    # informational and never consume budget; reserved is a hold that must
    # be settled (actual) or released; refunded/adjustment correct actuals.
    # Committed = open holds + actual - refunded + adjustment, enforced
    # transactionally at reservation/settle/adjust time.
    _INFO_KINDS = {'estimated', 'unavailable', 'subscription', 'local_resource'}

    def ledger_add(self, kind, amount, jid=None, aid=None, note=''):
        if kind not in self._INFO_KINDS:
            raise LedgerError(f'kind {kind!r} must go through the reservation lifecycle API')
        if not isinstance(amount, int) or amount < 0:
            raise LedgerError('informational amount must be a non-negative integer (cents)')
        if kind == 'unavailable' and amount != 0:
            raise LedgerError('unavailable cost has no amount; use estimated with a dated price')
        with self.S() as s:
            s.add(LedgerEntry(kind=kind, amount_cents=amount, job_id=jid,
                              attempt_id=aid, note=note)); s.commit()

    def ledger_totals(self):
        with self.S() as s:
            rows = s.execute(select(LedgerEntry.kind, func.sum(LedgerEntry.amount_cents))
                             .group_by(LedgerEntry.kind)).all()
            return {k: int(v) for k, v in rows}

    def _ledger_txn(self, fn):
        """Run fn(conn) inside one write transaction (BEGIN IMMEDIATE on
        SQLite serializes writers; other dialects need equivalent locking --
        PostgreSQL behavior is UNVERIFIED in this spike)."""
        with self._reserve_lock:
            with self.engine.connect() as conn:
                if self.engine.dialect.name == 'sqlite':
                    conn.exec_driver_sql('BEGIN IMMEDIATE')
                else:
                    conn.begin()
                try:
                    out = fn(conn); conn.commit(); return out
                except BaseException:
                    conn.rollback(); raise

    @staticmethod
    def _totals_conn(conn, reservation_id=None):
        q = 'SELECT kind, COALESCE(SUM(amount_cents),0) FROM ledger_entries'
        args = {}
        if reservation_id is not None:
            q += ' WHERE reservation_id = :r'; args['r'] = reservation_id
        return {k: int(v) for k, v in conn.execute(text(q + ' GROUP BY kind'), args).all()}

    @classmethod
    def _committed(cls, t):
        held = t.get('reserved', 0) - t.get('released_reservation', 0)
        return held + t.get('actual', 0) - t.get('refunded', 0) + t.get('adjustment', 0)

    def committed_cents(self):
        with self.engine.connect() as conn:
            return self._committed(self._totals_conn(conn))

    @staticmethod
    def _insert(conn, kind, amount, jid=None, aid=None, rid=None, idem=None):
        conn.execute(text(
            'INSERT INTO ledger_entries (kind, amount_cents, job_id, attempt_id, note, reservation_id, idempotency_key) '
            'VALUES (:k,:a,:j,:t,:n,:r,:i)'),
            {'k': kind, 'a': amount, 'j': jid, 't': aid, 'n': '', 'r': rid, 'i': idem})

    def reserve(self, amount, budget_cents, jid=None, aid=None, idempotency_key=None):
        """Atomically hold `amount` against the budget; returns reservation_id.
        Replay with the same idempotency_key and parameters returns the same
        reservation without double-holding; different parameters conflict."""
        if not isinstance(amount, int) or amount <= 0:
            raise LedgerError('reservation amount must be a positive integer (cents)')
        def fn(conn):
            if idempotency_key:
                row = conn.execute(text(
                    'SELECT reservation_id, amount_cents, job_id FROM ledger_entries '
                    'WHERE idempotency_key = :i'), {'i': idempotency_key}).first()
                if row is not None:
                    if row[1] != amount or row[2] != jid:
                        raise IdempotencyConflict('idempotency key reused with different reservation')
                    return row[0]
            if self._committed(self._totals_conn(conn)) + amount > budget_cents:
                raise BudgetExceeded('budget exhausted')
            rid = str(uuid.uuid4())
            self._insert(conn, 'reserved', amount, jid, aid, rid, idempotency_key)
            return rid
        return self._ledger_txn(fn)

    def _reservation_state(self, conn, rid):
        t = self._totals_conn(conn, rid)
        if 'reserved' not in t:
            raise LedgerError(f'unknown reservation {rid}')
        held = t.get('reserved', 0) - t.get('released_reservation', 0)
        return t, held

    def settle_reservation(self, rid, actual_cents, budget_cents):
        """Convert a hold into actual cost, releasing the remainder.
        Idempotent for the same actual amount; a different amount conflicts.
        Actual above the hold still respects the total budget invariant."""
        if not isinstance(actual_cents, int) or actual_cents < 0:
            raise LedgerError('actual must be a non-negative integer (cents)')
        def fn(conn):
            t, held = self._reservation_state(conn, rid)
            if 'actual' in t:
                if t['actual'] != actual_cents:
                    raise IdempotencyConflict('reservation already settled with different actual')
                return rid
            if held <= 0:
                raise LedgerError('reservation already released; cannot settle')
            if self._committed(self._totals_conn(conn)) - held + actual_cents > budget_cents:
                raise BudgetExceeded('settlement would exceed budget')
            self._insert(conn, 'actual', actual_cents, rid=rid)
            self._insert(conn, 'released_reservation', held, rid=rid)
            return rid
        return self._ledger_txn(fn)

    def release_reservation(self, rid):
        """Free an unsettled hold. Idempotent once fully released."""
        def fn(conn):
            t, held = self._reservation_state(conn, rid)
            if 'actual' in t:
                raise LedgerError('settled reservation cannot be released; use refund/adjustment')
            if held > 0:
                self._insert(conn, 'released_reservation', held, rid=rid)
            return rid
        return self._ledger_txn(fn)

    def refund_reservation(self, rid, amount):
        if not isinstance(amount, int) or amount <= 0:
            raise LedgerError('refund must be a positive integer (cents)')
        def fn(conn):
            t, held = self._reservation_state(conn, rid)
            refundable = t.get('actual', 0) - t.get('refunded', 0) + t.get('adjustment', 0)
            if amount > refundable:
                raise LedgerError('refund exceeds settled actual')
            self._insert(conn, 'refunded', amount, rid=rid)
            return rid
        return self._ledger_txn(fn)

    def adjust_reservation(self, rid, delta_cents, budget_cents):
        """Signed correction to a settled actual, bounded so neither the
        reservation net nor total committed can go negative / over budget."""
        if not isinstance(delta_cents, int) or delta_cents == 0:
            raise LedgerError('adjustment must be a non-zero integer (cents)')
        def fn(conn):
            t, held = self._reservation_state(conn, rid)
            if 'actual' not in t:
                raise LedgerError('only settled reservations can be adjusted')
            net = t.get('actual', 0) - t.get('refunded', 0) + t.get('adjustment', 0)
            if net + delta_cents < 0:
                raise LedgerError('adjustment would make reservation net negative')
            if self._committed(self._totals_conn(conn)) + delta_cents > budget_cents:
                raise BudgetExceeded('adjustment would exceed budget')
            self._insert(conn, 'adjustment', delta_cents, rid=rid)
            return rid
        return self._ledger_txn(fn)

class ResourceManager:
    """Capacity leases with ownership and expiry (Batch 01R.1 recovery).

    Root-cause fix: the previous `active` counter was never incremented by
    any lifecycle API, so capacity accounting reflected nothing. Leases are
    now owned (token+owner), expire, can heartbeat, and are reclaimed after
    expiry so a crashed owner cannot leak capacity forever. Invariant:
    unexpired leases never exceed max_concurrent, enforced under a lock.
    This is admission accounting, NOT OS resource enforcement (cgroup/Job
    Object limits remain BLOCKED platform work)."""
    def __init__(self, max_concurrent=2, min_available_mb=512):
        self.max_concurrent = max_concurrent
        self.min_available_mb = min_available_mb
        self._leases = {}  # token -> {owner, expires}
        self._lock = threading.Lock()

    def _reclaim(self, now):
        for tok in [t for t, l in self._leases.items() if l['expires'] <= now]:
            del self._leases[tok]

    @property
    def active(self):
        with self._lock:
            self._reclaim(time.time()); return len(self._leases)

    def acquire(self, owner, ttl_s=60, now=None, available_mb=None):
        now = time.time() if now is None else now
        with self._lock:
            self._reclaim(now)
            if len(self._leases) >= self.max_concurrent:
                return None
            if not self._memory_ok(available_mb):
                return None
            token = str(uuid.uuid4())
            self._leases[token] = {'owner': owner, 'expires': now + ttl_s}
            return token

    def heartbeat(self, token, ttl_s=60, now=None):
        now = time.time() if now is None else now
        with self._lock:
            lease = self._leases.get(token)
            if lease is None or lease['expires'] <= now:
                self._leases.pop(token, None); return False
            lease['expires'] = now + ttl_s; return True

    def release(self, token):
        with self._lock:
            return self._leases.pop(token, None) is not None

    def lease(self, owner, ttl_s=60, available_mb=None):
        """Context manager: acquire or raise; always release on exit."""
        import contextlib
        @contextlib.contextmanager
        def _cm():
            token = self.acquire(owner, ttl_s=ttl_s, available_mb=available_mb)
            if token is None:
                raise RuntimeError('resource capacity unavailable')
            try: yield token
            finally: self.release(token)
        return _cm()

    def _memory_ok(self, available_mb=None):
        avail = available_mb if available_mb is not None else psutil.virtual_memory().available // (1024 * 1024)
        return avail >= self.min_available_mb

    def snapshot(self):
        vm = psutil.virtual_memory()
        return {'ramTotal': vm.total, 'ramAvailable': vm.available,
                'cpuPercent': psutil.cpu_percent(interval=0.1),
                'cpuCount': psutil.cpu_count(), 'gpu': 'none-detected',
                'processes': len(psutil.pids()), 'activeLeases': self.active}

    def can_start(self, available_mb=None):
        return self.active < self.max_concurrent and self._memory_ok(available_mb)
