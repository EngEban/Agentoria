"""Agentoria Agent Runtime & Model Gateway (Batch 04).

Agents are bounded, auditable run loops over a policy-enforcing model
gateway and a closed tool registry. Deterministic planes stay authoritative:
agent output never completes a task, side-effecting tools need a run-bound
single-use approval, credentials are env-var references only, private data
never routes to external providers, and external dispatch requires an
owner-registered/enabled provider with known cost, owner actor, a
classification floor that permits it, and a pre-dispatch budget
reservation. Default routing picks the cheapest eligible provider; an
explicit provider_name pins routing with no fallback.

Cancellation vs. dispatch: the synchronous HTTP transport cannot be
interrupted safely (closing a socket from another thread neither proves
the provider did not receive/bill the request nor reliably unblocks the
reader), and changing a database row never cancels an HTTP request that
may already have been sent. Cancellation is therefore a durable pending
state (``cancelling``) whenever a model attempt holds a reservation:
the attempt either proves it was never dispatched (the atomic
``reserved -> dispatched`` claim is the gate; a claim that loses to
cancellation sends nothing and releases the reservation) or it settles
exactly once when the in-flight call returns, times out, or fails --
known usage settles to the exact cost, a dispatched failure or an
unknown outcome keeps the reservation and ``cost_actual=None``. Only
then does the run become ``cancelled``, so a terminal cancelled run
never claims an external request was not executed or not charged when
that is not proven. A dispatched attempt is never silently retried or
failed over to another provider.
"""

from __future__ import annotations

import hashlib
import html
import http.client
import io
import ipaddress
import json
import math
import os
import re
import select as _select
import socket
import ssl
import threading
import time
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import unquote, urlparse

from fastapi import Depends, HTTPException, Query
from pydantic import Field, field_validator
from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    delete,
    func,
    select,
    update,
)
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.control_plane import Audit, Base, Project, Strict, Task, audit, now, uid
from app.execution import sanitize

ROLES = {
    "ceo": {"tools": ["task_read"], "prompt": "Plan and delegate; never execute directly."},
    "product_manager": {"tools": ["task_read"], "prompt": "Define scope and acceptance."},
    "technical_architect": {"tools": ["task_read"], "prompt": "Design within constraints."},
    "engineering_manager": {"tools": ["task_read"], "prompt": "Sequence and unblock work."},
    "backend_developer": {
        "tools": ["task_read", "echo", "artifact_write"],
        "prompt": "Implement backend changes.",
    },
    "frontend_developer": {
        "tools": ["task_read", "echo", "artifact_write"],
        "prompt": "Implement frontend changes.",
    },
    "qa_engineer": {"tools": ["task_read", "echo"], "prompt": "Verify with evidence."},
    "independent_reviewer": {
        "tools": ["task_read"],
        "prompt": "Review read-only; structured findings; never approve own work.",
    },
}
TOOL_PERMISSIONS = {"task_read": "read", "echo": "read", "artifact_write": "approval"}
MAX_STEPS = 20
MAX_BUDGET_UNITS = 100000.0
MAX_COST_PER_1K = 1000000.0
MAX_OUTPUT_TOKENS = 1024
MAX_USAGE_TOKENS = 1000000
MAX_RESPONSE_BYTES = 262144
MAX_PROMPT_CHARS = 12000
TERMINAL_STATUSES = {"succeeded", "failed", "cancelled"}
# ``cancelling`` is not terminal: cancellation was requested while a
# model attempt held a reservation, and the run only becomes
# ``cancelled`` once that attempt is proven undispatched or settled.
CANCELLING_STATUS = "cancelling"
# Dispatch outcome taxonomy for one model attempt. ``not_dispatched`` is
# proof nothing was sent (safe to release/retry/fall back);
# ``dispatched_failed`` means the provider answered with a failure (the
# request definitely reached it, billing is not proven zero);
# ``dispatched_unknown`` means the request may have been sent and the
# outcome/usage is unknown (timeout, connection loss, missing usage).
DISPATCH_OUTCOMES = {"not_dispatched", "dispatched_failed", "dispatched_unknown"}
CLASSIFICATION_ORDER = {"public": 0, "internal": 1, "private": 2}
API_KEY_ENV_RE = re.compile(r"^AGENTORIA_PROVIDER_[A-Z0-9_]{2,80}$")
EPSILON = 1e-9
# Global cap on simultaneously executing agent runs (in-process semaphore
# plus a database count, so other processes / crashed rows also count).
MAX_CONCURRENT_AGENT_RUNS = 4
# A queued/running run is only recoverable once it has shown no activity
# for this long. The bound is derived from the worst legitimate run, not
# chosen independently (M2): one synchronous execution is capped at
# MAX_RUN_SECONDS below, every model step inside it shares one gateway
# deadline of at most STEP_TIMEOUT_SECONDS (DNS + every fallback/retry
# attempt included), every attempt records a step before dispatch, and
# the execution slot is heartbeat-renewed at each step/attempt. A live
# run therefore shows activity at least every STEP_TIMEOUT_SECONDS and
# its slot is never older than that, while STALE_RUN_SECONDS is twice
# the whole-run bound -- recovery/slot reclaim can never interrupt or
# steal from a run that is still inside its legitimate envelope.
STALE_RUN_SECONDS = 600
# Hard wall-clock bound for one synchronous run execution; the loop
# checks it before every model step and caps each step's gateway
# deadline by the time remaining, so a step starting near the bound
# cannot push the run past it (M2).
MAX_RUN_SECONDS = 300.0
# One model step's total gateway budget: provider selection, DNS, and
# every retry/fallback attempt share this single deadline. It is a
# step bound, never a per-attempt bound multiplied by the chain.
STEP_TIMEOUT_SECONDS = 30.0
# Fallback chain bound: at most this many providers per gateway call.
MAX_FALLBACK_PROVIDERS = 4


class AgentProfile(Base):
    __tablename__ = "agent_profiles"
    __table_args__ = (
        CheckConstraint("max_steps BETWEEN 1 AND 20", name="ck_agent_profiles_max_steps"),
        CheckConstraint("budget_units >= 0", name="ck_agent_profiles_budget"),
        CheckConstraint("enabled IN (0, 1)", name="ck_agent_profiles_enabled"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    role: Mapped[str] = mapped_column(String(50), unique=True, index=True)
    system_prompt: Mapped[str] = mapped_column(String(2000))
    allowed_tools: Mapped[list] = mapped_column(JSON, default=list)
    max_steps: Mapped[int] = mapped_column(Integer, default=8)
    budget_units: Mapped[float] = mapped_column(Float, default=100.0)
    enabled: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[object] = mapped_column(DateTime(timezone=True), default=now)


class ProviderConfig(Base):
    __tablename__ = "model_providers"
    __table_args__ = (
        CheckConstraint("enabled IN (0, 1)", name="ck_model_providers_enabled"),
        CheckConstraint("external IN (0, 1)", name="ck_model_providers_external"),
        CheckConstraint("cost_per_1k IS NULL OR cost_per_1k >= 0", name="ck_model_providers_cost"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    kind: Mapped[str] = mapped_column(String(30))  # mock | ollama | openai_compatible
    model: Mapped[str] = mapped_column(String(100))
    base_url: Mapped[str] = mapped_column(String(300), default="")
    api_key_env: Mapped[str] = mapped_column(String(100), default="")  # name only
    external: Mapped[int] = mapped_column(Integer, default=0)
    cost_per_1k: Mapped[float | None] = mapped_column(Float, nullable=True)
    enabled: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[object] = mapped_column(DateTime(timezone=True), default=now)


class AgentRun(Base):
    __tablename__ = "agent_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'running', 'awaiting_approval', 'cancelling',"
            " 'succeeded', 'failed', 'cancelled', 'interrupted')",
            name="ck_agent_runs_status",
        ),
        CheckConstraint(
            "classification IN ('public', 'internal', 'private')",
            name="ck_agent_runs_classification",
        ),
        CheckConstraint("steps_used >= 0", name="ck_agent_runs_steps_used"),
        CheckConstraint("cost_reserved >= 0", name="ck_agent_runs_cost_reserved"),
        CheckConstraint(
            "cost_actual IS NULL OR cost_actual >= 0", name="ck_agent_runs_cost_actual"
        ),
        CheckConstraint("version >= 1", name="ck_agent_runs_version"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    agent_id: Mapped[str] = mapped_column(ForeignKey("agent_profiles.id"), index=True)
    task_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    classification: Mapped[str] = mapped_column(String(20), default="private")
    provider_name: Mapped[str] = mapped_column(String(100), default="")
    model: Mapped[str] = mapped_column(String(100), default="")
    input_text: Mapped[str] = mapped_column(String(4000), default="")
    output_text: Mapped[str] = mapped_column(String(8000), default="")
    steps_used: Mapped[int] = mapped_column(Integer, default=0)
    cost_reserved: Mapped[float] = mapped_column(Float, default=0.0)
    cost_actual: Mapped[float | None] = mapped_column(Float, nullable=True)
    error_class: Mapped[str] = mapped_column(String(50), default="")
    idempotency_key: Mapped[str | None] = mapped_column(String(100), unique=True, nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[object] = mapped_column(DateTime(timezone=True), default=now)
    ended_at: Mapped[object | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AgentStep(Base):
    __tablename__ = "agent_steps"
    __table_args__ = (
        CheckConstraint("step_number >= 1", name="ck_agent_steps_number"),
        CheckConstraint("kind IN ('model', 'tool', 'system')", name="ck_agent_steps_kind"),
        CheckConstraint(
            "status IN ('reserved', 'dispatched', 'completed', 'failed',"
            " 'awaiting_approval', 'approved_approval', 'rejected_approval',"
            " 'consumed_approval', 'cancelled_approval', 'cancelled',"
            " 'interrupted')",
            name="ck_agent_steps_status",
        ),
        UniqueConstraint("run_id", "step_number", name="uq_agent_steps_run_number"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    run_id: Mapped[str] = mapped_column(ForeignKey("agent_runs.id"), index=True)
    step_number: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(20))  # model | tool | system
    name: Mapped[str] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(20), default="completed")
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[object] = mapped_column(DateTime(timezone=True), default=now)


class ExecutionSlot(Base):
    """One of MAX_CONCURRENT_AGENT_RUNS atomic execution slots.

    Claimed by primary-key insert (ON CONFLICT DO NOTHING), so the
    concurrency cap holds across processes, not only within one
    process semaphore. The holder heartbeat-renews ``acquired_at``
    at every model step and attempt (M2), so a live run's slot is
    never older than one step budget; only a crashed holder's slot
    ages to STALE_RUN_SECONDS and is reclaimed.
    """

    __tablename__ = "execution_slots"
    __table_args__ = (CheckConstraint("slot_id BETWEEN 1 AND 4", name="ck_execution_slots_id"),)
    slot_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    token: Mapped[str] = mapped_column(String(36), unique=True)
    acquired_at: Mapped[object] = mapped_column(DateTime(timezone=True), default=now)


def _renew_execution_slot(db: Session, token: str | None) -> bool:
    """Heartbeat a live run's execution slot (M2).

    Renewal is keyed by the unguessable slot token, so only the
    holder can extend its own slot. Returns False when the slot is
    gone (already reclaimed/released); the run's own deadline and
    step bounds still apply either way.
    """
    if not token:
        return False
    result = db.execute(
        update(ExecutionSlot)
        .execution_options(synchronize_session=False)
        .where(ExecutionSlot.token == token)
        .values(acquired_at=now())
    )
    db.commit()
    return result.rowcount == 1


class ProviderError(Exception):
    """A provider/policy failure with a stable, non-sensitive error class.

    ``outcome`` is the dispatch taxonomy in ``DISPATCH_OUTCOMES``. Only
    ``not_dispatched`` proves nothing was sent, so only it may release a
    budget reservation, retry, or fall back. ``dispatched`` is kept as a
    derived convenience (``outcome != "not_dispatched"``); the legacy
    ``dispatched=True`` constructor spelling maps to the conservative
    ``dispatched_unknown``.
    """

    def __init__(
        self,
        error_class: str,
        retryable: bool = False,
        dispatched: bool = False,
        outcome: str | None = None,
    ):
        super().__init__(error_class)
        if outcome is None:
            outcome = "dispatched_unknown" if dispatched else "not_dispatched"
        if outcome not in DISPATCH_OUTCOMES:
            raise ValueError(f"unknown dispatch outcome: {outcome!r}")
        self.error_class = error_class
        self.retryable = retryable
        self.outcome = outcome

    @property
    def dispatched(self) -> bool:
        return self.outcome != "not_dispatched"


class _RunCancelled(Exception):
    pass


# ---- Redaction -------------------------------------------------------------

# A sensitive label may be a bare word (``key=``), a separated compound
# (``aws_secret_access_key``, ``ssh-key``, ``api key``), or a concatenated
# camel-case compound (``AccountKey``, ``SharedAccessKey``, ``SSHKey``).
# Segment prefixes/suffixes around a sensitive core are part of the label,
# so ``aws_secret_access_key`` and ``my_token_value`` cannot slip past a
# word-boundary check that only knows the bare core.
_SEP = r"[ ._-]?"
_SENSITIVE_CORE = (
    rf"api{_SEP}keys?|access{_SEP}keys?|account{_SEP}keys?|ssh{_SEP}keys?|"
    rf"private{_SEP}keys?|public{_SEP}keys?|encryption{_SEP}keys?|signing{_SEP}keys?|"
    rf"master{_SEP}keys?|session{_SEP}keys?|auth{_SEP}keys?|client{_SEP}secret|"
    rf"app{_SEP}secret|shared{_SEP}access{_SEP}(?:keys?|signature)|"
    rf"secrets?(?:{_SEP}keys?)?|token|passwords?|passwd|pwd|passphrase|passcodes?|"
    rf"one{_SEP}time{_SEP}(?:password|code|pin)|otp|pin|"
    rf"authorization|cookie|session(?:{_SEP}id)?|credentials?|auth|key|"
    rf"ssn|social{_SEP}security(?:{_SEP}number)?|"
    rf"(?:credit{_SEP})?card(?:{_SEP}number)?|cvv|cvc|iban|"
    rf"phone(?:{_SEP}number)?|mobile(?:{_SEP}number)?|"
    # Common non-English password labels (unicode-label bypass).
    r"mot de passe|passwort|contraseña|contrasena|senha|пароль|كلمة السر"
)
# Camel-case compounds (``myApiKey``, ``userPassword``, ``accessTokenValue``):
# case-sensitive cores so benign lowercase words (``tokenizer``, ``monkey``,
# ``secretary``) never match, while a lowercase prefix segment plus a
# capitalized sensitive core (plus optional capitalized/digit suffix) does.
_CAMEL_CORE = (
    r"ApiKeys?|AccessKeys?|AccountKeys?|SshKeys?|SSHKeys?|PrivateKeys?|PublicKeys?|"
    r"EncryptionKeys?|SigningKeys?|MasterKeys?|SessionKeys?|AuthKeys?|ClientSecret|"
    r"AppSecret|ApiSecret|SharedAccessKeys?|SecretKeys?|Secret|Token|Password|"
    r"Passwd|Passphrase|Passcodes?|Credentials?|Authorization|Cookie|SessionId|SessionID|"
    r"Otp|OTP|Pin"
)
# The regex label rules are explicitly bounded so they stay linear
# (H-01): at most 4 prefix segments and 4 suffix segments of at most
# 64 chars each around a bounded core, so the work per start position
# is a small constant no matter how long the input is. The previous
# unbounded ``(?:segment[_-])*`` / ``(?:[_-]segment)*`` stars
# backtracked catastrophically on separator-dense text ("a-"*4000
# took tens of seconds), and every sink (run input, provider text,
# artifact text, run listing) paid it. These bounds are a regex
# performance bound only, NOT a coverage bound (MEDIUM-1): a
# sensitive core inside a longer label (``prod_eu_west_1_service_
# api_key``, a 65-char segment) cannot match here because _LABEL_START
# forbids starting mid-label, so _redact_long_labels below covers
# labels of any segment count/length with a linear segment scan.
_LABEL_PREFIX = r"(?:[A-Za-z0-9]{1,64}[_-]){0,4}"
_LABEL_SUFFIX = r"(?:[_-][A-Za-z0-9]{1,64}|[0-9]{1,12}){0,4}"
_SENSITIVE_KEY = (
    rf"{_LABEL_PREFIX}(?:{_SENSITIVE_CORE}){_LABEL_SUFFIX}"
    rf"|(?-i:(?:[a-z]{{1,24}}|[A-Z][a-z]{{1,24}})?(?:{_CAMEL_CORE})"
    r"(?:[A-Z][A-Za-z0-9]{0,24}|[0-9]{1,6})?)"
    # Concatenated compounds with no separator at all.
    r"|(?:aws|azure|gcp|account|ssh|api|access|private|public|client|"
    r"encryption|signing|master|session|auth|sharedaccess)key"
    r"|(?:aws|client|app|api)secret"
    r"|(?:access|refresh|auth|session)token"
)
# Strong credential labels whose unquoted value may be a multi-word
# phrase: the whole phrase (to end of line) is the secret, not only
# its first word. Personal-identifier labels (ssn/card/phone/iban)
# are excluded: their values are numeric shapes handled below, and
# eating the rest of the line after them would destroy benign text.
# Password-family labels are handled by their own full-line rule.
_STRONG_CORE = (
    rf"api{_SEP}keys?|access{_SEP}keys?|account{_SEP}keys?|ssh{_SEP}keys?|"
    rf"private{_SEP}keys?|encryption{_SEP}keys?|signing{_SEP}keys?|"
    rf"master{_SEP}keys?|session{_SEP}keys?|auth{_SEP}keys?|client{_SEP}secret|"
    rf"app{_SEP}secret|shared{_SEP}access{_SEP}(?:keys?|signature)|"
    rf"secrets?(?:{_SEP}keys?)?|token|credentials?|auth|key|"
    rf"one{_SEP}time{_SEP}(?:code|pin)|otp|pin|session(?:{_SEP}id)?"
)
_STRONG_KEY = (
    rf"{_LABEL_PREFIX}(?:{_STRONG_CORE}){_LABEL_SUFFIX}"
    rf"|(?-i:(?:[a-z]{{1,24}}|[A-Z][a-z]{{1,24}})?(?:{_CAMEL_CORE})"
    r"(?:[A-Z][A-Za-z0-9]{0,24}|[0-9]{1,6})?)"
    r"|(?:aws|azure|gcp|account|ssh|api|access|private|public|client|"
    r"encryption|signing|master|session|auth|sharedaccess)key"
    r"|(?:aws|client|app|api)secret"
    r"|(?:access|refresh|auth|session)token"
)
# A multi-word secret phrase after a strong label: the first token,
# then further words of at most 64 chars each. The word bound (with
# the following-delimiter lookahead, so a longer token is never
# partially eaten) keeps a long benign tail on the same line -- e.g.
# a 3000-char artifact body after ``api_key=<value> `` -- intact,
# while ordinary phrase words are all consumed. A following
# ``name=value`` assignment stops the phrase: it is a new field,
# redacted on its own if sensitive.
_PHRASE_VALUE = (
    r"[^\s,;}\]]++"
    r"(?:[ \t]+[^\s,;}\]=]{1,64}(?=[ \t]|$|[,;}\]]))*+"
)
# Already-redacted values are left alone (idempotence): stored
# approval inputs are re-normalized on decide/resume/detail, and
# mangling them would break the hash binding. The possessive
# delimiter whitespace in the rules below prevents the engine from
# giving a space back so this lookahead sees `` [redacted]`` and
# wrongly proceeds to eat the rest of the line.
_NOT_REDACTED = r"(?![\"']?\[redacted\][\"']?(?:[ \t]|$|[,;}\]&#]))"
# A label starts where the previous character is not part of a
# longer separated label: not alnum/underscore, and not an
# alnum-hyphen pair (``a-a-a-...`` would otherwise offer a fresh
# label start at every segment). A leading hyphen run (CLI style
# ``--api_key=``) or a hyphen after punctuation still allows the
# label, and a compound label matches from its first segment.
_LABEL_START = r"(?<![A-Za-z0-9_])(?<![A-Za-z0-9]-)"

# ---- Long-label fallback (MEDIUM-1) ----------------------------------------
# The bounded regexes above cannot see a sensitive core inside a label
# with more than 4 prefix/suffix segments or a segment longer than 64
# chars, and _LABEL_START forbids starting the match mid-label, so
# ``prod_eu_west_1_service_api_key=...`` leaked on every surface.
# Relaxing _LABEL_START plus a possessive unbounded suffix would
# rescan the remaining label at every segment start (quadratic on
# ``token-token-token-...``), so coverage is restored with a linear
# Python scan instead: each maximal separated token is split into
# segments (separator- and camelCase-delimited) once, and a sensitive
# core counts wherever it appears as a segment, at any depth or
# segment length. Benign compounds whose core is only a substring
# (``monkey``, ``tokenizer``, ``secretary``) have no sensitive segment
# and are preserved; plural/count compounds are context-ruled below
# (``reserve_tokens`` is a count, ``tokens``/``api_keys`` are not).
# The scan runs before the
# bounded assignment rules; those remain as backstop for
# space-separated labels and concatenated compounds.
_SEGMENT_KIND = {
    # Password family: unquoted value is a phrase to end of line.
    **dict.fromkeys(
        [
            "password",
            "passwords",
            "passwd",
            "passphrase",
            "passcode",
            "passcodes",
            "passwort",
            "contraseña",
            "contrasena",
            "senha",
            "пароль",
            # _normalize_for_redaction folds Cyrillic look-alikes to
            # Latin, so пароль reaches the scan in this spelling.
            "пapoль",
        ],
        "eol",
    ),
    # Strong credential cores: unquoted value is a multi-word phrase.
    **dict.fromkeys(
        [
            "secret",
            "secrets",
            "token",
            "credential",
            "credentials",
            "auth",
            "key",
            "otp",
            "pin",
            "session",
        ],
        "phrase",
    ),
    # Header labels: whole line after a colon, single token after ``=``.
    **dict.fromkeys(["authorization", "cookie"], "header"),
    # Remaining sensitive cores: single-token value.
    **dict.fromkeys(
        ["ssn", "card", "cvv", "cvc", "iban", "phone", "mobile", "pwd"],
        "single",
    ),
    # Query-parameter names only (mirrors the query rule above).
    **dict.fromkeys(["signature", "sig"], "query"),
}
# Multi-segment cores whose segments are not sensitive on their own.
_SEQUENCE_KIND = {
    ("mot", "de", "passe"): "eol",
    ("كلمة", "السر"): "eol",
    ("shared", "access", "signature"): "phrase",
    ("one", "time", "code"): "phrase",
    ("social", "security"): "single",
}
_SEQUENCE_TAILS = {"signature", "code", "passe", "security", "السر"}
_LABEL_TOKEN_RE = re.compile(r"[^\W_]+(?:[._-][^\W_]+)*")
_CAMEL_SPLIT_RE = re.compile(
    r"[A-Z]+(?=$|[A-Z][a-z]|[0-9])|[A-Z][a-z]*|[a-z]+|[0-9]+|[^A-Za-z0-9]+"
)
# Optional trailing separators: ``api_key-=...`` is the same label.
# A bracketed label (``[api_key]=...``, ``["api_key"]=...``) is the
# same label too (M3): the closing bracket sits between label and
# delimiter and must not break the tail match.
_LABEL_TAIL_RE = re.compile(r"""[_-]*["']?\]?(?:\s*([:=])\s*|\s+(is)\s+)""", re.I)
_PHRASE_VALUE_RE = re.compile(_PHRASE_VALUE)
# Escape-aware quoted value: ``api_key="abc\"def-secret-tail"`` is one
# quoted secret, not a short value plus a surviving tail (M3). The
# alternation branches are disjoint and possessive, so the scan stays
# linear; the closing quote is the first *unescaped* quote.
_QUOTED_VALUE_RE = {
    '"': re.compile(r'(?:\\.|[^"\\])*+"'),
    "'": re.compile(r"(?:\\.|[^'\\])*+'"),
}
_SINGLE_VALUE_RE = re.compile(r"[^\s,;}\]]++")
_QUERY_VALUE_RE = re.compile(r"[^&\s#]++")


def _segments_of_token(token: str) -> list[str]:
    """Lowercased segments of one separated token, camelCase split."""
    if token.isalpha() and token.islower():
        return [token]
    segments: list[str] = []
    for part in re.split(r"[._-]", token):
        if part.isalpha() and part.islower():
            segments.append(part)
        elif part.isdigit() or part.lower() in _SEGMENT_KIND:
            segments.append(part.lower())
        else:
            segments.extend(chunk.lower() for chunk in _CAMEL_SPLIT_RE.findall(part))
    return segments


def _label_segments(text: str) -> list[str]:
    """All label segments in ``text`` (dict keys, classification)."""
    segments: list[str] = []
    for match in _LABEL_TOKEN_RE.finditer(text):
        segments.extend(_segments_of_token(match.group()))
    return segments


# Count-context neighbours that make ``tokens``/``keys`` a quantity or
# a schema term rather than credential material (M3, see _label_kind).
_COUNT_PREFIX = {
    "reserve",
    "max",
    "maximum",
    "min",
    "minimum",
    "total",
    "prompt",
    "completion",
    "input",
    "output",
    "num",
    "count",
    "used",
    "remaining",
    "available",
    "estimated",
    "average",
    "avg",
}
_COUNT_SUFFIX = {"count", "counts", "used", "remaining", "total", "limit", "budget"}
_BENIGN_KEYS_PREFIX = {
    "sort",
    "primary",
    "foreign",
    "unique",
    "index",
    "map",
    "dict",
    "object",
    "json",
    "partition",
    "group",
    "join",
}
_PASS_BENIGN_SUFFIX = {
    "rate",
    "count",
    "counts",
    "percentage",
    "percent",
    "ratio",
    "throughput",
    "total",
    "mark",
    "grade",
    "score",
}


def _label_kind(segments: list[str], query_context: bool = False) -> str | None:
    """Value shape for a label's segments, or None if not sensitive.

    ``eol`` (password phrase), ``phrase`` (strong credential),
    ``header`` (authorization/cookie), ``single`` (other sensitive),
    or ``query`` (signature/sig parameter name).
    """
    strong = header = single = query = False
    for index, segment in enumerate(segments):
        # Plural/bare credential forms (M3): ``tokens``, ``keys`` and
        # ``pass`` are credentials as a label (``tokens=...``,
        # ``api_keys=...``, ``wifi_pass=...``), but the same segment
        # inside a count/schema compound is benign data
        # (``reserve_tokens=12``, ``sort_keys=True``, ``pass_rate=95``)
        # and must stay byte-for-byte intact. They therefore live in
        # context rules here, not in _SEGMENT_KIND or the regex cores,
        # whose prefix/suffix matching cannot tell the two apart.
        previous = segments[index - 1] if index else None
        following = segments[index + 1] if index + 1 < len(segments) else None
        if segment == "tokens":
            if previous not in _COUNT_PREFIX and following not in _COUNT_SUFFIX:
                strong = True
            continue
        if segment == "keys":
            if previous not in _BENIGN_KEYS_PREFIX and following not in _COUNT_SUFFIX:
                strong = True
            continue
        if segment == "pass":
            if following not in _PASS_BENIGN_SUFFIX:
                return "eol"
            continue
        kind = _SEGMENT_KIND.get(segment)
        if kind == "eol":
            return "eol"
        if kind == "phrase":
            strong = True
        elif kind == "header":
            header = True
        elif kind == "single":
            single = True
        elif kind == "query" and query_context:
            query = True
        if segment in _SEQUENCE_TAILS and index >= 1:
            for window in (2, 3):
                if index < window - 1:
                    continue
                sequence_kind = _SEQUENCE_KIND.get(tuple(segments[index - window + 1 : index + 1]))
                if sequence_kind == "eol":
                    return "eol"
                if sequence_kind == "phrase":
                    strong = True
                elif sequence_kind == "single":
                    single = True
    if strong:
        return "phrase"
    if header:
        return "header"
    if single:
        return "single"
    if query:
        return "query"
    return None


def _is_redacted_at(value: str, pos: int) -> bool:
    if not value.startswith("[redacted]", pos):
        return False
    end = pos + len("[redacted]")
    return end == len(value) or value[end] in " \t\r\n,;}]\"'&#"


def _redact_long_labels(value: str) -> str:
    """Redact values of sensitive labels of any segment count/length.

    Single left-to-right pass: every token is classified once and
    every character is copied at most once, so separator-dense input
    stays linear. Already-[redacted] values are left alone.
    """
    parts: list[str] = []
    copied = 0
    for match in _LABEL_TOKEN_RE.finditer(value):
        start, end = match.span()
        if start < copied:
            continue  # inside a value already redacted above
        query_context = start > 0 and value[start - 1] in "?&#"
        kind = _label_kind(_segments_of_token(match.group()), query_context)
        if kind is None:
            continue
        tail = _LABEL_TAIL_RE.match(value, end)
        if tail is None:
            continue
        value_start = tail.end()
        if value_start >= len(value):
            continue
        if not query_context and value[value_start] in "\"'":
            quote = value[value_start]
            # Escape-aware close (M3): an escaped quote inside the
            # value does not end it, so the secret tail after it
            # cannot survive as plain text.
            quoted = _QUOTED_VALUE_RE[quote].match(value, value_start + 1)
            if quoted is not None:
                close = quoted.end() - 1
                if value[value_start + 1 : close] == "[redacted]":
                    continue
                parts.append(value[copied : value_start + 1])
                parts.append("[redacted]")
                copied = close
                continue
            # No closing quote: fall through to the unquoted shapes.
        if _is_redacted_at(value, value_start):
            continue
        if query_context:
            value_match = _QUERY_VALUE_RE.match(value, value_start)
            value_end = value_match.end() if value_match else value_start
        elif kind == "eol" or (kind == "header" and tail.group(1) == ":"):
            newline = value.find("\n", value_start)
            value_end = len(value) if newline == -1 else newline
        elif kind == "phrase":
            value_match = _PHRASE_VALUE_RE.match(value, value_start)
            value_end = value_match.end() if value_match else value_start
        else:
            value_match = _SINGLE_VALUE_RE.match(value, value_start)
            value_end = value_match.end() if value_match else value_start
        if value_end <= value_start:
            continue
        parts.append(value[copied:value_start])
        parts.append("[redacted]")
        copied = value_end
    if not parts:
        return value
    parts.append(value[copied:])
    return "".join(parts)


_PRIVATE_KEY_BEGIN_RE = re.compile(r"-----BEGIN [A-Z ]{0,32}PRIVATE KEY-----", re.I)
_PRIVATE_KEY_END_RE = re.compile(r"-----END [A-Z ]{0,32}PRIVATE KEY-----", re.I)


def _redact_private_keys(value: str) -> str:
    """Redact PEM private-key blocks in one linear scan (LOW-1).

    The previous lazy ``BEGIN.*?END`` regex rescanned the tail for
    every BEGIN header with no END (quadratic on repeated headers).
    Here the search cursor only moves forward: the first BEGIN pairs
    with the first END after it, and a BEGIN with no END redacts to
    end of text (truncated paste) and stops.
    """
    parts: list[str] = []
    copied = search = 0
    while True:
        begin = _PRIVATE_KEY_BEGIN_RE.search(value, search)
        if begin is None:
            break
        end = _PRIVATE_KEY_END_RE.search(value, begin.end())
        span_end = end.end() if end else len(value)
        parts.append(value[copied : begin.start()])
        parts.append("[redacted-private-key]")
        copied = search = span_end
        if end is None:
            break
    if not parts:
        return value
    parts.append(value[copied:])
    return "".join(parts)


# Cyrillic/Greek look-alikes that NFKC does not fold to Latin.
_CONFUSABLES = str.maketrans(
    {
        "\u0430": "a",
        "\u0435": "e",
        "\u043e": "o",
        "\u0440": "p",
        "\u0441": "c",
        "\u0445": "x",
        "\u0443": "y",
        "\u0456": "i",
        "\u0458": "j",
        "\u0455": "s",
        "\u04bb": "h",
        "\u043a": "k",
        "\u043c": "m",
        "\u043d": "h",
        "\u0442": "t",
        "\u0432": "b",
        "\u0410": "A",
        "\u0415": "E",
        "\u041e": "O",
        "\u0420": "P",
        "\u0421": "C",
        "\u0425": "X",
        "\u0406": "I",
        "\u0405": "S",
        "\u0391": "A",
        "\u0392": "B",
        "\u0395": "E",
        "\u0397": "H",
        "\u0399": "I",
        "\u039a": "K",
        "\u039c": "M",
        "\u039d": "N",
        "\u039f": "O",
        "\u03a1": "P",
        "\u03a4": "T",
        "\u03a7": "X",
        "\u03bf": "o",
        "\u03b1": "a",
        "\u03b5": "e",
        "\u03b9": "i",
        "\u03ba": "k",
        "\u03c1": "p",
        "\u03c4": "t",
        "\u03c7": "x",
    }
)


def _normalize_for_redaction(value: str) -> str:
    """Fold encoded/unicode spellings so labels and delimiters are visible.

    Percent-encoding (``api%5fkey%3d``), HTML entities (``api&#95;key&#61;``),
    ``\\uXXXX``/``\\xXX`` escapes, fullwidth forms, zero-width/format
    characters inside a label, unicode dashes/colons, and homoglyph labels
    all normalize to the plain spelling the redaction patterns understand.
    Decoding is repeated a bounded number of times for double encoding.
    """
    normalized = value
    for _ in range(3):
        previous = normalized
        normalized = unicodedata.normalize("NFKC", normalized)
        normalized = normalized.translate(_CONFUSABLES)
        # Drop zero-width / format characters that can split a label.
        normalized = "".join(ch for ch in normalized if unicodedata.category(ch) != "Cf")
        normalized = re.sub(r"[\u2010-\u2015\u2212]", "-", normalized)
        normalized = re.sub(r"[\uff1a\u02f8\ua789]", ":", normalized)
        normalized = html.unescape(normalized)
        normalized = re.sub(
            r"\\u([0-9a-fA-F]{4})",
            lambda m: chr(int(m.group(1), 16)),
            normalized,
        )
        normalized = re.sub(
            r"\\x([0-9a-fA-F]{2})",
            lambda m: chr(int(m.group(1), 16)),
            normalized,
        )
        normalized = unquote(normalized)
        if normalized == previous:
            break
    return normalized


def _redact_plain(value: str) -> str:
    # PEM private-key blocks, incl. a BEGIN with no END (truncated
    # paste: everything from the header to end of text goes).
    value = _redact_private_keys(value)
    # URL userinfo and sensitive query parameters. Possessive value
    # runs: their charsets exclude the terminator, so backtracking
    # could never turn a failure into a match; possessive keeps the
    # scan linear on long separator-free runs.
    value = re.sub(r"(?i)\b([a-z][a-z0-9+.-]{0,31}+://)[^/@\s]++@", r"\1[redacted]@", value)
    value = re.sub(
        rf"(?i)([?&#](?:{_SENSITIVE_KEY}|signature|sig)=)[^&\s#]++",
        r"\1[redacted]",
        value,
    )
    # Authorization schemes (incl. ``Authorization: Token <value>``) and
    # cookie headers. Schemes run before assignments so the credential
    # itself, not just the scheme word, is removed.
    value = re.sub(
        r"(?i)\b(Bearer|Basic|Token|ApiKey|API-Key)(?![ \t]+is(?:[ \t]|$))"
        r"\s++[A-Za-z0-9._~+/=-]++",
        r"\1 [redacted]",
        value,
    )
    # Whole header value, wherever it appears: Digest parameters and
    # cookie pairs carry credentials beyond the first token.
    value = re.sub(
        r"(?i)\b(authorization|cookie|set-cookie)(\s*:)[^\n]*+", r"\1\2 [redacted]", value
    )
    # Sensitive labels of any segment count/length (MEDIUM-1): linear
    # segment scan covering assignment, quoted, ``is`` and query
    # surfaces before the bounded regex rules below.
    value = _redact_long_labels(value)
    # Quoted JSON / assignments first, then unquoted assignments.
    # Redaction is idempotent (already-[redacted] values are left
    # alone): stored approval inputs are re-normalized on decide/
    # resume/detail, and mangling them would break the hash binding.
    # Escape-aware quoted values (M3): ``\"``/``\'`` inside the value
    # does not close it. Disjoint possessive branches keep this linear.
    value = re.sub(
        rf"""(?i){_LABEL_START}(["']?(?:{_SENSITIVE_KEY})["']?\]?\s*[:=]\s*")"""
        rf"""(?:\\.|[^"\\])*+(")""",
        r"\1[redacted]\2",
        value,
    )
    value = re.sub(
        rf"(?i){_LABEL_START}(['\"]?(?:{_SENSITIVE_KEY})['\"]?\]?\s*[:=]\s*')"
        rf"(?:\\.|[^'\\])*+(')",
        r"\1[redacted]\2",
        value,
    )
    # Unquoted password/passphrase values may contain spaces; redact
    # to end of line rather than only the first word. This runs
    # before the single-token rule: afterwards the value would
    # already read [redacted] and the phrase tail would survive.
    value = re.sub(
        rf"(?i)\b(passwords?|passwd|passphrase|passcodes?|pass)(\s*[:=]\s*+){_NOT_REDACTED}[^\n]++",
        r"\1\2[redacted]",
        value,
    )
    # Strong credential labels likewise take a multi-word phrase
    # value (``token: correct horse battery``), bounded as
    # _PHRASE_VALUE describes so a long benign tail survives.
    value = re.sub(
        rf"(?i){_LABEL_START}({_STRONG_KEY})\b(\s*[:=]\s*+){_NOT_REDACTED}{_PHRASE_VALUE}",
        r"\1\2[redacted]",
        value,
    )
    value = re.sub(
        rf"(?i){_LABEL_START}({_SENSITIVE_KEY})\b(\s*[:=]\s*+){_NOT_REDACTED}[^\s,;}}\]]++",
        r"\1\2[redacted]",
        value,
    )
    # ``label is <value>`` phrasing: a phrase for strong labels,
    # a single token for the remaining sensitive labels.
    value = re.sub(
        rf"(?i){_LABEL_START}({_STRONG_KEY})\b(\s+is\s++){_NOT_REDACTED}{_PHRASE_VALUE}",
        r"\1\2[redacted]",
        value,
    )
    value = re.sub(
        rf"(?i){_LABEL_START}({_SENSITIVE_KEY})\b(\s+is\s++)(?!\[redacted\])[^\s,;}}\]]++",
        r"\1\2[redacted]",
        value,
    )
    # Personal identifiers with an explicit label but no delimiter.
    value = re.sub(
        r"(?i)\b(ssn|social[ -]security(?: number)?|phone(?: number)?|"
        r"credit card(?: number)?|card number)\b\s*[:#]?\s*"
        r"\+?[\d(][\d\s().-]{5,}\d",
        r"\1 [redacted]",
        value,
    )
    # Payment card numbers: grouped (incl. Amex 4-6-5) or contiguous.
    value = re.sub(
        r"\b(?:\d{4}[ -]\d{4}[ -]\d{4}(?:[ -]\d{1,4})?|"
        r"\d{4}[ -]\d{6}[ -]\d{5}|\d{13,19})\b",
        "[redacted-card]",
        value,
    )

    # Bare IBANs, validated by mod-97 so part numbers survive.
    def _iban(match: re.Match) -> str:
        compact = re.sub(r"\s", "", match.group(0))
        rearranged = compact[4:] + compact[:4]
        numeric = "".join(str(int(ch, 36)) if ch.isalpha() else ch for ch in rearranged)
        return "[redacted-iban]" if int(numeric) % 97 == 1 else match.group(0)

    value = re.sub(
        r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?\b",
        _iban,
        value,
    )
    # US SSN shape.
    value = re.sub(r"\b\d{3}-\d{2}-\d{4}\b", "[redacted-ssn]", value)
    # Phone numbers: NANP shapes and international ``+`` shapes. Dates
    # (2027-01-01) and version strings do not match either shape.
    value = re.sub(
        r"(?:\+\d{1,3}[\s.-]?)?(?:\(\d{3}\)|\b\d{3})[\s.-]\d{3}[\s.-]\d{4}\b",
        "[redacted-phone]",
        value,
    )

    def _intl_phone(match: re.Match) -> str:
        digits = re.sub(r"\D", "", match.group(0))
        return "[redacted-phone]" if 10 <= len(digits) <= 15 else match.group(0)

    value = re.sub(r"\+\d[\d\s().-]{8,}\d", _intl_phone, value)
    # Well-known credential shapes.
    value = re.sub(
        r"\b(?:sk-(?:proj-)?[A-Za-z0-9_-]{8,}|(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{8,}|"
        r"github_pat_[A-Za-z0-9_]{8,}|gh[pousr]_[A-Za-z0-9]{8,}|glpat-[A-Za-z0-9_-]{8,}|"
        r"xox[baprs]-[A-Za-z0-9-]{8,}|(?:AKIA|ASIA)[A-Z0-9]{12,}|AIza[A-Za-z0-9_-]{12,}|"
        r"hf_[A-Za-z0-9]{8,}|pypi-[A-Za-z0-9_-]{8,}|npm_[A-Za-z0-9]{8,})\b",
        "[redacted]",
        value,
    )
    # JWTs.
    value = re.sub(
        r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b",
        "[redacted]",
        value,
    )
    # Email addresses are personal data and do not belong in
    # prompts/logs. Local part and domain labels are bounded (RFC
    # limits) and possessive: the unbounded ``+`` runs backtracked
    # quadratically on long hyphen/letter runs with no ``@`` (H-01).
    value = re.sub(
        r"\b[A-Za-z0-9._%+-]{1,64}+@"
        r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
        r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?){0,8}"
        r"\.[A-Za-z]{2,63}\b",
        "[redacted-email]",
        value,
    )
    return sanitize(value)


def redact(text: object) -> str:
    """Redact credentials and common personal identifiers from any text sink.

    Benign text is returned byte-for-byte (only control characters are
    sanitized). If an encoded/unicode spelling hides a credential, the
    normalized-and-redacted form is returned instead, so the secret cannot
    reach a prompt, log, or external provider in decodable form.
    """
    value = "" if text is None else str(text)
    normalized = _normalize_for_redaction(value)
    redacted = _redact_plain(normalized)
    if redacted != sanitize(normalized):
        return redacted
    return sanitize(value)


def redact_value(value: object, _depth: int = 0) -> object:
    if _depth > 6:
        return "[redacted]"
    if isinstance(value, str):
        return redact(value)[:2000]
    if isinstance(value, dict):
        out: dict[str, object] = {}
        for key, item in list(value.items())[:100]:
            safe_key = redact(str(key))[:100]
            # Anchored: a compound sensitive label redacts its value, but a
            # benign key merely containing a core substring (reserve_tokens,
            # monkey) does not. The segment scan has no segment-count or
            # segment-length bound (MEDIUM-1); the fullmatch remains for
            # concatenated compounds (``apikey``, ``accesstoken``).
            normalized_key = _normalize_for_redaction(str(key)).strip()
            if re.fullmatch(_SENSITIVE_KEY, normalized_key, re.I) or (
                _label_kind(_label_segments(normalized_key)) is not None
            ):
                out[safe_key] = "[redacted]"
            else:
                out[safe_key] = redact_value(item, _depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [redact_value(item, _depth + 1) for item in list(value)[:100]]
    if isinstance(value, (int, float, bool)) or value is None:
        if isinstance(value, float) and not math.isfinite(value):
            return None
        return value
    return redact(str(value))[:2000]


def _approval_not_expired_clause():
    """SQL condition: the persisted approval expiry is still future.

    Expiry lives in the step detail JSON, so the final decide/resume
    CAS evaluates it in the database (M-04) instead of trusting a
    Python-side check made moments earlier: an approval that expires
    between the check and the conditional update must not be decided
    or consumed. ``strftime`` normalizes the stored ISO offset to
    UTC with millisecond precision; a missing/unparseable expiry
    yields NULL and the row does not match (fail closed).
    """
    return func.strftime(
        "%Y-%m-%d %H:%M:%f", func.json_extract(AgentStep.detail, "$.expires_at")
    ) > func.strftime("%Y-%m-%d %H:%M:%f", now().isoformat())


def _audit(db: Session, event: str, entity_type: str, entity_id: str, actor: str, detail=None):
    safe = redact_value(detail or {})
    audit(db, event, entity_type, entity_id, actor, safe if isinstance(safe, dict) else {})


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _canonical_hash(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _contains_sensitive(text: object) -> bool:
    value = "" if text is None else str(text)
    if redact(value) != sanitize(value):
        return True
    # Keyword floor on the normalized spelling, so an encoded or unicode
    # label still classifies private even without a recognizable value.
    normalized = _normalize_for_redaction(value)
    if re.search(
        r"(?i)\b(confidential|private|secrets?|passwords?|passwd|passphrase|"
        r"passcodes?|credentials?|api[ ._-]?keys?|access[ ._-]?keys?|accountkeys?|"
        r"ssh[ ._-]?keys?|aws[ ._-]?secret|tokens?|keys|pass|otp|"
        r"one[ ._-]?time[ ._-]?(?:code|pin)|"
        r"ssn|social[ -]security|credit[ -]card|"
        r"card[ -]number|phone[ -]number)\b"
        r"|(?-i:(?:[a-z]{1,24})?(?:" + _CAMEL_CORE + r")(?![a-z]))",
        normalized,
    ):
        return True
    # Segment floor (MEDIUM-1): a sensitive core as a segment of a
    # compound label (``prod_eu_west_1_service_api_key``) classifies
    # private at any segment count/length, even with no value present.
    # Substring-only compounds (monkey, tokenizer, reserve_tokens)
    # have no sensitive segment and stay benign.
    return _label_kind(_label_segments(normalized)) is not None


# ---- Provider URL / SSRF validation ---------------------------------------


@dataclass(frozen=True)
class ValidatedURL:
    scheme: str
    hostname: str
    port: int
    path: str
    external: bool
    loopback: bool
    addresses: tuple[str, ...] = ()


def _ip_kind(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str:
    # Encoded/transition forms are never accepted as a provider destination.
    if isinstance(ip, ipaddress.IPv6Address) and (
        ip.ipv4_mapped is not None or ip.sixtofour is not None or ip.teredo is not None
    ):
        return "blocked"
    if ip.is_loopback:
        return "loopback"
    if (
        ip.is_private
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
        or not ip.is_global
    ):
        return "blocked"
    return "global"


DNS_TIMEOUT_SECONDS = 10.0


def _resolve_host(hostname: str, port: int, timeout: float | None = None) -> tuple[str, ...]:
    # getaddrinfo has no deadline parameter; a hung resolver must not
    # hold a run (and its budget reservation) past cancellation/recovery.
    # Resolve on a daemon thread and abandon it on timeout: the caller
    # fails closed as provider_dns_failed and never dispatches.
    outcome: dict = {}

    def _lookup() -> None:
        try:
            outcome["infos"] = socket.getaddrinfo(
                hostname, port, proto=socket.IPPROTO_TCP, type=socket.SOCK_STREAM
            )
        except BaseException as exc:  # surfaced in the calling thread
            outcome["error"] = exc

    # DNS is charged against the caller's step deadline (M2): the
    # join is capped by both the DNS bound and the time remaining in
    # the gateway budget, never a fresh DNS_TIMEOUT_SECONDS on top.
    budget = DNS_TIMEOUT_SECONDS if timeout is None else min(DNS_TIMEOUT_SECONDS, timeout)
    if budget <= 0:
        raise socket.gaierror("dns resolution timed out")
    worker = threading.Thread(target=_lookup, daemon=True)
    worker.start()
    worker.join(budget)
    if worker.is_alive():
        raise socket.gaierror("dns resolution timed out")
    if "error" in outcome:
        raise outcome["error"]
    infos = outcome["infos"]
    addresses: list[str] = []
    for info in infos:
        address = str(info[4][0])
        if address not in addresses:
            addresses.append(address)
    return tuple(addresses)


def _validate_provider_url(
    base_url: str,
    *,
    resolve: bool = False,
    for_call: bool = False,
    dns_timeout: float | None = None,
) -> ValidatedURL:
    """Validate a provider base URL.

    Syntactic/IP-literal checks always run. Hostnames are resolved and every
    answer must be globally routable (or loopback for the exact name
    ``localhost``). At call time resolution is mandatory and the transport
    pins the validated address, closing DNS-rebinding between check and use.
    Registration may store a currently-unresolvable public hostname, but it
    can never be called until call-time validation succeeds.
    """
    raw = (base_url or "").strip()
    if (
        not raw
        or len(raw) > 300
        or raw != base_url.strip()
        or any(ord(ch) <= 32 or ord(ch) == 127 for ch in raw)
        or "\\" in raw
        or "#" in raw
        or "?" in raw
    ):
        raise ValueError("base_url_not_allowed")
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise ValueError("base_url_not_allowed")
    if parsed.username or parsed.password or "@" in parsed.netloc or "%" in parsed.netloc:
        raise ValueError("base_url_not_allowed")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        raise ValueError("base_url_not_allowed") from None
    if not 1 <= port <= 65535:
        raise ValueError("base_url_not_allowed")

    path = parsed.path or ""
    decoded_path = unquote(path)
    if (
        "//" in path
        or ";" in path
        or "\\" in decoded_path
        or any(ord(ch) <= 32 or ord(ch) == 127 for ch in decoded_path)
        or any(segment in (".", "..") for segment in decoded_path.split("/"))
    ):
        raise ValueError("base_url_not_allowed")
    path = path.rstrip("/")

    hostname = parsed.hostname.rstrip(".").lower()
    if not hostname or parsed.hostname.endswith(".") or "_" in hostname or len(hostname) > 253:
        raise ValueError("base_url_not_allowed")

    loopback = False
    addresses: tuple[str, ...] = ()
    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        ip = None
    if ip is not None:
        kind = _ip_kind(ip)
        if kind == "blocked":
            raise ValueError("base_url_not_allowed")
        loopback = kind == "loopback"
        addresses = (str(ip),)
        hostname_ascii = str(ip)
    else:
        labels = hostname.split(".")
        # Reject every non-canonical numeric IPv4 spelling: 2130706433,
        # 0x7f000001, 0177.0.0.1, 127.1, 127.000.0.1, and friends.
        if all(re.fullmatch(r"0x[0-9a-f]+|[0-9]+", label) for label in labels):
            raise ValueError("base_url_not_allowed")
        if hostname == "localhost":
            loopback = True
            addresses = ("127.0.0.1", "::1")
            hostname_ascii = hostname
        elif hostname.endswith(".localhost"):
            raise ValueError("base_url_not_allowed")
        else:
            if len(labels) < 2:
                raise ValueError("base_url_not_allowed")
            for label in labels:
                if (
                    not label
                    or len(label) > 63
                    or label.startswith("-")
                    or label.endswith("-")
                    or not re.fullmatch(r"[a-z0-9-]+", label, re.I)
                    and not any(ord(ch) > 127 for ch in label)
                ):
                    raise ValueError("base_url_not_allowed")
            try:
                hostname_ascii = hostname.encode("idna").decode("ascii").lower()
            except (UnicodeError, ValueError):
                raise ValueError("base_url_not_allowed") from None
            if resolve:
                try:
                    resolved = _resolve_host(hostname_ascii, port, timeout=dns_timeout)
                except (OSError, UnicodeError):
                    if for_call:
                        raise ProviderError("provider_dns_failed", retryable=True) from None
                    resolved = ()
                if resolved:
                    kinds = []
                    for address in resolved:
                        try:
                            kinds.append(_ip_kind(ipaddress.ip_address(address)))
                        except ValueError:
                            kinds.append("blocked")
                    if any(kind != "global" for kind in kinds):
                        if for_call:
                            raise ProviderError("provider_ssrf_blocked") from None
                        raise ValueError("base_url_not_allowed")
                    addresses = resolved
                elif for_call:
                    raise ProviderError("provider_dns_failed", retryable=True)

    if parsed.scheme == "http" and not loopback:
        raise ValueError("base_url_not_allowed")
    return ValidatedURL(
        scheme=parsed.scheme,
        hostname=hostname_ascii,
        port=port,
        path=path,
        external=not loopback,
        loopback=loopback,
        addresses=addresses,
    )


def _validate_provider_kind(
    kind: str, validated: ValidatedURL, api_key_env: str, external_flag: bool
) -> None:
    """Enforce kind/locality and credential-transport rules.

    Locality is a property of the kind, not a label the registrant picks:
    ``ollama`` is a local runtime and must stay on loopback with no
    credential; a bearer key is never sent in cleartext, so plain HTTP is
    only ever the keyless loopback Ollama endpoint. Raises ``ValueError``
    with a stable error class.
    """
    if kind == "ollama":
        if not validated.loopback or external_flag:
            raise ValueError("ollama_must_be_local")
        if api_key_env:
            raise ValueError("ollama_must_not_have_key")
    elif kind == "openai_compatible":
        if validated.loopback and validated.scheme != "https":
            # Cleartext loopback is reserved for keyless Ollama; an
            # OpenAI-compatible endpoint (keyed or not) must use TLS.
            raise ValueError("cleartext_bearer_not_allowed")
        if validated.external and not api_key_env:
            raise ValueError("provider_key_env_required")
    else:
        raise ValueError("provider_not_configured")
    if api_key_env and validated.scheme != "https":
        raise ValueError("cleartext_bearer_not_allowed")


def _provider_origin(kind: str, validated: ValidatedURL) -> tuple[str, str, str, int]:
    """The origin a credential is bound to: kind + scheme + host + port."""
    return (kind, validated.scheme, validated.hostname, validated.port)


def _validated_provider(provider: ProviderConfig) -> tuple[ValidatedURL, bool]:
    """Validate URL + kind/locality for a stored provider row.

    Re-run on every use so a tampered row (public Ollama URL, key added to
    a loopback HTTP endpoint, external flag cleared) can never route or
    dispatch. Raises ``ValueError`` with a stable error class.
    """
    validated = _validate_provider_url(provider.base_url or "")
    _validate_provider_kind(
        provider.kind, validated, provider.api_key_env or "", bool(provider.external)
    )
    return validated, bool(provider.external) or validated.external


def _provider_external(provider: ProviderConfig) -> bool:
    """Re-derive externality from the current URL on every use.

    The stored flag can only make routing more conservative; it can never
    turn a public URL into a local provider.
    """
    if provider.kind == "mock":
        if provider.base_url or provider.api_key_env or provider.external:
            raise ValueError("provider_not_configured")
        return False
    return _validated_provider(provider)[1]


def _credential_binding_conflicts(providers: list[ProviderConfig]) -> set[str]:
    """Env-var names bound to more than one credential origin.

    A credential reference may only ever be sent to the single origin
    (kind/scheme/host/port) it was registered for. The same env var
    appearing on providers with different origins — however it got there —
    makes every provider using it ineligible until the owner fixes it.
    """
    origins: dict[str, set[tuple[str, str, str, int]]] = {}
    for provider in providers:
        if not provider.api_key_env:
            continue
        try:
            validated, _external = _validated_provider(provider)
        except ValueError:
            continue
        origins.setdefault(provider.api_key_env, set()).add(
            _provider_origin(provider.kind, validated)
        )
    return {env for env, seen in origins.items() if len(seen) > 1}


def _provider_cost(provider: ProviderConfig, external: bool) -> float | None:
    cost = provider.cost_per_1k
    if cost is None:
        # Local compute has a known zero gateway cost. An external provider
        # with unknown pricing is never called under a budget.
        return None if external else 0.0
    if isinstance(cost, bool) or not isinstance(cost, (int, float)):
        return None
    cost = float(cost)
    if not math.isfinite(cost) or cost < 0 or cost > MAX_COST_PER_1K:
        return None
    return cost


# ---- Model gateway ----------------------------------------------------------


def _mock_complete(provider: ProviderConfig, prompt: str) -> dict:
    """Deterministic test provider. Clearly a mock; never a real model."""
    if "Tool result" in prompt:
        return {"text": "done after tool", "tool": None, "usage_tokens": 8}
    if "TOOL:echo" in prompt:
        return {
            "text": "",
            "tool": {"name": "echo", "input": {"text": "hello from agent"}},
            "usage_tokens": 12,
        }
    if "TOOL:artifact_write" in prompt:
        return {
            "text": "",
            "tool": {"name": "artifact_write", "input": {"name": "note.txt", "text": "agent note"}},
            "usage_tokens": 12,
        }
    return {
        "text": f"[{provider.model}] plan: {prompt[:200]}",
        "tool": None,
        "usage_tokens": max(1, len(prompt) // 4),
    }


def _remaining_or_timeout(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("provider transport deadline exceeded")
    return remaining


class _DeadlineReader(io.RawIOBase):
    """Raw socket reader bound by one shared transport deadline (M1).

    A per-recv socket timeout alone is not a total bound:
    ``HTTPResponse.read(n)`` loops over ``recv`` until ``n`` bytes or
    EOF, and every dripped byte earns a fresh full timeout, so a
    slow-drip provider held a 2s transport open for 21s. Here every
    single ``recv`` first re-checks the shared deadline and re-arms
    the socket timeout to the time *remaining*, so headers and body
    together can never outlive the deadline however slowly bytes
    arrive. All response parsing (status line, headers, chunked and
    content-length bodies) reads through this reader.
    """

    def __init__(self, sock, deadline: float):
        self._sock = sock
        self._deadline = deadline

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        self._sock.settimeout(_remaining_or_timeout(self._deadline))
        return self._sock.recv_into(buffer)

    def close(self) -> None:
        # The connection owns the socket; closing the buffered reader
        # must not close it from under the transport's cleanup.
        pass


class _DeadlineTransportMixin:
    """Deadline-bound send/response phases shared by HTTP and HTTPS.

    A mixin, not a base connection class: HTTPSConnection.__init__
    calls super().__init__ with http.client's own argument shape, so
    inheriting the HTTP connection class breaks real HTTPS
    construction (only fake-connection tests would ever pass).
    """

    _deadline: float
    sock: object

    def request(self, method, url, body=None, headers=None, **_kwargs):
        # Manual send loop: each send re-checks the shared deadline
        # and re-arms the socket timeout to the remaining budget, so
        # a peer that stops reading cannot stretch the send phase
        # one per-send timeout at a time. Headers are constructed
        # internally (validated host, control-free credential) and
        # the path is the validated provider path plus a fixed
        # endpoint, so no caller-controlled CRLF can reach the wire.
        payload = body or b""
        lines = [f"{method} {url} HTTP/1.1"]
        for name, value in (headers or {}).items():
            lines.append(f"{name}: {value}")
        lines.append(f"Content-Length: {len(payload)}")
        data = ("\r\n".join(lines) + "\r\n\r\n").encode() + payload
        sent = 0
        while sent < len(data):
            self.sock.settimeout(_remaining_or_timeout(self._deadline))
            count = self.sock.send(data[sent:])
            if count <= 0:
                raise ConnectionResetError("provider connection closed while sending")
            sent += count

    def getresponse(self):
        response = http.client.HTTPResponse(self.sock, method="POST")
        response.fp = io.BufferedReader(
            _DeadlineReader(self.sock, self._deadline), buffer_size=8192
        )
        response.begin()
        return response


class _PinnedHTTPConnection(_DeadlineTransportMixin, http.client.HTTPConnection):
    """HTTP to a pinned IP, every phase bound by one deadline (M1)."""

    def __init__(self, host, port, address, timeout, deadline=None):
        super().__init__(host, port, timeout=timeout)
        self._address = address
        self._deadline = deadline if deadline is not None else time.monotonic() + timeout

    def connect(self):
        self.sock = socket.create_connection(
            (self._address, self.port), _remaining_or_timeout(self._deadline)
        )
        if self._tunnel_host:
            self._tunnel()


class _PinnedHTTPSConnection(_DeadlineTransportMixin, http.client.HTTPSConnection):
    """HTTPS to a pinned IP, every phase bound by one deadline (M1)."""

    def __init__(self, host, port, address, timeout, context, deadline=None):
        super().__init__(host, port, timeout=timeout, context=context)
        self._address = address
        self._deadline = deadline if deadline is not None else time.monotonic() + timeout

    def connect(self):
        raw = socket.create_connection(
            (self._address, self.port), _remaining_or_timeout(self._deadline)
        )
        try:
            self.sock = self._context.wrap_socket(
                raw, server_hostname=self.host, do_handshake_on_connect=False
            )
            # Deadline-bound handshake: a blocking wrap_socket would
            # give every dripped handshake byte a fresh per-recv
            # timeout (the M1 slow-drip in TLS form). Drive the
            # handshake non-blockingly and wait with select() capped
            # by the shared deadline instead.
            self.sock.setblocking(False)
            while True:
                try:
                    self.sock.do_handshake()
                    break
                except ssl.SSLWantReadError:
                    readable, _, _ = _select.select(
                        [self.sock], [], [], _remaining_or_timeout(self._deadline)
                    )
                    if not readable:
                        raise TimeoutError("provider TLS handshake deadline exceeded") from None
                except ssl.SSLWantWriteError:
                    _, writable, _ = _select.select(
                        [], [self.sock], [], _remaining_or_timeout(self._deadline)
                    )
                    if not writable:
                        raise TimeoutError("provider TLS handshake deadline exceeded") from None
            self.sock.setblocking(True)
            self.sock.settimeout(_remaining_or_timeout(self._deadline))
        except BaseException:
            raw.close()
            self.sock = None
            raise
        if self._tunnel_host:
            self._tunnel()


def _http_transport(
    validated: ValidatedURL, path: str, payload: dict, headers: dict, timeout: float
) -> tuple[int, bytes, dict]:
    """POST to a validated, pinned IP. Redirects are returned, never followed.

    ``timeout`` is one total deadline for connect + TLS handshake +
    send + response headers + body across every pinned address (M1):
    each phase checks the shared deadline between socket operations
    and re-arms per-operation timeouts to the remaining budget, so a
    slow-drip peer cannot extend the call byte by byte.
    """
    if not validated.addresses:
        raise ProviderError("provider_dns_failed", retryable=True)
    body = json.dumps(payload).encode()
    deadline = time.monotonic() + timeout
    last_connect_error: Exception | None = None
    for address in validated.addresses:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if validated.scheme == "https":
            conn = _PinnedHTTPSConnection(
                validated.hostname,
                validated.port,
                address,
                remaining,
                ssl.create_default_context(),
                deadline=deadline,
            )
        else:
            conn = _PinnedHTTPConnection(
                validated.hostname, validated.port, address, remaining, deadline=deadline
            )
        try:
            conn.connect()
        except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
            last_connect_error = exc
            conn.close()
            continue
        try:
            conn.request("POST", path, body=body, headers=headers)
            response = conn.getresponse()
            chunks: list[bytes] = []
            total = 0
            while total <= MAX_RESPONSE_BYTES:
                # Small reads plus the deadline reader underneath:
                # the deadline is re-checked between every recv, not
                # only between large buffered reads (M1).
                _remaining_or_timeout(deadline)
                chunk = response.read(min(8192, MAX_RESPONSE_BYTES + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            data = b"".join(chunks)
            response_headers = {k.lower(): v for k, v in response.getheaders()}
            return int(response.status), data, response_headers
        except (TimeoutError, ssl.SSLWantReadError, ssl.SSLWantWriteError):
            # The request may have been dispatched and billed; a timeout
            # after dispatch is an unknown outcome, never a zero cost and
            # never a silent retry against another address/provider.
            raise ProviderError(
                "provider_timeout", retryable=False, outcome="dispatched_unknown"
            ) from None
        except (OSError, ssl.SSLError, http.client.HTTPException):
            # Connection loss while sending/reading: dispatch is
            # uncertain, so the outcome is unknown, not "not sent".
            raise ProviderError(
                "provider_unavailable", retryable=False, outcome="dispatched_unknown"
            ) from None
        finally:
            conn.close()
    # Every address failed at connect/handshake, before any request
    # bytes were sent: provably not dispatched, safe to retry/fall back.
    raise ProviderError(
        "provider_unavailable", retryable=True, outcome="not_dispatched"
    ) from last_connect_error


def _valid_usage(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProviderError("malformed_provider_response", outcome="dispatched_failed")
    if value < 0 or value > MAX_USAGE_TOKENS:
        raise ProviderError("malformed_provider_response", outcome="dispatched_failed")
    return value


def _http_complete(
    provider: ProviderConfig, prompt: str, timeout: float, pre_dispatch=None, on_dispatch=None
) -> dict:
    # One deadline for DNS + validation + transport (M2): DNS time is
    # deducted from the same budget the transport then receives.
    deadline = time.monotonic() + timeout
    try:
        validated = _validate_provider_url(
            provider.base_url or "",
            resolve=True,
            for_call=True,
            dns_timeout=deadline - time.monotonic(),
        )
        # Kind/locality is re-checked at dispatch: a tampered row cannot
        # turn Ollama external, attach a key to cleartext loopback, or
        # send a bearer over plain HTTP.
        _validate_provider_kind(
            provider.kind, validated, provider.api_key_env or "", bool(provider.external)
        )
    except ValueError as exc:
        raise ProviderError(str(exc) or "provider_ssrf_blocked") from None
    external = bool(provider.external) or validated.external
    cost = _provider_cost(provider, external)
    if cost is None:
        raise ProviderError("unknown_provider_cost")

    key = ""
    if provider.api_key_env:
        if not API_KEY_ENV_RE.fullmatch(provider.api_key_env):
            raise ProviderError("provider_not_configured")
        key = os.environ.get(provider.api_key_env, "")
        if key and (key.strip() != key or any(ord(ch) <= 32 or ord(ch) == 127 for ch in key)):
            raise ProviderError("provider_not_configured")
    if provider.kind == "openai_compatible" and external and not key:
        raise ProviderError("provider_not_configured")
    if not provider.model or any(ord(ch) <= 31 or ord(ch) == 127 for ch in provider.model):
        raise ProviderError("provider_not_configured")

    endpoint = "/api/generate" if provider.kind == "ollama" else "/chat/completions"
    path = f"{validated.path}{endpoint}"
    if provider.kind == "ollama":
        payload = {
            "model": provider.model,
            "prompt": prompt,
            "stream": False,
            "options": {"num_predict": MAX_OUTPUT_TOKENS, "temperature": 0},
        }
    else:
        payload = {
            "model": provider.model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": MAX_OUTPUT_TOKENS,
            "temperature": 0,
        }
    host_header = validated.hostname
    if ":" in host_header and not host_header.startswith("["):
        host_header = f"[{host_header}]"
    default_port = 443 if validated.scheme == "https" else 80
    if validated.port != default_port:
        host_header = f"{host_header}:{validated.port}"
    headers = {
        "Host": host_header,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Accept-Encoding": "identity",
        "Connection": "close",
        "User-Agent": "Agentoria/1",
        **({"Authorization": f"Bearer {key}"} if key else {}),
    }
    if pre_dispatch is not None:
        # Last-moment state recheck after DNS/validation: a run whose
        # cancellation was requested while resolving must never dispatch
        # afterwards. This raises a provably-undispatched error so the
        # reservation is settled/released, never left dangling.
        pre_dispatch()
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        # The step budget ran out during DNS/validation, before the
        # dispatch claim: provably not dispatched, never claimed.
        raise ProviderError("run_deadline_exceeded", outcome="not_dispatched")
    if on_dispatch is not None:
        # Atomic dispatch claim (reserved -> dispatched, only while the
        # run is still running). Losing this claim to cancellation means
        # nothing is sent; winning it means cancellation stays pending
        # until this call settles. The claim is recorded before any
        # request bytes leave, so a crash after it is honestly unknown.
        on_dispatch()
    status, raw, response_headers = _http_transport(validated, path, payload, headers, remaining)
    if 300 <= status < 400:
        # Never follow a provider redirect, and never forward Authorization
        # to a Location chosen by the first endpoint. The provider did
        # answer, so this is a dispatched failure, not "not sent".
        raise ProviderError("provider_redirect_refused", outcome="dispatched_failed")
    if status == 429 or status >= 500:
        raise ProviderError(f"provider_http_{status}", retryable=True, outcome="dispatched_failed")
    if status < 200 or status >= 300:
        raise ProviderError(f"provider_http_{status}", outcome="dispatched_failed")
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ProviderError("malformed_provider_response", outcome="dispatched_failed")
    encoding = response_headers.get("content-encoding", "identity").lower()
    if encoding not in ("", "identity"):
        raise ProviderError("malformed_provider_response", outcome="dispatched_failed")
    content_type = response_headers.get("content-type", "").lower()
    if "text/html" in content_type:
        raise ProviderError("malformed_provider_response", outcome="dispatched_failed")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        raise ProviderError("malformed_provider_response", outcome="dispatched_failed") from None
    if not isinstance(data, dict) or "error" in data:
        raise ProviderError("malformed_provider_response", outcome="dispatched_failed")

    if provider.kind == "ollama":
        if data.get("done_reason") == "length":
            raise ProviderError("provider_truncated", outcome="dispatched_failed")
        text = data.get("response")
        if not isinstance(text, str):
            raise ProviderError("malformed_provider_response", outcome="dispatched_failed")
        eval_count = _valid_usage(data.get("eval_count"))
        prompt_count = _valid_usage(data.get("prompt_eval_count"))
        # Both input and output counts are required to know usage. A
        # missing/zero input count is unknown usage, never a zero cost.
        usage = None
        if eval_count is not None and prompt_count:
            usage = _valid_usage(eval_count + prompt_count)
        result = {"text": text[:8000], "tool": None, "usage_tokens": usage}
    else:
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ProviderError("malformed_provider_response", outcome="dispatched_failed")
        if choices[0].get("finish_reason") in ("length", "content_filter"):
            raise ProviderError("provider_truncated", outcome="dispatched_failed")
        message = choices[0].get("message")
        if not isinstance(message, dict):
            raise ProviderError("malformed_provider_response", outcome="dispatched_failed")
        if message.get("tool_calls"):
            # Real-provider tool calling is not implemented yet; an empty
            # content + tool_calls response must not read as plain success.
            raise ProviderError("tool_calls_unsupported", outcome="dispatched_failed")
        content = message.get("content")
        if isinstance(content, list):
            parts: list[str] = []
            for part in content:
                if not isinstance(part, dict) or part.get("type") != "text":
                    raise ProviderError("malformed_provider_response", outcome="dispatched_failed")
                if not isinstance(part.get("text"), str):
                    raise ProviderError("malformed_provider_response", outcome="dispatched_failed")
                parts.append(part["text"])
            content = "".join(parts)
        if not isinstance(content, str):
            raise ProviderError("malformed_provider_response", outcome="dispatched_failed")
        usage_obj = data.get("usage")
        if usage_obj is not None and not isinstance(usage_obj, dict):
            raise ProviderError("malformed_provider_response", outcome="dispatched_failed")
        usage_obj = usage_obj or {}
        # Input and output counts must both be reported (either naming
        # convention). A bare/zero total, or a missing/zero input count,
        # is unknown usage — the prompt was non-empty, so its cost cannot
        # honestly be recorded as zero.
        input_tokens = _valid_usage(usage_obj.get("prompt_tokens", usage_obj.get("input_tokens")))
        output_tokens = _valid_usage(
            usage_obj.get("completion_tokens", usage_obj.get("output_tokens"))
        )
        total_tokens = _valid_usage(usage_obj.get("total_tokens"))
        usage = None
        if input_tokens and output_tokens is not None:
            usage = _valid_usage(input_tokens + output_tokens)
            if total_tokens is not None and total_tokens != usage:
                raise ProviderError("malformed_provider_response", outcome="dispatched_failed")
        result = {"text": content[:8000], "tool": None, "usage_tokens": usage}

    if (cost > 0 or external) and not result["usage_tokens"]:
        raise ProviderError("usage_unknown", outcome="dispatched_unknown")
    return result


def _validate_result(result: object) -> dict:
    if not isinstance(result, dict):
        raise ProviderError("malformed_provider_response", outcome="dispatched_failed")
    text = result.get("text")
    tool = result.get("tool")
    if not isinstance(text, str) or len(text) > 8000:
        raise ProviderError("malformed_provider_response", outcome="dispatched_failed")
    if tool is not None:
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
            raise ProviderError("malformed_provider_response", outcome="dispatched_failed")
        if not isinstance(tool.get("input", {}), dict):
            raise ProviderError("malformed_provider_response", outcome="dispatched_failed")
    return {
        "text": text,
        "tool": tool,
        "usage_tokens": _valid_usage(result.get("usage_tokens")),
    }


def call_provider(
    provider: ProviderConfig,
    prompt: str,
    timeout: float = 30.0,
    pre_dispatch=None,
    on_dispatch=None,
) -> dict:
    if not math.isfinite(float(timeout)) or float(timeout) <= 0:
        raise ProviderError("run_deadline_exceeded", outcome="not_dispatched")
    timeout = min(float(timeout), 120.0)
    if provider.kind == "mock":
        if provider.base_url or provider.api_key_env or provider.external:
            raise ProviderError("provider_not_configured")
        # The local mock follows the same dispatch lifecycle: a pending
        # cancellation blocks it before "dispatch", and the claim marks
        # the attempt in flight so settlement is uniform.
        if pre_dispatch is not None:
            pre_dispatch()
        if on_dispatch is not None:
            on_dispatch()
        result = _mock_complete(provider, prompt)
    elif provider.kind in ("ollama", "openai_compatible"):
        result = _http_complete(
            provider, prompt, timeout, pre_dispatch=pre_dispatch, on_dispatch=on_dispatch
        )
    else:
        raise ProviderError("provider_not_configured")
    result = _validate_result(result)
    try:
        external = _provider_external(provider)
    except ValueError:
        raise ProviderError("provider_not_configured", dispatched=provider.kind != "mock") from None
    cost = _provider_cost(provider, external)
    if cost is None:
        raise ProviderError("unknown_provider_cost", dispatched=provider.kind != "mock")
    # Zero/missing usage on a paid or external call is unknown cost, not
    # a free call. Only a genuinely local zero-cost provider may settle
    # at a known zero.
    if (cost > 0 or external) and not result["usage_tokens"]:
        raise ProviderError("usage_unknown", outcome="dispatched_unknown")
    return result


def select_providers(
    db: Session, classification: str, provider_name: str | None = None
) -> list[ProviderConfig]:
    """Eligible providers in deterministic cost order.

    An explicit provider is used alone (no silent fallback). By default the
    mock is excluded whenever an eligible real provider exists, so it cannot
    shadow configured providers; it remains the local fallback when it is the
    only eligible provider and can always be selected explicitly.
    """
    rows = db.scalars(select(ProviderConfig).where(ProviderConfig.enabled == 1)).all()
    # A credential bound to two origins is eligible for neither.
    binding_conflicts = _credential_binding_conflicts(list(rows))
    if provider_name:
        rows = [row for row in rows if row.name == provider_name]
        if not rows:
            raise ProviderError("provider_not_available")
    eligible: list[tuple[float, object, ProviderConfig]] = []
    saw_unknown_cost = False
    saw_classification_block = False
    saw_invalid = False
    saw_blocked_real = False
    for provider in rows:
        if provider.api_key_env and provider.api_key_env in binding_conflicts:
            saw_invalid = True
            saw_blocked_real = saw_blocked_real or provider.kind != "mock"
            continue
        try:
            external = _provider_external(provider)
        except ValueError:
            saw_invalid = True
            saw_blocked_real = saw_blocked_real or provider.kind != "mock"
            continue
        if classification == "private" and external:
            saw_classification_block = True
            saw_blocked_real = saw_blocked_real or provider.kind != "mock"
            continue
        cost = _provider_cost(provider, external)
        if cost is None:
            saw_unknown_cost = True
            saw_blocked_real = saw_blocked_real or provider.kind != "mock"
            continue
        eligible.append((cost, provider.created_at, provider))
    if not eligible:
        if provider_name and saw_classification_block:
            raise ProviderError("classification_blocked")
        if saw_unknown_cost:
            raise ProviderError("unknown_provider_cost")
        if provider_name and saw_invalid:
            raise ProviderError("provider_not_configured")
        raise ProviderError("no_provider_for_classification")
    # Deterministic even on cost/created_at ties (SQLite timestamp ties
    # are common): name is the final tie-break.
    eligible.sort(key=lambda item: (item[0], item[1], item[2].name))
    providers = [item[2] for item in eligible]
    if not provider_name and any(p.kind != "mock" for p in providers):
        providers = [p for p in providers if p.kind != "mock"]
    return providers[:MAX_FALLBACK_PROVIDERS]


def gateway_complete(
    db: Session,
    classification: str,
    prompt: str,
    timeout: float = 30.0,
    provider_name: str | None = None,
    before_call=None,
    after_call=None,
    pre_dispatch=None,
    on_dispatch=None,
) -> tuple[ProviderConfig, dict, object]:
    """Route by privacy then cost; retry/fall back only if undispatched.

    ``before_call`` reserves budget and records the attempt before
    dispatch; ``on_dispatch`` atomically claims the attempt as dispatched
    immediately before anything is sent; ``after_call`` settles/records
    every attempt exactly once, including failures and attempts whose
    cancellation was requested in flight. Retry and fallback are only
    ever for provably undispatched failures: repeating a request that
    may already have been sent could silently double a paid call, so a
    dispatched failure (even a retryable 429/5xx) and an unknown outcome
    are terminal for this gateway call.

    ``timeout`` is the whole step's budget (M2): one deadline starts
    here and provider selection, reservation, DNS and every
    retry/fallback attempt are charged against it. The previous
    per-attempt timeout multiplied across the chain (up to
    4 providers x 2 attempts x (DNS + transport)), so one step could
    run ~320s -- past MAX_RUN_SECONDS, past the slot-reclaim bound,
    and into recovery interrupting a live run.
    """
    if not math.isfinite(float(timeout)) or float(timeout) <= 0:
        raise ProviderError("run_deadline_exceeded", outcome="not_dispatched")
    deadline = time.monotonic() + float(timeout)
    providers = select_providers(db, classification, provider_name)
    last: ProviderError | None = None
    for provider in providers:
        for attempt in (1, 2):
            if deadline - time.monotonic() <= 0:
                # Budget exhausted between attempts: every prior
                # attempt was provably undispatched and already
                # settled, and no new reservation is taken.
                raise ProviderError("run_deadline_exceeded", outcome="not_dispatched")
            try:
                reservation = before_call(provider, attempt) if before_call else None
            except ProviderError as exc:
                # Provably undispatched availability failures (provider
                # disabled/misconfigured between selection and dispatch)
                # may fall back; policy/budget/state failures are terminal.
                if exc.error_class in ("provider_not_available", "provider_not_configured"):
                    last = exc
                    break
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                # Reservation taken but the budget ran out before
                # dispatch: settle it as provably undispatched.
                exc = ProviderError("run_deadline_exceeded", outcome="not_dispatched")
                if after_call:
                    after_call(provider, reservation, None, exc)
                raise exc
            claimed = {"value": False}

            def _claim(provider=provider, reservation=reservation, claimed=claimed) -> None:
                if on_dispatch is not None:
                    on_dispatch(provider, reservation)
                claimed["value"] = True

            try:
                result = call_provider(
                    provider,
                    prompt,
                    remaining,
                    pre_dispatch=pre_dispatch,
                    on_dispatch=_claim,
                )
            except ProviderError as exc:
                if after_call:
                    after_call(provider, reservation, None, exc)
                last = exc
                if exc.outcome != "not_dispatched":
                    raise
                if deadline - time.monotonic() <= 0:
                    # The attempt consumed the rest of the step
                    # budget: deadline is the terminal error, not
                    # the last undispatched provider failure.
                    raise ProviderError("run_deadline_exceeded", outcome="not_dispatched") from None
                if exc.retryable and attempt == 1:
                    continue
                if exc.error_class not in (
                    "provider_not_available",
                    "provider_dns_failed",
                    "provider_unavailable",
                ):
                    raise
                break
            except _RunCancelled:
                # Settlement already happened inside after_call (or no
                # reservation existed); never retry/fall back past a
                # cancellation.
                raise
            except Exception:
                # An unexpected transport/code failure must still settle
                # the reservation honestly: unknown if the dispatch claim
                # was taken, provably undispatched otherwise.
                exc = ProviderError(
                    "provider_internal_error",
                    outcome="dispatched_unknown" if claimed["value"] else "not_dispatched",
                )
                if after_call:
                    after_call(provider, reservation, None, exc)
                raise exc from None
            settlement = after_call(provider, reservation, result, None) if after_call else None
            return provider, result, settlement
    raise last or ProviderError("gateway_failed")


# ---- Context ----------------------------------------------------------------


def build_context(db: Session, task_id: str | None, input_text: str) -> str:
    parts = [f"Request: {redact(input_text)[:2000]}"]
    if task_id:
        task = db.get(Task, task_id)
        if task:
            project = db.get(Project, task.project_id)
            parts.append(
                f"Task: {redact(task.title)[:300]} status={redact(task.status)[:50]} "
                f"priority={redact(task.priority)[:50]} "
                f"project={redact(project.name)[:200] if project else '?'}"
            )
            parts.append(f"Description: {redact(task.description)[:1000]}")
    return "\n".join(parts)[:4000]


def build_prompt(system_prompt: str, context: str, history: list[str]) -> str:
    """Preserve the system prompt, original context, and latest history."""
    head = f"System: {redact(system_prompt)[:1000]}\nContext:\n{context}"
    if not history:
        return head[:MAX_PROMPT_CHARS]
    history_text = "\n".join(redact(item)[:2000] for item in history)
    prompt = f"{head}\nHistory:\n{history_text}\nContinue the task."
    if len(prompt) <= MAX_PROMPT_CHARS:
        return prompt
    suffix = "\nContinue the task."
    available = (
        MAX_PROMPT_CHARS
        - len(head)
        - len("\nHistory:\n[earlier history truncated]\n")
        - len(suffix)
    )
    tail = history_text[-max(available, 0) :] if available > 0 else ""
    return f"{head}\nHistory:\n[earlier history truncated]\n{tail}{suffix}"[:MAX_PROMPT_CHARS]


def run_out(r: AgentRun, pending_approval_id: str | None = None) -> dict:
    return {
        "id": r.id,
        "agent_id": r.agent_id,
        "task_id": r.task_id,
        "status": r.status,
        "classification": r.classification,
        "provider": redact(r.provider_name)[:100],
        "model": redact(r.model)[:100],
        "output_text": redact(r.output_text)[:8000],
        "steps_used": r.steps_used,
        "cost_reserved": r.cost_reserved,
        "cost_actual": r.cost_actual,
        # Cancellation requested while an attempt is in flight: the run
        # is not terminal and its cost is not final yet.
        "cancellation_pending": r.status == CANCELLING_STATUS,
        # Cost is only claimed complete for a finished run with a known
        # actual and no retained reservation/exposure. A cancelled run
        # with a possibly-billed unsettled attempt reports False, never
        # a silent zero.
        "cost_complete": (
            r.status in TERMINAL_STATUSES | {"interrupted"}
            and r.cost_actual is not None
            and not (r.cost_reserved or 0)
        ),
        "error_class": r.error_class,
        "pending_approval_id": pending_approval_id,
        "created_at": r.created_at.isoformat(),
    }


# ---- Request schemas ---------------------------------------------------------


def _strip_required(value: object) -> object:
    if isinstance(value, str):
        value = value.strip()
        if not value:
            raise ValueError("blank")
    return value


def _strip_optional(value: object) -> object:
    if isinstance(value, str):
        value = value.strip()
        if not value:
            raise ValueError("blank")
    return value


class AgentIn(Strict):
    role: str = Field(pattern="^(" + "|".join(ROLES) + ")$")
    max_steps: int = Field(default=8, ge=1, le=MAX_STEPS)
    budget_units: float = Field(default=100.0, gt=0, le=MAX_BUDGET_UNITS)

    @field_validator("budget_units")
    @classmethod
    def _finite_budget(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("budget_not_finite")
        return value


class ProviderIn(Strict):
    name: str = Field(min_length=1, max_length=100)
    kind: str = Field(pattern="^(mock|ollama|openai_compatible)$")
    model: str = Field(min_length=1, max_length=100)
    base_url: str = Field(default="", max_length=300)
    api_key_env: str = Field(default="", pattern=r"^$|^AGENTORIA_PROVIDER_[A-Z0-9_]{2,80}$")
    external: bool = False
    cost_per_1k: float | None = Field(default=None, ge=0, le=MAX_COST_PER_1K)

    @field_validator("name", "model", "base_url", mode="before")
    @classmethod
    def _strip_fields(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("name", "model")
    @classmethod
    def _nonblank(cls, value: str) -> str:
        if not value or any(ord(ch) <= 31 or ord(ch) == 127 for ch in value):
            raise ValueError("blank_or_control")
        return value

    @field_validator("cost_per_1k")
    @classmethod
    def _finite_cost(cls, value: float | None) -> float | None:
        if value is not None and not math.isfinite(value):
            raise ValueError("cost_not_finite")
        return value


class RunIn(Strict):
    role: str = Field(pattern="^(" + "|".join(ROLES) + ")$")
    task_id: str | None = Field(default=None, max_length=100)
    input_text: str = Field(min_length=1, max_length=4000)
    classification: str | None = Field(default=None, pattern="^(public|internal|private)$")
    provider_name: str | None = Field(default=None, max_length=100)
    approval_id: str | None = Field(default=None, max_length=100)
    idempotency_key: str | None = Field(default=None, max_length=100)

    @field_validator("input_text", mode="before")
    @classmethod
    def _input_nonblank(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            raise ValueError("blank")
        return value

    @field_validator("task_id", "provider_name", "approval_id", "idempotency_key", mode="before")
    @classmethod
    def _optional_nonblank(cls, value: object) -> object:
        return _strip_optional(value)


class ResumeIn(Strict):
    approval_id: str = Field(min_length=1, max_length=100)

    @field_validator("approval_id", mode="before")
    @classmethod
    def _approval_nonblank(cls, value: object) -> object:
        return _strip_required(value)


class ApprovalDecisionIn(Strict):
    reason: str = Field(default="", max_length=1000)


# ---- Effective governance ----------------------------------------------------


@dataclass(frozen=True)
class EffectiveAgent:
    id: str
    role: str
    system_prompt: str
    allowed_tools: tuple[str, ...]
    max_steps: int
    budget_units: float
    enabled: bool


def effective_agent(agent: AgentProfile) -> EffectiveAgent:
    """Re-enforce canonical role tools/prompt and global caps at runtime.

    Stored profile rows are configuration, not authority: a tampered row
    cannot grant the reviewer a write tool or raise step/budget caps.
    """
    cfg = ROLES[agent.role]
    stored_tools = agent.allowed_tools if isinstance(agent.allowed_tools, list) else []
    allowed = tuple(tool for tool in cfg["tools"] if tool in stored_tools)
    try:
        max_steps = int(agent.max_steps)
    except (TypeError, ValueError):
        max_steps = 1
    max_steps = min(max(max_steps, 1), MAX_STEPS)
    try:
        budget = float(agent.budget_units)
    except (TypeError, ValueError):
        budget = 0.0
    if not math.isfinite(budget) or budget <= 0:
        budget = 0.0
    budget = min(budget, MAX_BUDGET_UNITS)
    return EffectiveAgent(
        id=agent.id,
        role=agent.role,
        system_prompt=cfg["prompt"],
        allowed_tools=allowed,
        max_steps=max_steps,
        budget_units=budget,
        enabled=bool(agent.enabled) and budget > 0,
    )


def seed_defaults(db: Session) -> None:
    for role, cfg in ROLES.items():
        agent = db.scalar(select(AgentProfile).where(AgentProfile.role == role))
        if not agent:
            db.add(AgentProfile(role=role, system_prompt=cfg["prompt"], allowed_tools=cfg["tools"]))
        else:
            # Repair authority-bearing drift; preserve owner enable/disable
            # and in-cap numeric configuration.
            agent.system_prompt = cfg["prompt"]
            stored = agent.allowed_tools if isinstance(agent.allowed_tools, list) else []
            # Only non-canonical tools are repaired away. A deliberately
            # emptied tool list is owner configuration and stays empty
            # across restarts; seeding must not re-grant tools.
            agent.allowed_tools = [tool for tool in cfg["tools"] if tool in stored]
            try:
                stored_steps = int(agent.max_steps or 1)
            except (TypeError, ValueError):
                stored_steps = 1
            agent.max_steps = min(max(stored_steps, 1), MAX_STEPS)
            try:
                stored_budget = float(agent.budget_units or 0)
            except (TypeError, ValueError):
                stored_budget = 0.0
            if not math.isfinite(stored_budget) or stored_budget <= 0:
                stored_budget = 100.0
            agent.budget_units = min(stored_budget, MAX_BUDGET_UNITS)
    mock = db.scalar(select(ProviderConfig).where(ProviderConfig.name == "mock-local"))
    if not mock:
        db.add(
            ProviderConfig(
                name="mock-local", kind="mock", model="mock-1", external=0, cost_per_1k=0.0
            )
        )
    else:
        # Preserve a deliberate owner disable across restarts.
        mock.kind = "mock"
        mock.model = "mock-1"
        mock.base_url = ""
        mock.api_key_env = ""
        mock.external = 0
        mock.cost_per_1k = 0.0
    db.commit()


def _normalize_tool_input(name: str, tool_input: object) -> dict:
    if not isinstance(tool_input, dict):
        raise ProviderError("tool_input_invalid", dispatched=True)
    if name == "echo":
        if set(tool_input) != {"text"} or not isinstance(tool_input["text"], str):
            raise ProviderError("tool_input_invalid", dispatched=True)
        return {"text": redact(tool_input["text"])[:500]}
    if name == "task_read":
        if tool_input:
            raise ProviderError("tool_input_invalid", dispatched=True)
        return {}
    if name == "artifact_write":
        if set(tool_input) != {"name", "text"}:
            raise ProviderError("tool_input_invalid", dispatched=True)
        filename = tool_input["name"]
        text = tool_input["text"]
        if (
            not isinstance(filename, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", filename)
            or ".." in filename
            or not isinstance(text, str)
            or len(text) > 4000
        ):
            raise ProviderError("tool_input_invalid", dispatched=True)
        return {"name": filename, "text": redact(text)[:4000]}
    raise ProviderError("tool_not_allowed", dispatched=True)


def _approval_action(tool: str, input_hash: str) -> str:
    return f"agent.tool.{tool}.{input_hash}"


def _redact_detail_preserving_input(detail: dict) -> dict:
    """Redact a step detail without truncating its bound tool input.

    ``redact_value`` caps strings at 2000 chars; an artifact_write input
    may legitimately be 4000. Truncating the stored approval input made
    its hash unverifiable on decide/resume and bricked the run. The input
    was already normalized/redacted before hashing, so it is preserved
    whole (re-redacted, capped at the tool's own 4000-char limit) and the
    stored hash revalidates against exactly what the owner approved.
    """
    safe = redact_value(detail)
    if not isinstance(safe, dict):
        return {}
    tool_input = detail.get("input")
    if isinstance(tool_input, dict):
        preserved: dict[str, object] = {}
        for key, item in tool_input.items():
            if isinstance(item, str):
                preserved[str(key)[:100]] = redact(item)[:4000]
            else:
                preserved[str(key)[:100]] = redact_value(item)
        safe["input"] = preserved
    return safe


def register_agents(app, factory, auth, get_db) -> None:
    with factory() as db:
        seed_defaults(db)

    def _cas_run(
        db: Session,
        run_id: str,
        statuses: tuple[str, ...],
        values: dict,
        expected_version: int | None = None,
    ) -> bool:
        conditions = [AgentRun.id == run_id, AgentRun.status.in_(statuses)]
        if expected_version is not None:
            conditions.append(AgentRun.version == expected_version)
        result = db.execute(
            update(AgentRun)
            .execution_options(synchronize_session=False)
            .where(*conditions)
            .values(**values, version=AgentRun.version + 1)
        )
        return result.rowcount == 1

    def _refresh(db: Session, run_id: str) -> AgentRun:
        db.expire_all()
        run = db.get(AgentRun, run_id)
        if run is None:
            raise ProviderError("run_not_found")
        return run

    def _next_step_number(db: Session, run_id: str) -> int:
        current = db.scalar(
            select(func.max(AgentStep.step_number)).where(AgentStep.run_id == run_id)
        )
        return int(current or 0) + 1

    def _in_flight_steps(db: Session, run_id: str) -> list[AgentStep]:
        """Model attempts holding a reservation: reserved (provably not
        dispatched yet -- the claim has not been taken) or dispatched
        (claim taken, outcome still pending)."""
        return list(
            db.scalars(
                select(AgentStep)
                .where(
                    AgentStep.run_id == run_id,
                    AgentStep.kind == "model",
                    AgentStep.status.in_(("reserved", "dispatched")),
                )
                .order_by(AgentStep.step_number)
            ).all()
        )

    def _latest_dispatch_state(db: Session, run_id: str) -> str:
        step = db.scalar(
            select(AgentStep)
            .where(AgentStep.run_id == run_id, AgentStep.kind == "model")
            .order_by(AgentStep.step_number.desc())
        )
        if step and isinstance(step.detail, dict):
            value = step.detail.get("dispatch_state")
            if isinstance(value, str) and value:
                return value
        return "not_dispatched"

    def _finalize_cancelled(db: Session, state: dict, error_class: str = "") -> dict:
        """Move ``cancelling`` to terminal ``cancelled`` after settlement.

        Accounting is preserved exactly as settled: a known cost stays
        known, an unsettled possibly-billed attempt (defensive path --
        the executor normally settles before finalizing) keeps its
        reservation and forces ``cost_actual=None`` so the cancelled run
        never claims the external request was free or never happened.
        Idempotent and CAS-guarded against concurrent cancel/recovery.
        """
        run_id = state["run_id"]
        for _ in range(8):
            run = _refresh(db, run_id)
            if run.status == "cancelled":
                return run_out(run)
            if run.status != CANCELLING_STATUS:
                return run_out(run, _pending_approval_id(db, run_id))
            unsettled = _in_flight_steps(db, run_id)
            values: dict = {
                "status": "cancelled",
                "ended_at": now(),
                "steps_used": state.get("model_steps_used", run.steps_used),
            }
            if unsettled:
                exposure = sum(
                    float(step.detail.get("reserved") or 0.0)
                    for step in unsettled
                    if isinstance(step.detail, dict)
                    and isinstance(step.detail.get("reserved"), (int, float))
                    and not isinstance(step.detail.get("reserved"), bool)
                )
                values["cost_actual"] = None
                values["cost_reserved"] = max(float(run.cost_reserved or 0.0), exposure)
            if not _cas_run(db, run_id, (CANCELLING_STATUS,), values, expected_version=run.version):
                db.rollback()
                continue
            final = _refresh(db, run_id)
            _audit(
                db,
                "AgentRunCancelled",
                "agent_run",
                run_id,
                state.get("actor", "owner"),
                {
                    "dispatch_state": _latest_dispatch_state(db, run_id),
                    "unsettled_step_ids": [step.id for step in unsettled],
                    "cost_reserved": final.cost_reserved,
                    "cost_actual": final.cost_actual,
                    "cost_complete": run_out(final)["cost_complete"],
                    **({"error_class": error_class} if error_class else {}),
                },
            )
            db.commit()
            return run_out(_refresh(db, run_id))
        return run_out(_refresh(db, run_id))

    def _pending_approval_id(db: Session, run_id: str) -> str | None:
        step = db.scalar(
            select(AgentStep)
            .where(
                AgentStep.run_id == run_id,
                AgentStep.kind == "tool",
                AgentStep.status.in_(("awaiting_approval", "approved_approval")),
            )
            .order_by(AgentStep.step_number.desc())
        )
        if step and isinstance(step.detail, dict):
            value = step.detail.get("approval_id")
            return value if isinstance(value, str) else None
        return None

    # Global execution cap: an atomic database slot claim (primary-key
    # insert, valid across processes) plus a count of queued/running
    # runs so crashed/fabricated rows also occupy capacity. The old
    # check-then-insert count + per-process semaphore let two processes
    # both observe spare capacity and overshoot the cap.
    def _acquire_execution_slot(db: Session, exclude_run_id: str | None = None) -> str:
        query = (
            select(func.count())
            .select_from(AgentRun)
            .where(AgentRun.status.in_(("queued", "running", CANCELLING_STATUS)))
        )
        if exclude_run_id:
            query = query.where(AgentRun.id != exclude_run_id)
        if int(db.scalar(query) or 0) >= MAX_CONCURRENT_AGENT_RUNS:
            raise HTTPException(429, "agent_run_concurrency_limit")
        # Reclaim slots whose holder crashed without releasing.
        db.execute(
            delete(ExecutionSlot).where(
                ExecutionSlot.acquired_at < now() - timedelta(seconds=STALE_RUN_SECONDS)
            )
        )
        token = uid()
        for slot_id in range(1, MAX_CONCURRENT_AGENT_RUNS + 1):
            claimed = db.execute(
                sqlite_insert(ExecutionSlot)
                .values(slot_id=slot_id, token=token, acquired_at=now())
                .on_conflict_do_nothing(index_elements=["slot_id"])
            )
            if claimed.rowcount == 1:
                db.commit()
                return token
        db.rollback()
        raise HTTPException(429, "agent_run_concurrency_limit")

    def _release_execution_slot(db: Session, token: str) -> None:
        try:
            db.execute(delete(ExecutionSlot).where(ExecutionSlot.token == token))
            db.commit()
        except Exception:
            db.rollback()

    def _run_creator(db: Session, run_id: str) -> str | None:
        created = db.scalar(
            select(Audit)
            .where(
                Audit.event_type == "AgentRunCreated",
                Audit.entity_type == "agent_run",
                Audit.entity_id == run_id,
            )
            .order_by(Audit.seq.asc())
        )
        return created.actor if created else None

    def _require_run_access(db: Session, run: AgentRun, actor: str) -> None:
        """The service may only touch its own runs; the owner may touch all.

        A run with no creation audit has no proven service ownership and
        is owner-only.
        """
        if actor != "owner" and _run_creator(db, run.id) != actor:
            raise HTTPException(403, "owner_required")

    def _providers_may_spend_external(
        db: Session, classification: str, provider_name: str | None
    ) -> bool:
        """True if routing could dispatch to an external provider.

        Includes fallback providers, not just the first choice. When no
        provider is currently eligible nothing can be dispatched, so this
        is False and the run fails through the normal gateway path.
        """
        try:
            providers = select_providers(db, classification, provider_name)
        except ProviderError:
            return False
        for provider in providers:
            try:
                if _provider_external(provider):
                    return True
            except ValueError:
                return True
        return False

    def _require_external_spend_owner(
        db: Session, actor: str, classification: str, provider_name: str | None
    ) -> None:
        if actor != "owner" and _providers_may_spend_external(db, classification, provider_name):
            raise HTTPException(403, "owner_required_for_external_provider")

    def _run_may_spend_external(db: Session, run: AgentRun) -> bool:
        if run.provider_name:
            provider = db.scalar(
                select(ProviderConfig).where(ProviderConfig.name == run.provider_name)
            )
            if provider is not None:
                try:
                    return _provider_external(provider)
                except ValueError:
                    return True
            return True
        if (run.cost_reserved or 0) > 0 or (run.cost_actual or 0) > 0:
            return True
        # Not yet routed: anything not pinned private could go external.
        return run.classification != "private"

    # -- Agents / providers governance -------------------------------------

    @app.get("/api/v1/agents", dependencies=[Depends(auth)])
    def list_agents(db: Session = Depends(get_db)):
        rows = db.scalars(select(AgentProfile).order_by(AgentProfile.role)).all()
        items = []
        for row in rows:
            if row.role not in ROLES:
                continue
            agent = effective_agent(row)
            items.append(
                {
                    "id": agent.id,
                    "role": agent.role,
                    "allowed_tools": list(agent.allowed_tools),
                    "max_steps": agent.max_steps,
                    "budget_units": agent.budget_units,
                    "enabled": agent.enabled,
                }
            )
        return {"items": items}

    @app.post("/api/v1/agents", status_code=201)
    def upsert_agent(body: AgentIn, actor: str = Depends(auth), db: Session = Depends(get_db)):
        if actor != "owner":
            raise HTTPException(403, "owner_required")
        cfg = ROLES[body.role]
        agent = db.scalar(select(AgentProfile).where(AgentProfile.role == body.role))
        try:
            if agent:
                stored_tools = agent.allowed_tools if isinstance(agent.allowed_tools, list) else []
                result = db.execute(
                    update(AgentProfile)
                    .execution_options(synchronize_session=False)
                    .where(AgentProfile.id == agent.id)
                    .values(
                        system_prompt=cfg["prompt"],
                        # Preserve the owner's tool selection (incl. empty);
                        # only non-canonical tools are dropped.
                        allowed_tools=[tool for tool in cfg["tools"] if tool in stored_tools],
                        max_steps=body.max_steps,
                        budget_units=body.budget_units,
                        # Updating configuration must not silently re-enable
                        # an agent the owner disabled; enable is explicit.
                    )
                )
                if result.rowcount != 1:
                    db.rollback()
                    raise HTTPException(409, "agent_state_conflict")
                agent_id = agent.id
            else:
                agent = AgentProfile(
                    role=body.role,
                    system_prompt=cfg["prompt"],
                    allowed_tools=cfg["tools"],
                    max_steps=body.max_steps,
                    budget_units=body.budget_units,
                    enabled=1,
                )
                db.add(agent)
                db.flush()
                agent_id = agent.id
            _audit(
                db,
                "AgentProfileUpdated",
                "agent_profile",
                agent_id,
                actor,
                {"role": body.role, "max_steps": body.max_steps, "budget_units": body.budget_units},
            )
            db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(409, "agent_exists") from None
        db.expire_all()
        effective = effective_agent(db.get(AgentProfile, agent_id))
        return {
            "id": effective.id,
            "role": effective.role,
            "allowed_tools": list(effective.allowed_tools),
            "max_steps": effective.max_steps,
            "budget_units": effective.budget_units,
            "enabled": effective.enabled,
        }

    @app.post("/api/v1/agents/{role}/disable")
    def disable_agent(role: str, actor: str = Depends(auth), db: Session = Depends(get_db)):
        return _set_agent_enabled(role, False, actor, db)

    @app.post("/api/v1/agents/{role}/enable")
    def enable_agent(role: str, actor: str = Depends(auth), db: Session = Depends(get_db)):
        return _set_agent_enabled(role, True, actor, db)

    def _set_agent_enabled(role: str, enabled: bool, actor: str, db: Session):
        if actor != "owner":
            raise HTTPException(403, "owner_required")
        if role not in ROLES:
            raise HTTPException(404, "agent_not_found")
        agent = db.scalar(select(AgentProfile).where(AgentProfile.role == role))
        if not agent:
            raise HTTPException(404, "agent_not_found")
        result = db.execute(
            update(AgentProfile)
            .execution_options(synchronize_session=False)
            .where(AgentProfile.id == agent.id, AgentProfile.enabled != int(enabled))
            .values(enabled=int(enabled))
        )
        if result.rowcount:
            _audit(
                db,
                "AgentProfileEnabled" if enabled else "AgentProfileDisabled",
                "agent_profile",
                agent.id,
                actor,
                {"role": role},
            )
        db.commit()
        db.expire_all()
        effective = effective_agent(db.get(AgentProfile, agent.id))
        return {"id": effective.id, "role": role, "enabled": effective.enabled}

    @app.get("/api/v1/providers", dependencies=[Depends(auth)])
    def list_providers(db: Session = Depends(get_db)):
        rows = db.scalars(select(ProviderConfig).order_by(ProviderConfig.created_at)).all()
        items = []
        for provider in rows:
            try:
                external = _provider_external(provider)
            except ValueError:
                external = True
            items.append(
                {
                    "id": provider.id,
                    "name": redact(provider.name)[:100],
                    "kind": provider.kind,
                    "model": redact(provider.model)[:100],
                    "base_url": redact(provider.base_url)[:300],
                    "external": external,
                    "cost_per_1k": _provider_cost(provider, external),
                    "enabled": bool(provider.enabled),
                    "key_configured": bool(
                        provider.api_key_env
                        and API_KEY_ENV_RE.fullmatch(provider.api_key_env)
                        and os.environ.get(provider.api_key_env)
                    ),
                }
            )
        return {"items": items}

    @app.post("/api/v1/providers", status_code=201)
    def create_provider(
        body: ProviderIn, actor: str = Depends(auth), db: Session = Depends(get_db)
    ):
        if actor != "owner":
            raise HTTPException(403, "owner_required")
        if db.scalar(select(ProviderConfig).where(ProviderConfig.name == body.name)):
            raise HTTPException(409, "provider_exists")
        if body.kind == "mock":
            if (
                body.base_url
                or body.api_key_env
                or body.external
                or body.cost_per_1k not in (None, 0, 0.0)
            ):
                raise HTTPException(422, "mock_provider_must_be_local")
            external = False
            cost = 0.0
            base_url = ""
        else:
            try:
                validated = _validate_provider_url(body.base_url, resolve=True)
            except ValueError:
                raise HTTPException(422, "base_url_not_allowed") from None
            try:
                # Ollama stays loopback/keyless; no cleartext bearer, ever.
                _validate_provider_kind(body.kind, validated, body.api_key_env, body.external)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            external = bool(body.external or validated.external)
            if external and body.cost_per_1k is None:
                raise HTTPException(422, "provider_cost_required")
            if external and body.kind == "openai_compatible" and not body.api_key_env:
                raise HTTPException(422, "provider_key_env_required")
            if body.api_key_env:
                # Credential host binding: an env-var reference already
                # registered for one origin cannot be re-pointed at
                # another kind/scheme/host/port.
                origin = _provider_origin(body.kind, validated)
                for other in db.scalars(
                    select(ProviderConfig).where(ProviderConfig.api_key_env == body.api_key_env)
                ).all():
                    try:
                        other_validated, _ = _validated_provider(other)
                    except ValueError:
                        raise HTTPException(422, "credential_host_binding_mismatch") from None
                    if _provider_origin(other.kind, other_validated) != origin:
                        raise HTTPException(422, "credential_host_binding_mismatch")
            cost = body.cost_per_1k if body.cost_per_1k is not None else 0.0
            base_url = body.base_url.rstrip("/")
        provider = ProviderConfig(
            name=body.name,
            kind=body.kind,
            model=body.model,
            base_url=base_url,
            api_key_env=body.api_key_env,
            external=int(external),
            cost_per_1k=cost,
            enabled=1,
        )
        try:
            db.add(provider)
            db.flush()
            _audit(
                db,
                "ProviderRegistered",
                "provider",
                provider.id,
                actor,
                {
                    "name": provider.name,
                    "kind": provider.kind,
                    "external": external,
                    "cost_per_1k": cost,
                },
            )
            db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(409, "provider_exists") from None
        return {
            "id": provider.id,
            "name": provider.name,
            "kind": provider.kind,
            "external": external,
            "enabled": True,
        }

    @app.post("/api/v1/providers/{pid}/disable")
    def disable_provider(pid: str, actor: str = Depends(auth), db: Session = Depends(get_db)):
        return _set_provider_enabled(pid, False, actor, db)

    @app.post("/api/v1/providers/{pid}/enable")
    def enable_provider(pid: str, actor: str = Depends(auth), db: Session = Depends(get_db)):
        return _set_provider_enabled(pid, True, actor, db)

    def _set_provider_enabled(pid: str, enabled: bool, actor: str, db: Session):
        if actor != "owner":
            raise HTTPException(403, "owner_required")
        provider = db.get(ProviderConfig, pid)
        if not provider:
            raise HTTPException(404, "provider_not_found")
        if enabled and provider.api_key_env:
            # Enabling must not create a credential bound to two origins.
            others = db.scalars(
                select(ProviderConfig).where(ProviderConfig.enabled == 1, ProviderConfig.id != pid)
            ).all()
            if provider.api_key_env in _credential_binding_conflicts([provider, *others]):
                raise HTTPException(409, "credential_host_binding_mismatch")
        result = db.execute(
            update(ProviderConfig)
            .execution_options(synchronize_session=False)
            .where(ProviderConfig.id == pid, ProviderConfig.enabled != int(enabled))
            .values(enabled=int(enabled))
        )
        if result.rowcount:
            _audit(
                db,
                "ProviderEnabled" if enabled else "ProviderDisabled",
                "provider",
                pid,
                actor,
                {"name": provider.name, "kind": provider.kind},
            )
        db.commit()
        db.expire_all()
        provider = db.get(ProviderConfig, pid)
        return {"id": provider.id, "name": redact(provider.name), "enabled": bool(provider.enabled)}

    # -- Run creation ---------------------------------------------------------

    def _effective_classification(
        actor: str,
        requested: str | None,
        input_text: str,
        task: Task | None,
        project: Project | None,
    ) -> str:
        sensitive = _contains_sensitive(input_text)
        if task:
            sensitive = (
                sensitive
                or _contains_sensitive(task.title)
                or _contains_sensitive(task.description)
            )
        if project:
            sensitive = (
                sensitive
                or _contains_sensitive(project.name)
                or _contains_sensitive(project.description)
            )
        derived = "private" if sensitive else "internal"
        if requested is None:
            return derived
        if requested != "private" and actor != "owner":
            raise HTTPException(403, "classification_owner_required")
        # Even the owner cannot downgrade below the derived floor.
        return max((requested, derived), key=lambda value: CLASSIFICATION_ORDER[value])

    def _request_fingerprint(body: RunIn, actor: str) -> str:
        return _canonical_hash(
            {
                "actor": actor,
                "role": body.role,
                "task_id": body.task_id,
                "input_text": body.input_text,
                "classification": body.classification,
                "provider_name": body.provider_name,
            }
        )

    def _existing_replay(db: Session, body: RunIn, actor: str) -> AgentRun | None:
        if not body.idempotency_key:
            return None
        existing = db.scalar(
            select(AgentRun).where(AgentRun.idempotency_key == body.idempotency_key)
        )
        if not existing:
            return None
        created = db.scalar(
            select(Audit)
            .where(
                Audit.event_type == "AgentRunCreated",
                Audit.entity_type == "agent_run",
                Audit.entity_id == existing.id,
            )
            .order_by(Audit.created_at.desc())
        )
        fingerprint = _request_fingerprint(body, actor)
        stored = created.detail.get("request_fingerprint") if created else None
        if stored != fingerprint:
            raise HTTPException(409, "idempotency_conflict")
        return existing

    @app.post("/api/v1/agent-runs", status_code=201)
    def create_run(body: RunIn, actor: str = Depends(auth), db: Session = Depends(get_db)):
        if body.approval_id:
            # Approvals are created for one concrete run/tool/input and are
            # consumed through resume; a pre-supplied approval cannot bind.
            raise HTTPException(422, "approval_must_be_run_bound")
        if body.classification not in (None, "private") and actor != "owner":
            raise HTTPException(403, "classification_owner_required")
        replay = _existing_replay(db, body, actor)
        if replay:
            return run_out(replay, _pending_approval_id(db, replay.id))

        profile = db.scalar(select(AgentProfile).where(AgentProfile.role == body.role))
        if not profile:
            raise HTTPException(422, "agent_unavailable")
        agent = effective_agent(profile)
        if not agent.enabled:
            raise HTTPException(422, "agent_unavailable")
        task = db.get(Task, body.task_id) if body.task_id else None
        if body.task_id and not task:
            raise HTTPException(404, "task_not_found")
        project = db.get(Project, task.project_id) if task else None
        classification = _effective_classification(
            actor, body.classification, body.input_text, task, project
        )
        if body.provider_name:
            try:
                select_providers(db, classification, body.provider_name)
            except ProviderError as exc:
                raise HTTPException(422, exc.error_class) from None

        # External spend is owner-only: the service may create local runs,
        # but any routing (incl. fallback) that could dispatch externally
        # requires the owner credential, whatever the classification.
        _require_external_spend_owner(db, actor, classification, body.provider_name)
        slot_token = _acquire_execution_slot(db)
        try:
            run = AgentRun(
                agent_id=agent.id,
                task_id=body.task_id,
                classification=classification,
                provider_name=body.provider_name or "",
                input_text=redact(body.input_text)[:4000],
                idempotency_key=body.idempotency_key,
                cost_reserved=0.0,
                cost_actual=0.0,
            )
            try:
                db.add(run)
                db.flush()
                _audit(
                    db,
                    "AgentRunCreated",
                    "agent_run",
                    run.id,
                    actor,
                    {
                        "role": body.role,
                        "classification": classification,
                        "provider_name": body.provider_name or "default",
                        "request_fingerprint": _request_fingerprint(body, actor),
                    },
                )
                db.commit()
            except IntegrityError:
                db.rollback()
                replay = _existing_replay(db, body, actor)
                if replay:
                    return run_out(replay, _pending_approval_id(db, replay.id))
                raise HTTPException(409, "idempotency_conflict") from None

            state = {
                "run_id": run.id,
                "agent": agent,
                "actor": actor,
                "task_id": body.task_id,
                "input_text": run.input_text,
                "classification": classification,
                "provider_name": body.provider_name,
                "context": build_context(db, body.task_id, body.input_text),
                "history": [],
                "actual_total": 0.0,
                "outstanding_reserved": 0.0,
                "version": run.version,
                "model_steps_used": 0,
                "slot_token": slot_token,
                "deadline": time.monotonic() + MAX_RUN_SECONDS,
            }
            return _execute(db, state, start_model_step=1)
        finally:
            _release_execution_slot(db, slot_token)

    # -- Execution ------------------------------------------------------------

    def _record_failure(db: Session, state: dict, exc: ProviderError) -> dict:
        run = _refresh(db, state["run_id"])
        if run.status == "cancelled":
            return run_out(run)
        if run.status == CANCELLING_STATUS:
            # Cancellation was requested in flight and the attempt has
            # settled (after_call ran before this failure surfaced):
            # finalize as cancelled with the settled accounting, never
            # overwrite it as a plain failure.
            return _finalize_cancelled(db, state, error_class=exc.error_class)
        if run.status in TERMINAL_STATUSES:
            return run_out(run, _pending_approval_id(db, run.id))
        changed = _cas_run(
            db,
            run.id,
            ("queued", "running", "awaiting_approval"),
            {
                "status": "failed",
                "error_class": exc.error_class,
                "steps_used": state["model_steps_used"],
                "cost_actual": None if state.get("cost_unknown") else state["actual_total"],
                "cost_reserved": state["outstanding_reserved"],
                "ended_at": now(),
            },
            expected_version=state["version"],
        )
        if not changed:
            db.rollback()
            run = _refresh(db, run.id)
            if run.status == CANCELLING_STATUS:
                return _finalize_cancelled(db, state, error_class=exc.error_class)
            return run_out(run, _pending_approval_id(db, run.id))
        db.add(
            AgentStep(
                run_id=run.id,
                step_number=_next_step_number(db, run.id),
                kind="system",
                name="run_failed",
                status="failed",
                detail={"error_class": exc.error_class},
            )
        )
        _audit(
            db,
            "AgentRunFailed",
            "agent_run",
            run.id,
            state["actor"],
            {"error_class": exc.error_class},
        )
        db.commit()
        return run_out(_refresh(db, run.id))

    def _refresh_agent(db: Session, state: dict) -> EffectiveAgent:
        """Re-enforce enablement, role tools, and caps during a run."""
        current: EffectiveAgent = state["agent"]
        profile = db.get(AgentProfile, current.id)
        if not profile or profile.role != current.role or profile.role not in ROLES:
            raise ProviderError("agent_unavailable")
        agent = effective_agent(profile)
        if not agent.enabled:
            raise ProviderError("agent_unavailable")
        state["agent"] = agent
        return agent

    def _execute(db: Session, state: dict, start_model_step: int) -> dict:
        run = _refresh(db, state["run_id"])
        state["version"] = run.version
        if run.status == "queued":
            if not _cas_run(
                db, run.id, ("queued",), {"status": "running"}, expected_version=run.version
            ):
                db.rollback()
                run = _refresh(db, run.id)
                return run_out(run, _pending_approval_id(db, run.id))
            db.commit()
            run = _refresh(db, run.id)
            state["version"] = run.version
        elif run.status == CANCELLING_STATUS:
            return _finalize_cancelled(db, state)
        elif run.status != "running":
            return run_out(run, _pending_approval_id(db, run.id))

        try:
            model_step = start_model_step
            while True:
                run = _refresh(db, state["run_id"])
                if run.status == "cancelled":
                    return run_out(run)
                if run.status == CANCELLING_STATUS:
                    return _finalize_cancelled(db, state)
                if run.status != "running":
                    return run_out(run, _pending_approval_id(db, run.id))
                agent = _refresh_agent(db, state)
                if model_step > agent.max_steps:
                    break
                if time.monotonic() > state.get("deadline", time.monotonic() + MAX_RUN_SECONDS):
                    # Deadline is checked before reserving/dispatching
                    # this step: provably not dispatched. Prior settled
                    # or unknown accounting is already recorded.
                    raise ProviderError("run_deadline_exceeded", outcome="not_dispatched")
                state["version"] = run.version
                state["current_model_step"] = model_step
                # Slot heartbeat (M2): a live run renews its slot at
                # every step, so reclaim only ever sees crashed
                # holders. Committed immediately to be visible to
                # other processes competing for slots.
                _renew_execution_slot(db, state.get("slot_token"))
                prompt = build_prompt(agent.system_prompt, state["context"], state["history"])

                def before_call(provider: ProviderConfig, attempt: int, prompt=prompt, agent=agent):
                    # Attempt heartbeat too: fallback chains renew
                    # between attempts, not only between steps.
                    _renew_execution_slot(db, state.get("slot_token"))
                    current = _refresh(db, state["run_id"])
                    if current.status in ("cancelled", CANCELLING_STATUS):
                        # No reservation exists for this attempt yet, so
                        # nothing can be dispatched past a cancellation.
                        raise _RunCancelled
                    if current.status != "running":
                        raise ProviderError("run_state_conflict")
                    state["version"] = current.version
                    if not provider.enabled:
                        raise ProviderError("provider_not_available")
                    try:
                        external = _provider_external(provider)
                    except ValueError:
                        raise ProviderError("provider_not_configured") from None
                    # Defense in depth at dispatch: external spend is
                    # owner-only even if routing changed after creation,
                    # and a credential bound to two origins never sends.
                    if external and state["actor"] != "owner":
                        raise ProviderError("owner_required_for_external_provider")
                    if provider.api_key_env and provider.api_key_env in (
                        _credential_binding_conflicts(
                            list(
                                db.scalars(
                                    select(ProviderConfig).where(ProviderConfig.enabled == 1)
                                ).all()
                            )
                        )
                    ):
                        raise ProviderError("credential_host_binding_mismatch")
                    cost = _provider_cost(provider, external)
                    if cost is None:
                        raise ProviderError("unknown_provider_cost")
                    if state["classification"] == "private" and external:
                        raise ProviderError("classification_blocked")
                    reserve_tokens = len(prompt.encode()) + MAX_OUTPUT_TOKENS + 64
                    reserve = (reserve_tokens / 1000.0) * cost
                    if (
                        state["actual_total"] + state["outstanding_reserved"] + reserve
                        > agent.budget_units + EPSILON
                    ):
                        # Record the refused attempt; no provider is dispatched.
                        if _cas_run(
                            db,
                            state["run_id"],
                            ("running",),
                            {"provider_name": provider.name, "model": provider.model},
                            expected_version=state["version"],
                        ):
                            db.add(
                                AgentStep(
                                    run_id=state["run_id"],
                                    step_number=_next_step_number(db, state["run_id"]),
                                    kind="model",
                                    name=redact(provider.name)[:100],
                                    status="failed",
                                    detail={
                                        "model": redact(provider.model)[:100],
                                        "attempt": attempt,
                                        "external": external,
                                        "classification": state["classification"],
                                        "reserved": reserve,
                                        "cost": 0.0,
                                        "cost_kind": "not_dispatched",
                                        "dispatch_state": "not_dispatched",
                                        "error_class": "budget_exceeded",
                                    },
                                )
                            )
                            db.commit()
                            state["version"] = _refresh(db, state["run_id"]).version
                        else:
                            db.rollback()
                        raise ProviderError("budget_exceeded")
                    if not _cas_run(
                        db,
                        state["run_id"],
                        ("running",),
                        {
                            "provider_name": provider.name,
                            "model": provider.model,
                            "cost_reserved": state["outstanding_reserved"] + reserve,
                        },
                        expected_version=state["version"],
                    ):
                        db.rollback()
                        current = _refresh(db, state["run_id"])
                        if current.status in ("cancelled", CANCELLING_STATUS):
                            raise _RunCancelled
                        raise ProviderError("run_state_conflict")
                    step = AgentStep(
                        run_id=state["run_id"],
                        step_number=_next_step_number(db, state["run_id"]),
                        kind="model",
                        name=redact(provider.name)[:100],
                        status="reserved",
                        detail={
                            "model": redact(provider.model)[:100],
                            "attempt": attempt,
                            "external": external,
                            "classification": state["classification"],
                            "reserved": reserve,
                            "reserve_tokens": reserve_tokens,
                            "cost": None,
                            "cost_kind": "reserved",
                            # Reserved means the dispatch claim has not
                            # been taken: provably not dispatched yet.
                            "dispatch_state": "not_dispatched",
                        },
                    )
                    db.add(step)
                    db.flush()
                    step_id = step.id
                    db.commit()
                    state["outstanding_reserved"] += reserve
                    state["version"] = _refresh(db, state["run_id"]).version
                    return {
                        "step_id": step_id,
                        "reserve": reserve,
                        "cost_per_1k": cost,
                        "external": external,
                        "attempt": attempt,
                    }

                def after_call(
                    provider, reservation, result, error, model_step=model_step, agent=agent
                ):
                    """Settle one attempt exactly once, whatever happened.

                    Settlement is keyed by the step's own CAS
                    (``reserved``/``dispatched`` -> final), so a duplicate
                    or late settlement can never re-apply accounting or
                    overwrite another attempt. Run totals are derived
                    from the freshly read run row plus this attempt's
                    delta inside the same transaction, retrying on a
                    version race with a concurrent cancellation -- so a
                    response that arrives after cancellation was
                    requested still settles to its exact known cost (or
                    stays explicitly unknown with its reservation
                    retained) before the run is finalized as cancelled.
                    """
                    if reservation is None:
                        return None
                    reserve = float(reservation["reserve"])
                    cost_per_1k = float(reservation["cost_per_1k"])
                    budget_exceeded = False
                    usage_unknown = False
                    detail: dict = {}
                    if error is not None:
                        dispatch_state = error.outcome
                        if dispatch_state == "not_dispatched":
                            # Proof nothing was sent: release the
                            # reservation, known zero charge.
                            step_cost: float | None = 0.0
                            released = reserve
                            cost_kind = "not_dispatched"
                        else:
                            # Dispatched failure / unknown outcome: the
                            # attempt may be billable and no usage came
                            # back. Keep the reservation in the budget
                            # envelope; total cost stays unknown, never
                            # a silent zero.
                            step_cost = None
                            released = 0.0
                            cost_kind = "reserved_unsettled"
                        detail.update(
                            {
                                "error_class": error.error_class,
                                "cost": step_cost,
                                "cost_kind": cost_kind,
                                "dispatch_state": dispatch_state,
                            }
                        )
                        step_status = "failed"
                    else:
                        usage = result["usage_tokens"]
                        # Zero/missing usage on a paid or external call is
                        # unknown cost, never a settled zero. Only local
                        # zero-cost providers may settle at known zero.
                        usage_unknown = not usage and (
                            cost_per_1k > 0 or bool(reservation.get("external"))
                        )
                        if usage_unknown:
                            dispatch_state = "dispatched_unknown"
                            step_cost = None
                            released = 0.0
                            detail.update(
                                {
                                    "usage_tokens": usage,
                                    "cost": None,
                                    "cost_kind": "reserved_unsettled",
                                    "dispatch_state": dispatch_state,
                                    "error_class": "usage_unknown",
                                    "text": redact(result["text"])[:1000],
                                    "tool": redact_value(result["tool"])
                                    if result["tool"]
                                    else None,
                                }
                            )
                            step_status = "failed"
                        else:
                            dispatch_state = "dispatched_settled"
                            step_cost = (usage / 1000.0) * cost_per_1k if usage else 0.0
                            if step_cost < 0 or not math.isfinite(step_cost):
                                raise ProviderError(
                                    "malformed_provider_response",
                                    outcome="dispatched_failed",
                                )
                            released = reserve
                            budget_exceeded = (
                                state["actual_total"] + step_cost > agent.budget_units + EPSILON
                            )
                            detail.update(
                                {
                                    "usage_tokens": usage,
                                    "cost": step_cost,
                                    "cost_kind": "actual" if usage else "known_zero",
                                    "dispatch_state": dispatch_state,
                                    "text": redact(result["text"])[:1000],
                                    "tool": redact_value(result["tool"])
                                    if result["tool"]
                                    else None,
                                }
                            )
                            if budget_exceeded:
                                detail["error_class"] = "budget_exceeded"
                            step_status = "failed" if budget_exceeded else "completed"
                    unknown = step_cost is None

                    settled = None
                    for _ in range(8):
                        db.expire_all()
                        run = db.get(AgentRun, state["run_id"])
                        step = db.get(AgentStep, reservation["step_id"])
                        if run is None or step is None:
                            db.rollback()
                            raise ProviderError("run_state_conflict", outcome="dispatched_unknown")
                        if step.status not in ("reserved", "dispatched"):
                            # Duplicate/late settlement (e.g. recovery
                            # already interrupted this attempt): accounting
                            # was applied exactly once and stays as
                            # recorded; a late known cost is audited, not
                            # silently merged or used to rewrite history.
                            existing = step.detail if isinstance(step.detail, dict) else {}
                            _audit(
                                db,
                                "AgentModelSettlementIgnored",
                                "agent_run",
                                run.id,
                                state["actor"],
                                {
                                    "step_id": step.id,
                                    "step_status": step.status,
                                    "run_status": run.status,
                                    "dispatch_state": dispatch_state,
                                    "late_cost": step_cost,
                                    "recorded_cost": existing.get("cost"),
                                },
                            )
                            db.commit()
                            state["version"] = _refresh(db, run.id).version
                            if run.status in ("cancelled", CANCELLING_STATUS):
                                raise _RunCancelled
                            return {
                                "cost": existing.get("cost"),
                                "usage_tokens": existing.get("usage_tokens"),
                            }
                        cancellation_requested = run.status in (
                            "cancelled",
                            CANCELLING_STATUS,
                        )
                        final_step_status = (
                            "cancelled" if run.status == "cancelled" else step_status
                        )
                        base_detail = step.detail if isinstance(step.detail, dict) else {}
                        final_detail = {
                            **base_detail,
                            **detail,
                            "cancellation_requested": cancellation_requested,
                            "settled_after_cancellation": cancellation_requested,
                        }
                        new_reserved = max(float(run.cost_reserved or 0.0) - released, 0.0)
                        if unknown or run.cost_actual is None:
                            # Unknown stays unknown: a prior unsettled
                            # attempt is not erased by this settlement,
                            # and this attempt's unknown charge is not
                            # presented as a complete total.
                            new_actual = None
                        else:
                            new_actual = float(run.cost_actual) + float(step_cost or 0.0)
                        step_changed = db.execute(
                            update(AgentStep)
                            .execution_options(synchronize_session=False)
                            .where(
                                AgentStep.id == step.id,
                                AgentStep.status.in_(("reserved", "dispatched")),
                            )
                            .values(
                                status=final_step_status,
                                detail=redact_value(final_detail),
                            )
                        )
                        if step_changed.rowcount != 1:
                            db.rollback()
                            continue
                        if not _cas_run(
                            db,
                            run.id,
                            (run.status,),
                            {
                                "provider_name": provider.name,
                                "model": provider.model,
                                "steps_used": model_step,
                                "cost_reserved": new_reserved,
                                "cost_actual": new_actual,
                            },
                            expected_version=run.version,
                        ):
                            # Concurrent cancellation/settlement bumped
                            # the version; roll the step CAS back too and
                            # re-derive from fresh state.
                            db.rollback()
                            continue
                        _audit(
                            db,
                            "AgentModelSettled",
                            "agent_run",
                            run.id,
                            state["actor"],
                            {
                                "step_id": step.id,
                                "provider": provider.name,
                                "dispatch_state": dispatch_state,
                                "cost_kind": detail.get("cost_kind"),
                                "cost": step_cost,
                                "reserved_released": released,
                                "reserved_retained": reserve - released,
                                "cost_reserved": new_reserved,
                                "cost_actual": new_actual,
                                "cancellation_requested": cancellation_requested,
                            },
                        )
                        db.commit()
                        settled = (new_reserved, new_actual, cancellation_requested)
                        break
                    if settled is None:
                        # Settlement could not commit under contention;
                        # the step remains reserved/dispatched and
                        # recovery will record it as unknown -- never
                        # claim it settled.
                        raise ProviderError("settlement_conflict", outcome="dispatched_unknown")
                    new_reserved, new_actual, cancellation_requested = settled
                    state["outstanding_reserved"] = new_reserved
                    if step_cost:
                        state["actual_total"] += step_cost
                    state["cost_unknown"] = new_actual is None
                    state["model_steps_used"] = model_step
                    state["version"] = _refresh(db, state["run_id"]).version
                    if cancellation_requested:
                        # The attempt is settled; discard any result/tool
                        # and let the executor finalize the cancellation.
                        raise _RunCancelled
                    if usage_unknown:
                        raise ProviderError("usage_unknown", outcome="dispatched_unknown")
                    if budget_exceeded:
                        raise ProviderError("budget_exceeded", outcome="dispatched_unknown")
                    return {"cost": detail.get("cost"), "usage_tokens": detail.get("usage_tokens")}

                def pre_dispatch():
                    current = _refresh(db, state["run_id"])
                    if current.status in ("cancelled", CANCELLING_STATUS):
                        # Cancelled during DNS/preparation: provably not
                        # dispatched, so gateway settlement releases the
                        # reservation instead of leaving it dangling.
                        raise ProviderError("run_cancelled", outcome="not_dispatched")
                    if current.status != "running":
                        raise ProviderError("run_state_conflict", outcome="not_dispatched")

                def claim_dispatch(provider, reservation):
                    """Atomically claim ``reserved -> dispatched``.

                    The claim only succeeds while the run is still
                    ``running``; if cancellation won the race, nothing is
                    sent and the attempt settles as not dispatched. If
                    the claim wins, cancellation stays pending until
                    settlement. A second claim never dispatches twice.
                    """
                    if reservation is None:
                        return
                    for _ in range(8):
                        db.expire_all()
                        step = db.get(AgentStep, reservation["step_id"])
                        if step is None:
                            db.rollback()
                            raise ProviderError("run_state_conflict", outcome="not_dispatched")
                        if step.status == "dispatched":
                            db.rollback()
                            raise ProviderError(
                                "dispatch_already_claimed", outcome="dispatched_unknown"
                            )
                        if step.status != "reserved":
                            db.rollback()
                            raise ProviderError("run_state_conflict", outcome="not_dispatched")
                        base_detail = step.detail if isinstance(step.detail, dict) else {}
                        changed = db.execute(
                            update(AgentStep)
                            .execution_options(synchronize_session=False)
                            .where(
                                AgentStep.id == step.id,
                                AgentStep.status == "reserved",
                                AgentStep.run_id.in_(
                                    select(AgentRun.id).where(
                                        AgentRun.id == state["run_id"],
                                        AgentRun.status == "running",
                                    )
                                ),
                            )
                            .values(
                                status="dispatched",
                                detail={
                                    **base_detail,
                                    "dispatch_state": "dispatch_in_progress",
                                    "dispatched_at": now().isoformat(),
                                },
                            )
                        )
                        if changed.rowcount == 1:
                            db.commit()
                            reservation["dispatched"] = True
                            state["version"] = _refresh(db, state["run_id"]).version
                            return
                        db.rollback()
                        current = _refresh(db, state["run_id"])
                        if current.status in ("cancelled", CANCELLING_STATUS):
                            raise ProviderError("run_cancelled", outcome="not_dispatched")
                        if current.status != "running":
                            raise ProviderError("run_state_conflict", outcome="not_dispatched")
                    raise ProviderError("run_state_conflict", outcome="not_dispatched")

                remaining = (
                    state.get("deadline", time.monotonic() + MAX_RUN_SECONDS) - time.monotonic()
                )
                if remaining <= 0:
                    raise ProviderError("run_deadline_exceeded", outcome="not_dispatched")
                provider, result, _settlement = gateway_complete(
                    db,
                    state["classification"],
                    prompt,
                    # Step budget is the smaller of the step bound
                    # and the run time left (M2): a step can never
                    # push the run past MAX_RUN_SECONDS.
                    timeout=min(STEP_TIMEOUT_SECONDS, remaining),
                    provider_name=state["provider_name"],
                    before_call=before_call,
                    after_call=after_call,
                    pre_dispatch=pre_dispatch,
                    on_dispatch=claim_dispatch,
                )

                run = _refresh(db, state["run_id"])
                if run.status == "cancelled":
                    return run_out(run)
                if run.status == CANCELLING_STATUS:
                    return _finalize_cancelled(db, state)
                if run.status != "running":
                    return run_out(run, _pending_approval_id(db, run.id))
                state["version"] = run.version

                tool = result.get("tool")
                if not tool:
                    changed = _cas_run(
                        db,
                        run.id,
                        ("running",),
                        {
                            "status": "succeeded",
                            "output_text": redact(result["text"])[:8000],
                            "provider_name": provider.name,
                            "model": provider.model,
                            "steps_used": model_step,
                            "cost_actual": None
                            if state.get("cost_unknown")
                            else state["actual_total"],
                            "cost_reserved": state["outstanding_reserved"],
                            "error_class": "",
                            "ended_at": now(),
                        },
                        expected_version=state["version"],
                    )
                    if not changed:
                        db.rollback()
                        run = _refresh(db, run.id)
                        if run.status == CANCELLING_STATUS:
                            return _finalize_cancelled(db, state)
                        return run_out(run, _pending_approval_id(db, run.id))
                    _audit(
                        db,
                        "AgentRunSucceeded",
                        "agent_run",
                        run.id,
                        state["actor"],
                        {"provider": provider.name, "model": provider.model},
                    )
                    db.commit()
                    return run_out(_refresh(db, run.id))

                outcome = _handle_tool(db, state, tool, model_step)
                if outcome is not None:
                    if outcome.get("status") == CANCELLING_STATUS:
                        return _finalize_cancelled(db, state)
                    return outcome
                model_step += 1
            raise ProviderError("max_steps_exceeded", outcome="not_dispatched")
        except _RunCancelled:
            run = _refresh(db, state["run_id"])
            if run.status == CANCELLING_STATUS:
                return _finalize_cancelled(db, state)
            return run_out(run)
        except ProviderError as exc:
            return _record_failure(db, state, exc)

    def _handle_tool(db: Session, state: dict, tool: dict, model_step: int) -> dict | None:
        agent = _refresh_agent(db, state)
        name = tool.get("name", "")
        try:
            if name not in TOOL_PERMISSIONS or name not in agent.allowed_tools:
                raise ProviderError("tool_not_allowed", dispatched=True)
            tool_input = _normalize_tool_input(name, tool.get("input", {}))
        except ProviderError as exc:
            _record_tool_step(
                db, state, name or "unknown", "failed", {"error_class": exc.error_class}
            )
            raise

        if model_step >= agent.max_steps:
            # No model step remains to consume a tool result; requesting
            # approval (or executing) here would spend the single-use
            # approval on a run that can never synthesize an outcome.
            _record_tool_step(db, state, name, "failed", {"error_class": "max_steps_exceeded"})
            raise ProviderError("max_steps_exceeded", dispatched=True)
        input_hash = _canonical_hash({"tool": name, "input": tool_input})
        state["history"].append(
            f"Assistant tool call: {name} input={json.dumps(redact_value(tool_input), sort_keys=True)}"
        )
        if TOOL_PERMISSIONS[name] == "approval":
            return _await_approval(db, state, name, tool_input, input_hash, model_step)

        output = _run_tool(db, name, tool_input, state["task_id"])
        safe_output = redact(output)[:1000]
        if not _record_tool_step(
            db,
            state,
            name,
            "completed",
            {"input": tool_input, "input_hash": input_hash, "output": safe_output},
        ):
            run = _refresh(db, state["run_id"])
            return run_out(run, _pending_approval_id(db, run.id))
        state["history"].append(f"Tool result ({name}): {safe_output}")
        return None

    def _record_tool_step(db: Session, state: dict, name: str, status: str, detail: dict) -> bool:
        run = _refresh(db, state["run_id"])
        if run.status != "running":
            return False
        state["version"] = run.version
        if not _cas_run(db, run.id, ("running",), {}, expected_version=state["version"]):
            db.rollback()
            return False
        db.add(
            AgentStep(
                run_id=run.id,
                step_number=_next_step_number(db, run.id),
                kind="tool",
                name=redact(name)[:100],
                status=status,
                detail=_redact_detail_preserving_input(detail),
            )
        )
        db.commit()
        state["version"] = _refresh(db, run.id).version
        return True

    def _await_approval(
        db: Session,
        state: dict,
        name: str,
        tool_input: dict,
        input_hash: str,
        model_step: int,
    ) -> dict:
        run = _refresh(db, state["run_id"])
        if run.status != "running":
            return run_out(run, _pending_approval_id(db, run.id))
        state["version"] = run.version
        action = _approval_action(name, input_hash)
        # Agent tool approvals are deliberately separate from the closed
        # Batch 02 approval actions. The awaiting tool step is the durable,
        # CAS-transitioned approval record for exactly this run/tool/input.
        approval_id = uid()
        expires_at = now() + timedelta(hours=72)
        changed = _cas_run(
            db,
            run.id,
            ("running",),
            {
                "status": "awaiting_approval",
                "steps_used": model_step,
                "cost_actual": None if state.get("cost_unknown") else state["actual_total"],
                "cost_reserved": state["outstanding_reserved"],
            },
            expected_version=state["version"],
        )
        if not changed:
            db.rollback()
            run = _refresh(db, run.id)
            return run_out(run, _pending_approval_id(db, run.id))
        db.add(
            AgentStep(
                id=approval_id,
                run_id=run.id,
                step_number=_next_step_number(db, run.id),
                kind="tool",
                name=name,
                status="awaiting_approval",
                detail=_redact_detail_preserving_input(
                    {
                        "approval_id": approval_id,
                        "action": action,
                        "target_type": "agent_run",
                        "target_id": run.id,
                        "tool": name,
                        "input": tool_input,
                        "input_hash": input_hash,
                        "requested_by": state["actor"],
                        "expires_at": expires_at.isoformat(),
                    }
                ),
            )
        )
        _audit(
            db,
            "AgentRunAwaitingApproval",
            "agent_run",
            run.id,
            state["actor"],
            {"tool": name, "approval_id": approval_id, "input_hash": input_hash},
        )
        _audit(
            db,
            "AgentToolApprovalRequested",
            "agent_tool_approval",
            approval_id,
            "agent-runtime",
            {"action": action, "run_id": run.id, "tool": name, "input_hash": input_hash},
        )
        db.commit()
        return run_out(_refresh(db, run.id), approval_id)

    def _run_tool(db: Session, name: str, tool_input: dict, task_id: str | None) -> str:
        if name == "echo":
            return redact(tool_input["text"])[:500]
        if name == "task_read":
            task = db.get(Task, task_id) if task_id else None
            if not task:
                return "no_task"
            return redact(f"{task.title}:{task.status}")[:500]
        if name == "artifact_write":
            # Recorded as a proposal only in Batch 04; real file writes go
            # through Batch 03 execution workspaces, not the agent loop.
            return f"artifact_proposed:{tool_input['name']}"
        raise ProviderError("tool_not_allowed", dispatched=True)

    def _approval_expiry(detail: dict) -> datetime | None:
        raw = detail.get("expires_at")
        if not isinstance(raw, str):
            return None
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)

    def _validate_approval_step(step: AgentStep, rid: str) -> dict:
        detail = step.detail if isinstance(step.detail, dict) else {}
        tool_name = detail.get("tool")
        tool_input = detail.get("input")
        input_hash = detail.get("input_hash")
        if (
            step.run_id != rid
            or step.kind != "tool"
            or detail.get("approval_id") != step.id
            or detail.get("target_type") != "agent_run"
            or detail.get("target_id") != rid
            or not isinstance(tool_name, str)
            or step.name != tool_name
            or not isinstance(tool_input, dict)
            or not isinstance(input_hash, str)
            or detail.get("action") != _approval_action(tool_name, input_hash)
        ):
            raise HTTPException(409, "approval_binding_mismatch")
        try:
            normalized = _normalize_tool_input(tool_name, tool_input)
        except ProviderError:
            raise HTTPException(409, "approval_binding_mismatch") from None
        if _canonical_hash({"tool": tool_name, "input": normalized}) != input_hash:
            raise HTTPException(409, "approval_binding_mismatch")
        return {**detail, "normalized_input": normalized}

    @app.get("/api/v1/agent-runs/{rid}/approvals/{aid}")
    def read_tool_approval_detail(
        rid: str, aid: str, actor: str = Depends(auth), db: Session = Depends(get_db)
    ):
        """Authoritative exact-action detail for native owner confirmation.

        Owner-only and read-only: the native host fetches this with the
        owner credential it already holds (never exposed to the WebView,
        and this route is not on the WebView proxy allowlist) so the
        confirmation dialog shows the persisted approval step itself --
        exact tool, exact normalized input, input hash, expiry, cost --
        instead of generic run metadata or anything the frontend claims.
        The binding (run, approval, tool, normalized input, hash) is
        revalidated here exactly as decide/resume revalidate it; any
        mismatch is a 409, never a best-effort rendering. This endpoint
        decides nothing: approve/reject/resume keep their own checks.
        """
        if actor != "owner":
            raise HTTPException(403, "owner_required")
        run = db.get(AgentRun, rid)
        if not run:
            raise HTTPException(404, "run_not_found")
        step = db.get(AgentStep, aid)
        if not step or step.run_id != rid:
            raise HTTPException(404, "approval_not_found")
        detail = _validate_approval_step(step, rid)
        requested_by = detail.get("requested_by")
        if not isinstance(requested_by, str) or not requested_by:
            raise HTTPException(409, "approval_binding_mismatch")
        profile = db.get(AgentProfile, run.agent_id)
        if not profile or profile.role not in ROLES:
            raise HTTPException(409, "agent_unavailable")
        expires_at = _approval_expiry(detail)
        if expires_at is None:
            raise HTTPException(409, "approval_binding_mismatch")
        tool_name = detail["tool"]
        normalized_input = detail["normalized_input"]
        if tool_name == "artifact_write":
            explanation = (
                "Execute artifact_write: record an artifact proposal named "
                f"'{normalized_input['name']}' with the exact text shown. "
                "In Batch 04 this tool records a proposal only; it does not "
                "write a file. Approving and then resuming also continues "
                "the agent run with the provider/model shown, which may "
                "incur further cost."
            )
        else:
            explanation = (
                f"Execute {tool_name} with the exact normalized input shown. "
                "Approving and then resuming also continues the agent run "
                "with the provider/model shown, which may incur further cost."
            )
        return {
            "run_id": run.id,
            "approval_id": step.id,
            "agent_role": profile.role,
            "requesting_actor": redact(requested_by)[:100],
            "tool": tool_name,
            "action": detail["action"],
            "normalized_input": normalized_input,
            "input_hash": detail["input_hash"],
            "run_status": run.status,
            "approval_status": step.status,
            "classification": run.classification,
            "target_type": detail["target_type"],
            "target_id": detail["target_id"],
            "task_id": run.task_id,
            "provider": redact(run.provider_name)[:100],
            "model": redact(run.model)[:100],
            "expires_at": expires_at.isoformat(),
            "expired": expires_at <= now(),
            "cost_reserved": run.cost_reserved,
            "cost_actual": run.cost_actual,
            # Unknown actual cost is reported as unknown, never as zero:
            # a possibly-billed attempt may still settle.
            "cost_unknown": run.cost_actual is None,
            "explanation": explanation,
        }

    @app.post("/api/v1/agent-runs/{rid}/approvals/{aid}/approve")
    def approve_tool(
        rid: str,
        aid: str,
        body: ApprovalDecisionIn,
        actor: str = Depends(auth),
        db: Session = Depends(get_db),
    ):
        return _decide_tool_approval(rid, aid, True, body, actor, db)

    @app.post("/api/v1/agent-runs/{rid}/approvals/{aid}/reject")
    def reject_tool(
        rid: str,
        aid: str,
        body: ApprovalDecisionIn,
        actor: str = Depends(auth),
        db: Session = Depends(get_db),
    ):
        return _decide_tool_approval(rid, aid, False, body, actor, db)

    def _decide_tool_approval(
        rid: str, aid: str, approved: bool, body: ApprovalDecisionIn, actor: str, db: Session
    ):
        if actor != "owner":
            raise HTTPException(403, "owner_decision_required")
        run = db.get(AgentRun, rid)
        if not run:
            raise HTTPException(404, "run_not_found")
        if run.status != "awaiting_approval":
            raise HTTPException(409, "run_not_awaiting_approval")
        step = db.get(AgentStep, aid)
        if not step:
            raise HTTPException(404, "approval_not_found")
        detail = _validate_approval_step(step, rid)
        # Single-owner desktop: the owner is the only possible decider, so
        # separation-of-duties against the run creator cannot apply; the
        # recorded requested_by is the truthful run creator for audit.
        expires_at = _approval_expiry(detail)
        if expires_at is None or expires_at <= now():
            raise HTTPException(409, "approval_expired")
        if step.status != "awaiting_approval":
            raise HTTPException(409, "already_decided")
        decision = "approved" if approved else "rejected"
        new_detail = {key: value for key, value in detail.items() if key != "normalized_input"}
        new_detail.update(
            {
                "decided_by": actor,
                "decided_at": now().isoformat(),
                "decision_reason": redact(body.reason)[:1000],
            }
        )
        changed = db.execute(
            update(AgentStep)
            .execution_options(synchronize_session=False)
            .where(
                AgentStep.id == aid,
                AgentStep.run_id == rid,
                AgentStep.status == "awaiting_approval",
                # Expiry re-evaluated inside the CAS (M-04), not only
                # by the Python check above.
                _approval_not_expired_clause(),
                AgentStep.run_id.in_(
                    select(AgentRun.id).where(
                        AgentRun.id == rid, AgentRun.status == "awaiting_approval"
                    )
                ),
            )
            .values(
                status=f"{decision}_approval",
                detail=_redact_detail_preserving_input(new_detail),
            )
        )
        if changed.rowcount != 1:
            db.rollback()
            if expires_at <= now():
                raise HTTPException(409, "approval_expired")
            raise HTTPException(409, "already_decided")
        _audit(
            db,
            "AgentToolApprovalGranted" if approved else "AgentToolApprovalRejected",
            "agent_tool_approval",
            aid,
            actor,
            {
                "run_id": rid,
                "tool": detail["tool"],
                "input_hash": detail["input_hash"],
                "reason": body.reason,
            },
        )
        db.commit()
        return {
            "id": aid,
            "run_id": rid,
            "status": decision,
            "action": detail["action"],
            "tool": detail["tool"],
            "input_hash": detail["input_hash"],
            "expires_at": detail["expires_at"],
        }

    # -- Resume ---------------------------------------------------------------

    @app.post("/api/v1/agent-runs/{rid}/resume")
    def resume_run(
        rid: str, body: ResumeIn, actor: str = Depends(auth), db: Session = Depends(get_db)
    ):
        run = db.get(AgentRun, rid)
        if not run:
            raise HTTPException(404, "run_not_found")
        _require_run_access(db, run, actor)
        if run.status != "awaiting_approval":
            raise HTTPException(409, "run_not_awaiting_approval")
        step = db.get(AgentStep, body.approval_id)
        if not step:
            raise HTTPException(409, "approval_binding_mismatch")
        detail = _validate_approval_step(step, rid)
        tool_name = detail["tool"]

        expires_at = _approval_expiry(detail)
        status_map = {
            "awaiting_approval": "pending",
            "approved_approval": "approved",
            "rejected_approval": "rejected",
            "consumed_approval": "consumed",
            "cancelled_approval": "cancelled",
        }
        approval_status = status_map.get(step.status, "invalid")
        expired = expires_at is None or expires_at <= now()
        if approval_status in ("pending", "approved") and expired:
            approval_status = "expired"
        if approval_status == "pending":
            raise HTTPException(409, "approval_pending")
        if approval_status in ("rejected", "expired"):
            # Terminal approval outcomes always terminate the run, even
            # when its cost is unknown or the agent/provider changed
            # meanwhile. Checking those first deadlocked the run in
            # awaiting_approval forever. Unknown cost stays unknown and
            # the reservation stays in the budget envelope.
            state = {
                "run_id": rid,
                "actor": actor,
                "model_steps_used": run.steps_used,
                "actual_total": float(run.cost_actual or 0.0),
                "outstanding_reserved": float(run.cost_reserved or 0.0),
                "cost_unknown": run.cost_actual is None,
                "version": run.version,
            }
            return _record_failure(db, state, ProviderError(f"approval_{approval_status}"))
        if approval_status != "approved":
            raise HTTPException(409, "approval_not_approved")

        # Continuing a run that may spend externally is owner-only, even
        # if the service created it while routing was still local.
        if actor != "owner" and _run_may_spend_external(db, run):
            raise HTTPException(403, "owner_required_for_external_provider")
        _require_external_spend_owner(db, actor, run.classification, run.provider_name or None)
        profile = db.get(AgentProfile, run.agent_id)
        if not profile or profile.role not in ROLES:
            raise HTTPException(409, "agent_unavailable")
        agent = effective_agent(profile)
        if not agent.enabled or tool_name not in agent.allowed_tools:
            raise HTTPException(409, "tool_not_allowed")
        # Re-derive the classification floor from current task/project
        # content: an edit during the approval wait must not smuggle
        # private content out under the classification stored at create.
        task = db.get(Task, run.task_id) if run.task_id else None
        project = db.get(Project, task.project_id) if task else None
        derived = _effective_classification(actor, None, run.input_text, task, project)
        stored = run.classification if run.classification in CLASSIFICATION_ORDER else "private"
        effective = max((stored, derived), key=lambda v: CLASSIFICATION_ORDER[v])
        if effective != run.classification:
            if not _cas_run(
                db,
                rid,
                ("awaiting_approval",),
                {"classification": effective},
                expected_version=run.version,
            ):
                db.rollback()
                raise HTTPException(409, "run_state_conflict")
            db.commit()
            run = _refresh(db, rid)
        # Unknown prior cost does not deadlock an approved resume: the
        # retained reservation stays in the budget envelope and the total
        # stays honestly unknown (state cost_unknown in _resume_approved).
        try:
            # Do not consume a one-time approval if the provider that must
            # continue the run is currently unavailable.
            select_providers(db, run.classification, run.provider_name or None)
        except ProviderError as exc:
            raise HTTPException(409, exc.error_class) from None
        # Global concurrency cap, checked before the approval is consumed
        # so a refused resume leaves the approval intact.
        slot_token = _acquire_execution_slot(db, exclude_run_id=rid)
        try:
            return _resume_approved(db, run, step, detail, agent, actor, slot_token)
        finally:
            _release_execution_slot(db, slot_token)

    def _resume_approved(db, run, step, detail, agent, actor, slot_token=None):
        rid = run.id
        tool_name = detail["tool"]
        normalized_input = detail["normalized_input"]
        input_hash = detail["input_hash"]
        # Consume the approval step and claim the run in one transaction.
        # Either CAS failing rolls both back, so it can never be replayed.
        consumed_detail = {key: value for key, value in detail.items() if key != "normalized_input"}
        consumed_detail.update({"consumed_by": actor, "consumed_at": now().isoformat()})
        consumed = db.execute(
            update(AgentStep)
            .execution_options(synchronize_session=False)
            .where(
                AgentStep.id == step.id,
                AgentStep.run_id == rid,
                AgentStep.status == "approved_approval",
                # Expiry re-evaluated inside the consume CAS (M-04).
                _approval_not_expired_clause(),
            )
            .values(
                status="consumed_approval", detail=_redact_detail_preserving_input(consumed_detail)
            )
        )
        if consumed.rowcount != 1:
            db.rollback()
            expiry = _approval_expiry(detail)
            if expiry is None or expiry <= now():
                raise HTTPException(409, "approval_expired")
            raise HTTPException(409, "approval_already_consumed")
        if not _cas_run(
            db, rid, ("awaiting_approval",), {"status": "running"}, expected_version=run.version
        ):
            db.rollback()
            raise HTTPException(409, "run_state_conflict")
        _audit(
            db,
            "AgentToolApprovalConsumed",
            "agent_tool_approval",
            step.id,
            actor,
            {"run_id": rid, "tool": tool_name, "input_hash": input_hash},
        )
        _audit(
            db,
            "AgentRunResumed",
            "agent_run",
            rid,
            actor,
            {"approval_id": step.id, "tool": tool_name, "input_hash": input_hash},
        )
        db.commit()

        run = _refresh(db, rid)
        history = _history_from_steps(db, rid)
        history.append(
            f"Assistant tool call: {tool_name} "
            f"input={json.dumps(redact_value(normalized_input), sort_keys=True)}"
        )
        state = {
            "run_id": rid,
            "agent": agent,
            "actor": actor,
            "task_id": run.task_id,
            "input_text": run.input_text,
            "classification": run.classification,
            # Continue with the provider that proposed the approved tool;
            # if it was disabled meanwhile, fail rather than silently fall
            # back to the mock or another provider.
            "provider_name": run.provider_name or None,
            "context": build_context(db, run.task_id, run.input_text),
            "history": history,
            "actual_total": float(run.cost_actual or 0.0),
            "outstanding_reserved": float(run.cost_reserved or 0.0),
            "cost_unknown": run.cost_actual is None,
            "version": run.version,
            "model_steps_used": run.steps_used,
            "slot_token": slot_token,
            "deadline": time.monotonic() + MAX_RUN_SECONDS,
        }
        try:
            output = _run_tool(db, tool_name, normalized_input, run.task_id)
            safe_output = redact(output)[:1000]
            if not _record_tool_step(
                db,
                state,
                tool_name,
                "completed",
                {
                    "approval_id": step.id,
                    "input": normalized_input,
                    "input_hash": input_hash,
                    "output": safe_output,
                },
            ):
                current = _refresh(db, rid)
                if current.status == CANCELLING_STATUS:
                    return _finalize_cancelled(db, state)
                return run_out(current, _pending_approval_id(db, rid))
            state["history"].append(f"Tool result ({tool_name}): {safe_output}")
        except ProviderError as exc:
            return _record_failure(db, state, exc)
        return _execute(db, state, start_model_step=run.steps_used + 1)

    def _history_from_steps(db: Session, run_id: str) -> list[str]:
        steps = db.scalars(
            select(AgentStep)
            .where(AgentStep.run_id == run_id)
            .order_by(AgentStep.step_number, AgentStep.created_at)
        ).all()
        history: list[str] = []
        for step in steps:
            detail = step.detail if isinstance(step.detail, dict) else {}
            if step.kind == "model" and step.status == "completed":
                if detail.get("tool"):
                    history.append(f"Assistant tool call: {redact_value(detail['tool'])}")
                elif detail.get("text"):
                    history.append(f"Assistant: {redact(detail['text'])[:1000]}")
            elif step.kind == "tool" and step.status == "completed":
                history.append(
                    f"Tool result ({redact(step.name)}): {redact(detail.get('output', ''))[:1000]}"
                )
        return history

    # -- Read / cancel / recover ---------------------------------------------

    @app.get("/api/v1/agent-runs")
    def list_runs(
        status: str | None = None,
        limit: int = Query(50, ge=1, le=100),
        actor: str = Depends(auth),
        db: Session = Depends(get_db),
    ):
        query = select(AgentRun)
        if status:
            query = query.where(AgentRun.status == status)
        if actor != "owner":
            # The service lists only its own runs, never the owner's;
            # scoped in SQL via the creation audit, not in Python.
            own = select(Audit.entity_id).where(
                Audit.event_type == "AgentRunCreated",
                Audit.entity_type == "agent_run",
                Audit.actor == actor,
            )
            query = query.where(AgentRun.id.in_(own))
        rows = db.scalars(
            query.order_by(AgentRun.created_at.desc(), AgentRun.id.desc()).limit(limit)
        ).all()
        return {"items": [run_out(row, _pending_approval_id(db, row.id)) for row in rows]}

    @app.get("/api/v1/agent-runs/{rid}")
    def read_run(rid: str, actor: str = Depends(auth), db: Session = Depends(get_db)):
        run = db.get(AgentRun, rid)
        if not run:
            raise HTTPException(404, "run_not_found")
        _require_run_access(db, run, actor)
        steps = db.scalars(
            select(AgentStep)
            .where(AgentStep.run_id == rid)
            .order_by(AgentStep.step_number, AgentStep.created_at)
        ).all()
        return {
            **run_out(run, _pending_approval_id(db, rid)),
            "steps": [
                {
                    "step_number": step.step_number,
                    "kind": step.kind,
                    "name": redact(step.name)[:100],
                    "status": step.status,
                    "detail": _redact_detail_preserving_input(
                        step.detail if isinstance(step.detail, dict) else {}
                    ),
                }
                for step in steps
            ],
        }

    @app.post("/api/v1/agent-runs/{rid}/cancel")
    def cancel_run(rid: str, actor: str = Depends(auth), db: Session = Depends(get_db)):
        """Request cancellation; pending while an attempt is in flight.

        A database transition cannot cancel an HTTP request that may
        already have been sent, and the synchronous transport cannot be
        interrupted safely. So when a model attempt holds a reservation
        (``reserved`` = not yet dispatched, ``dispatched`` = in flight),
        cancellation is recorded as the durable pending state
        ``cancelling`` and the executor finalizes it to ``cancelled``
        only after that attempt proves undispatched or settles. With no
        in-flight attempt the run cancels immediately. Idempotent:
        cancelling/cancelled runs return their current state unchanged.
        """
        run = db.get(AgentRun, rid)
        if not run:
            raise HTTPException(404, "run_not_found")
        _require_run_access(db, run, actor)
        # Cancelling a run that may spend externally is owner-only, even
        # for a service-created run whose routing changed meanwhile.
        if actor != "owner" and _run_may_spend_external(db, run):
            raise HTTPException(403, "owner_required_for_external_provider")
        for _ in range(8):
            db.expire_all()
            run = db.get(AgentRun, rid)
            if run is None:
                raise HTTPException(404, "run_not_found")
            if run.status in TERMINAL_STATUSES or run.status == CANCELLING_STATUS:
                return run_out(run, _pending_approval_id(db, rid))
            in_flight = _in_flight_steps(db, rid)
            approval_id = _pending_approval_id(db, rid)
            if in_flight:
                values: dict = {"status": CANCELLING_STATUS}
            else:
                values = {"status": "cancelled", "ended_at": now()}
            changed = _cas_run(
                db,
                rid,
                ("queued", "running", "awaiting_approval", "interrupted"),
                values,
                expected_version=run.version,
            )
            if not changed:
                # A concurrent reservation/settlement bumped the version;
                # re-read and re-decide (an attempt may now be in flight,
                # which must turn this into a pending cancellation).
                db.rollback()
                continue
            if in_flight:
                _audit(
                    db,
                    "AgentRunCancellationRequested",
                    "agent_run",
                    rid,
                    actor,
                    {
                        "in_flight_step_ids": [step.id for step in in_flight],
                        "in_flight_step_statuses": [step.status for step in in_flight],
                        "dispatch_state": _latest_dispatch_state(db, rid),
                        "cost_reserved": run.cost_reserved,
                        "cost_actual": run.cost_actual,
                    },
                )
            else:
                if approval_id:
                    db.execute(
                        update(AgentStep)
                        .execution_options(synchronize_session=False)
                        .where(
                            AgentStep.id == approval_id,
                            AgentStep.run_id == rid,
                            AgentStep.status.in_(("awaiting_approval", "approved_approval")),
                        )
                        .values(status="cancelled_approval")
                    )
                final = _refresh(db, rid)
                _audit(
                    db,
                    "AgentRunCancelled",
                    "agent_run",
                    rid,
                    actor,
                    {
                        "dispatch_state": _latest_dispatch_state(db, rid),
                        "unsettled_step_ids": [],
                        "cost_reserved": final.cost_reserved,
                        "cost_actual": final.cost_actual,
                        "cost_complete": run_out(final)["cost_complete"],
                    },
                )
            db.commit()
            return run_out(_refresh(db, rid), _pending_approval_id(db, rid))
        run = _refresh(db, rid)
        return run_out(run, _pending_approval_id(db, rid))

    @app.post("/api/v1/agent-runs/recover")
    def recover_runs(actor: str = Depends(auth), db: Session = Depends(get_db)):
        """Stale queued/running/cancelling runs become interrupted.

        Never auto-resumed and never finalized as cancelled: a stale
        ``cancelling`` run means the executor died before settlement, so
        a dispatched attempt's outcome is unknown. Only runs with no
        activity (creation or latest step) for ``STALE_RUN_SECONDS`` are
        recovered, so a live run executing in another request/process is
        never interrupted underneath itself: one step (selection, DNS
        and every fallback attempt together) is capped at
        STEP_TIMEOUT_SECONDS inside a MAX_RUN_SECONDS run, every
        attempt records a step before dispatch, and the stale bound is
        twice the whole-run bound (M2).

        Accounting is preserved honestly per attempt: a ``dispatched``
        step (or a legacy ``reserved`` step with no explicit
        not-dispatched proof) may be billable, so cost becomes unknown
        (``cost_actual=None``) and its reservation is retained. A
        ``reserved`` step recorded as ``not_dispatched`` provably never
        took the dispatch claim -- and the claim gate (run must be
        ``running``) proves it never will after recovery -- so its
        reservation is released and known accounting is preserved.
        """
        if actor != "owner":
            raise HTTPException(403, "owner_required")
        rows = db.scalars(
            select(AgentRun).where(AgentRun.status.in_(("queued", "running", CANCELLING_STATUS)))
        ).all()
        recovered: list[str] = []
        cutoff = now() - timedelta(seconds=STALE_RUN_SECONDS)
        for run in rows:
            latest_step_at = db.scalar(
                select(func.max(AgentStep.created_at)).where(AgentStep.run_id == run.id)
            )
            activity = run.created_at
            if latest_step_at is not None and (
                activity is None or _aware(latest_step_at) > _aware(activity)
            ):
                activity = latest_step_at
            if activity is None or _aware(activity) > cutoff:
                continue
            in_flight = _in_flight_steps(db, run.id)
            unsettled = 0.0
            released = 0.0
            has_unknown = False
            for step in in_flight:
                detail = step.detail if isinstance(step.detail, dict) else {}
                amount = detail.get("reserved")
                amount = (
                    float(amount)
                    if isinstance(amount, (int, float)) and not isinstance(amount, bool)
                    else 0.0
                )
                if step.status == "reserved" and detail.get("dispatch_state") == "not_dispatched":
                    released += amount
                else:
                    unsettled += amount
                    has_unknown = True
            cost_reserved = max(float(run.cost_reserved or 0.0) - released, unsettled)
            cost_unknown = has_unknown or run.cost_actual is None
            changed = _cas_run(
                db,
                run.id,
                ("queued", "running", CANCELLING_STATUS),
                {
                    "status": "interrupted",
                    "error_class": "recovered",
                    "ended_at": now(),
                    "cost_actual": None if cost_unknown else run.cost_actual,
                    "cost_reserved": cost_reserved,
                },
                expected_version=run.version,
            )
            if not changed:
                db.rollback()
                continue
            for step in in_flight:
                detail = dict(step.detail) if isinstance(step.detail, dict) else {}
                if step.status == "reserved" and detail.get("dispatch_state") == "not_dispatched":
                    detail.update(
                        {
                            "cost": 0.0,
                            "cost_kind": "not_dispatched",
                            "dispatch_state": "not_dispatched",
                            "error_class": "recovered",
                        }
                    )
                else:
                    detail.update(
                        {
                            "cost": None,
                            "cost_kind": "reserved_unsettled",
                            "dispatch_state": "dispatched_unknown",
                            "error_class": "recovered",
                        }
                    )
                db.execute(
                    update(AgentStep)
                    .execution_options(synchronize_session=False)
                    .where(
                        AgentStep.id == step.id,
                        AgentStep.status.in_(("reserved", "dispatched")),
                    )
                    .values(status="interrupted", detail=redact_value(detail))
                )
            _audit(
                db,
                "AgentRunRecovered",
                "agent_run",
                run.id,
                actor,
                {
                    "stale_seconds": int((now() - _aware(activity)).total_seconds()),
                    "was_cancelling": run.status == CANCELLING_STATUS,
                    "cost_unknown": cost_unknown,
                    "cost_reserved": cost_reserved,
                    "reserved_released": released,
                },
            )
            recovered.append(run.id)
        db.commit()
        return {"recovered": recovered}
