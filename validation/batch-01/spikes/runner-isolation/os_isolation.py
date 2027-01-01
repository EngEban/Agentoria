"""OS-level isolation capability assessment (Batch 01R.1 recovery).

Honesty boundary: NOTHING in this spike provides OS-level isolation for
agent-generated code. Path validation, per-run fencing, dir_fd/O_NOFOLLOW
file access, and Git worktrees constrain only cooperative callers of this
API; a child process running with the user's privileges can ignore them.

Status: BLOCKED for any 'safe execution of untrusted/agent code' claim.
Required platform designs before such a claim may be made:
- Windows: restricted token / AppContainer or separate low-privilege user,
  Job Object (process-tree kill, CPU/memory limits), ACL-scoped workspace,
  no inherited handles except explicit pipes, network policy, junction and
  reparse-point tests on a clean Windows 11 machine.
- Linux: user+mount+network namespaces (or Landlock + seccomp), cgroup v2
  CPU/memory/pids limits, dropped capabilities, no_new_privs, bind-mounted
  workspace only, escape tests (symlink, /proc, fd inheritance).
Each requires platform integration tests; documentation alone proves nothing.
"""

import platform


def capability_report():
    return {
        "platform": platform.system(),
        "os_level_isolation": "BLOCKED",
        "safe_untrusted_code_execution": "BLOCKED",
        "filesystem_checks": "application-level only (POSIX dir_fd/O_NOFOLLOW); not a sandbox",
        "git_worktree_is_sandbox": False,
        "required": [
            "OS isolation boundary per platform design in module docstring",
            "platform integration/escape tests",
            "resource-exhaustion limits",
        ],
    }
