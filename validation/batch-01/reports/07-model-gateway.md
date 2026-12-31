# Prompt 07 — Multi-Provider Model Gateway Spike

**Status: PASS (mock contract); live providers NOT RUN**

## Contract
Provider/model, text + structured generation, tool-calling capability flag, context limit where known, usage, classified errors/rate-limit/retry eligibility, timeout field, privacy classification allowlist, cost kind separation (estimated vs unavailable; actual only from real usage/pricing source). No prices hardcoded.

## Capability matrix (adapter contract, not live-verified)
| Provider | Structured | Tools | Context | Classifications in spike | Live |
|---|---|---|---|---|---|
| Ollama | yes | no | 8192 placeholder | public/internal/sensitive | NOT RUN — Ollama not installed, no model downloaded |
| Gemini | yes | yes | unknown | public/internal | NOT RUN — no authorized credential/cost ceiling used |
| Grok/xAI | yes | yes | unknown | public | NOT RUN — no authorized credential/cost ceiling used |

## Evidence — 5 passed
Same structured request through all three mock adapters without workflow change; usage present vs unavailable cost separation; sensitive data blocked from cloud adapter; fallback cannot bypass classification; retryable failure falls back only when policy allows.

## Limits
Adapter HTTP payloads, real structured-output/tool behavior, latency, rate limits and pricing are unverified. Acceptance condition “at least one real provider if authorized available” was not triggered: none was authorized/available in this environment.
