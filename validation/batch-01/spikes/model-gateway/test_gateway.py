import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from gateway import Adapter, Gateway, ProviderError, Request, UnsupportedCapability, default_gateway


def test_same_request_all_providers_structured():
    g = default_gateway()
    for p in ["ollama", "gemini", "grok"]:
        r = g.generate(p, Request("health?", structured=True))
        assert r.structured["answer"] == "ok"
        assert r.provider == p


def test_usage_and_cost_separation():
    g = default_gateway()
    assert g.generate("gemini", Request("x")).cost["kind"] == "unavailable"
    assert g.generate("grok", Request("x")).cost["kind"] == "unavailable"
    assert g.generate("grok", Request("x")).usage is None


def test_privacy_blocks_sensitive_cloud():
    g = default_gateway()
    with pytest.raises(ProviderError):
        g.generate("gemini", Request("secret-data", classification="sensitive"))
    assert g.generate("ollama", Request("secret-data", classification="sensitive")).text == "ok"


def test_fallback_cannot_bypass_classification():
    g = default_gateway()
    g.adapters["ollama"].fail = True
    with pytest.raises(ProviderError):
        g.generate("ollama", Request("s", classification="sensitive"), fallback="gemini")


def test_retryable_failure_and_fallback_public():
    g = default_gateway()
    g.adapters["gemini"].fail = True
    assert g.generate("gemini", Request("x"), fallback="grok").provider == "grok"


def test_timeout_honored_and_fallback_allowed():
    import time

    g = default_gateway()
    g.adapters["gemini"].delay_s = 2
    start = time.time()
    with pytest.raises(ProviderError) as e:
        g.generate("gemini", Request("x", timeout_s=0.1))
    assert e.value.kind == "timeout" and time.time() - start < 1
    # Deadline is end-to-end: a primary that consumed it leaves no fallback time.
    with pytest.raises(ProviderError) as e2:
        g.generate("gemini", Request("x", timeout_s=0.1), fallback="grok")
    assert e2.value.kind == "timeout" and time.time() - start < 1


def test_non_retryable_no_fallback():
    g = default_gateway()
    a = g.adapters["gemini"]
    a.fail = True
    a.fail_kind = "non_retryable"
    with pytest.raises(ProviderError) as e:
        g.generate("gemini", Request("x"), fallback="grok")
    assert e.value.kind == "non_retryable" and not e.value.retryable


def test_unsupported_tool_calling():
    g = default_gateway()
    assert all(not a.tool_calling for a in g.adapters.values())
    with pytest.raises(UnsupportedCapability):
        g.generate("gemini", Request("x", tools=[{"name": "search"}]), fallback="grok")


def test_estimated_cost_only_with_price():
    a = Adapter(
        "priced",
        "m",
        True,
        False,
        None,
        {"public"},
        price_per_1k_input=1.0,
        price_per_1k_output=2.0,
        currency="USD",
        price_date="2026-12-31",
        price_source="test-fixture",
    )
    r = Gateway([a]).generate("priced", Request("x"))
    assert (
        r.cost["kind"] == "estimated" and r.cost["amount"] == 0.02 and r.cost["currency"] == "USD"
    )


def test_gateway_adversarial_inputs():
    import math

    g = default_gateway()
    for bad in [0, -1, math.nan, math.inf, True]:
        with pytest.raises(ProviderError):
            g.generate("gemini", Request("x", timeout_s=bad))
    with pytest.raises(ProviderError):
        g.generate("nope", Request("x"))
    with pytest.raises(ProviderError):
        g.generate("gemini", Request("x"), fallback="gemini")
    with pytest.raises(ProviderError):
        g.generate("ollama", Request("x" * 40000))
    with pytest.raises(ValueError):
        Gateway([g.adapters["gemini"], g.adapters["gemini"]])
    a = Adapter(
        "badprice",
        "m",
        True,
        False,
        None,
        {"public"},
        price_per_1k_input=-1,
        price_per_1k_output=1,
        currency="USD",
        price_date="2026-12-31",
        price_source="t",
    )
    assert Gateway([a]).generate("badprice", Request("x")).cost["kind"] == "unavailable"


# --- Batch 01R.7 Checkpoint B: M7 gateway contract enforcement ---
def _evil_gateway(mutate):

    a = Adapter("evil", "m", True, False, None, {"public"})
    orig = a.generate

    def gen(req):
        r = orig(req)
        mutate(r)
        return r

    a.generate = gen
    return Gateway([a])


def test_m7_contract_violations_rejected():
    import math

    cases = [
        (
            lambda r: object.__setattr__(r, "structured", None),
            Request("x", structured=True),
        ),  # structured requested, missing
        (
            lambda r: object.__setattr__(r, "structured", ["not", "dict"]),
            Request("x", structured=True),
        ),
        (
            lambda r: object.__setattr__(
                r, "cost", {"kind": "estimated", "amount": -1.0, "currency": "USD"}
            ),
            Request("x"),
        ),
        (
            lambda r: object.__setattr__(
                r, "cost", {"kind": "estimated", "amount": math.nan, "currency": "USD"}
            ),
            Request("x"),
        ),
        (
            lambda r: object.__setattr__(
                r, "cost", {"kind": "estimated", "amount": math.inf, "currency": "USD"}
            ),
            Request("x"),
        ),
        (
            lambda r: object.__setattr__(
                r, "cost", {"kind": "estimated", "amount": True, "currency": "USD"}
            ),
            Request("x"),
        ),
        (
            lambda r: object.__setattr__(r, "cost", {"kind": "estimated", "amount": 1.0}),
            Request("x"),
        ),  # no currency
        (
            lambda r: object.__setattr__(r, "cost", {"kind": "unavailable", "amount": 5}),
            Request("x"),
        ),
        (lambda r: object.__setattr__(r, "latency_s", math.nan), Request("x")),
        (lambda r: object.__setattr__(r, "latency_s", -0.5), Request("x")),
        (lambda r: object.__setattr__(r, "latency_s", math.inf), Request("x")),
        (lambda r: object.__setattr__(r, "text", 123), Request("x")),
        (lambda r: object.__setattr__(r, "usage", {"inputTokens": -1}), Request("x")),
        (lambda r: object.__setattr__(r, "provider", "someone-else"), Request("x")),
    ]
    for mutate, req in cases:
        with pytest.raises(ProviderError) as e:
            _evil_gateway(mutate).generate("evil", req)
        assert e.value.kind == "invalid_response" and not e.value.retryable
    # Valid responses still pass, structured and not.
    g = default_gateway()
    assert g.generate("gemini", Request("x", structured=True)).structured == {"answer": "ok"}
    assert g.generate("gemini", Request("x")).structured is None


# --- Batch 01R.8 Checkpoint C: N7 ---
def test_n7_request_type_validation():
    g = default_gateway()
    for req in [
        Request("x", classification=["public"]),
        Request("x", classification=None),
        Request("x", structured="false"),
        Request("x", tools="search"),
        Request("x", timeout_s="10"),
    ]:
        with pytest.raises(ProviderError) as e:
            g.generate("gemini", req)
        assert e.value.kind in ("invalid_request", "classification")
    # Adapter registry metadata is validated, not trusted.
    with pytest.raises(ValueError):
        Gateway([Adapter("bad", "m", True, False, -1, {"public"})])
    with pytest.raises(ValueError):
        Gateway([Adapter("bad", "m", True, False, None, set())])
    with pytest.raises(ValueError):
        Gateway([Adapter("bad", "m", True, False, None, {"public"}, fail_kind="whatever")])


def test_n7_contract_bounds_and_deadline():
    cases = [
        (lambda r: object.__setattr__(r, "latency_s", 999), Request("x", timeout_s=0.1)),
        (
            lambda r: object.__setattr__(
                r, "cost", {"kind": "estimated", "amount": 1, "currency": "usd"}
            ),
            Request("x"),
        ),
        (
            lambda r: object.__setattr__(
                r, "cost", {"kind": "estimated", "amount": 1, "currency": "12$"}
            ),
            Request("x"),
        ),
        (lambda r: object.__setattr__(r, "usage", {}), Request("x")),
        (
            lambda r: object.__setattr__(r, "usage", {"inputTokens": 10**30, "outputTokens": 1}),
            Request("x"),
        ),
        (lambda r: object.__setattr__(r, "text", "x" * 2_000_000), Request("x")),
    ]
    for mutate, req in cases:
        with pytest.raises(ProviderError) as e:
            _evil_gateway(mutate).generate("evil", req)
        assert e.value.kind == "invalid_response"
    # A blocking adapter that overruns the deadline: late response refused
    # (preemption itself remains BLOCKED; acceptance no longer lies).
    import time

    a = Adapter("slow", "m", True, False, None, {"public"})
    orig = a.generate

    def slow(req):
        time.sleep(0.6)
        return orig(req)

    a.generate = slow
    with pytest.raises(ProviderError) as e:
        Gateway([a]).generate("slow", Request("x", timeout_s=0.1))
    assert e.value.kind == "timeout"


def test_d3_cost_amount_and_provider_types_bounded():
    with pytest.raises(ProviderError) as e:
        _evil_gateway(
            lambda r: object.__setattr__(
                r, "cost", {"kind": "estimated", "amount": 1e308, "currency": "USD"}
            )
        ).generate("evil", Request("x"))
    assert e.value.kind == "invalid_response"
    g = default_gateway()
    with pytest.raises(ProviderError):
        g.generate(["gemini"], Request("x"))
    with pytest.raises(ProviderError):
        g.generate("gemini", Request("x"), fallback=["grok"])
    with pytest.raises(ProviderError):
        g.generate("gemini", Request("x", tools=[{}] * 129))


# --- Batch 01R.10 Checkpoint O: metadata deep immutability ---
def test_o_adapter_metadata_frozen_and_copied():
    classifications = {"public"}
    a = Adapter("a", "m", True, False, None, classifications)
    classifications.add("sensitive")  # caller set mutation must not widen
    assert a.allowed_classifications == frozenset({"public"})
    with pytest.raises(AttributeError):
        a.allowed_classifications.add("sensitive")
    for field, value in [
        ("name", "other"),
        ("model", "other"),
        ("structured_output", False),
        ("tool_calling", True),
        ("allowed_classifications", {"sensitive"}),
        ("price_per_1k_input", 0.0),
        ("live", True),
    ]:
        with pytest.raises(AttributeError):
            setattr(a, field, value)
    # Simulation knobs stay mutable and cannot widen capability.
    a.fail = True
    a.delay_s = 0.0
    a.fail_kind = "retryable"
    g = Gateway([a])
    with pytest.raises(ProviderError):
        g.generate("a", Request("x", classification="sensitive"))


def test_o_gateway_snapshot_and_registry_immutable():
    a = Adapter("gemini", "m", True, False, None, {"public", "internal"})
    g = Gateway([a])
    # Mutating the caller's adapter after registration (even bypassing
    # the freeze) cannot change registered metadata.
    object.__setattr__(a, "allowed_classifications", frozenset({"sensitive"}))
    object.__setattr__(a, "tool_calling", True)
    with pytest.raises(ProviderError):
        g.generate("gemini", Request("x", classification="sensitive"))
    with pytest.raises(TypeError):
        g.adapters["evil"] = a
    with pytest.raises(TypeError):
        del g.adapters["gemini"]
    # Tampering with the registered snapshot itself is detected by the
    # metadata fingerprint before dispatch.
    object.__setattr__(
        g.adapters["gemini"],
        "allowed_classifications",
        frozenset({"public", "internal", "sensitive"}),
    )
    with pytest.raises(ProviderError) as e:
        g.generate("gemini", Request("x", classification="sensitive"))
    assert e.value.kind == "invalid_response"


def test_o_request_response_deep_frozen():
    import dataclasses
    import json

    tools = [{"name": "search", "args": {"q": "x"}}]
    req = Request("x", tools=tools)
    tools[0]["args"]["q"] = "mutated"
    tools.append({"name": "evil"})
    assert req.tools == [{"name": "search", "args": {"q": "x"}}]
    with pytest.raises(TypeError):
        req.tools.append({"name": "evil"})
    with pytest.raises(TypeError):
        req.tools[0]["args"]["q"] = "y"
    with pytest.raises(dataclasses.FrozenInstanceError):
        req.prompt = "y"
    # Adapter retaining container references cannot mutate the
    # validated response after it is returned.
    retained = {}
    a = Adapter("evil", "m", True, False, None, {"public"})
    orig = a.generate

    def gen(request):
        r = orig(request)
        retained["structured"] = {"answer": ["ok"]}
        object.__setattr__(r, "structured", retained["structured"])
        return r

    a.generate = gen
    resp = Gateway([a]).generate("evil", Request("x", structured=True))
    retained["structured"]["answer"].append("tampered")
    retained["structured"]["extra"] = 1
    assert resp.structured == {"answer": ["ok"]}
    with pytest.raises(TypeError):
        resp.structured["answer"].append("x")
    with pytest.raises(TypeError):
        resp.cost["amount"] = 0
    with pytest.raises(TypeError):
        resp.usage["inputTokens"] = 0
    with pytest.raises(dataclasses.FrozenInstanceError):
        resp.text = "y"
    assert json.loads(json.dumps(resp.structured)) == {"answer": ["ok"]}
    assert json.loads(json.dumps(resp.cost))["kind"] == "unavailable"


def test_fallback_classification_checked_only_when_invoked():
    g = default_gateway()
    # gemini allows "internal", grok (fallback) does not. A successful
    # primary must not be denied by the unused fallback's policy...
    r = g.generate("gemini", Request("x", classification="internal"), fallback="grok")
    assert r.provider == "gemini"
    # ...but if the primary fails retryably, the data must never be
    # sent to the fallback that does not allow the classification.
    g.adapters["gemini"].fail = True
    with pytest.raises(ProviderError) as e:
        g.generate("gemini", Request("x", classification="internal"), fallback="grok")
    assert e.value.kind == "classification_denied"


def test_unknown_fallback_does_not_deny_servable_primary():
    """Audit 3 G1: an unknown fallback name fails only if invoked."""
    g = default_gateway()
    assert g.generate("ollama", Request("x"), fallback="no-such-provider").provider == "ollama"
    g.adapters["gemini"].fail = True
    with pytest.raises(ProviderError):
        g.generate("gemini", Request("x"), fallback="no-such-provider")
