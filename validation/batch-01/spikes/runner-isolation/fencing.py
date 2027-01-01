"""Persistent cross-process Runner fencing + publication pointer (01R.10 N).

Root cause this closes: Runner attempts/fencing tokens lived in one
process's memory (M9), so two Runner processes over the same roots could
both believe an attempt was current, a restart reset token space, and
promotion wrote directly into a mutable target directory where a stale
process could interleave with the current one.

Design (SQLite, same proven scope as the reliability ledger):
- ``runner_ownership``: one row per run_id with a MONOTONIC generation,
  the owning process identity, the attempt id, and a lease expiry.
  Claim/renew/expire are compare-and-swap updates inside
  ``BEGIN IMMEDIATE`` transactions, so they are atomic across processes:
  claim always advances the generation (superseding any previous owner,
  active or expired -- a newer attempt for the same run fences the old
  one by construction), renew only succeeds for the exact
  (generation, owner, attempt) while the lease is still unexpired, and
  expire only transitions the exact current generation.
- Stale rejection: a protected operation is valid only while the
  ownership row still names its (generation, owner, attempt) with an
  unexpired lease. Validation reads the persistent row, so it holds
  across processes and restarts, not just within one Runner instance.
- ``runner_publications``: the transactional publication pointer. A
  promotion first writes a complete, immutable staging tree (unique
  name, never reused or mutated after completion; see isolation.py),
  then ONE transaction re-checks ownership and swaps the pointer for
  the publication name. That transaction is the linearization point:
  either the publisher was still current and the pointer moves, or it
  was superseded/expired and the pointer does not move -- the orphaned
  staging tree is simply never referenced. Readers resolve the pointer
  and therefore see either the whole old tree or the whole new tree,
  never a torn mix. ``runner_publication_history`` is appended in the
  same transaction as an audit trail.

Limits, stated plainly: this is cooperative fencing among processes
that use this API against a shared SQLite file on one host. It is NOT
an OS sandbox, does not constrain a child process holding a pathname,
does not stop a same-user process writing files directly, and does not
provide exactly-once execution of anything. Lease expiry uses wall
clock; a process whose lease expires mid-operation is fenced at its
next validation/publication transaction, which is why promotion
re-checks ownership inside the pointer transaction itself.
"""

import math
import pathlib
import sqlite3
import time

MAX_LEASE_S = 3600.0


class FencingError(Exception):
    pass


def _set_wal(conn, attempts=50):
    """Switch/confirm WAL, retrying transient lock contention.

    Even with busy_timeout set, the journal-mode change can surface
    SQLITE_BUSY when several processes open a fresh database at once
    (observed in CI spawn claim race). WAL is persistent once set, so
    a bounded retry converges; anything else re-raises."""
    for i in range(attempts):
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as e:
            if "locked" not in str(e).lower() or i == attempts - 1:
                raise
            time.sleep(0.02 * (i + 1))


def _valid_lease(lease_s):
    if (
        isinstance(lease_s, bool)
        or not isinstance(lease_s, (int, float))
        or not math.isfinite(lease_s)
        or lease_s <= 0
        or lease_s > MAX_LEASE_S
    ):
        raise FencingError(f"lease_s must be positive, finite, and <= {MAX_LEASE_S:g} seconds")


def _valid_now(now):
    """`now` must be near the wall clock in both directions: a past
    `now` would validate/publish for an already-expired lease (stale
    owner resurrection), a far-future `now` could expire a live owner.
    It is a skew tolerance, not caller-controlled time travel."""
    if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(now):
        raise FencingError("now must be a finite number")
    if abs(now - time.time()) > 300:
        raise FencingError("now outside allowed clock skew")


def _valid_name(value, what):
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > 256
        or any(ord(c) < 32 for c in value)
    ):
        raise FencingError(f"{what} must be a bounded non-empty string")


_SCHEMA = {
    "runner_ownership": {
        "run_id",
        "generation",
        "owner",
        "attempt_id",
        "lease_expires",
        "status",
        "updated_at",
    },
    "runner_publications": {
        "name",
        "run_id",
        "generation",
        "owner",
        "attempt_id",
        "staging",
        "manifest_sha256",
        "published_at",
    },
    "runner_publication_history": {
        "id",
        "name",
        "run_id",
        "generation",
        "owner",
        "attempt_id",
        "staging",
        "manifest_sha256",
        "published_at",
    },
}

_DDL = (
    """CREATE TABLE IF NOT EXISTS runner_ownership (
         run_id TEXT PRIMARY KEY,
         generation INTEGER NOT NULL CHECK (generation > 0),
         owner TEXT NOT NULL,
         attempt_id TEXT NOT NULL,
         lease_expires REAL NOT NULL,
         status TEXT NOT NULL CHECK (status IN ('active','expired','closed')),
         updated_at REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS runner_publications (
         name TEXT PRIMARY KEY,
         run_id TEXT NOT NULL,
         generation INTEGER NOT NULL,
         owner TEXT NOT NULL,
         attempt_id TEXT NOT NULL,
         staging TEXT NOT NULL,
         manifest_sha256 TEXT NOT NULL,
         published_at REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS runner_publication_history (
         id INTEGER PRIMARY KEY AUTOINCREMENT,
         name TEXT NOT NULL,
         run_id TEXT NOT NULL,
         generation INTEGER NOT NULL,
         owner TEXT NOT NULL,
         attempt_id TEXT NOT NULL,
         staging TEXT NOT NULL,
         manifest_sha256 TEXT NOT NULL,
         published_at REAL NOT NULL)""",
)


class OwnershipStore:
    """Shared SQLite ownership/publication state for Runner processes."""

    def __init__(self, db_path):
        self.db_path = str(db_path)
        parent = pathlib.Path(self.db_path).expanduser().parent
        if str(parent):
            parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            # Fail closed on a pre-existing database whose shape is not
            # exactly this schema: CREATE IF NOT EXISTS must not mask a
            # foreign/partial database that happens to share table names.
            existing = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            }
            foreign = existing - set(_SCHEMA)
            if foreign:
                raise FencingError(
                    f"ownership database contains foreign tables {sorted(foreign)}; "
                    "refusing to share it"
                )
            for table in existing:
                cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
                if cols != _SCHEMA[table]:
                    raise FencingError(
                        f"ownership table {table} has unexpected columns "
                        f"{sorted(cols)}; refusing to use it"
                    )
            conn.execute("BEGIN IMMEDIATE")
            try:
                for ddl in _DDL:
                    conn.execute(ddl)
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        finally:
            conn.close()

    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=30, isolation_level=None)
        # busy_timeout MUST precede journal_mode: switching to (or
        # confirming) WAL needs a brief exclusive lock, and with the
        # default timeout of 0 concurrent spawn processes opening the
        # same database raced into 'database is locked' here.
        conn.execute("PRAGMA busy_timeout=30000")
        _set_wal(conn)
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _txn(self, fn):
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                out = fn(conn)
                conn.commit()
                return out
            except BaseException:
                conn.rollback()
                raise
        finally:
            conn.close()

    # -- ownership lifecycle -------------------------------------------------
    def claim(self, run_id, owner, attempt_id, lease_s=300, now=None):
        """Atomically claim `run_id` for a new attempt; returns generation.

        The generation is monotonic per run across processes and
        restarts: every claim increments it, so any previous owner --
        still running, expired, or closed -- is fenced by the increment
        itself, never by timing luck. The conditional UPDATE re-checks
        the observed generation inside the write transaction (CAS), so
        two racing claims cannot both land on the same generation."""
        _valid_name(run_id, "run_id")
        _valid_name(owner, "owner")
        _valid_name(attempt_id, "attempt_id")
        _valid_lease(lease_s)
        now = time.time() if now is None else now
        _valid_now(now)

        def fn(conn):
            row = conn.execute(
                "SELECT generation FROM runner_ownership WHERE run_id=?", (run_id,)
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO runner_ownership VALUES (?,?,?,?,?,?,?)",
                    (run_id, 1, owner, attempt_id, now + lease_s, "active", now),
                )
                return 1
            generation = int(row[0]) + 1
            cur = conn.execute(
                "UPDATE runner_ownership SET generation=?, owner=?, "
                "attempt_id=?, lease_expires=?, status=?, updated_at=? "
                "WHERE run_id=? AND generation=?",
                (generation, owner, attempt_id, now + lease_s, "active", now, run_id, int(row[0])),
            )
            if cur.rowcount != 1:
                raise FencingError("ownership claim raced; retry")
            return generation

        return self._txn(fn)

    def renew(self, run_id, generation, owner, attempt_id, lease_s=300, now=None):
        """Extend the lease iff this exact generation is still current
        and unexpired. An expired lease cannot be renewed back to life:
        the owner must claim a new generation (fencing everyone who
        observed the expiry). Returns the new expiry."""
        _valid_name(run_id, "run_id")
        _valid_name(owner, "owner")
        _valid_name(attempt_id, "attempt_id")
        _valid_lease(lease_s)
        if isinstance(generation, bool) or not isinstance(generation, int):
            raise FencingError("generation must be an integer")
        now = time.time() if now is None else now
        _valid_now(now)

        def fn(conn):
            cur = conn.execute(
                "UPDATE runner_ownership SET lease_expires=?, updated_at=? "
                "WHERE run_id=? AND generation=? AND owner=? AND attempt_id=? "
                "AND status='active' AND lease_expires > ?",
                (now + lease_s, now, run_id, generation, owner, attempt_id, now),
            )
            if cur.rowcount != 1:
                raise FencingError("cannot renew: generation is stale, expired, or not owned")
            return now + lease_s

        return self._txn(fn)

    def expire(self, run_id, generation, owner, attempt_id, now=None, status="expired"):
        """CAS-transition the exact current generation to expired/closed.
        A stale owner expiring 'its' run cannot expire the successor:
        the generation/owner/attempt must still match. Returns True iff
        this call performed the transition."""
        if status not in ("expired", "closed"):
            raise FencingError("status must be expired|closed")
        now = time.time() if now is None else now
        _valid_now(now)

        def fn(conn):
            cur = conn.execute(
                "UPDATE runner_ownership SET status=?, lease_expires=?, "
                "updated_at=? WHERE run_id=? AND generation=? AND owner=? "
                "AND attempt_id=? AND status='active'",
                (status, now, now, run_id, generation, owner, attempt_id),
            )
            return cur.rowcount == 1

        return self._txn(fn)

    def current(self, run_id):
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT run_id, generation, owner, attempt_id, "
                "lease_expires, status FROM runner_ownership WHERE run_id=?",
                (run_id,),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        return {
            "run_id": row[0],
            "generation": row[1],
            "owner": row[2],
            "attempt_id": row[3],
            "lease_expires": row[4],
            "status": row[5],
        }

    def validate(self, run_id, generation, owner, attempt_id, now=None):
        """True iff (generation, owner, attempt) is the current, active,
        unexpired owner of run_id. Read against persistent state, so a
        supersede/expire performed by ANY process is observed."""
        now = time.time() if now is None else now
        _valid_now(now)
        row = self.current(run_id)
        return bool(
            row
            and row["generation"] == generation
            and row["owner"] == owner
            and row["attempt_id"] == attempt_id
            and row["status"] == "active"
            and row["lease_expires"] > now
        )

    # -- transactional publication pointer -----------------------------------
    def publish(
        self,
        name,
        run_id,
        generation,
        owner,
        attempt_id,
        staging,
        manifest_sha256,
        allow_reuse=False,
        now=None,
    ):
        """Swap the publication pointer for `name` to `staging`, iff the
        publisher is still the current owner at transaction time.

        Ownership re-check, pointer upsert and history append are ONE
        BEGIN IMMEDIATE transaction: a supersede/expire either commits
        first (this publish is rejected as stale and the pointer does
        not move) or after (this publish linearized while current).
        A publication name belongs to the run that first published it;
        a different run may only take it over with allow_reuse=True,
        and even then only while it is the current owner of its run."""
        _valid_name(name, "publication name")
        _valid_name(run_id, "run_id")
        _valid_name(owner, "owner")
        _valid_name(attempt_id, "attempt_id")
        _valid_name(staging, "staging")
        if not isinstance(manifest_sha256, str) or len(manifest_sha256) != 64:
            raise FencingError("manifest_sha256 must be a sha256 hex digest")
        now = time.time() if now is None else now
        _valid_now(now)

        def fn(conn):
            row = conn.execute(
                "SELECT generation, owner, attempt_id, lease_expires, status "
                "FROM runner_ownership WHERE run_id=?",
                (run_id,),
            ).fetchone()
            if (
                row is None
                or row[0] != generation
                or row[1] != owner
                or row[2] != attempt_id
                or row[3] <= now
                or row[4] != "active"
            ):
                raise FencingError("stale attempt: publication refused, pointer unchanged")
            existing = conn.execute(
                "SELECT run_id FROM runner_publications WHERE name=?", (name,)
            ).fetchone()
            if existing is not None and existing[0] != run_id and not allow_reuse:
                raise FencingError(
                    "publication name belongs to another run; "
                    "choose a fresh name or pass allow_reuse=True"
                )
            conn.execute(
                "INSERT INTO runner_publications VALUES (?,?,?,?,?,?,?,?) "
                "ON CONFLICT(name) DO UPDATE SET run_id=excluded.run_id, "
                "generation=excluded.generation, owner=excluded.owner, "
                "attempt_id=excluded.attempt_id, staging=excluded.staging, "
                "manifest_sha256=excluded.manifest_sha256, "
                "published_at=excluded.published_at",
                (name, run_id, generation, owner, attempt_id, staging, manifest_sha256, now),
            )
            conn.execute(
                "INSERT INTO runner_publication_history "
                "(name, run_id, generation, owner, attempt_id, staging, "
                "manifest_sha256, published_at) VALUES (?,?,?,?,?,?,?,?)",
                (name, run_id, generation, owner, attempt_id, staging, manifest_sha256, now),
            )
            return {
                "name": name,
                "run_id": run_id,
                "generation": generation,
                "owner": owner,
                "attempt_id": attempt_id,
                "staging": staging,
                "manifest_sha256": manifest_sha256,
                "published_at": now,
            }

        return self._txn(fn)

    def publication(self, name):
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT name, run_id, generation, owner, attempt_id, "
                "staging, manifest_sha256, published_at "
                "FROM runner_publications WHERE name=?",
                (name,),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        keys = (
            "name",
            "run_id",
            "generation",
            "owner",
            "attempt_id",
            "staging",
            "manifest_sha256",
            "published_at",
        )
        return dict(zip(keys, row, strict=False))

    def publication_history(self, name=None):
        conn = self._connect()
        try:
            if name is None:
                rows = conn.execute(
                    "SELECT name, run_id, generation, owner, attempt_id, "
                    "staging, manifest_sha256, published_at "
                    "FROM runner_publication_history ORDER BY id"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT name, run_id, generation, owner, attempt_id, "
                    "staging, manifest_sha256, published_at "
                    "FROM runner_publication_history WHERE name=? ORDER BY id",
                    (name,),
                ).fetchall()
        finally:
            conn.close()
        keys = (
            "name",
            "run_id",
            "generation",
            "owner",
            "attempt_id",
            "staging",
            "manifest_sha256",
            "published_at",
        )
        return [dict(zip(keys, r, strict=False)) for r in rows]
