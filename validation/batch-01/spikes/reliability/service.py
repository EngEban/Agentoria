"""Reliability spike: leases, fencing, idempotent tool results, ledger.

Guarantee boundary: this provides at-most-once *recording* of a tool result
per (job, tool key) and rejects stale/expired workers. It does NOT provide
exactly-once external execution: a crash after an external side effect but
before recording leaves the operation in 'unknown' state for reconciliation.
"""

import hashlib
import json
import math
import pathlib
import re
import threading
import time
import uuid

_LEGACY_OLD_FORM = re.compile(r"legacy:(\d+)")
import psutil
from models import Attempt, Base, BudgetConfig, Event, Job, LedgerEntry, ToolResult
from sqlalchemy import create_engine, select, text, update
from sqlalchemy.orm import sessionmaker


class StaleWorker(Exception):
    pass


class BudgetExceeded(Exception):
    pass


class IdempotencyConflict(Exception):
    pass


class LedgerError(Exception):
    pass


class SchemaError(LedgerError):
    """Database schema is missing/partial/unmigrated (01R.7 M5).
    Raised instead of silently mutating schema via create_all or leaking
    a raw SQLAlchemy error; the message says how to fix it."""


# Alembic head this code expects; a DB stamped with anything else (or with
# a shape that does not match the models) is refused, never auto-mutated.
EXPECTED_ALEMBIC_HEAD = "0006_scope_ttl_resolution"


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


# Amounts are stored in SQLite INTEGER (int64); anything beyond that used
# to leak a raw OverflowError from the driver (01R.8 N5).
MAX_CENTS = 2**63 - 1


def _valid_cents(v, what="amount"):
    if not _is_int(v) or abs(v) > MAX_CENTS:
        raise LedgerError(f"{what} must be an integer within +/-{MAX_CENTS} cents")


def _valid_budget(b):
    if not _is_int(b) or b <= 0 or b > MAX_CENTS:
        raise LedgerError("budget must be a positive integer (cents) within int64 range")


def _valid_scope(scope):
    if not isinstance(scope, str) or not scope or len(scope) > 128:
        raise LedgerError("scope required (bounded string)")


def _valid_optional_id(v, what):
    if v is not None and (not isinstance(v, str) or not v or len(v) > 512):
        raise LedgerError(f"{what} must be a bounded string or None")


def _valid_rid(rid):
    if not isinstance(rid, str) or not rid:
        raise LedgerError("reservation_id must be a non-empty string")


def _valid_key(key, required=False):
    if key is None:
        if required:
            raise LedgerError("idempotency_key is required for this financial operation")
        return
    if not isinstance(key, str) or not key or len(key) > 256:
        raise LedgerError("idempotency_key must be a non-empty bounded string")
    if key.startswith("expire:"):
        # Reserved for the TTL sweeper (01R.8 N2): a user key in this
        # namespace could pre-claim a hold's expiry key and block its
        # release forever.
        raise LedgerError("idempotency_key prefix 'expire:' is reserved")


def _valid_now(now):
    """Caller-supplied `now` must be near the wall clock in BOTH
    directions. Rejecting only the future (the old check) let a stale
    worker pass a past `now` and resurrect its expired lease for
    register/save/renew; a far-future `now` could expire others'
    leases/holds. `now` is a clock-skew tolerance, not time travel."""
    if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(now):
        raise ValueError("now must be finite")
    if abs(now - time.time()) > 300:
        raise ValueError("now outside allowed clock skew")


# Lease/TTL ceilings (01R.7 L1): an unbounded positive TTL (e.g. 10^9 s)
# silently disables expiry, which is the whole point of a lease. Values
# above the ceiling are refused, not clamped, so misconfiguration is loud.
MAX_LEASE_S = 3600.0  # job claim/renew + ResourceManager leases
MAX_RESERVATION_TTL_S = 7 * 86400.0


def _valid_lease(lease_s, maximum=MAX_LEASE_S):
    if (
        isinstance(lease_s, bool)
        or not isinstance(lease_s, (int, float))
        or not math.isfinite(lease_s)
        or lease_s <= 0
        or lease_s > maximum
    ):
        raise ValueError(f"lease_s must be positive, finite, and <= {maximum:g} seconds")


# --- Schema fingerprint, verified read-only (01R.10 Checkpoint O) ---
# Previous verification (M5/N4) checked table/column presence and the
# NAMES of a few constraints: a database with CHECK (1) under the right
# name, an extra table/column/trigger, changed column types/defaults,
# or a dropped index was accepted. Now the whole schema is reduced to
# a canonical structure (tables; columns with type affinity, nullability,
# PK position and default; foreign keys; unique column sets; check
# constraint name+normalized SQL; non-auto indexes; views/triggers;
# WITHOUT ROWID/STRICT options) and fingerprinted with sha256. Exactly
# two provenances are accepted, each an explicit expected structure:
# 'create_all' (fresh bootstrap from the models) and 'migrated'
# (Alembic head), which differ only in the enumerated nullability /
# server-default allowances below -- historical migration shape, named
# here rather than silently tolerated. Anything else is refused with a
# structural diff. Verification of an existing database opens it with
# SQLite mode=ro + query_only: it cannot create the file, a journal, or
# mutate schema/data, and a refused database is left byte-identical.
_MIGRATED_NULLABLE = {
    ("jobs", "status"),
    ("jobs", "fencing_token"),
    ("attempts", "job_id"),
    ("attempts", "worker"),
    ("attempts", "fencing_token"),
    ("attempts", "status"),
    ("events", "job_id"),
    ("events", "kind"),
    ("events", "detail"),
    ("ledger_entries", "kind"),
    ("ledger_entries", "amount_cents"),
    ("ledger_entries", "note"),
    ("tool_results", "job_id"),
    ("tool_results", "status"),
    ("tool_results", "output"),
    ("tool_results", "tool_key"),
    ("tool_results", "payload_hash"),
}
_MIGRATED_DEFAULTS = {
    ("budget_config", "currency"): "USD",
    ("budget_config", "status"): "active",
    ("budget_config", "updated_at"): "0",
    ("ledger_quarantine", "reason"): "",
    ("ledger_quarantine", "quarantined_at"): "0",
    ("tool_results", "tool_key"): "",
    ("tool_results", "payload_hash"): "",
}


def _type_affinity(declared):
    t = (declared or "").upper()
    if "INT" in t:
        return "INTEGER"
    if any(x in t for x in ("CHAR", "CLOB", "TEXT")):
        return "TEXT"
    if "BLOB" in t or not t:
        return "BLOB"
    if any(x in t for x in ("REAL", "FLOA", "DOUB")):
        return "REAL"
    return "NUMERIC"


def _norm_default(value):
    if value is None:
        return None
    v = str(value).strip()
    while len(v) >= 2 and v[0] == "(" and v[-1] == ")":
        v = v[1:-1].strip()
    if len(v) >= 2 and v[0] == "'" and v[-1] == "'":
        v = v[1:-1].replace("''", "'")
    return v


def _norm_check_sql(sql):
    v = re.sub(r'["`\[\]]', "", str(sql)).lower()
    v = re.sub(r"\s+", " ", v).strip()
    # Strip redundant outer parentheses wrapping the whole expression.
    while len(v) >= 2 and v[0] == "(" and v[-1] == ")":
        depth = 0
        wraps = True
        in_str = False
        for i, ch in enumerate(v):
            if ch == "'":
                in_str = not in_str
            elif not in_str and ch == "(":
                depth += 1
            elif not in_str and ch == ")":
                depth -= 1
                if depth == 0 and i != len(v) - 1:
                    wraps = False
                    break
        if not wraps or depth != 0:
            break
        v = v[1:-1].strip()
    return v


def _parse_checks(table_sql):
    """[(name, normalized_sql)] for CHECK constraints in a CREATE TABLE."""
    checks = []
    claimed = []
    for m in re.finditer(r'CONSTRAINT\s+"?(\w+)"?\s+CHECK\s*\(', table_sql, re.IGNORECASE):
        start = m.end() - 1
        claimed.append(start)
        checks.append((m.group(1), _balanced(table_sql, start)))
    for m in re.finditer(r"\bCHECK\s*\(", table_sql, re.IGNORECASE):
        start = m.end() - 1
        if start not in claimed:
            checks.append(("", _balanced(table_sql, start)))
    return sorted([name, _norm_check_sql(sql)] for name, sql in checks)


def _balanced(sql, start):
    depth = 0
    in_str = False
    for i in range(start, len(sql)):
        ch = sql[i]
        if ch == "'":
            in_str = not in_str
        elif not in_str and ch == "(":
            depth += 1
        elif not in_str and ch == ")":
            depth -= 1
            if depth == 0:
                return sql[start + 1 : i]
    return sql[start + 1 :]


def _canonical_schema(conn):
    """Canonical schema structure from a sqlite3 connection (read-only
    use). alembic_version/sqlite_sequence are excluded here; the
    Alembic head is checked separately."""
    tables = {}
    rows = conn.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
    ).fetchall()
    views = sorted(r[1] for r in rows if r[0] == "view")
    triggers = sorted(r[1] for r in rows if r[0] == "trigger")
    for _type, name, _tbl, sql in rows:
        if _type != "table" or name == "alembic_version":
            continue
        columns = []
        for _cid, cname, ctype, notnull, dflt, pk in conn.execute(f'PRAGMA table_info("{name}")'):
            columns.append(
                [
                    cname,
                    _type_affinity(ctype),
                    1 if (notnull or pk) else 0,
                    int(pk),
                    _norm_default(dflt),
                ]
            )
        columns.sort()
        fk_groups = {}
        for fid, seq, ref_table, from_col, to_col, on_update, on_delete, _m in conn.execute(
            f'PRAGMA foreign_key_list("{name}")'
        ):
            group = fk_groups.setdefault(fid, [[], ref_table, [], on_update, on_delete])
            group[0].append((seq, from_col))
            group[2].append((seq, to_col))
        fks = sorted(
            [[c for _s, c in sorted(g[0])], g[1], [c for _s, c in sorted(g[2])], g[3], g[4]]
            for g in fk_groups.values()
        )
        uniques = []
        indexes = []
        for row in conn.execute(f'PRAGMA index_list("{name}")'):
            # seq, name, unique, origin, partial (older SQLite: 4 cols)
            iname, unique, origin = row[1], row[2], row[3]
            partial = row[4] if len(row) > 4 else 0
            cols = [r[2] for r in sorted(conn.execute(f'PRAGMA index_info("{iname}")'))]
            if unique and origin in ("u", "c"):
                uniques.append(cols)
            if origin == "c":
                indexes.append([iname, cols, int(unique), int(partial)])
        upper = (sql or "").upper()
        tables[name] = {
            "columns": columns,
            "foreign_keys": fks,
            "uniques": sorted(uniques),
            "checks": _parse_checks(sql or ""),
            "indexes": sorted(indexes),
            "without_rowid": "WITHOUT ROWID" in upper,
            "strict": bool(re.search(r"\)\s*STRICT\s*$", upper.strip())),
        }
    return {"tables": tables, "views": views, "triggers": triggers}


def _expected_schema(provenance):
    """Expected canonical structure for one accepted provenance."""
    from sqlalchemy import CheckConstraint, UniqueConstraint

    tables = {}
    for table in Base.metadata.sorted_tables:
        columns = []
        for col in table.columns:
            affinity = (
                "TEXT"
                if col.type.python_type is str
                else "INTEGER"
                if col.type.python_type is int
                else "REAL"
                if col.type.python_type is float
                else "BLOB"
            )
            nullable = col.nullable
            default = None
            if col.server_default is not None:
                default = _norm_default(str(col.server_default.arg))
            if provenance == "migrated":
                if (table.name, col.name) in _MIGRATED_NULLABLE:
                    nullable = True
                if (table.name, col.name) in _MIGRATED_DEFAULTS:
                    default = _MIGRATED_DEFAULTS[(table.name, col.name)]
            columns.append(
                [
                    col.name,
                    affinity,
                    0 if nullable and not col.primary_key else 1,
                    1 if col.primary_key else 0,
                    default,
                ]
            )
        columns.sort()
        fks = []
        for col in table.columns:
            for fk in col.foreign_keys:
                fks.append(
                    [[col.name], fk.column.table.name, [fk.column.name], "NO ACTION", "NO ACTION"]
                )
        uniques = [[c.name] for c in table.columns if c.unique]
        checks = []
        for constraint in table.constraints:
            if isinstance(constraint, UniqueConstraint):
                uniques.append([c.name for c in constraint.columns])
            elif isinstance(constraint, CheckConstraint):
                checks.append([constraint.name or "", _norm_check_sql(str(constraint.sqltext))])
        indexes = [[f"ix_{table.name}_{c.name}", [c.name], 0, 0] for c in table.columns if c.index]
        tables[table.name] = {
            "columns": columns,
            "foreign_keys": sorted(fks),
            "uniques": [list(u) for u in sorted({tuple(u) for u in uniques})],
            "checks": sorted(checks),
            "indexes": sorted(indexes),
            "without_rowid": False,
            "strict": False,
        }
    return {"tables": tables, "views": [], "triggers": []}


def _fingerprint_of(canonical):
    return hashlib.sha256(json.dumps(canonical, sort_keys=True).encode()).hexdigest()


EXPECTED_SCHEMA_FINGERPRINTS = {
    provenance: _fingerprint_of(_expected_schema(provenance))
    for provenance in ("create_all", "migrated")
}


def _schema_problems(actual, expected):
    problems = []
    a_tables, e_tables = actual["tables"], expected["tables"]
    for name in sorted(set(e_tables) - set(a_tables)):
        problems.append(f"missing table {name}")
    for name in sorted(set(a_tables) - set(e_tables)):
        problems.append(f"unexpected table {name}")
    for name in sorted(set(a_tables) & set(e_tables)):
        a, e = a_tables[name], e_tables[name]
        a_cols = {c[0]: c for c in a["columns"]}
        e_cols = {c[0]: c for c in e["columns"]}
        for col in sorted(set(e_cols) - set(a_cols)):
            problems.append(f"table {name} missing column {col}")
        for col in sorted(set(a_cols) - set(e_cols)):
            problems.append(f"table {name} unexpected column {col}")
        for col in sorted(set(a_cols) & set(e_cols)):
            if a_cols[col] != e_cols[col]:
                problems.append(
                    f"table {name} column {col} differs: "
                    f"actual {a_cols[col][1:]} != expected {e_cols[col][1:]}"
                )
        for field in ("foreign_keys", "uniques", "checks", "indexes", "without_rowid", "strict"):
            if a[field] != e[field]:
                problems.append(
                    f"table {name} {field} differ: actual {a[field]} != expected {e[field]}"
                )
    if actual["views"] != expected["views"]:
        problems.append(f"unexpected views {actual['views']}")
    if actual["triggers"] != expected["triggers"]:
        problems.append(f"unexpected triggers {actual['triggers']}")
    return problems


def compute_schema_fingerprint(db_path):
    """Read-only schema fingerprint of an existing SQLite database.
    Opens mode=ro + query_only; never creates or mutates the file."""
    import sqlite3 as _sqlite3

    uri = "file:" + str(db_path).replace("?", "%3f") + "?mode=ro"
    conn = _sqlite3.connect(uri, uri=True)
    try:
        conn.execute("PRAGMA query_only=ON")
        return _fingerprint_of(_canonical_schema(conn))
    finally:
        conn.close()


def _verify_schema_readonly(db_path):
    """Verify an existing database against the accepted fingerprints,
    read-only. Returns the fingerprint; raises SchemaError with the
    structural diff (and leaves the file byte-identical) otherwise."""
    import sqlite3 as _sqlite3

    uri = "file:" + str(db_path).replace("?", "%3f") + "?mode=ro"
    try:
        conn = _sqlite3.connect(uri, uri=True)
    except _sqlite3.Error as e:
        raise SchemaError(
            f"cannot open database read-only: {e}; check the database path/permissions"
        ) from e
    try:
        conn.execute("PRAGMA query_only=ON")
        try:
            canonical = _canonical_schema(conn)
            fingerprint = _fingerprint_of(canonical)
            problems = []
            if fingerprint not in EXPECTED_SCHEMA_FINGERPRINTS.values():
                candidates = [
                    _schema_problems(canonical, _expected_schema(p))
                    for p in EXPECTED_SCHEMA_FINGERPRINTS
                ]
                problems = min(candidates, key=len)
            has_alembic = conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='alembic_version'"
            ).fetchone()[0]
            if has_alembic:
                cols = [r[1] for r in conn.execute('PRAGMA table_info("alembic_version")')]
                versions = (
                    [r[0] for r in conn.execute("SELECT version_num FROM alembic_version")]
                    if cols == ["version_num"]
                    else []
                )
                if versions != [EXPECTED_ALEMBIC_HEAD]:
                    problems.append(
                        f"alembic revision {versions} != expected head {EXPECTED_ALEMBIC_HEAD!r}"
                    )
        except _sqlite3.Error as e:
            raise SchemaError(f"cannot verify database schema read-only: {e}") from e
    finally:
        conn.close()
    if problems:
        raise SchemaError(
            "database schema fingerprint mismatch ("
            + "; ".join(problems)
            + f"); fingerprint {fingerprint} is neither the create_all "
            f"nor migrated-head schema -- opening a Store never "
            "mutates an existing schema; run Alembic migrations "
            "(upgrade head) or use a fresh database"
        )
    return fingerprint


class Store:
    def __init__(self, url, budget_cents=None, bootstrap_schema=None):
        """Open a store without silently mutating schema (01R.7 M5).

        bootstrap_schema=None (default): create tables ONLY on a
        completely empty database (fresh file / :memory:); an existing
        database is verified read-only against the models (and the
        Alembic head, when stamped) and refused with SchemaError if it
        is unmigrated or partially migrated -- opening never creates
        missing tables on an existing DB, which previously could mask a
        half-applied migration and confuse Alembic.
        bootstrap_schema=True: explicit opt-in to the same fresh-DB
        creation (still refuses to patch an existing partial schema).
        bootstrap_schema=False: never create; even a fresh DB must
        already be migrated."""
        if not url.startswith("sqlite"):
            # Ledger atomicity is proven only on SQLite (BEGIN IMMEDIATE);
            # silently accepting PostgreSQL would race. Explicitly BLOCKED.
            raise LedgerError(
                "only SQLite is supported in this spike; PostgreSQL ledger locking is BLOCKED/unverified"
            )
        if budget_cents is not None:
            _valid_budget(budget_cents)
        # timeout lets concurrent writers queue instead of erroring on SQLite locks.
        connect_args = {"timeout": 30} if url.startswith("sqlite") else {}
        self.engine = create_engine(url, connect_args=connect_args)
        # SQLite FK enforcement is per-connection and off by default
        # (01R.8 N4): without this, attempts.job_id -> jobs.id is
        # decorative and orphan attempts insert silently.
        from sqlalchemy import event as _event

        @_event.listens_for(self.engine, "connect")
        def _fk_on(dbapi_conn, _record):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

        self.schema_fingerprint = self._verify_or_bootstrap_schema(bootstrap_schema, url)
        self.S = sessionmaker(bind=self.engine, expire_on_commit=False)
        self._reserve_lock = threading.Lock()
        if budget_cents is not None:
            existing = self.budget()
            if existing is None:
                self.configure_budget(budget_cents)
            elif existing["amount_cents"] != budget_cents:
                raise LedgerError(
                    "persisted budget differs; constructor cannot override trusted budget state"
                )

    def _verify_or_bootstrap_schema(self, bootstrap_schema, url):
        """Fingerprint-verify an existing DB read-only, or bootstrap a
        fresh one (01R.10 O). Returns the schema fingerprint.

        An existing non-empty database is verified with SQLite
        mode=ro BEFORE the engine ever connects: verification cannot
        create the file/journal or mutate anything, and a mismatched
        schema is refused byte-identical. Table creation happens only
        on a completely empty database (or :memory:), after which the
        created schema is itself fingerprint-verified."""
        from sqlalchemy.engine import make_url

        database = make_url(url).database
        if database in (None, "", ":memory:"):
            if bootstrap_schema is False:
                raise SchemaError(
                    "database is empty and bootstrap_schema=False; "
                    "run Alembic migrations (upgrade head) first"
                )
            Base.metadata.create_all(self.engine)
            return EXPECTED_SCHEMA_FINGERPRINTS["create_all"]
        path = pathlib.Path(database)
        if not path.exists() or path.stat().st_size == 0:
            if bootstrap_schema is False:
                raise SchemaError(
                    "database is empty and bootstrap_schema=False; "
                    "run Alembic migrations (upgrade head) first"
                )
            Base.metadata.create_all(self.engine)
            return _verify_schema_readonly(path)
        return _verify_schema_readonly(path)

    def create_job(self):
        jid = str(uuid.uuid4())
        with self.S() as s:
            s.add(Job(id=jid))
            s.add(Event(job_id=jid, kind="created"))
            s.commit()
        return jid

    def claim(self, jid, worker, lease_s=30, now=None):
        _valid_lease(lease_s)
        if now is not None:
            _valid_now(now)
        if not isinstance(worker, str) or not worker.strip():
            raise ValueError("worker required")
        now = time.time() if now is None else now
        with self.S() as s:
            job = s.get(Job, jid)
            if job is None or job.status not in ("queued", "running"):
                return None
            if job.status == "running" and job.lease_expires and job.lease_expires > now:
                return None
            old_token = job.fencing_token
            token = old_token + 1
            # Conditional update: only one concurrent claimant wins.
            r = s.execute(
                update(Job)
                .where(
                    Job.id == jid,
                    Job.fencing_token == old_token,
                    (Job.status == "queued")
                    | (
                        (Job.status == "running")
                        & ((Job.lease_expires <= now) | (Job.lease_expires.is_(None)))
                    ),
                )
                .values(
                    status="running",
                    fencing_token=token,
                    lease_owner=worker,
                    lease_expires=now + lease_s,
                )
            )
            if r.rowcount != 1:
                s.rollback()
                return None
            # Any previous running attempt is now superseded/expired.
            s.execute(
                update(Attempt)
                .where(Attempt.job_id == jid, Attempt.status == "running")
                .values(status="expired")
            )
            aid = str(uuid.uuid4())
            s.add(Attempt(id=aid, job_id=jid, worker=worker, fencing_token=token))
            s.add(Event(job_id=jid, kind="claimed", detail=worker))
            s.commit()
            return aid, token

    def _check(self, s, jid, aid, token, now):
        job = s.get(Job, jid)
        att = s.get(Attempt, aid)
        if (
            not job
            or not att
            or att.job_id != jid
            or job.fencing_token != token
            or att.fencing_token != token
            or att.status != "running"
            or job.status != "running"
            or job.lease_owner != att.worker
            or not job.lease_expires
            or job.lease_expires <= now
        ):
            raise StaleWorker("stale, expired, or non-owning worker")
        return job, att

    def _guarded_job_update(self, s, jid, token, worker, now, values):
        """Atomic compare-and-swap on (token, owner, running, unexpired lease)
        so a concurrent reclaim/expiry cannot race past the check."""
        r = s.execute(
            update(Job)
            .where(
                Job.id == jid,
                Job.fencing_token == token,
                Job.status == "running",
                Job.lease_owner == worker,
                Job.lease_expires > now,
            )
            .values(**values)
        )
        if r.rowcount != 1:
            s.rollback()
            raise StaleWorker("lease lost concurrently")

    def renew(self, jid, aid, token, lease_s=30, now=None):
        _valid_lease(lease_s)
        if now is not None:
            _valid_now(now)
        if not _is_int(token):
            raise StaleWorker("fencing token must be an integer")
        now = time.time() if now is None else now
        with self.S() as s:
            job, att = self._check(s, jid, aid, token, now)  # expired -> rejected
            self._guarded_job_update(
                s, jid, token, att.worker, now, {"lease_expires": now + lease_s}
            )
            s.commit()

    def register_result(self, jid, aid, token, result, artifact_ref=None, now=None):
        if now is not None:
            _valid_now(now)
        if not _is_int(token):
            raise StaleWorker("fencing token must be an integer")
        if not isinstance(result, str) or len(result) > 1_000_000:
            raise LedgerError("result must be a bounded string")
        if artifact_ref is not None and (
            not isinstance(artifact_ref, str) or len(artifact_ref) > 4096
        ):
            raise LedgerError("artifact_ref must be a bounded string")
        now = time.time() if now is None else now
        with self.S() as s:
            job, att = self._check(s, jid, aid, token, now)  # expired -> rejected
            self._guarded_job_update(
                s,
                jid,
                token,
                att.worker,
                now,
                {
                    "status": "completed",
                    "result": result,
                    "lease_owner": None,
                    "lease_expires": None,
                },
            )
            r = s.execute(
                update(Attempt)
                .where(
                    Attempt.id == aid, Attempt.status == "running", Attempt.fencing_token == token
                )
                .values(status="completed")
            )
            if r.rowcount != 1:
                s.rollback()
                raise StaleWorker("attempt no longer running")
            s.add(Event(job_id=jid, kind="completed", detail=artifact_ref or ""))
            s.commit()

    def save_tool_result(
        self, jid, tool_key, status, output="", request_hash="", aid=None, token=None, now=None
    ):
        """Atomically record a tool result per (job, key) (Batch 01R.3 CP3).

        Worker-originated writes REQUIRE a valid attempt identity and
        fencing token. Fencing validation and insertion run in ONE
        BEGIN IMMEDIATE transaction, so a lease expiry/reclaim cannot
        interleave between check and insert: either this transaction
        commits first (worker was still owner) or the reclaim committed
        first and validation fails. Identical replay returns 'replayed';
        different request/result conflicts. Guarantee: at-most-once
        *recording*; external execution is never exactly-once."""
        if status not in ("succeeded", "failed", "unknown"):
            raise LedgerError("status must be succeeded|failed|unknown")
        if not request_hash:
            raise LedgerError("request_hash is required to detect conflicting reuse")
        if (
            not all(isinstance(x, str) for x in (jid, tool_key, status, output, request_hash))
            or not jid
            or not tool_key
        ):
            raise LedgerError("tool result fields must be non-empty strings")
        if (
            len(output) > 1_000_000
            or len(tool_key) > 512
            or len(jid) > 512
            or len(request_hash) > 512
        ):
            raise LedgerError("tool result exceeds size limit")
        if not aid or not _is_int(token):
            raise StaleWorker("attempt identity and fencing token are required")
        now = time.time() if now is None else now
        _valid_now(now)
        scoped_id = hashlib.sha256(json.dumps([jid, tool_key]).encode()).hexdigest()
        payload_hash = hashlib.sha256(
            json.dumps([request_hash, status, output]).encode()
        ).hexdigest()

        def fn(conn):
            job = conn.execute(
                text(
                    "SELECT status, fencing_token, lease_owner, lease_expires FROM jobs WHERE id=:j"
                ),
                {"j": jid},
            ).first()
            if job is None:
                raise LedgerError("unknown job")
            att = conn.execute(
                text("SELECT job_id, worker, fencing_token, status FROM attempts WHERE id=:a"),
                {"a": aid},
            ).first()
            if (
                att is None
                or att[0] != jid
                or job[1] != token
                or att[2] != token
                or att[3] != "running"
                or job[0] != "running"
                or job[2] != att[1]
                or not job[3]
                or job[3] <= now
            ):
                raise StaleWorker("stale, expired, or non-owning worker")
            existing = conn.execute(
                text(
                    "SELECT payload_hash, status, resolved_status, resolved_output "
                    "FROM tool_results WHERE job_id=:j AND tool_key=:k"
                ),
                {"j": jid, "k": tool_key},
            ).first()
            if existing is not None:
                if status == "unknown" and existing[2] is not None:
                    # begin_tool_operation after completion: returning
                    # 'replayed' would let a caller believe it holds a
                    # fresh intent and re-execute the side effect.
                    raise IdempotencyConflict(
                        f"tool key {tool_key!r} for job {jid} already completed; "
                        "begin after completion is refused"
                    )
                if existing[0] == payload_hash:
                    return "replayed"
                # begin_tool_operation recorded intent as 'unknown' with
                # payload hash([request_hash, 'unknown', '']). Completing
                # that same operation (same request_hash, now a final
                # status) must succeed -- the old code conflicted every
                # completion, so intent-first recording made the normal
                # path unusable. Completion is stored as the resolution
                # (original row preserved, M6), verified against the
                # intent hash so a different request cannot complete it.
                intent_hash = hashlib.sha256(
                    json.dumps([request_hash, "unknown", ""]).encode()
                ).hexdigest()
                if (
                    existing[1] == "unknown"
                    and existing[0] == intent_hash
                    and status in ("succeeded", "failed")
                ):
                    if existing[2] is not None:
                        if (existing[2], existing[3] or "") == (status, output):
                            return "replayed"
                        raise IdempotencyConflict(
                            f"tool key {tool_key!r} for job {jid} already completed differently"
                        )
                    r = conn.execute(
                        text(
                            "UPDATE tool_results SET resolved_status=:s, resolved_output=:o, "
                            "resolution_evidence=:e, resolved_at=:t "
                            "WHERE job_id=:j AND tool_key=:k AND status='unknown' "
                            "AND resolved_status IS NULL"
                        ),
                        {
                            "s": status,
                            "o": output,
                            "e": "worker completion of begin_tool_operation intent",
                            "t": now,
                            "j": jid,
                            "k": tool_key,
                        },
                    )
                    if r.rowcount != 1:
                        raise IdempotencyConflict("tool operation completed concurrently")
                    return "recorded"
                raise IdempotencyConflict(
                    f"tool key {tool_key!r} for job {jid} reused with different request/result"
                )
            conn.execute(
                text(
                    "INSERT INTO tool_results (id, job_id, tool_key, payload_hash, status, output) "
                    "VALUES (:i,:j,:k,:p,:s,:o)"
                ),
                {
                    "i": scoped_id,
                    "j": jid,
                    "k": tool_key,
                    "p": payload_hash,
                    "s": status,
                    "o": output,
                },
            )
            return "recorded"

        return self._ledger_txn(fn)

    def begin_tool_operation(self, jid, tool_key, request_hash, aid, token, now=None):
        # Intent-first (01R.10): record 'unknown' BEFORE the external side
        # effect so a crash leaves a reconcilable row, never silent absence.
        return self.save_tool_result(
            jid,
            tool_key,
            "unknown",
            output="",
            request_hash=request_hash,
            aid=aid,
            token=token,
            now=now,
        )

    def tool_result(self, jid, tool_key):
        if not isinstance(jid, str) or not isinstance(tool_key, str):
            raise LedgerError("job_id and tool_key must be strings")
        with self.S() as s:
            r = s.scalar(
                select(ToolResult).where(ToolResult.job_id == jid, ToolResult.tool_key == tool_key)
            )
            if not r:
                return None
            # Effective view: a resolved unknown reports its resolution;
            # the original recording row is never overwritten (M6).
            if r.resolved_status is not None:
                return (r.resolved_status, r.resolved_output or "")
            return (r.status, r.output)

    def resolve_tool_result(self, jid, tool_key, resolved_status, output="", evidence="", now=None):
        """Resolve an 'unknown' tool result with evidence (01R.7 M6).

        This is the reconciliation path for a crash after an external side
        effect but before recording: the owner confirms, from evidence
        outside this spike (provider receipt, idempotency lookup, manual
        check), whether the operation succeeded or failed. Rules:
        - only a recorded 'unknown' can be resolved, and only to
          'succeeded' or 'failed'; evidence is required;
        - the original row (status/output/payload_hash) is preserved;
          the resolution is stored alongside it (at-most-once recording
          is untouched, no second result row is created);
        - replaying the identical resolution is idempotent; a conflicting
          second resolution is refused, never silently overwritten.
        It does NOT make external execution exactly-once."""
        if resolved_status not in ("succeeded", "failed"):
            raise LedgerError("resolved_status must be succeeded|failed")
        if (
            not all(isinstance(x, str) for x in (jid, tool_key, output, evidence))
            or not jid
            or not tool_key
        ):
            raise LedgerError("tool result fields must be non-empty strings")
        if not evidence.strip():
            raise LedgerError("resolution evidence is required")
        if len(output) > 1_000_000 or len(evidence) > 10_000:
            raise LedgerError("resolution exceeds size limit")
        now = time.time() if now is None else now
        _valid_now(now)

        def fn(conn):
            row = conn.execute(
                text(
                    "SELECT status, resolved_status, resolved_output, resolution_evidence "
                    "FROM tool_results WHERE job_id=:j AND tool_key=:k"
                ),
                {"j": jid, "k": tool_key},
            ).first()
            if row is None:
                raise LedgerError("unknown tool result; nothing to resolve")
            if row[1] is not None:
                if (row[1], row[2] or "", row[3] or "") == (resolved_status, output, evidence):
                    return "replayed"
                raise IdempotencyConflict("tool result already resolved differently")
            if row[0] != "unknown":
                raise LedgerError(
                    f"tool result is {row[0]!r}, not 'unknown'; only unknown results can be resolved"
                )
            r = conn.execute(
                text(
                    "UPDATE tool_results SET resolved_status=:s, resolved_output=:o, "
                    "resolution_evidence=:e, resolved_at=:t "
                    "WHERE job_id=:j AND tool_key=:k AND status=:u AND resolved_status IS NULL"
                ),
                {
                    "s": resolved_status,
                    "o": output,
                    "e": evidence,
                    "t": now,
                    "j": jid,
                    "k": tool_key,
                    "u": "unknown",
                },
            )
            if r.rowcount != 1:
                raise IdempotencyConflict("tool result resolved concurrently")
            return "resolved"

        return self._ledger_txn(fn)

    def recover_expired(self, now=None):
        if now is not None:
            _valid_now(now)
        now = time.time() if now is None else now
        recovered = []
        with self.S() as s:
            # A running job with NO lease expiry (legacy/crashed state)
            # is recoverable too (01R.8 N6): previously it could neither
            # be claimed nor recovered and was stuck forever.
            rows = s.execute(
                select(Job.id, Job.fencing_token, Job.lease_expires).where(
                    Job.status == "running",
                    (Job.lease_expires <= now) | (Job.lease_expires.is_(None)),
                )
            ).all()
            for jid, token, expires in rows:
                # CAS on the exact observed lease: a concurrent renew/reclaim
                # must not be overwritten by recovery.
                r = s.execute(
                    update(Job)
                    .where(
                        Job.id == jid,
                        Job.status == "running",
                        Job.fencing_token == token,
                        Job.lease_expires == expires,
                    )
                    .values(status="queued", lease_owner=None, lease_expires=None)
                )
                if r.rowcount != 1:
                    continue
                s.execute(
                    update(Attempt)
                    .where(
                        Attempt.job_id == jid,
                        Attempt.status == "running",
                        Attempt.fencing_token == token,
                    )
                    .values(status="expired")
                )
                recovered.append(jid)
                s.add(Event(job_id=jid, kind="recovered"))
            s.commit()
        return recovered

    # Ledger: append-only financial lifecycle. Kinds are NOT interchangeable
    # counters: estimated/unavailable/subscription/local_resource are
    # informational and never consume budget; reserved is a hold that must
    # be settled (actual) or released; refunded/adjustment correct actuals.
    # Committed = open holds + actual - refunded + adjustment, enforced
    # transactionally at reservation/settle/adjust time.
    _INFO_KINDS = {"estimated", "unavailable", "subscription", "local_resource"}

    def ledger_add(self, kind, amount, jid=None, aid=None, note="", scope="global"):
        if kind not in self._INFO_KINDS:
            raise LedgerError(f"kind {kind!r} must go through the reservation lifecycle API")
        if not _is_int(amount) or amount < 0 or amount > MAX_CENTS:
            raise LedgerError(
                "informational amount must be a non-negative integer (cents) within int64 range"
            )
        if kind == "unavailable" and amount != 0:
            raise LedgerError("unavailable cost has no amount; use estimated with a dated price")
        _valid_scope(scope)
        _valid_optional_id(jid, "job_id")
        _valid_optional_id(aid, "attempt_id")
        if not isinstance(note, str) or len(note) > 4096:
            raise LedgerError("note must be a bounded string")
        with self.S() as s:
            s.add(
                LedgerEntry(
                    kind=kind,
                    amount_cents=amount,
                    job_id=jid,
                    attempt_id=aid,
                    note=note,
                    scope=scope,
                )
            )
            s.commit()

    def ledger_totals(self, scope=None):
        # Exact Python summation (01R.9 D1): SQLite SUM over int64
        # amounts overflows (raw OperationalError) once cumulative
        # append-only history exceeds int64 -- e.g. two informational
        # entries of MAX_CENTS, or repeated reserve/release cycles at
        # the budget ceiling -- even though every individual amount and
        # the net committed value are in range. Summing in Python is
        # exact at any history length; the scan is O(rows) either way.
        if scope is not None:
            _valid_scope(scope)
        with self.engine.connect() as conn:
            return self._totals_conn(conn, scope=scope)

    # --- Trusted persistent budget (Batch 01R.3 CP2) ---
    def budget(self, scope="global"):
        _valid_scope(scope)
        with self.S() as s:
            row = s.get(BudgetConfig, scope)
            return (
                None
                if row is None
                else {
                    "scope": row.scope,
                    "currency": row.currency,
                    "amount_cents": row.amount_cents,
                    "status": row.status,
                }
            )

    def configure_budget(self, amount_cents, currency="USD", scope="global"):
        _valid_budget(amount_cents)
        if (
            not isinstance(currency, str)
            or len(currency) != 3
            or not currency.isalpha()
            or currency != currency.upper()
        ):
            raise LedgerError("currency must be ISO-4217 alpha-3 uppercase")
        _valid_scope(scope)

        def fn(conn):
            row = conn.execute(
                text("SELECT amount_cents FROM budget_config WHERE scope=:s"), {"s": scope}
            ).first()
            if row is not None:
                raise LedgerError("budget already configured; use change_budget")
            # M1: a first budget may not be configured below what is
            # already effectively committed in this scope (incl. the
            # legacy-deficit offset); exactly-equal is allowed (zero
            # headroom, existing holds still settle up to their hold).
            if amount_cents < self._effective_committed(conn, scope):
                raise LedgerError("budget cannot be configured below effectively committed amount")
            conn.execute(
                text(
                    "INSERT INTO budget_config (scope,currency,amount_cents,status,updated_at) VALUES (:s,:c,:a,:st,:t)"
                ),
                {"s": scope, "c": currency, "a": amount_cents, "st": "active", "t": time.time()},
            )
            return amount_cents

        return self._ledger_txn(fn)

    def change_budget(self, amount_cents, scope="global"):
        _valid_budget(amount_cents)
        _valid_scope(scope)

        def fn(conn):
            row = conn.execute(
                text("SELECT status FROM budget_config WHERE scope=:s"), {"s": scope}
            ).first()
            if row is None:
                raise LedgerError("no budget configured")
            # M1: compare against EFFECTIVE committed (raw + legacy
            # deficit offset), the same quantity reserve/settle enforce.
            # Comparing against raw committed let the budget drop below
            # effective committed, throttling settlement of pre-existing
            # holds. Lowering to exactly effective committed is allowed.
            if amount_cents < self._effective_committed(conn, scope):
                raise LedgerError("budget cannot be lowered below effectively committed amount")
            conn.execute(
                text("UPDATE budget_config SET amount_cents=:a, updated_at=:t WHERE scope=:s"),
                {"a": amount_cents, "t": time.time(), "s": scope},
            )
            return amount_cents

        return self._ledger_txn(fn)

    def close_budget(self, scope="global"):
        """Close a budget to NEW reservations (01R.7 M2).

        Closing is a stop-spending switch, not an accounting freeze:
        settlement/adjustment/refund/release of pre-existing holds remain
        recordable after close, because a real incurred cost must never
        become unrecordable. If recording such a cost pushes effective
        committed above the (closed) budget amount, the entry is still
        written and flagged note='overage:closed-budget' for owner
        review -- flagged, never silently dropped and never silently
        treated as within budget. New reservations stay refused."""
        _valid_scope(scope)

        def fn(conn):
            r = conn.execute(
                text("UPDATE budget_config SET status='closed', updated_at=:t WHERE scope=:s"),
                {"t": time.time(), "s": scope},
            )
            if r.rowcount != 1:
                raise LedgerError("no budget configured")

        return self._ledger_txn(fn)

    @staticmethod
    def _budget_conn(conn, scope="global", allow_closed=False):
        """Return (amount_cents, status). New reservations require an
        active budget; recording costs of pre-existing holds passes
        allow_closed=True (M2) and handles overage explicitly."""
        row = conn.execute(
            text("SELECT amount_cents, status FROM budget_config WHERE scope=:s"), {"s": scope}
        ).first()
        if row is None:
            raise LedgerError("no trusted budget configured; financial operations are refused")
        if row[1] != "active" and not allow_closed:
            raise LedgerError("budget is closed")
        return int(row[0]), row[1]

    def _ledger_txn(self, fn):
        """Run fn(conn) inside one write transaction (BEGIN IMMEDIATE on
        SQLite serializes writers; other dialects need equivalent locking --
        PostgreSQL behavior is UNVERIFIED in this spike)."""
        with self._reserve_lock:
            with self.engine.connect() as conn:
                if self.engine.dialect.name == "sqlite":
                    conn.exec_driver_sql("BEGIN IMMEDIATE")
                else:
                    conn.begin()
                try:
                    out = fn(conn)
                    conn.commit()
                    return out
                except BaseException:
                    conn.rollback()
                    raise

    @staticmethod
    def _totals_conn(conn, reservation_id=None, scope=None, exclude_legacy=False):
        # Exact summation in Python, never SQL SUM (01R.9 D1, see
        # ledger_totals): cumulative int64 history must not overflow.
        q = "SELECT kind, amount_cents FROM ledger_entries"
        args = {}
        where = []
        if reservation_id is not None:
            where.append("reservation_id = :r")
            args["r"] = reservation_id
        if scope is not None:
            where.append("scope = :scope")
            args["scope"] = scope
        if exclude_legacy:
            where.append("legacy_ungrouped = 0")
        if where:
            q += " WHERE " + " AND ".join(where)
        totals = {}
        for kind, amount in conn.execute(text(q), args):
            totals[kind] = totals.get(kind, 0) + int(amount)
        return totals

    @classmethod
    def _committed(cls, t):
        held = t.get("reserved", 0) - t.get("released_reservation", 0)
        return held + t.get("actual", 0) - t.get("refunded", 0) + t.get("adjustment", 0)

    @classmethod
    def _legacy_conservative_cents(cls, conn):
        """Conservative budget contribution of ungrouped legacy history
        (01R.10 Checkpoint O).

        Multi-row legacy history is UNGROUPED: nothing proves that a
        released/refunded/negative-adjustment row offsets the specific
        reserved/actual rows it is netted against in raw totals, so
        netting it before owner review can manufacture budget headroom
        (e.g. legacy reserved 100 + released 100 + actual 40 nets to
        40, but the release may belong to a different, missing hold).
        Policy: while ANY legacy row still requires reconciliation,
        only positive contributions count (reserved/actual/positive
        adjustment); credits count as zero. Once the owner has
        acknowledged every legacy entry (reconcile_legacy_entry --
        an explicit review decision), the net legacy history is
        accepted, still floored at zero so a legacy deficit can never
        create headroom (01R.4)."""
        rows = conn.execute(
            text(
                "SELECT kind, amount_cents, reconciliation_required "
                "FROM ledger_entries WHERE legacy_ungrouped=1"
            )
        ).all()
        if any(r[2] for r in rows):
            return sum(
                int(amount)
                for kind, amount, _req in rows
                if amount is not None
                and int(amount) > 0
                and kind in ("reserved", "actual", "adjustment")
            )
        totals = {}
        for kind, amount, _req in rows:
            totals[kind] = totals.get(kind, 0) + int(amount)
        return max(0, cls._committed(totals))

    @staticmethod
    def _quarantine_uncertainty(conn):
        """(finite_reserve_cents, unbounded_rows) for quarantined rows.

        Quarantined rows (migration 0004) were previously EXCLUDED
        from committed entirely, so a quarantined row that represented
        real spend silently created budget headroom. Conservative
        policy (01R.10 O): each quarantined row reserves
        abs(amount_cents) of budget uncertainty until the owner
        resolves it (corrected re-admission / operator removal -- never
        silently). A row whose amount is NULL or non-integer has
        UNBOUNDED uncertainty: new financial operations fail closed
        until it is resolved, while recording real costs of
        pre-existing holds remains possible and is flagged."""
        exists = conn.execute(
            text(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='ledger_quarantine'"
            )
        ).scalar()
        if not exists:
            return 0, 0
        finite = 0
        unbounded = 0
        for (amount,) in conn.execute(text("SELECT amount_cents FROM ledger_quarantine")):
            if _is_int(amount):
                finite += abs(amount)
            else:
                unbounded += 1
        return finite, unbounded

    @classmethod
    def _effective_committed_detail(cls, conn, scope="global"):
        """(effective_committed_cents, quarantine_unbounded_rows).
        Legacy/quarantine uncertainty belongs to 'global' only (L2);
        other scopes count only their own entries."""
        if scope != "global":
            return cls._committed(cls._totals_conn(conn, scope=scope)), 0
        base = cls._committed(cls._totals_conn(conn, scope=scope, exclude_legacy=True))
        finite, unbounded = cls._quarantine_uncertainty(conn)
        return (base + cls._legacy_conservative_cents(conn) + finite, unbounded)

    @classmethod
    def _effective_committed(cls, conn, scope="global", allow_unbounded=False):
        value, unbounded = cls._effective_committed_detail(conn, scope)
        if unbounded and not allow_unbounded:
            raise LedgerError(
                f"{unbounded} quarantined ledger row(s) have unbounded "
                "amount uncertainty; resolve quarantine before new "
                "financial operations (fail-closed, 01R.10 O)"
            )
        return value

    def effective_committed_cents(self, scope="global"):
        """Budget-enforcement committed amount (conservative legacy +
        quarantine uncertainty included), as opposed to the raw
        committed_cents() accounting total. Raises LedgerError while
        unbounded quarantine uncertainty is unresolved."""
        _valid_scope(scope)
        with self.engine.connect() as conn:
            return self._effective_committed(conn, scope)

    def budget_uncertainty(self, scope="global"):
        """Owner-visible breakdown of the conservative reserves that
        effective_committed_cents adds over raw committed."""
        _valid_scope(scope)
        if scope != "global":
            return {
                "legacy_conservative_cents": 0,
                "quarantine_reserve_cents": 0,
                "quarantine_unbounded_rows": 0,
            }
        with self.engine.connect() as conn:
            finite, unbounded = self._quarantine_uncertainty(conn)
            return {
                "legacy_conservative_cents": self._legacy_conservative_cents(conn),
                "quarantine_reserve_cents": finite,
                "quarantine_unbounded_rows": unbounded,
            }

    def committed_cents(self, scope=None):
        if scope is not None:
            _valid_scope(scope)
        with self.engine.connect() as conn:
            return self._committed(self._totals_conn(conn, scope=scope))

    @staticmethod
    def _insert(
        conn,
        kind,
        amount,
        jid=None,
        aid=None,
        rid=None,
        idem=None,
        scope="global",
        expires_at=None,
        note="",
    ):
        conn.execute(
            text(
                "INSERT INTO ledger_entries (kind, amount_cents, job_id, attempt_id, note, reservation_id, idempotency_key, scope, expires_at) "
                "VALUES (:k,:a,:j,:t,:n,:r,:i,:scope,:exp)"
            ),
            {
                "k": kind,
                "a": amount,
                "j": jid,
                "t": aid,
                "n": note,
                "r": rid,
                "i": idem,
                "scope": scope,
                "exp": expires_at,
            },
        )

    def _expire_conn(self, conn, now):
        """Release every open hold whose TTL has passed (M6). Runs inside
        the caller's ledger transaction; the per-reservation idempotency
        key plus the held>0 recheck make double-release impossible even
        if the sweeper runs concurrently or repeatedly. A hold that was
        settled before the sweep is untouched (settle linearizes first);
        settle after a sweep is refused as already-released."""
        rows = conn.execute(
            text(
                "SELECT reservation_id FROM ledger_entries WHERE kind='reserved' "
                "AND expires_at IS NOT NULL AND expires_at <= :now "
                "AND reservation_id IS NOT NULL"
            ),
            {"now": now},
        ).all()
        expired = []
        for (rid,) in rows:
            t = self._totals_conn(conn, rid)
            held = t.get("reserved", 0) - t.get("released_reservation", 0)
            if held <= 0 or "actual" in t:
                continue
            key = f"expire:{rid}"
            existing = conn.execute(
                text("SELECT kind, reservation_id FROM ledger_entries WHERE idempotency_key=:i"),
                {"i": key},
            ).first()
            if existing is not None:
                if tuple(existing) == ("released_reservation", rid):
                    continue  # this hold was already expiry-released
                # Key pre-claimed by a different operation (pre-N2 rows):
                # expiry must not be blocked forever (N2). The held>0
                # recheck inside this serialized transaction is the
                # double-release guard; use a unique key for the release.
                key = f"expire:{rid}:{uuid.uuid4().hex}"
            scope = (
                conn.execute(
                    text(
                        "SELECT scope FROM ledger_entries WHERE reservation_id=:r AND kind='reserved' "
                        "ORDER BY id LIMIT 1"
                    ),
                    {"r": rid},
                ).scalar()
                or "global"
            )
            self._insert(
                conn,
                "released_reservation",
                held,
                rid=rid,
                idem=key,
                scope=scope,
                note="expired:ttl",
            )
            expired.append(rid)
        return expired

    def expire_reservations(self, now=None):
        """Sweep leaked/expired reservation holds (M6); returns the
        reservation ids released by this sweep (empty on replay)."""
        now = time.time() if now is None else now
        _valid_now(now)
        return self._ledger_txn(lambda conn: self._expire_conn(conn, now))

    def reserve(
        self, amount, jid=None, aid=None, idempotency_key=None, scope="global", ttl_s=None, now=None
    ):
        """Atomically hold `amount` against the budget; returns reservation_id.
        Replay with the same idempotency_key and parameters returns the same
        reservation without double-holding; different parameters conflict.
        scope selects the budget enforced (L2); ttl_s optionally bounds
        the hold's life (M6) -- expired holds are swept opportunistically
        here and via expire_reservations(), freeing headroom exactly once."""
        _valid_key(idempotency_key)
        if not _is_int(amount) or amount <= 0 or amount > MAX_CENTS:
            raise LedgerError(
                "reservation amount must be a positive integer (cents) within int64 range"
            )
        _valid_scope(scope)
        _valid_optional_id(jid, "job_id")
        _valid_optional_id(aid, "attempt_id")
        if ttl_s is not None:
            _valid_lease(ttl_s, MAX_RESERVATION_TTL_S)
        now = time.time() if now is None else now
        _valid_now(now)

        def fn(conn):
            self._expire_conn(conn, now)
            if idempotency_key:
                row = conn.execute(
                    text(
                        "SELECT reservation_id, amount_cents, job_id, scope FROM ledger_entries "
                        "WHERE idempotency_key = :i"
                    ),
                    {"i": idempotency_key},
                ).first()
                if row is not None:
                    if row[1] != amount or row[2] != jid or row[3] != scope:
                        raise IdempotencyConflict(
                            "idempotency key reused with different reservation"
                        )
                    t, held, _scope = self._reservation_state(conn, row[0])
                    if held <= 0:
                        raise IdempotencyConflict(
                            "reservation already settled/released; replay is not an active hold"
                        )
                    return row[0]
            budget_amount, _status = self._budget_conn(conn, scope)
            if self._effective_committed(conn, scope) + amount > budget_amount:
                raise BudgetExceeded("budget exhausted")
            rid = str(uuid.uuid4())
            self._insert(
                conn,
                "reserved",
                amount,
                jid,
                aid,
                rid,
                idempotency_key,
                scope=scope,
                expires_at=(now + ttl_s) if ttl_s is not None else None,
            )
            return rid

        return self._ledger_txn(fn)

    @staticmethod
    def _idem_replay(conn, key, kind, amount, rid):
        row = conn.execute(
            text(
                "SELECT kind, amount_cents, reservation_id FROM ledger_entries "
                "WHERE idempotency_key = :i"
            ),
            {"i": key},
        ).first()
        if row is None:
            return False
        if tuple(row) != (kind, amount, rid):
            raise IdempotencyConflict("idempotency key reused with different operation")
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
        legit = conn.execute(
            text(
                "SELECT COUNT(*) FROM ledger_entries WHERE reservation_id=:r AND legacy_ungrouped=0"
            ),
            {"r": rid},
        ).scalar()
        legacy = (
            0
            if legit
            else conn.execute(
                text(
                    "SELECT COUNT(*) FROM ledger_entries WHERE legacy_entry_id=:r AND legacy_ungrouped=1"
                ),
                {"r": rid},
            ).scalar()
        )
        if legacy:
            raise LedgerError(
                f"reservation {rid} is ungrouped legacy history and immutable; "
                "acknowledgement does not enable lifecycle operations"
            )
        marked = conn.execute(
            text(
                "SELECT COUNT(*) FROM ledger_entries WHERE reservation_id=:r AND reconciliation_required=1"
            ),
            {"r": rid},
        ).scalar()
        if marked:
            raise LedgerError(
                f"reservation {rid} requires explicit reconciliation before lifecycle operations"
            )
        # Old-form 0005 guard (01R.7 M4), for databases that already ran
        # the earlier revision and will not re-run the fixed migration:
        # a singleton financial row whose reservation_id is exactly
        # 'legacy:<its own id>' is old-migration output, not a live
        # reservation. Refuse lifecycle ops on it (amount preserved).
        # A legitimate reservation merely *named* legacy:<other> (the
        # 01R.5 collision case) is unaffected. A legitimate singleton
        # coincidentally named legacy:<own row id> is indistinguishable
        # from old-form output and is refused fail-safe; documented.
        m = _LEGACY_OLD_FORM.fullmatch(rid)
        if m:
            row = conn.execute(
                text("SELECT COUNT(*) FROM ledger_entries WHERE reservation_id=:r"), {"r": rid}
            ).scalar()
            own = conn.execute(
                text("SELECT COUNT(*) FROM ledger_entries WHERE id=:i AND reservation_id=:r"),
                {"i": int(m.group(1)), "r": rid},
            ).scalar()
            if own and row == 1:
                raise LedgerError(
                    f"reservation {rid} is old-form legacy history and immutable; "
                    "run migration 0005 (fixed form) to convert it to the legacy namespace"
                )
        t = self._totals_conn(conn, rid)
        if "reserved" not in t:
            raise LedgerError(f"unknown reservation {rid}")
        held = t.get("reserved", 0) - t.get("released_reservation", 0)
        scope = (
            conn.execute(
                text(
                    "SELECT scope FROM ledger_entries WHERE reservation_id=:r AND kind='reserved' "
                    "ORDER BY id LIMIT 1"
                ),
                {"r": rid},
            ).scalar()
            or "global"
        )
        return t, held, scope

    def settle_reservation(self, rid, actual_cents):
        """Convert a hold into actual cost, releasing the remainder.
        Idempotent for the same actual amount; a different amount conflicts.
        Actual above the hold still respects the total budget invariant."""
        _valid_rid(rid)
        if not _is_int(actual_cents) or actual_cents < 0 or actual_cents > MAX_CENTS:
            raise LedgerError("actual must be a non-negative integer (cents) within int64 range")

        def fn(conn):
            # TTL is enforced at settle, not only by an explicit sweep:
            # an expired hold is released first, then settle is refused
            # as already-released instead of reviving stale headroom.
            self._expire_conn(conn, time.time())
            t, held, scope = self._reservation_state(conn, rid)
            if "actual" in t:
                if t["actual"] != actual_cents:
                    raise IdempotencyConflict("reservation already settled with different actual")
                return rid
            if held <= 0:
                raise LedgerError("reservation already released; cannot settle")
            # M2: a closed budget still records the real cost of a
            # pre-existing hold; overage is flagged, never dropped.
            budget_amount, status = self._budget_conn(conn, scope, allow_closed=True)
            effective, unbounded = self._effective_committed_detail(conn, scope)
            after = effective - held + actual_cents
            note = "quarantine-unresolved" if unbounded else ""
            if after > budget_amount:
                if status == "active" and not unbounded:
                    raise BudgetExceeded("settlement would exceed budget")
                # Real cost is never dropped (M2): closed budget or
                # unbounded quarantine uncertainty records + flags.
                note = (
                    "overage:closed-budget"
                    if status != "active"
                    else "overage:quarantine-unresolved"
                )
            self._insert(conn, "actual", actual_cents, rid=rid, scope=scope, note=note)
            self._insert(conn, "released_reservation", held, rid=rid, scope=scope)
            return rid

        return self._ledger_txn(fn)

    def release_reservation(self, rid):
        """Free an unsettled hold. Idempotent once fully released."""
        _valid_rid(rid)

        def fn(conn):
            t, held, scope = self._reservation_state(conn, rid)
            if "actual" in t:
                raise LedgerError("settled reservation cannot be released; use refund/adjustment")
            if held > 0:
                self._insert(conn, "released_reservation", held, rid=rid, scope=scope)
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
            r = conn.execute(
                text(
                    "UPDATE ledger_entries SET reconciliation_required=0 "
                    "WHERE legacy_entry_id=:r AND legacy_ungrouped=1"
                ),
                {"r": legacy_entry_id},
            )
            if r.rowcount == 0:
                raise LedgerError(f"unknown legacy entry {legacy_entry_id}")
            return legacy_entry_id

        return self._ledger_txn(fn)

    def reconcile_reservation(self, rid):
        """Backward-compatible alias: acknowledgement is defined only
        for legacy entries and resolves in the legacy identity
        namespace, never against reservation_id."""
        return self.reconcile_legacy_entry(rid)

    def refund_reservation(self, rid, amount, idempotency_key=None):
        _valid_rid(rid)
        _valid_key(idempotency_key, required=True)
        if not _is_int(amount) or amount <= 0 or amount > MAX_CENTS:
            raise LedgerError("refund must be a positive integer (cents) within int64 range")

        def fn(conn):
            if idempotency_key and self._idem_replay(
                conn, idempotency_key, "refunded", amount, rid
            ):
                return rid
            t, held, scope = self._reservation_state(conn, rid)
            refundable = t.get("actual", 0) - t.get("refunded", 0) + t.get("adjustment", 0)
            if amount > refundable:
                raise LedgerError("refund exceeds settled actual")
            self._insert(conn, "refunded", amount, rid=rid, idem=idempotency_key, scope=scope)
            return rid

        return self._ledger_txn(fn)

    def adjust_reservation(self, rid, delta_cents, idempotency_key=None):
        """Signed correction to a settled actual, bounded so neither the
        reservation net nor total committed can go negative / over budget."""
        _valid_rid(rid)
        _valid_key(idempotency_key, required=True)
        if not _is_int(delta_cents) or delta_cents == 0 or abs(delta_cents) > MAX_CENTS:
            raise LedgerError("adjustment must be a non-zero integer (cents) within int64 range")

        def fn(conn):
            if idempotency_key and self._idem_replay(
                conn, idempotency_key, "adjustment", delta_cents, rid
            ):
                return rid
            t, held, scope = self._reservation_state(conn, rid)
            if "actual" not in t:
                raise LedgerError("only settled reservations can be adjusted")
            net = t.get("actual", 0) - t.get("refunded", 0) + t.get("adjustment", 0)
            if net + delta_cents < 0:
                raise LedgerError("adjustment would make reservation net negative")
            budget_amount, status = self._budget_conn(conn, scope, allow_closed=True)
            effective, unbounded = self._effective_committed_detail(conn, scope)
            note = "quarantine-unresolved" if unbounded else ""
            if effective + delta_cents > budget_amount:
                if status == "active" and not unbounded:
                    raise BudgetExceeded("adjustment would exceed budget")
                note = (
                    "overage:closed-budget"
                    if status != "active"
                    else "overage:quarantine-unresolved"
                )
            self._insert(
                conn,
                "adjustment",
                delta_cents,
                rid=rid,
                idem=idempotency_key,
                scope=scope,
                note=note,
            )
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
    Object limits remain BLOCKED platform work).
    SINGLE-PROCESS BOUNDARY (01R.7 M9): leases live in this process's
    memory only. Two ResourceManager processes do NOT capacity-limit each
    other, and a restart loses all lease state (owners then hold tokens
    nobody recognizes; capacity resets). Proven scope is one process;
    multi-process capacity needs shared state (DB/file locking or a
    supervisor) and is BLOCKED/unverified until built. Do not read this
    class as a cross-process or OS-level limit."""

    def __init__(self, max_concurrent=2, min_available_mb=512):
        if not _is_int(max_concurrent) or max_concurrent < 1:
            raise ValueError("max_concurrent must be a positive integer")
        if (
            isinstance(min_available_mb, bool)
            or not isinstance(min_available_mb, (int, float))
            or not math.isfinite(min_available_mb)
            or min_available_mb < 0
        ):
            raise ValueError("min_available_mb must be finite and non-negative")
        self.max_concurrent = max_concurrent
        self.min_available_mb = min_available_mb
        self._leases = {}  # token -> {owner, expires}
        self._lock = threading.Lock()

    def _reclaim(self, now):
        for tok in [t for t, lease in self._leases.items() if lease["expires"] <= now]:
            del self._leases[tok]

    @property
    def active(self):
        with self._lock:
            self._reclaim(time.time())
            return len(self._leases)

    def acquire(self, owner, ttl_s=60, now=None, available_mb=None):
        _valid_lease(ttl_s)
        if now is not None:
            _valid_now(now)
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError("owner required")
        now = time.time() if now is None else now
        with self._lock:
            self._reclaim(now)
            if len(self._leases) >= self.max_concurrent:
                return None
            if not self._memory_ok(available_mb):
                return None
            token = str(uuid.uuid4())
            self._leases[token] = {"owner": owner, "expires": now + ttl_s}
            return token

    def heartbeat(self, token, ttl_s=60, now=None, owner=None):
        _valid_lease(ttl_s)
        if now is not None:
            _valid_now(now)
        now = time.time() if now is None else now
        with self._lock:
            lease = self._leases.get(token)
            if lease is None:
                return False
            if lease["expires"] <= now:
                self._leases.pop(token, None)
                return False
            if owner is not None and lease["owner"] != owner:
                return False  # do not destroy another owner's lease
            lease["expires"] = max(lease["expires"], now + ttl_s)
            return True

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
                raise RuntimeError("resource capacity unavailable")
            try:
                yield token
            finally:
                self.release(token)

        return _cm()

    def _memory_ok(self, available_mb=None):
        if available_mb is not None and (
            isinstance(available_mb, bool)
            or not isinstance(available_mb, (int, float))
            or not math.isfinite(available_mb)
            or available_mb < 0
        ):
            raise ValueError("available_mb must be finite and non-negative")
        avail = (
            available_mb
            if available_mb is not None
            else psutil.virtual_memory().available // (1024 * 1024)
        )
        return avail >= self.min_available_mb

    def snapshot(self):
        vm = psutil.virtual_memory()
        return {
            "ramTotal": vm.total,
            "ramAvailable": vm.available,
            "cpuPercent": psutil.cpu_percent(interval=0.1),
            "cpuCount": psutil.cpu_count(),
            "gpu": "none-detected",
            "processes": len(psutil.pids()),
            "activeLeases": self.active,
        }

    def can_start(self, available_mb=None):
        return self.active < self.max_concurrent and self._memory_ok(available_mb)


class SharedResourceManager:
    """Cross-process capacity leases backed by SQLite (01R.10 CP-D).

    Root cause of the previous boundary: in-memory leases cannot limit
    independent processes. This manager stores leases in a shared SQLite
    database; every acquire/heartbeat/release runs in a BEGIN IMMEDIATE
    transaction so capacity check + insert are atomic across processes.
    Fencing: each lease carries a monotonically increasing generation;
    heartbeat/release require the exact (token, generation, owner).
    Admission accounting only -- NOT OS resource enforcement.
    """

    def __init__(self, db_path, max_concurrent=2):
        if not _is_int(max_concurrent) or max_concurrent < 1:
            raise ValueError("max_concurrent must be a positive integer")
        self.db_path = str(db_path)
        self.max_concurrent = max_concurrent
        conn = self._connect()
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS resource_leases "
                "(token TEXT PRIMARY KEY, owner TEXT NOT NULL, "
                "generation INTEGER NOT NULL, expires REAL NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS resource_meta "
                "(id INTEGER PRIMARY KEY CHECK (id=1), generation INTEGER NOT NULL)"
            )
            conn.execute("INSERT OR IGNORE INTO resource_meta VALUES (1, 0)")
            conn.commit()
        finally:
            conn.close()

    def _connect(self):
        import sqlite3

        conn = sqlite3.connect(self.db_path, timeout=30)
        # busy_timeout before journal_mode: WAL switch/confirm needs a
        # brief exclusive lock; concurrent spawn openers otherwise race
        # into 'database is locked' (CI). Bounded retry converges since
        # WAL persists once set.
        conn.execute("PRAGMA busy_timeout=30000")
        for i in range(50):
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                break
            except sqlite3.OperationalError as e:
                if "locked" not in str(e).lower() or i == 49:
                    raise
                time.sleep(0.02 * (i + 1))
        return conn

    def _txn(self, fn):
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            out = fn(conn)
            conn.commit()
            return out
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def acquire(self, owner, ttl_s=60, now=None):
        _valid_lease(ttl_s)
        if now is not None:
            _valid_now(now)
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError("owner required")
        now = time.time() if now is None else now

        def fn(conn):
            conn.execute("DELETE FROM resource_leases WHERE expires <= ?", (now,))
            n = conn.execute("SELECT COUNT(*) FROM resource_leases").fetchone()[0]
            if n >= self.max_concurrent:
                return None
            conn.execute("UPDATE resource_meta SET generation = generation + 1 WHERE id=1")
            gen = conn.execute("SELECT generation FROM resource_meta WHERE id=1").fetchone()[0]
            token = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO resource_leases VALUES (?,?,?,?)", (token, owner, gen, now + ttl_s)
            )
            return token, gen

        return self._txn(fn)

    def heartbeat(self, token, generation, owner, ttl_s=60, now=None):
        _valid_lease(ttl_s)
        if now is not None:
            _valid_now(now)
        now = time.time() if now is None else now

        def fn(conn):
            r = conn.execute(
                "UPDATE resource_leases SET expires = MAX(expires, ?) "
                "WHERE token=? AND generation=? AND owner=? AND expires > ?",
                (now + ttl_s, token, generation, owner, now),
            )
            return r.rowcount == 1

        return self._txn(fn)

    def release(self, token, generation, owner):
        def fn(conn):
            r = conn.execute(
                "DELETE FROM resource_leases WHERE token=? AND generation=? AND owner=?",
                (token, generation, owner),
            )
            return r.rowcount == 1

        return self._txn(fn)

    @property
    def active(self):
        import sqlite3

        conn = sqlite3.connect(self.db_path, timeout=30)
        try:
            return conn.execute(
                "SELECT COUNT(*) FROM resource_leases WHERE expires > ?", (time.time(),)
            ).fetchone()[0]
        finally:
            conn.close()
