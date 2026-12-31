"""Model gateway contract spike. All adapters are MOCKS: no live provider
integration is implemented or claimed. Capability metadata describes only
what the mock contract actually implements/tests."""
from dataclasses import dataclass
import json, time

class ProviderError(Exception):
    def __init__(self, msg, retryable=False, rate_limited=False, kind='provider'):
        super().__init__(msg)
        self.retryable = retryable; self.rate_limited = rate_limited; self.kind = kind

class UnsupportedCapability(ProviderError):
    def __init__(self, msg):
        super().__init__(msg, retryable=False, kind='unsupported_capability')

@dataclass
class Request:
    prompt: str; classification: str = 'public'; structured: bool = False
    timeout_s: float = 10; tools: list | None = None

@dataclass
class Response:
    provider: str; model: str; text: str; structured: dict | None
    usage: dict | None; latency_s: float; cost: dict

@dataclass
class Adapter:
    name: str; model: str; structured_output: bool; tool_calling: bool
    context_tokens: int | None; allowed_classifications: set
    live: bool = False; fail: bool = False
    fail_kind: str = 'retryable'   # retryable | non_retryable | rate_limited
    delay_s: float = 0.0           # simulated provider latency for timeout tests
    price_per_1k_input: float | None = None   # dated official price, if known
    price_per_1k_output: float | None = None
    currency: str | None = None

    def generate(self, req: Request) -> Response:
        if req.timeout_s <= 0:
            raise ProviderError('timeout_s must be positive', kind='invalid_request')
        if req.classification not in self.allowed_classifications:
            raise ProviderError('classification not allowed for provider',
                                kind='classification')
        if req.tools and not self.tool_calling:
            raise UnsupportedCapability(
                f'tool calling is not implemented by the {self.name} mock adapter')
        if req.structured and not self.structured_output:
            raise UnsupportedCapability(
                f'structured output is not implemented by the {self.name} mock adapter')
        if self.fail:
            if self.fail_kind == 'non_retryable':
                raise ProviderError('simulated non-retryable provider failure',
                                    retryable=False, kind='non_retryable')
            if self.fail_kind == 'rate_limited':
                raise ProviderError('simulated rate limit', retryable=True,
                                    rate_limited=True, kind='rate_limited')
            raise ProviderError('simulated provider failure', retryable=True)
        t = time.time()
        if self.delay_s > req.timeout_s:
            # Honor the deadline instead of waiting for the full delay.
            time.sleep(req.timeout_s)
            raise ProviderError(f'provider timed out after {req.timeout_s}s',
                                retryable=True, kind='timeout')
        if self.delay_s:
            time.sleep(self.delay_s)
        text = json.dumps({'answer': 'ok', 'echo': req.prompt[:40]}) if req.structured else 'ok'
        structured = json.loads(text) if req.structured else None
        usage = {'inputTokens': 10, 'outputTokens': 5} if self.name != 'grok' else None
        cost = self._cost(usage)
        return Response(self.name, self.model, text, structured, usage,
                        round(time.time() - t, 4), cost)

    def _cost(self, usage):
        # 'estimated' only when an actual amount can be computed from a known
        # price; otherwise the cost is explicitly unavailable, not estimated.
        if usage and self.price_per_1k_input is not None and self.price_per_1k_output is not None:
            amount = (usage['inputTokens'] / 1000 * self.price_per_1k_input
                      + usage['outputTokens'] / 1000 * self.price_per_1k_output)
            return {'kind': 'estimated', 'amount': round(amount, 8),
                    'currency': self.currency}
        return {'kind': 'unavailable', 'amount': None, 'currency': None,
                'note': 'no dated official price configured; cost not estimated'}

class Gateway:
    def __init__(self, adapters):
        self.adapters = {a.name: a for a in adapters}

    def generate(self, provider, req, fallback=None):
        try:
            return self.adapters[provider].generate(req)
        except ProviderError as e:
            # Fallback only when policy allows: retryable or rate-limited.
            # Non-retryable, classification, and unsupported-capability
            # failures must surface, not silently fall back.
            if not fallback or not (e.retryable or e.rate_limited):
                raise
            return self.adapters[fallback].generate(req)

def default_gateway():
    # tool_calling=False everywhere: the mocks do not implement tool calls,
    # so metadata must not imply tested functionality.
    return Gateway([
        Adapter('ollama', 'installed-model-only', True, False, 8192,
                {'public', 'internal', 'sensitive'}),
        Adapter('gemini', 'gemini-model-placeholder', True, False, None,
                {'public', 'internal'}),
        Adapter('grok', 'grok-model-placeholder', True, False, None, {'public'}),
    ])
