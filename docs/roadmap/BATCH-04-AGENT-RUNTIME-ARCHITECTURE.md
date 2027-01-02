# Batch 04 — Agent Runtime & Model Gateway Architecture

Owner authorized Batch 04 immediately after Batch 03, overriding gates;
no live paid calls, no secrets in repo/DB/logs, no merge/main/CI.

## Principles
Deterministic Control/Execution Planes remain authoritative. Agents are
configuration + bounded run loops, never always-running processes and never
a source of truth: an agent run proposes steps; tool side effects require
policy + approval where declared; task completion still needs Batch 02
approval. Model providers sit behind one gateway with capability, privacy,
cost and fallback policy. Credentials are referenced by environment-variable
name only and read at call time; never stored or logged.

## Components
- Agent profiles: the eight MVP roles (CEO, Product Manager, Technical
  Architect, Engineering Manager, Backend Developer, Frontend Developer,
  QA Engineer, Independent Reviewer) with system prompt, allowed tools,
  model policy, step/token/cost budgets. Reviewer is read-only.
- Model Gateway: provider adapters (deterministic mock for tests, Ollama
  local HTTP, OpenAI-compatible disabled unless key env present), routing
  by capability/privacy/cost ceiling, timeout, retry only on retryable
  errors, fallback chain, usage/cost accounting (actual vs estimated vs
  unavailable), classification enforcement (private data never routes to
  external providers).
- Tool registry: closed set with JSON-schema-ish validation, permission
  class (read / write / approval-required), bounded input/output.
- Agent run loop: bounded steps, structured step records, tool-call
  records, budget reservation before provider call and settlement after,
  cancellation, deterministic replay from step records, evaluation hooks.
- Context builder: task + project + recent audit, bounded and redacted.
- Observability: run/step/tool timeline endpoints; desktop Agents view.

## Out of scope
Autonomous multi-agent collaboration, unrestricted shell/filesystem,
live paid provider verification, LangGraph as authority, Android/SaaS.
