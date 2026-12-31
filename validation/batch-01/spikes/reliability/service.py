"""Reliability spike: leases, fencing, idempotent tool results, ledger.

Guarantee boundary: this provides at-most-once *recording* of a tool result
per (job, tool key) and rejects stale/expired workers. It does NOT provide
exactly-once external execution: a crash after an external side effect but
before recording leaves the operation in 'unknown' state for reconciliation.
"""
import hashlib, json, math, threading, time, uuid
import psutil
from sqlalchemy import create_engine, select, update, func, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from models import Base, Job, Attempt, Event, ToolResult, LedgerEntry, BudgetConfig

class StaleWorker(Exception): pass
class BudgetExceeded(Exception): pass
class IdempotencyConflict(Exception): pass
class LedgerError(Exception): pass

def _is_int(v): return isinstance(v, int) and not isinstance(v, bool)
def _valid_budget(b):
    if not _is_int(b) or b <= 0: raise LedgerError('budget must be a positive integer (cents)')
def _valid_rid(rid):
    if not isinstance(rid,str) or not rid: raise LedgerError('reservation_id must be a non-empty string')
def _valid_key(key, required=False):
    if key is None:
        if required: raise LedgerError('idempotency_key is required for this financial operation')
        return
    if not isinstance(key,str) or not key or len(key)>256:
        raise LedgerError('idempotency_key must be a non-empty bounded string')
def _valid_now(now):
    if isinstance(now,bool) or not isinstance(now,(int,float)) or not math.isfinite(now):
        raise ValueError('now must be finite')
def _valid_lease(lease_s):
    if isinstance(lease_s, bool) or not isinstance(lease_s,(int,float)) or not math.isfinite(lease_s) or lease_s <= 0:
        raise ValueError('lease_s must be positive and finite')

class Store:
    def __init__(self, url, budget_cents=None):
        if not url.startswith('sqlite'):
            # Ledger atomicity is proven only on SQLite (BEGIN IMMEDIATE);
            # silently accepting PostgreSQL would race. Explicitly BLOCKED.
            raise LedgerError('only SQLite is supported in this spike; PostgreSQL ledger locking is BLOCKED/unverified')
        if budget_cents is not None: _valid_budget(budget_cents)
        # timeout lets concurrent writers queue instead of erroring on SQLite locks.
        connect_args = {'timeout': 30} if url.startswith('sqlite') else {}
        self.engine = create_engine(url, connect_args=connect_args)
        Base.metadata.create_all(self.engine)
        self.S = sessionmaker(bind=self.engine, expire_on_commit=False)
        self._reserve_lock = threading.Lock()
        if budget_cents is not None:
            existing = self.budget()
            if existing is None:
                self.configure_budget(budget_cents)
            elif existing['amount_cents'] != budget_cents:
                raise LedgerError('persisted budget differs; constructor cannot override trusted budget state')

    def create_job(self):
        jid = str(uuid.uuid4())
        with self.S() as s:
            s.add(Job(id=jid)); s.add(Event(job_id=jid, kind='created')); s.commit()
        return jid

    def claim(self, jid, worker, lease_s=30, now=None):
        _valid_lease(lease_s)
        if now is not None: _valid_now(now)
        if not isinstance(worker,str) or not worker.strip(): raise ValueError('worker required')
        now = time.time() if now is None else now
        with self.S() as s:
            job = s.get(Job, jid)
            if job is None or job.status not in ('queued','running'):
                return None
            if job.status == 'running' and job.lease_expires and job.lease_expires > now:
                return None
            old_token = job.fencing_token; token = old_token + 1
            # Conditional update: only one concurrent claimant wins.
            r = s.execute(update(Job).where(
                Job.id == jid, Job.fencing_token == old_token,
                (Job.status == 'queued') |
                ((Job.status == 'running') & (Job.lease_expires <= now))).values(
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
        _valid_lease(lease_s)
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

    def save_tool_result(self, jid, tool_key, status, output='', request_hash='', aid=None, token=None, now=None):
        """Atomically record a tool result per (job, key) (Batch 01R.3 CP3).

        Worker-originated writes REQUIRE a valid attempt identity and
        fencing token. Fencing validation and insertion run in ONE
        BEGIN IMMEDIATE transaction, so a lease expiry/reclaim cannot
        interleave between check and insert: either this transaction
        commits first (worker was still owner) or the reclaim committed
        first and validation fails. Identical replay returns 'replayed';
        different request/result conflicts. Guarantee: at-most-once
        *recording*; external execution is never exactly-once."""
        if status not in ('succeeded','failed','unknown'):
            raise LedgerError('status must be succeeded|failed|unknown')
        if not request_hash:
            raise LedgerError('request_hash is required to detect conflicting reuse')
        if not all(isinstance(x,str) for x in (jid,tool_key,status,output,request_hash)) or not jid or not tool_key:
            raise LedgerError('tool result fields must be non-empty strings')
        if len(output) > 1_000_000 or len(tool_key) > 512:
            raise LedgerError('tool result exceeds size limit')
        if not aid or not _is_int(token):
            raise StaleWorker('attempt identity and fencing token are required')
        now = time.time() if now is None else now
        _valid_now(now)
        scoped_id = hashlib.sha256(json.dumps([jid,tool_key]).encode()).hexdigest()
        payload_hash = hashlib.sha256(json.dumps([request_hash,status,output]).encode()).hexdigest()
        def fn(conn):
            job = conn.execute(text(
                'SELECT status, fencing_token, lease_owner, lease_expires FROM jobs WHERE id=:j'),
                {'j':jid}).first()
            if job is None: raise LedgerError('unknown job')
            att = conn.execute(text(
                'SELECT job_id, worker, fencing_token, status FROM attempts WHERE id=:a'),
                {'a':aid}).first()
            if (att is None or att[0] != jid or job[1] != token or att[2] != token
                    or att[3] != 'running' or job[0] != 'running'
                    or job[2] != att[1] or not job[3] or job[3] <= now):
                raise StaleWorker('stale, expired, or non-owning worker')
            existing = conn.execute(text(
                'SELECT payload_hash FROM tool_results WHERE job_id=:j AND tool_key=:k'),
                {'j':jid,'k':tool_key}).first()
            if existing is not None:
                if existing[0] != payload_hash:
                    raise IdempotencyConflict(
                        f'tool key {tool_key!r} for job {jid} reused with different request/result')
                return 'replayed'
            conn.execute(text(
                'INSERT INTO tool_results (id, job_id, tool_key, payload_hash, status, output) '
                'VALUES (:i,:j,:k,:p,:s,:o)'),
                {'i':scoped_id,'j':jid,'k':tool_key,'p':payload_hash,'s':status,'o':output})
            return 'recorded'
        return self._ledger_txn(fn)

    def tool_result(self, jid, tool_key):
        with self.S() as s:
            scoped_id = hashlib.sha256(json.dumps([jid,tool_key]).encode()).hexdigest()
            r = s.get(ToolResult, scoped_id) or s.scalar(select(ToolResult).where(
                ToolResult.job_id==jid, ToolResult.tool_key==tool_key))
            return None if not r else (r.status, r.output)

    def recover_expired(self, now=None):
        now = time.time() if now is None else now
        recovered = []
        with self.S() as s:
            rows = s.execute(select(Job.id, Job.fencing_token, Job.lease_expires).where(
                    Job.status == 'running', Job.lease_expires <= now)).all()
            for jid, token, expires in rows:
                # CAS on the exact observed lease: a concurrent renew/reclaim
                # must not be overwritten by recovery.
                r = s.execute(update(Job).where(
                    Job.id == jid, Job.status == 'running',
                    Job.fencing_token == token, Job.lease_expires == expires)
                    .values(status='queued', lease_owner=None, lease_expires=None))
                if r.rowcount != 1: continue
                s.execute(update(Attempt).where(
                    Attempt.job_id == jid, Attempt.status == 'running',
                    Attempt.fencing_token == token).values(status='expired'))
                recovered.append(jid)
                s.add(Event(job_id=jid, kind='recovered'))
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
        if not _is_int(amount) or amount < 0:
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

    # --- Trusted persistent budget (Batch 01R.3 CP2) ---
    def budget(self, scope='global'):
        with self.S() as s:
            row = s.get(BudgetConfig, scope)
            return None if row is None else {'scope': row.scope, 'currency': row.currency,
                    'amount_cents': row.amount_cents, 'status': row.status}

    def configure_budget(self, amount_cents, currency='USD', scope='global'):
        _valid_budget(amount_cents)
        if not isinstance(currency,str) or len(currency)!=3 or not currency.isalpha() or currency!=currency.upper():
            raise LedgerError('currency must be ISO-4217 alpha-3 uppercase')
        if not isinstance(scope,str) or not scope: raise LedgerError('scope required')
        def fn(conn):
            row = conn.execute(text('SELECT amount_cents FROM budget_config WHERE scope=:s'),{'s':scope}).first()
            if row is not None:
                raise LedgerError('budget already configured; use change_budget')
            conn.execute(text('INSERT INTO budget_config (scope,currency,amount_cents,status,updated_at) VALUES (:s,:c,:a,:st,:t)'),
                         {'s':scope,'c':currency,'a':amount_cents,'st':'active','t':time.time()})
            return amount_cents
        return self._ledger_txn(fn)

    def change_budget(self, amount_cents, scope='global'):
        _valid_budget(amount_cents)
        def fn(conn):
            row = conn.execute(text('SELECT status FROM budget_config WHERE scope=:s'),{'s':scope}).first()
            if row is None: raise LedgerError('no budget configured')
            if amount_cents < self._committed(self._totals_conn(conn)):
                raise LedgerError('budget cannot be lowered below committed amount')
            conn.execute(text('UPDATE budget_config SET amount_cents=:a, updated_at=:t WHERE scope=:s'),
                         {'a':amount_cents,'t':time.time(),'s':scope})
            return amount_cents
        return self._ledger_txn(fn)

    def close_budget(self, scope='global'):
        def fn(conn):
            r = conn.execute(text("UPDATE budget_config SET status='closed', updated_at=:t WHERE scope=:s"),
                             {'t':time.time(),'s':scope})
            if r.rowcount != 1: raise LedgerError('no budget configured')
        return self._ledger_txn(fn)

    @staticmethod
    def _budget_conn(conn, scope='global'):
        row = conn.execute(text('SELECT amount_cents, status FROM budget_config WHERE scope=:s'),{'s':scope}).first()
        if row is None:
            raise LedgerError('no trusted budget configured; financial operations are refused')
        if row[1] != 'active':
            raise LedgerError('budget is closed')
        return int(row[0])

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

    @classmethod
    def _effective_committed(cls, conn):
        # Negative legacy history must never create budget headroom (01R.4):
        # a legacy deficit offsets committed permanently for budget checks.
        legacy = {k: int(v) for k, v in conn.execute(text(
            'SELECT kind, COALESCE(SUM(amount_cents),0) FROM ledger_entries '
            'WHERE legacy_ungrouped=1 GROUP BY kind')).all()}
        return cls._committed(cls._totals_conn(conn)) + max(0, -cls._committed(legacy))

    def committed_cents(self):
        with self.engine.connect() as conn:
            return self._committed(self._totals_conn(conn))

    @staticmethod
    def _insert(conn, kind, amount, jid=None, aid=None, rid=None, idem=None):
        conn.execute(text(
            'INSERT INTO ledger_entries (kind, amount_cents, job_id, attempt_id, note, reservation_id, idempotency_key) '
            'VALUES (:k,:a,:j,:t,:n,:r,:i)'),
            {'k': kind, 'a': amount, 'j': jid, 't': aid, 'n': '', 'r': rid, 'i': idem})

    def reserve(self, amount, jid=None, aid=None, idempotency_key=None):
        """Atomically hold `amount` against the budget; returns reservation_id.
        Replay with the same idempotency_key and parameters returns the same
        reservation without double-holding; different parameters conflict."""
        _valid_key(idempotency_key)
        if not _is_int(amount) or amount <= 0:
            raise LedgerError('reservation amount must be a positive integer (cents)')
        def fn(conn):
            if idempotency_key:
                row = conn.execute(text(
                    'SELECT reservation_id, amount_cents, job_id FROM ledger_entries '
                    'WHERE idempotency_key = :i'), {'i': idempotency_key}).first()
                if row is not None:
                    if row[1] != amount or row[2] != jid:
                        raise IdempotencyConflict('idempotency key reused with different reservation')
                    t, held = self._reservation_state(conn, row[0])
                    if held <= 0:
                        raise IdempotencyConflict('reservation already settled/released; replay is not an active hold')
                    return row[0]
            if self._effective_committed(conn) + amount > self._budget_conn(conn):
                raise BudgetExceeded('budget exhausted')
            rid = str(uuid.uuid4())
            self._insert(conn, 'reserved', amount, jid, aid, rid, idempotency_key)
            return rid
        return self._ledger_txn(fn)

    @staticmethod
    def _idem_replay(conn, key, kind, amount, rid):
        row = conn.execute(text(
            'SELECT kind, amount_cents, reservation_id FROM ledger_entries '
            'WHERE idempotency_key = :i'), {'i': key}).first()
        if row is None: return False
        if tuple(row) != (kind, amount, rid):
            raise IdempotencyConflict('idempotency key reused with different operation')
        return True

    def _reservation_state(self, conn, rid):
        # A legacy-entry identity is not a reservation identity (01R.5):
        # addressing ungrouped history through lifecycle APIs is refused
        # explicitly, and can never shadow a legitimate reservation.
        # Reservation namespace wins: a legitimate reservation whose id
        # textually equals a legacy-entry identity stays fully usable;
        # legacy rows have reservation_id NULL so they never enter its
        # totals. Only when no such reservation exists does addressing
        # a legacy identity get the explicit immutable refusal.
        legit = conn.execute(text(
            'SELECT COUNT(*) FROM ledger_entries WHERE reservation_id=:r AND legacy_ungrouped=0'),
            {'r':rid}).scalar()
        legacy = 0 if legit else conn.execute(text(
            'SELECT COUNT(*) FROM ledger_entries WHERE legacy_entry_id=:r AND legacy_ungrouped=1'),
            {'r':rid}).scalar()
        if legacy:
            raise LedgerError(
                f'reservation {rid} is ungrouped legacy history and immutable; '
                'acknowledgement does not enable lifecycle operations')
        marked = conn.execute(text(
            'SELECT COUNT(*) FROM ledger_entries WHERE reservation_id=:r AND reconciliation_required=1'),
            {'r':rid}).scalar()
        if marked:
            raise LedgerError(f'reservation {rid} requires explicit reconciliation before lifecycle operations')
        t = self._totals_conn(conn, rid)
        if 'reserved' not in t:
            raise LedgerError(f'unknown reservation {rid}')
        held = t.get('reserved', 0) - t.get('released_reservation', 0)
        return t, held

    def settle_reservation(self, rid, actual_cents):
        """Convert a hold into actual cost, releasing the remainder.
        Idempotent for the same actual amount; a different amount conflicts.
        Actual above the hold still respects the total budget invariant."""
        _valid_rid(rid)
        if not _is_int(actual_cents) or actual_cents < 0:
            raise LedgerError('actual must be a non-negative integer (cents)')
        def fn(conn):
            t, held = self._reservation_state(conn, rid)
            if 'actual' in t:
                if t['actual'] != actual_cents:
                    raise IdempotencyConflict('reservation already settled with different actual')
                return rid
            if held <= 0:
                raise LedgerError('reservation already released; cannot settle')
            if self._effective_committed(conn) - held + actual_cents > self._budget_conn(conn):
                raise BudgetExceeded('settlement would exceed budget')
            self._insert(conn, 'actual', actual_cents, rid=rid)
            self._insert(conn, 'released_reservation', held, rid=rid)
            return rid
        return self._ledger_txn(fn)

    def release_reservation(self, rid):
        """Free an unsettled hold. Idempotent once fully released."""
        _valid_rid(rid)
        def fn(conn):
            t, held = self._reservation_state(conn, rid)
            if 'actual' in t:
                raise LedgerError('settled reservation cannot be released; use refund/adjustment')
            if held > 0:
                self._insert(conn, 'released_reservation', held, rid=rid)
            return rid
        return self._ledger_txn(fn)

    def reconcile_legacy_entry(self, legacy_entry_id):
        """Owner acknowledgement that one ungrouped legacy entry was
        reviewed. Targets ONLY the migration-owned legacy identity
        (legacy_entry_id + legacy_ungrouped=1), never reservation_id, so
        it cannot modify a legitimate reservation even one whose id
        textually resembles a legacy identity (01R.5). Clears only
        reconciliation_required (idempotent, amount-neutral); the entry
        stays immutable forever (01R.4)."""
        _valid_rid(legacy_entry_id)
        def fn(conn):
            r = conn.execute(text(
                'UPDATE ledger_entries SET reconciliation_required=0 '
                'WHERE legacy_entry_id=:r AND legacy_ungrouped=1'),
                {'r':legacy_entry_id})
            if r.rowcount == 0: raise LedgerError(f'unknown legacy entry {legacy_entry_id}')
            return legacy_entry_id
        return self._ledger_txn(fn)

    def reconcile_reservation(self, rid):
        """Backward-compatible alias: acknowledgement is defined only
        for legacy entries and resolves in the legacy identity
        namespace, never against reservation_id."""
        return self.reconcile_legacy_entry(rid)

    def refund_reservation(self, rid, amount, idempotency_key=None):
        _valid_rid(rid); _valid_key(idempotency_key, required=True)
        if not _is_int(amount) or amount <= 0:
            raise LedgerError('refund must be a positive integer (cents)')
        def fn(conn):
            if idempotency_key and self._idem_replay(conn, idempotency_key, 'refunded', amount, rid):
                return rid
            t, held = self._reservation_state(conn, rid)
            refundable = t.get('actual', 0) - t.get('refunded', 0) + t.get('adjustment', 0)
            if amount > refundable:
                raise LedgerError('refund exceeds settled actual')
            self._insert(conn, 'refunded', amount, rid=rid, idem=idempotency_key)
            return rid
        return self._ledger_txn(fn)

    def adjust_reservation(self, rid, delta_cents, idempotency_key=None):
        """Signed correction to a settled actual, bounded so neither the
        reservation net nor total committed can go negative / over budget."""
        _valid_rid(rid); _valid_key(idempotency_key, required=True)
        if not _is_int(delta_cents) or delta_cents == 0:
            raise LedgerError('adjustment must be a non-zero integer (cents)')
        def fn(conn):
            if idempotency_key and self._idem_replay(conn, idempotency_key, 'adjustment', delta_cents, rid):
                return rid
            t, held = self._reservation_state(conn, rid)
            if 'actual' not in t:
                raise LedgerError('only settled reservations can be adjusted')
            net = t.get('actual', 0) - t.get('refunded', 0) + t.get('adjustment', 0)
            if net + delta_cents < 0:
                raise LedgerError('adjustment would make reservation net negative')
            if self._effective_committed(conn) + delta_cents > self._budget_conn(conn):
                raise BudgetExceeded('adjustment would exceed budget')
            self._insert(conn, 'adjustment', delta_cents, rid=rid, idem=idempotency_key)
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
        if not _is_int(max_concurrent) or max_concurrent < 1:
            raise ValueError('max_concurrent must be a positive integer')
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
        _valid_lease(ttl_s)
        if now is not None: _valid_now(now)
        if not isinstance(owner,str) or not owner.strip(): raise ValueError('owner required')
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

    def heartbeat(self, token, ttl_s=60, now=None, owner=None):
        _valid_lease(ttl_s)
        if now is not None: _valid_now(now)
        now = time.time() if now is None else now
        with self._lock:
            lease = self._leases.get(token)
            if lease is None: return False
            if lease['expires'] <= now:
                self._leases.pop(token, None); return False
            if owner is not None and lease['owner'] != owner:
                return False  # do not destroy another owner's lease
            lease['expires'] = max(lease['expires'], now + ttl_s); return True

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
