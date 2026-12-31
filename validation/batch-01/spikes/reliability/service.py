"""Reliability spike: leases, fencing, idempotent tool results, ledger.

Guarantee boundary: this provides at-most-once *recording* of a tool result
per (job, tool key) and rejects stale/expired workers. It does NOT provide
exactly-once external execution: a crash after an external side effect but
before recording leaves the operation in 'unknown' state for reconciliation.
"""
import hashlib, threading, time, uuid
import psutil
from sqlalchemy import create_engine, select, update, func, text
from sqlalchemy.orm import sessionmaker
from models import Base, Job, Attempt, Event, ToolResult, LedgerEntry

class StaleWorker(Exception): pass
class BudgetExceeded(Exception): pass
class IdempotencyConflict(Exception): pass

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

    def save_tool_result(self, jid, tool_key, status, output=''):
        scoped_id = f'{jid}:{tool_key}'
        payload_hash = hashlib.sha256(f'{status}\0{output}'.encode()).hexdigest()
        with self.S() as s:
            existing = s.get(ToolResult, scoped_id)
            if existing is not None:
                if existing.payload_hash != payload_hash:
                    raise IdempotencyConflict(
                        f'tool key {tool_key!r} for job {jid} reused with different result')
                return  # idempotent replay of the same recorded result
            s.add(ToolResult(id=scoped_id, job_id=jid, tool_key=tool_key,
                             payload_hash=payload_hash, status=status, output=output))
            s.commit()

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

    # Ledger: append-only API; amounts in cents to avoid float drift.
    def ledger_add(self, kind, amount, jid=None, aid=None, note=''):
        with self.S() as s:
            s.add(LedgerEntry(kind=kind, amount_cents=amount, job_id=jid,
                              attempt_id=aid, note=note)); s.commit()

    def ledger_totals(self):
        with self.S() as s:
            rows = s.execute(select(LedgerEntry.kind, func.sum(LedgerEntry.amount_cents))
                             .group_by(LedgerEntry.kind)).all()
            return {k: int(v) for k, v in rows}

    def reserve(self, amount, budget_cents, jid=None, aid=None):
        """Atomic reservation: check-and-insert inside one write transaction
        (BEGIN IMMEDIATE on SQLite) so concurrent reservations cannot both
        pass the budget check."""
        with self._reserve_lock:
            with self.engine.connect() as conn:
                if self.engine.dialect.name == 'sqlite':
                    conn.exec_driver_sql('BEGIN IMMEDIATE')
                else:
                    conn.begin()
                try:
                    rows = conn.execute(text(
                        'SELECT kind, COALESCE(SUM(amount_cents),0) FROM ledger_entries '
                        'GROUP BY kind')).all()
                    t = {k: int(v) for k, v in rows}
                    committed = (t.get('reserved', 0) - t.get('released_reservation', 0)
                                 + t.get('actual', 0) + t.get('adjustment', 0))
                    if committed + amount > budget_cents:
                        conn.rollback()
                        raise BudgetExceeded('budget exhausted')
                    conn.execute(text(
                        'INSERT INTO ledger_entries (kind, amount_cents, job_id, attempt_id, note) '
                        'VALUES (:k,:a,:j,:t,:n)'),
                        {'k': 'reserved', 'a': amount, 'j': jid, 't': aid, 'n': ''})
                    conn.commit()
                except BudgetExceeded:
                    raise
                except Exception:
                    conn.rollback(); raise

class ResourceManager:
    def __init__(self, max_concurrent=2, min_available_mb=512):
        self.max_concurrent = max_concurrent
        self.min_available_mb = min_available_mb
        self.active = 0
    def snapshot(self):
        vm = psutil.virtual_memory()
        return {'ramTotal': vm.total, 'ramAvailable': vm.available,
                'cpuPercent': psutil.cpu_percent(interval=0.1),
                'cpuCount': psutil.cpu_count(), 'gpu': 'none-detected',
                'processes': len(psutil.pids())}
    def can_start(self, available_mb=None):
        avail = available_mb if available_mb is not None else psutil.virtual_memory().available // (1024 * 1024)
        return self.active < self.max_concurrent and avail >= self.min_available_mb
