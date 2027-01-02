# Agentoria Validation Desktop Shell — Sidecar Lifecycle (Checkpoint L)

Tauri 2 host (`src-tauri/src/main.rs`) that launches the two Python
sidecars declared as `bundle.externalBin` in `src-tauri/tauri.conf.json`
(`binaries/agentoria-backend`, `binaries/agentoria-runner`) with
`std::process` — no shell plugin, no extra WebView permissions. The
WebView only ever sees `app_info` and `backend_status`
(state / restart count / non-sensitive detail). The session secret and
the backend port never reach the WebView, argv, or logs.

## Lifecycle

1. **Resolve** each sidecar binary, in order: debug-only env override
   (`AGENTORIA_BACKEND_BIN` / `AGENTORIA_RUNNER_BIN`, compiled out of
   release builds), next to the app executable (bundled `externalBin`
   layout, target-triple suffix stripped), `binaries/` next to the
   executable, Tauri resource dir (plain and `binaries/`), triple-suffixed
   name next to the executable, and in debug builds
   `src-tauri/binaries/<name>-<target-triple>` (dev layout). The triple
   is the exact build target, emitted by `build.rs` as
   `AGENTORIA_TARGET_TRIPLE`. Missing binary = failed state, no spawn.
2. **Secret**: 32 bytes from the OS CSPRNG (`/dev/urandom` on Unix,
   `BCryptGenRandom` with the system-preferred RNG on Windows),
   hex-encoded, generated fresh per attempt (rotated on every restart),
   scrubbed from memory on drop, redacted from drained child output.
   It is sent to the backend only as one JSON line on its stdin
   (`{"port":…,"sessionSecret":…}` with `--stdio-config`), matching
   `spikes/python-sidecars/src/backend.py`. The inherited
   `AGENTORIA_VALIDATION_SESSION` env var is explicitly removed from
   the child environment.
3. **Containment before execution**: on Windows each child is created
   `CREATE_SUSPENDED | CREATE_NO_WINDOW`, assigned to a per-attempt Job
   Object with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, then resumed
   (main thread found via Toolhelp snapshot). If job creation,
   assignment, or resume fails, the child is killed and the attempt
   fails closed — no uncontained sidecar runs. On Unix each child gets
   its own process group (`process_group(0)`) so the whole tree
   (including the PyInstaller onefile child) can be signalled.
4. **Ready gate**: the runner must print its `{"event":"ready"}` line
   (10 s bound), then the backend must answer `GET /health` identifying
   as `agentoria-backend` **and** `GET /api/status` with the session
   header (15 s bound, loopback only, bounded response size). Only
   then does `backend_status` report `ready`. The ephemeral port is
   picked by binding `127.0.0.1:0` and releasing it; the authenticated
   status check proves the answering process holds the secret.
5. **Monitor**: both children are polled (`try_wait`, 200 ms); backend
   health+auth is re-checked every 5 s and 3 consecutive failures
   trigger a restart. Child stdout/stderr are drained on threads with
   an 8 KiB per-line cap (truncated, secret-redacted) so a flooding
   child cannot block on a full pipe or grow host memory.
6. **Bounded restart**: unexpected exit or repeated health failure
   restarts both sidecars together with exponential backoff
   (0.5 s doubling, capped at 8 s), at most **4 restarts** after
   consecutive failures (5 attempts total), then state `failed`.
   A run that stayed ready ≥ 60 s resets the consecutive-failure
   budget. Every restart uses a fresh secret and port.
7. **Shutdown**: on Tauri `ExitRequested`/`Exit` the supervisor is
   signalled and joined (bounded): runner gets `shutdown` on stdin,
   backend process group gets SIGTERM (Unix) / the Job Object is
   terminated (Windows), 2 s grace, then SIGKILL / job termination +
   `kill`, and both children are reaped. Closing the job handle is a
   kill-on-close backstop even if the host dies abruptly.

States: `starting`, `ready`, `restarting`, `failed`, `stopped`
(plus `unavailable` in the browser-preview frontend fallback).

## Toolchain and lockfile

- Rust is pinned by `rust-toolchain.toml` at the **repository root**
  (channel `1.101.0`, minimal profile + `rustfmt`/`clippy`) so rustup
  finds it for any cargo invocation inside the repo.
- `src-tauri/Cargo.lock` is committed (generated with the pinned
  toolchain's cargo). CI should build with `--locked` (the validation
  workflow already does so when the lockfile exists). To regenerate
  after a dependency change:

  ```sh
  cargo generate-lockfile --manifest-path validation/batch-01/spikes/desktop-shell/src-tauri/Cargo.toml
  # then verify:
  cargo check --locked --manifest-path validation/batch-01/spikes/desktop-shell/src-tauri/Cargo.toml
  ```

  If the lockfile is ever absent in CI, the generation step is exactly
  the `cargo generate-lockfile` command above, followed by committing
  the result — builds without it are not reproducible and must be
  reported as such.

## Icons (placeholder)

`src-tauri/build.rs` deterministically generates the placeholder icon
set (`icons/32x32.png`, `128x128.png`, `128x128@2x.png`, `icon.ico`
with 16/32/48/256 PNG entries) from committed code if the files are
missing, before `tauri_build` runs — so local builds, CI, and the NSIS
bundler always find them without committing binaries. To use real
artwork later, drop files with the same names into `src-tauri/icons/`
(the generator never overwrites existing files) and remove the
`icons/` line from `.gitignore`.

## Verification status

- Frontend build and Rust checks are recorded in the Checkpoint L
  report. Windows runtime behaviour (Job Object containment, NSIS
  bundle, sidecar launch from the installed app) is **not proven**
  until the Windows CI job / a Windows host runs it; a Linux
  `cargo check --target x86_64-pc-windows-msvc` proves the Windows
  code compiles and type-checks, not that it runs.
- Known residual risks: ephemeral-port bind race (mitigated by the
  authenticated status check), a local attacker who can already run
  code as the user is out of scope for the loopback secret, and the
  runner protocol is line-based stdin/stdout (no auth — it never
  receives the secret and opens no socket).
