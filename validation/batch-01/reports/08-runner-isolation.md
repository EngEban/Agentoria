# Prompt 08 — Local Agent Runner & Attempt Isolation Spike

**Status: PASS (Linux prototype); Windows isolation mechanism NOT RUN**

## Architecture
Each attempt: UUID attempt_id/run_id, private workspace seeded by copy from original snapshot, monotonic fencing token, lease status, process list. Every write/read/artifact/promotion validates active attempt + latest token + resolved path inside workspace. Promotion copies only diffed files to a separate target after caller validation; original project never written. Git Worktree isolation also tested separately; worktree is not treated as OS sandbox.

## Evidence — 6 passed
- Stale attempt A after expiry/new token for B: write, artifact registration, and promotion all rejected/logged; B unaffected; original untouched.
- `../` traversal rejected; symlink-to-original escape rejected via resolved-path check.
- Diff + controlled promotion to separate target; invalid syntax Golden Task fails compile gate and is not promoted.
- Child writer process cancelled on expiry (process-group SIGTERM); late write did not occur.
- Git worktree change does not modify main worktree file.

## Threat model / gaps
Path validation + fencing do **not** stop arbitrary code running as the user from reading/writing outside workspace, network access, or secret theft. Before untrusted code execution: Windows Job Objects/restricted token/AppContainer or equivalent evaluation, command allowlist, network policy, secret isolation, resource limits. Junction/reparse-point behavior on Windows NOT RUN. ADR-004 remains Proposed.
