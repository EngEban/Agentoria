"""Model gateway contract spike. All adapters are MOCKS: no live provider
integration is implemented or claimed. Capability metadata describes only
what the mock contract actually implements/tests.

Metadata deep immutability (01R.10 Checkpoint O): adapter capability /
classification / pricing metadata is frozen at construction (the
classification set is copied into a frozenset), the Gateway snapshots
adapters at registration and re-verifies a metadata fingerprint before
every dispatch, the registry itself is a read-only mapping, and
Request/Response are frozen dataclasses whose nested tools/structured/
usage/cost containers are deep-frozen copies. Mutating the caller's
original containers, or the adapter object after registration, cannot
widen classifications, capabilities or prices, and mutating a response
after validation cannot alter the validated snapshot that is returned.
The mock simulation knobs (fail/fail_kind/delay_s) stay mutable: they
simulate provider behavior and cannot widen any capability. This is
aliasing/mutation hygiene inside one process, not a security boundary
against code that deliberately bypasses it with object.__setattr__ --
which is exactly why the Gateway fingerprint check exists."""

import copy
import dataclasses
import json
import math
import time
from dataclasses import dataclass
from types import MappingProxyType


class FrozenDict(dict):
    """dict that refuses mutation (json.dumps/isinstance dict intact)."""

    def _refuse(self, *a, **k):
        raise TypeError("frozen mapping is immutable")

    __setitem__ = __delitem__ = clear = pop = popitem = setdefault = update = __ior__ = _refuse


class FrozenList(list):
    """list that refuses mutation."""

    def _refuse(self, *a, **k):
        raise TypeError("frozen sequence is immutable")

    __setitem__ = __delitem__ = append = extend = insert = remove = pop = clear = sort = reverse = (
        __iadd__
    ) = __imul__ = _refuse


def _deep_freeze(value, _depth=0, _seen=None):
    """Deep-copy containers into immutable equivalents (cycle/depth safe)."""
    if _depth > 32:
        raise ValueError("value nested too deeply")
    if isinstance(value, (dict, list, tuple, set, frozenset)):
        _seen = set() if _seen is None else _seen
        if id(value) in _seen:
            raise ValueError("cyclic value cannot be frozen")
        _seen = _seen | {id(value)}
    if isinstance(value, dict):
        return FrozenDict((k, _deep_freeze(v, _depth + 1, _seen)) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return FrozenList(_deep_freeze(v, _depth + 1, _seen) for v in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_deep_freeze(v, _depth + 1, _seen) for v in value)
    if isinstance(value, (bytearray, memoryview)):
        return bytes(value)
    return value


class ProviderError(Exception):
    def __init__(self, msg, retryable=False, rate_limited=False, kind="provider"):
        super().__init__(msg)
        self.retryable = retryable
        self.rate_limited = rate_limited
        self.kind = kind


class UnsupportedCapability(ProviderError):
    def __init__(self, msg):
        super().__init__(msg, retryable=False, kind="unsupported_capability")


@dataclass(frozen=True)
class Request:
    prompt: str
    classification: str = "public"
    structured: bool = False
    timeout_s: float = 10
    tools: list | None = None

    def __post_init__(self):
        if isinstance(self.tools, (list, tuple)):
            object.__setattr__(self, "tools", _deep_freeze(self.tools))


@dataclass(frozen=True)
class Response:
    provider: str
    model: str
    text: str
    structured: dict | None
    usage: dict | None
    latency_s: float
    cost: dict

    def __post_init__(self):
        for field_name in ("structured", "usage", "cost"):
            value = getattr(self, field_name)
            if isinstance(value, dict):
                object.__setattr__(self, field_name, _deep_freeze(value))


@dataclass
class Adapter:
    name: str
    model: str
    structured_output: bool
    tool_calling: bool
    context_tokens: int | None
    allowed_classifications: set
    live: bool = False
    fail: bool = False
    fail_kind: str = "retryable"  # retryable | non_retryable | rate_limited
    delay_s: float = 0.0  # simulated provider latency for timeout tests
    price_per_1k_input: float | None = None  # dated official price, if known
    price_per_1k_output: float | None = None
    currency: str | None = None
    price_date: str | None = None
    price_source: str | None = None
    reports_usage: bool = True

    # Capability/classification/pricing metadata: frozen after
    # construction. fail/fail_kind/delay_s are simulation knobs only.
    _METADATA_FIELDS = frozenset(
        {
            "name",
            "model",
            "structured_output",
            "tool_calling",
            "context_tokens",
            "allowed_classifications",
            "live",
            "price_per_1k_input",
            "price_per_1k_output",
            "currency",
            "price_date",
            "price_source",
            "reports_usage",
        }
    )

    def __setattr__(self, name, value):
        if name in self._METADATA_FIELDS and getattr(self, "_metadata_frozen", False):
            raise AttributeError(f"adapter metadata field {name!r} is immutable")
        object.__setattr__(self, name, value)

    def __post_init__(self):
        if isinstance(self.allowed_classifications, (set, frozenset)):
            object.__setattr__(
                self, "allowed_classifications", frozenset(self.allowed_classifications)
            )
        object.__setattr__(self, "_metadata_frozen", True)

    def metadata_fingerprint(self):
        return tuple(getattr(self, f) for f in sorted(self._METADATA_FIELDS))

    def generate(self, req: Request) -> Response:
        _validate_request(req)
        if self.context_tokens is not None and len(req.prompt) > self.context_tokens * 4:
            raise ProviderError("prompt exceeds adapter context budget", kind="invalid_request")
        if (
            isinstance(self.delay_s, bool)
            or not isinstance(self.delay_s, (int, float))
            or not math.isfinite(self.delay_s)
            or self.delay_s < 0
        ):
            raise ProviderError("adapter delay misconfigured", kind="invalid_request")
        if req.classification not in self.allowed_classifications:
            raise ProviderError("classification not allowed for provider", kind="classification")
        if req.tools and not self.tool_calling:
            raise UnsupportedCapability(
                f"tool calling is not implemented by the {self.name} mock adapter"
            )
        if req.structured and not self.structured_output:
            raise UnsupportedCapability(
                f"structured output is not implemented by the {self.name} mock adapter"
            )
        if self.fail:
            if self.fail_kind == "non_retryable":
                raise ProviderError(
                    "simulated non-retryable provider failure",
                    retryable=False,
                    kind="non_retryable",
                )
            if self.fail_kind == "rate_limited":
                raise ProviderError(
                    "simulated rate limit", retryable=True, rate_limited=True, kind="rate_limited"
                )
            raise ProviderError("simulated provider failure", retryable=True)
        t = time.time()
        if self.delay_s > req.timeout_s:
            # Honor the deadline instead of waiting for the full delay.
            # Sleep until the monotonic deadline, not for timeout_s:
            # a single time.sleep can undershoot on coarse timer
            # granularity (Windows), which would leave phantom
            # "remaining" time for a fallback the deadline should
            # have excluded. The loop makes deadline consumption
            # deterministic on every platform.
            deadline = time.monotonic() + req.timeout_s
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(remaining)
            raise ProviderError(
                f"provider timed out after {req.timeout_s}s", retryable=True, kind="timeout"
            )
        if self.delay_s:
            time.sleep(self.delay_s)
        text = json.dumps({"answer": "ok"}) if req.structured else "ok"
        structured = json.loads(text) if req.structured else None
        usage = {"inputTokens": 10, "outputTokens": 5} if self.reports_usage else None
        cost = self._cost(usage)
        return Response(
            self.name, self.model, text, structured, usage, round(time.time() - t, 4), cost
        )

    def _cost(self, usage):
        # 'estimated' only when an actual amount can be computed from a known
        # price; otherwise the cost is explicitly unavailable, not estimated.
        prices_ok = all(
            isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and x >= 0
            for x in (self.price_per_1k_input, self.price_per_1k_output)
        )
        if usage and prices_ok and self.currency and self.price_date and self.price_source:
            amount = (
                usage["inputTokens"] / 1000 * self.price_per_1k_input
                + usage["outputTokens"] / 1000 * self.price_per_1k_output
            )
            return {"kind": "estimated", "amount": round(amount, 8), "currency": self.currency}
        return {
            "kind": "unavailable",
            "amount": None,
            "currency": None,
            "note": "no dated official price configured; cost not estimated",
        }


def _validate_request(req):
    """Request contract, checked by BOTH Adapter.generate and
    Gateway.generate (01R.8 N7) so a misbehaving adapter cannot bypass
    it and malformed types surface as ProviderError, not TypeError."""
    if not isinstance(req, Request):
        raise ProviderError("request must be a Request", kind="invalid_request")
    if (
        isinstance(req.timeout_s, bool)
        or not isinstance(req.timeout_s, (int, float))
        or not math.isfinite(req.timeout_s)
        or req.timeout_s <= 0
    ):
        raise ProviderError("timeout_s must be positive and finite", kind="invalid_request")
    if not isinstance(req.prompt, str) or len(req.prompt) > 1_000_000:
        raise ProviderError("prompt invalid or too large", kind="invalid_request")
    if not isinstance(req.classification, str) or not req.classification:
        raise ProviderError("classification must be a non-empty string", kind="invalid_request")
    if not isinstance(req.structured, bool):
        raise ProviderError("structured must be a boolean", kind="invalid_request")
    if req.tools is not None and (not isinstance(req.tools, (list, tuple)) or len(req.tools) > 128):
        raise ProviderError("tools must be a bounded list or None", kind="invalid_request")


class Gateway:
    def __init__(self, adapters):
        # Snapshot adapters at registration: later mutation of the
        # caller's adapter objects (even via object.__setattr__) must
        # not change registered metadata (01R.10 O).
        snapshots = []
        for a in adapters:
            snap = copy.copy(a)
            if isinstance(snap.allowed_classifications, (set, frozenset)):
                object.__setattr__(
                    snap, "allowed_classifications", frozenset(snap.allowed_classifications)
                )
            object.__setattr__(snap, "_metadata_frozen", True)
            snapshots.append(snap)
        adapters = snapshots
        names = [a.name for a in adapters]
        if not names or not all(isinstance(n, str) for n in names) or len(names) != len(set(names)):
            raise ValueError("duplicate or empty adapter registry")
        if any(a.live for a in adapters):
            raise ValueError("live adapters are not implemented in this mock gateway")
        for a in adapters:
            if (
                not isinstance(a.name, str)
                or not a.name
                or not isinstance(a.model, str)
                or not a.model
                or not isinstance(a.structured_output, bool)
                or not isinstance(a.tool_calling, bool)
                or not (
                    a.context_tokens is None
                    or (
                        isinstance(a.context_tokens, int)
                        and not isinstance(a.context_tokens, bool)
                        and a.context_tokens > 0
                    )
                )
                or not isinstance(a.allowed_classifications, (set, frozenset))
                or not a.allowed_classifications
                or not all(isinstance(c, str) and c for c in a.allowed_classifications)
                or a.fail_kind not in ("retryable", "non_retryable", "rate_limited")
            ):
                raise ValueError(f"adapter {a.name!r} metadata is malformed")
        self.adapters = MappingProxyType({a.name: a for a in adapters})
        self._metadata_fingerprints = {a.name: a.metadata_fingerprint() for a in adapters}

    @staticmethod
    def _validate(adapter, resp, req=None):
        """Enforce the response contract (01R.7 M7). The request is part
        of validation: structured output that was requested MUST be
        present as an object; cost amounts must be finite/non-negative
        when estimated and absent when unavailable; latency must be a
        finite non-negative number; text must be a string. A violating
        adapter response is an invalid_response ProviderError (not
        retryable, so fallback cannot launder a contract breach)."""

        def bad(msg):
            raise ProviderError(msg, kind="invalid_response")

        if not isinstance(resp, Response):
            bad("adapter did not return a Response")
        if resp.provider != adapter.name or resp.model != adapter.model:
            bad("adapter response identity mismatch")
        if not isinstance(resp.text, str) or len(resp.text) > 1_000_000:
            bad("response text is not a bounded string")
        if req is not None and req.structured and resp.structured is None:
            bad("structured output was requested but is missing")
        if resp.structured is not None:
            if not isinstance(resp.structured, dict):
                bad("structured response is not an object")
            try:
                if len(json.dumps(resp.structured)) > 1_000_000:
                    bad("structured response exceeds size limit")
            except (TypeError, ValueError):
                bad("structured response is not JSON-serializable")
        if resp.usage is not None:
            if (
                not isinstance(resp.usage, dict)
                or not {"inputTokens", "outputTokens"} <= set(resp.usage)
                or any(
                    not isinstance(k, str)
                    or not isinstance(v, int)
                    or isinstance(v, bool)
                    or v < 0
                    or v > 10**9
                    for k, v in resp.usage.items()
                )
            ):
                bad("usage is malformed")
        if (
            isinstance(resp.latency_s, bool)
            or not isinstance(resp.latency_s, (int, float))
            or not math.isfinite(resp.latency_s)
            or resp.latency_s < 0
        ):
            bad("latency_s must be finite and non-negative")
        if req is not None and resp.latency_s > req.timeout_s + 1:
            bad("latency_s exceeds the request deadline")
        if not isinstance(resp.cost, dict) or resp.cost.get("kind") not in (
            "estimated",
            "unavailable",
        ):
            bad("cost is malformed")
        amount = resp.cost.get("amount")
        if resp.cost["kind"] == "estimated":
            if (
                isinstance(amount, bool)
                or not isinstance(amount, (int, float))
                or not math.isfinite(amount)
                or amount < 0
                or amount > 10**12
            ):
                # Bounded like usage/latency/text (01R.9 D3): a finite
                # but absurd amount (1e308) is a contract breach, not a
                # cost anyone may record against a budget.
                bad("estimated cost amount must be finite, non-negative and bounded")
            cur = resp.cost.get("currency")
            if not isinstance(cur, str) or len(cur) != 3 or not cur.isalpha() or cur != cur.upper():
                bad("estimated cost requires an ISO-4217 alpha-3 uppercase currency")
        elif amount is not None:
            bad("unavailable cost must not carry an amount")
        # Return a deep-frozen snapshot, not the adapter's object:
        # an adapter retaining references to its structured/usage/
        # cost containers cannot mutate the validated response.
        return Response(
            resp.provider,
            resp.model,
            resp.text,
            _deep_freeze(resp.structured),
            _deep_freeze(resp.usage),
            resp.latency_s,
            _deep_freeze(resp.cost),
        )

    def _adapter(self, name):
        if not isinstance(name, str):
            raise ProviderError("provider name must be a string", kind="unknown_provider")
        try:
            adapter = self.adapters[name]
        except KeyError:
            raise ProviderError(f"unknown provider {name!r}", kind="unknown_provider") from None
        if adapter.metadata_fingerprint() != self._metadata_fingerprints[name]:
            raise ProviderError(
                "adapter metadata changed after registration; refusing dispatch",
                kind="invalid_response",
            )
        return adapter

    def generate(self, provider, req, fallback=None):
        _validate_request(req)
        # Snapshot the request so an adapter mutating it mid-call
        # cannot change validation or the fallback request.
        req = dataclasses.replace(req, tools=_deep_freeze(req.tools))
        if fallback is not None and fallback == provider:
            raise ProviderError("fallback must differ from provider", kind="invalid_request")
        # Classification is enforced for the provider actually used.
        # The fallback is checked only if/when it is invoked (below):
        # pre-checking it let an unused fallback's narrower policy (or
        # an unknown fallback name) deny a request the primary could
        # lawfully serve, while the data must still never be sent to a
        # fallback that does not allow its classification.
        if fallback is not None and not isinstance(fallback, str):
            raise ProviderError("fallback must be a provider name", kind="invalid_request")
        # Unknown fallback name is NOT checked here: it must not deny
        # a request the primary can serve. It is resolved (and fails)
        # only if fallback is actually invoked below.
        _ad = self._adapter(provider)
        if req.classification not in _ad.allowed_classifications:
            raise ProviderError(
                f"classification {req.classification!r} not allowed for {provider}",
                kind="classification_denied",
            )
        started = time.monotonic()
        try:
            resp = self._validate(
                self._adapter(provider), self._adapter(provider).generate(req), req
            )
            # Deadline honesty (01R.8 N7): a blocking in-process adapter
            # cannot be preempted (BLOCKED -- needs process isolation),
            # but a response that arrives after the deadline is no
            # longer accepted as if it were on time. Grace covers
            # scheduling jitter for adapters that honor the deadline.
            if time.monotonic() - started > req.timeout_s + max(0.25, req.timeout_s * 0.5):
                raise ProviderError(
                    "provider exceeded the request deadline", retryable=True, kind="timeout"
                )
            return resp
        except ProviderError as e:
            # Fallback only when policy allows: retryable or rate-limited.
            # Non-retryable, classification, and unsupported-capability
            # failures must surface, not silently fall back.
            if not fallback or not (e.retryable or e.rate_limited):
                raise
            # The deadline is for the whole request, not per attempt: the
            # fallback only gets the time that remains.
            remaining = req.timeout_s - (time.monotonic() - started)
            if remaining <= 0:
                raise ProviderError(
                    "request deadline exhausted before fallback", retryable=True, kind="timeout"
                ) from e
            fb = self._adapter(fallback)
            if req.classification not in fb.allowed_classifications:
                raise ProviderError(
                    f"classification {req.classification!r} not allowed for {fallback}",
                    kind="classification_denied",
                ) from e
            fb_req = dataclasses.replace(req, timeout_s=remaining)
            resp = self._validate(fb, fb.generate(fb_req), fb_req)
            if time.monotonic() - started > req.timeout_s + max(0.25, req.timeout_s * 0.5):
                raise ProviderError(
                    "fallback exceeded the request deadline", retryable=True, kind="timeout"
                ) from e
            return resp


def default_gateway():
    # tool_calling=False everywhere: the mocks do not implement tool calls,
    # so metadata must not imply tested functionality.
    return Gateway(
        [
            Adapter(
                "ollama",
                "installed-model-only",
                True,
                False,
                8192,
                {"public", "internal", "sensitive"},
            ),
            Adapter(
                "gemini", "gemini-model-placeholder", True, False, None, {"public", "internal"}
            ),
            Adapter(
                "grok", "grok-model-placeholder", True, False, None, {"public"}, reports_usage=False
            ),
        ]
    )
