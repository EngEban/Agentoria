#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

//! Agentoria validation desktop host with sidecar lifecycle management.
//!
//! The host launches the backend and runner `externalBin` sidecars with
//! `std::process` (no shell plugin, no extra WebView permissions),
//! delivers a fresh per-attempt session secret to the backend over its
//! stdin only, reports `ready` only after health + authenticated-status
//! checks pass, restarts with bounded backoff, and cleans up the whole
//! process tree on exit. The secret and backend port never reach the
//! WebView, argv, or logs. See `../README.md` for the full contract.

#[allow(dead_code)]
mod isolation;

use serde::Serialize;
use std::io::{self, BufRead, BufReader, Read, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{mpsc, Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};
use tauri::Manager;

const BACKEND_NAME: &str = "agentoria-backend";
const RUNNER_NAME: &str = "agentoria-runner";
const TARGET_TRIPLE: &str = env!("AGENTORIA_TARGET_TRIPLE");

const MAX_RESTARTS: u32 = 4; // after the initial attempt: 5 attempts total
const BACKOFF_BASE: Duration = Duration::from_millis(500);
const BACKOFF_CAP: Duration = Duration::from_secs(8);
const HEALTHY_RESET_AFTER: Duration = Duration::from_secs(60);
const RUNNER_READY_TIMEOUT: Duration = Duration::from_secs(10);
const HEALTH_TIMEOUT: Duration = Duration::from_secs(15);
const HEALTH_POLL: Duration = Duration::from_millis(100);
const MONITOR_POLL: Duration = Duration::from_millis(200);
const HEALTH_RECHECK: Duration = Duration::from_secs(5);
const HEALTH_FAILURE_LIMIT: u32 = 3;
const SHUTDOWN_GRACE: Duration = Duration::from_secs(2);
const MAX_CHILD_LINE_BYTES: usize = 8192;
const MAX_HTTP_RESPONSE_BYTES: u64 = 8192;
const MAX_PROXY_RESPONSE_BYTES: u64 = 1_048_576;
const MAX_PROXY_REQUEST_BYTES: usize = 65_536;

// ---------------------------------------------------------------------------
// Status exposed to the WebView (never contains secret or port)
// ---------------------------------------------------------------------------

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
struct StatusView {
    state: String,
    restarts: u32,
    detail: String,
}

impl StatusView {
    fn new(state: &str, restarts: u32, detail: &str) -> Self {
        Self {
            state: state.to_string(),
            restarts,
            detail: detail.to_string(),
        }
    }
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct AppInfo {
    name: &'static str,
    version: &'static str,
    platform: &'static str,
    native_runtime: bool,
    backend_status: String,
}

// ---------------------------------------------------------------------------
// Session secret: OS CSPRNG, scrubbed on drop, redacted Debug
// ---------------------------------------------------------------------------

struct Secret(String);

impl Secret {
    fn generate() -> io::Result<Self> {
        let mut bytes = [0u8; 32];
        fill_random(&mut bytes)?;
        let mut hex = String::with_capacity(64);
        for byte in bytes {
            hex.push_str(&format!("{byte:02x}"));
        }
        bytes.fill(0);
        Ok(Self(hex))
    }

    fn as_str(&self) -> &str {
        &self.0
    }
}

impl Drop for Secret {
    fn drop(&mut self) {
        // Best-effort scrub; the allocator may still hold copies made by
        // formatting/serialization, which is why the secret is never
        // logged, cloned into long-lived state, or sent to the WebView.
        unsafe {
            self.0.as_mut_vec().fill(0);
        }
    }
}

impl std::fmt::Debug for Secret {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("Secret([redacted])")
    }
}

#[cfg(unix)]
fn fill_random(buf: &mut [u8]) -> io::Result<()> {
    let mut file = std::fs::File::open("/dev/urandom")?;
    file.read_exact(buf)
}

#[cfg(windows)]
fn fill_random(buf: &mut [u8]) -> io::Result<()> {
    use windows_sys::Win32::Security::Cryptography::{
        BCryptGenRandom, BCRYPT_USE_SYSTEM_PREFERRED_RNG,
    };
    let status = unsafe {
        BCryptGenRandom(
            std::ptr::null_mut(),
            buf.as_mut_ptr(),
            buf.len() as u32,
            BCRYPT_USE_SYSTEM_PREFERRED_RNG,
        )
    };
    if status == 0 {
        Ok(())
    } else {
        Err(io::Error::other("BCryptGenRandom failed"))
    }
}

#[cfg(not(any(unix, windows)))]
fn fill_random(_buf: &mut [u8]) -> io::Result<()> {
    Err(io::Error::new(
        io::ErrorKind::Unsupported,
        "no OS CSPRNG binding for this platform",
    ))
}

// ---------------------------------------------------------------------------
// Windows Job Object containment (kill-on-close, terminate tree)
// ---------------------------------------------------------------------------

#[cfg(windows)]
struct JobObject {
    handle: usize, // HANDLE stored as usize so the type is Send
}

#[cfg(windows)]
impl JobObject {
    fn create() -> io::Result<Self> {
        use windows_sys::Win32::System::JobObjects::{
            CreateJobObjectW, JobObjectExtendedLimitInformation, SetInformationJobObject,
            JOBOBJECT_EXTENDED_LIMIT_INFORMATION, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
        };
        let handle = unsafe { CreateJobObjectW(std::ptr::null(), std::ptr::null()) };
        if handle.is_null() {
            return Err(io::Error::last_os_error());
        }
        let job = Self {
            handle: handle as usize,
        };
        let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = unsafe { std::mem::zeroed() };
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        let ok = unsafe {
            SetInformationJobObject(
                handle,
                JobObjectExtendedLimitInformation,
                &info as *const _ as *const std::ffi::c_void,
                std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
            )
        };
        if ok == 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(job)
    }

    fn assign(&self, child: &Child) -> io::Result<()> {
        use std::os::windows::io::AsRawHandle;
        use windows_sys::Win32::System::JobObjects::AssignProcessToJobObject;
        let ok = unsafe {
            AssignProcessToJobObject(self.handle as *mut std::ffi::c_void, child.as_raw_handle())
        };
        if ok == 0 {
            Err(io::Error::last_os_error())
        } else {
            Ok(())
        }
    }

    fn terminate(&self) {
        use windows_sys::Win32::System::JobObjects::TerminateJobObject;
        unsafe {
            TerminateJobObject(self.handle as *mut std::ffi::c_void, 1);
        }
    }
}

#[cfg(windows)]
impl Drop for JobObject {
    fn drop(&mut self) {
        use windows_sys::Win32::Foundation::CloseHandle;
        // KILL_ON_JOB_CLOSE: closing the last handle kills every process
        // still in the job — the backstop if the host dies abruptly.
        unsafe {
            CloseHandle(self.handle as *mut std::ffi::c_void);
        }
    }
}

/// Resume a process created with CREATE_SUSPENDED by finding its main
/// thread through a Toolhelp snapshot. Fails closed: the caller kills
/// the child if this returns an error.
#[cfg(windows)]
fn resume_suspended_process(pid: u32) -> io::Result<()> {
    use windows_sys::Win32::Foundation::{CloseHandle, INVALID_HANDLE_VALUE};
    use windows_sys::Win32::System::Diagnostics::ToolHelp::{
        CreateToolhelp32Snapshot, Thread32First, Thread32Next, TH32CS_SNAPTHREAD, THREADENTRY32,
    };
    use windows_sys::Win32::System::Threading::{OpenThread, ResumeThread, THREAD_SUSPEND_RESUME};

    unsafe {
        let snapshot = CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0);
        if snapshot == INVALID_HANDLE_VALUE {
            return Err(io::Error::last_os_error());
        }
        let mut entry: THREADENTRY32 = std::mem::zeroed();
        entry.dwSize = std::mem::size_of::<THREADENTRY32>() as u32;
        let mut result = Err(io::Error::new(
            io::ErrorKind::NotFound,
            "suspended sidecar thread not found",
        ));
        if Thread32First(snapshot, &mut entry) != 0 {
            loop {
                if entry.th32OwnerProcessID == pid {
                    let thread = OpenThread(THREAD_SUSPEND_RESUME, 0, entry.th32ThreadID);
                    if thread.is_null() {
                        result = Err(io::Error::last_os_error());
                    } else {
                        let previous = ResumeThread(thread);
                        CloseHandle(thread);
                        result = if previous == u32::MAX {
                            Err(io::Error::last_os_error())
                        } else {
                            Ok(())
                        };
                    }
                    break;
                }
                if Thread32Next(snapshot, &mut entry) == 0 {
                    break;
                }
            }
        } else {
            result = Err(io::Error::last_os_error());
        }
        CloseHandle(snapshot);
        result
    }
}

// ---------------------------------------------------------------------------
// Sidecar resolution
// ---------------------------------------------------------------------------

fn exe_file_name(name: &str) -> String {
    if cfg!(windows) {
        format!("{name}.exe")
    } else {
        name.to_string()
    }
}

fn sidecar_candidates(name: &str, resource_dir: Option<&Path>) -> Vec<PathBuf> {
    let mut candidates: Vec<PathBuf> = Vec::new();
    let mut push = |path: PathBuf| {
        if !candidates.contains(&path) {
            candidates.push(path);
        }
    };
    // Debug-only override for local development; compiled out of release
    // so a release binary cannot be redirected by the environment.
    #[cfg(debug_assertions)]
    {
        let var = if name == BACKEND_NAME {
            "AGENTORIA_BACKEND_BIN"
        } else {
            "AGENTORIA_RUNNER_BIN"
        };
        if let Ok(path) = std::env::var(var) {
            if !path.is_empty() {
                push(PathBuf::from(path));
            }
        }
    }
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            // Bundled externalBin layout: next to the app executable,
            // target-triple suffix stripped by the bundler.
            push(dir.join(exe_file_name(name)));
            push(dir.join("binaries").join(exe_file_name(name)));
            push(dir.join(exe_file_name(&format!("{name}-{TARGET_TRIPLE}"))));
        }
    }
    if let Some(dir) = resource_dir {
        push(dir.join(exe_file_name(name)));
        push(dir.join("binaries").join(exe_file_name(name)));
    }
    // Dev layout: src-tauri/binaries/<name>-<target-triple>[.exe].
    #[cfg(debug_assertions)]
    {
        let dev = Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("binaries")
            .join(exe_file_name(&format!("{name}-{TARGET_TRIPLE}")));
        push(dev);
    }
    candidates
}

fn resolve_sidecar(name: &str, resource_dir: Option<&Path>) -> Option<PathBuf> {
    sidecar_candidates(name, resource_dir)
        .into_iter()
        .find(|path| path.is_file())
}

// ---------------------------------------------------------------------------
// Child output draining (bounded lines, secret redaction, no pipe stalls)
// ---------------------------------------------------------------------------

fn read_capped_line(reader: &mut impl BufRead, out: &mut Vec<u8>, cap: usize) -> io::Result<usize> {
    out.clear();
    let mut total = 0usize;
    loop {
        let available = reader.fill_buf()?;
        if available.is_empty() {
            break;
        }
        let (chunk_len, found_newline) = match available.iter().position(|&b| b == b'\n') {
            Some(index) => (index + 1, true),
            None => (available.len(), false),
        };
        let keep = chunk_len.min(cap.saturating_sub(out.len()));
        out.extend_from_slice(&available[..keep]);
        reader.consume(chunk_len);
        total += chunk_len;
        if found_newline {
            break;
        }
    }
    Ok(total)
}

fn sanitize_line(raw: &[u8], redact: Option<&str>) -> String {
    let mut line = String::from_utf8_lossy(raw).trim_end().to_string();
    if let Some(secret) = redact {
        if !secret.is_empty() && line.contains(secret) {
            line = line.replace(secret, "[redacted]");
        }
    }
    line.chars().filter(|c| !c.is_control()).take(512).collect()
}

/// Drain a child stream to the host log. If `forward` is set, each line
/// is also sent to the supervisor (runner protocol); forwarding stops
/// silently when the receiver is gone but draining continues so the
/// child never blocks on a full pipe.
fn drain_stream<R: Read + Send + 'static>(
    stream: R,
    label: &'static str,
    redact: Option<Arc<str>>,
    forward: Option<mpsc::SyncSender<String>>,
) {
    thread::spawn(move || {
        let mut reader = BufReader::new(stream);
        let mut buf: Vec<u8> = Vec::new();
        loop {
            match read_capped_line(&mut reader, &mut buf, MAX_CHILD_LINE_BYTES) {
                Ok(0) | Err(_) => break,
                Ok(_) => {
                    let line = sanitize_line(&buf, redact.as_deref());
                    if !line.is_empty() {
                        eprintln!("[agentoria:{label}] {line}");
                    }
                    if let Some(sender) = &forward {
                        let _ = sender.try_send(line); // drop on full: bounded
                    }
                }
            }
        }
    });
}

// ---------------------------------------------------------------------------
// Loopback HTTP checks (health + authenticated status)
// ---------------------------------------------------------------------------

fn http_get_json(port: u16, path: &str, secret: Option<&Secret>) -> io::Result<serde_json::Value> {
    let addr = SocketAddr::from(([127, 0, 0, 1], port));
    let mut stream = TcpStream::connect_timeout(&addr, Duration::from_secs(2))?;
    stream.set_read_timeout(Some(Duration::from_secs(2)))?;
    stream.set_write_timeout(Some(Duration::from_secs(2)))?;
    // The session header goes only to the loopback backend that owns the
    // secret; it is never logged.
    let mut request =
        format!("GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n");
    if let Some(secret) = secret {
        request.push_str(&format!("X-Agentoria-Session: {}\r\n", secret.as_str()));
    }
    request.push_str("\r\n");
    stream.write_all(request.as_bytes())?;
    let mut response = Vec::new();
    stream
        .take(MAX_HTTP_RESPONSE_BYTES)
        .read_to_end(&mut response)?;
    let text = String::from_utf8_lossy(&response);
    let (head, body) = text
        .split_once("\r\n\r\n")
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "malformed HTTP response"))?;
    let status_ok = head
        .lines()
        .next()
        .map(|line| line.contains(" 200"))
        .unwrap_or(false);
    if !status_ok {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "non-200 HTTP response from backend",
        ));
    }
    serde_json::from_str(body.trim())
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidData, "backend returned non-JSON body"))
}

fn backend_is_ready(port: u16, secret: &Secret) -> bool {
    // Health identifies the service; the authenticated status check
    // proves the answering process holds this attempt's secret (guards
    // the ephemeral-port race against an unrelated local process).
    let health_ok = http_get_json(port, "/health", None)
        .map(|value| {
            value.get("status").and_then(|v| v.as_str()) == Some("ok")
                && matches!(
                    value.get("service").and_then(|v| v.as_str()),
                    Some("agentoria-backend") | Some("agentoria-control-plane")
                )
        })
        .unwrap_or(false);
    if !health_ok {
        return false;
    }
    http_get_json(port, "/api/status", Some(secret))
        .map(|value| value.get("status").and_then(|v| v.as_str()) == Some("protected-ok"))
        .unwrap_or(false)
}

fn pick_ephemeral_port() -> io::Result<u16> {
    let listener = TcpListener::bind(("127.0.0.1", 0))?;
    let port = listener.local_addr()?.port();
    drop(listener);
    Ok(port)
}

// ---------------------------------------------------------------------------
// Supervisor
// ---------------------------------------------------------------------------

struct Running {
    backend: Child,
    /// `None` only during early startup failure cleanup, before the
    /// runner has been spawned.
    runner: Option<Child>,
    runner_stdin: Option<ChildStdin>,
    #[cfg(windows)]
    job: JobObject,
}

enum Outcome {
    Shutdown,
    /// Failed before or after ready; `ready_for` is how long it stayed
    /// ready (zero if it never became ready).
    Failed {
        detail: &'static str,
        ready_for: Duration,
    },
}

/// Live backend connection for the native proxy. Held only in native
/// memory while the backend is verified ready; never sent to WebView.
#[derive(Clone)]
struct BackendConn {
    port: u16,
    secret: Arc<str>,
    owner_secret: Arc<str>,
}

struct Supervisor {
    status: Mutex<StatusView>,
    shutdown: AtomicBool,
    resource_dir: Option<PathBuf>,
    data_dir: Option<PathBuf>,
    conn: Mutex<Option<BackendConn>>,
    thread: Mutex<Option<JoinHandle<()>>>,
}

impl Supervisor {
    fn new(resource_dir: Option<PathBuf>, data_dir: Option<PathBuf>) -> Arc<Self> {
        Arc::new(Self {
            status: Mutex::new(StatusView::new("starting", 0, "sidecars not started yet")),
            shutdown: AtomicBool::new(false),
            resource_dir,
            data_dir,
            conn: Mutex::new(None),
            thread: Mutex::new(None),
        })
    }

    fn conn(&self) -> Option<BackendConn> {
        self.conn.lock().ok().and_then(|guard| guard.clone())
    }

    fn set_conn(&self, conn: Option<BackendConn>) {
        if let Ok(mut guard) = self.conn.lock() {
            *guard = conn;
        }
    }

    fn status(&self) -> StatusView {
        self.status
            .lock()
            .map(|guard| guard.clone())
            .unwrap_or_else(|_| StatusView::new("failed", 0, "status unavailable"))
    }

    fn set_status(&self, state: &str, restarts: u32, detail: &str) {
        eprintln!("[agentoria:supervisor] state={state} restarts={restarts} detail={detail}");
        if let Ok(mut guard) = self.status.lock() {
            *guard = StatusView::new(state, restarts, detail);
        }
    }

    fn start(self: &Arc<Self>) {
        let supervisor = Arc::clone(self);
        let handle = thread::spawn(move || supervisor.run());
        if let Ok(mut guard) = self.thread.lock() {
            *guard = Some(handle);
        }
    }

    /// Signal shutdown and join the supervisor thread. Cleanup inside
    /// the thread is bounded (grace + kill + reap), so joining cannot
    /// hang indefinitely on a stuck child.
    fn shutdown_and_join(&self) {
        self.shutdown.store(true, Ordering::SeqCst);
        let handle = self.thread.lock().ok().and_then(|mut guard| guard.take());
        if let Some(handle) = handle {
            let _ = handle.join();
        }
    }

    fn shutting_down(&self) -> bool {
        self.shutdown.load(Ordering::SeqCst)
    }

    fn sleep_interruptible(&self, duration: Duration) -> bool {
        let deadline = Instant::now() + duration;
        while Instant::now() < deadline {
            if self.shutting_down() {
                return false;
            }
            thread::sleep(
                Duration::from_millis(50).min(deadline.saturating_duration_since(Instant::now())),
            );
        }
        !self.shutting_down()
    }

    fn run(&self) {
        let mut restarts: u32 = 0;
        let mut consecutive_failures: u32 = 0;
        loop {
            if self.shutting_down() {
                break;
            }
            let state = if restarts == 0 {
                "starting"
            } else {
                "restarting"
            };
            self.set_status(state, restarts, "launching sidecars");
            match self.run_once(restarts) {
                Outcome::Shutdown => break,
                Outcome::Failed { detail, ready_for } => {
                    if self.shutting_down() {
                        break;
                    }
                    if ready_for >= HEALTHY_RESET_AFTER {
                        consecutive_failures = 0;
                    }
                    consecutive_failures += 1;
                    if consecutive_failures > MAX_RESTARTS {
                        self.set_status("failed", restarts, "restart limit reached");
                        return;
                    }
                    let shift = (consecutive_failures - 1).min(4);
                    let backoff = (BACKOFF_BASE * (1u32 << shift)).min(BACKOFF_CAP);
                    self.set_status("restarting", restarts, detail);
                    if !self.sleep_interruptible(backoff) {
                        break;
                    }
                    restarts += 1;
                }
            }
        }
        self.set_status("stopped", restarts, "sidecars stopped");
    }

    fn run_once(&self, restarts: u32) -> Outcome {
        let resource_dir = self.resource_dir.as_deref();
        let backend_path = match resolve_sidecar(BACKEND_NAME, resource_dir) {
            Some(path) => path,
            None => {
                eprintln!("[agentoria:supervisor] backend sidecar binary not found");
                return Outcome::Failed {
                    detail: "backend sidecar binary not found",
                    ready_for: Duration::ZERO,
                };
            }
        };
        let runner_path = match resolve_sidecar(RUNNER_NAME, resource_dir) {
            Some(path) => path,
            None => {
                eprintln!("[agentoria:supervisor] runner sidecar binary not found");
                return Outcome::Failed {
                    detail: "runner sidecar binary not found",
                    ready_for: Duration::ZERO,
                };
            }
        };
        let secret = match Secret::generate() {
            Ok(secret) => secret,
            Err(_) => {
                return Outcome::Failed {
                    detail: "could not generate session secret",
                    ready_for: Duration::ZERO,
                }
            }
        };
        let owner_secret = match Secret::generate() {
            Ok(secret) => secret,
            Err(_) => {
                return Outcome::Failed {
                    detail: "could not generate owner secret",
                    ready_for: Duration::ZERO,
                }
            }
        };
        let port = match pick_ephemeral_port() {
            Ok(port) => port,
            Err(_) => {
                return Outcome::Failed {
                    detail: "could not allocate a loopback port",
                    ready_for: Duration::ZERO,
                }
            }
        };

        #[cfg(windows)]
        let job = match JobObject::create() {
            Ok(job) => job,
            Err(_) => {
                return Outcome::Failed {
                    detail: "could not create Windows job object",
                    ready_for: Duration::ZERO,
                }
            }
        };

        // --- backend ---
        let mut backend_cmd = Command::new(&backend_path);
        backend_cmd
            .arg("--stdio-config")
            .env_clear()
            .envs(std::env::vars().filter(|(k, _)| {
                matches!(
                    k.as_str(),
                    "PATH" | "SystemRoot" | "TEMP" | "TMP" | "LANG" | "HOME" | "USERPROFILE"
                )
            }))
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        #[cfg(windows)]
        let mut backend = match spawn_contained(&mut backend_cmd, &job) {
            Ok(child) => child,
            Err(_) => {
                return Outcome::Failed {
                    detail: "backend sidecar failed to start",
                    ready_for: Duration::ZERO,
                }
            }
        };
        #[cfg(not(windows))]
        let mut backend = match spawn_contained(&mut backend_cmd) {
            Ok(child) => child,
            Err(_) => {
                return Outcome::Failed {
                    detail: "backend sidecar failed to start",
                    ready_for: Duration::ZERO,
                }
            }
        };
        let redact: Arc<str> = Arc::from(secret.as_str());
        if let Some(stdout) = backend.stdout.take() {
            drain_stream(stdout, "backend", Some(Arc::clone(&redact)), None);
        }
        if let Some(stderr) = backend.stderr.take() {
            drain_stream(stderr, "backend", Some(redact), None);
        }
        // Deliver port + secret over stdin only, then close it. The
        // backend reads exactly one JSON line (see backend.py).
        let db_path = self
            .data_dir
            .as_ref()
            .map(|dir| dir.join("agentoria.db"))
            .unwrap_or_else(|| std::env::temp_dir().join("agentoria-control-plane.db"));
        if let Some(parent) = db_path.parent() {
            let _ = std::fs::create_dir_all(parent);
        }
        let config_line = serde_json::json!({
            "port": port,
            "sessionSecret": secret.as_str(),
            "ownerSecret": owner_secret.as_str(),
            "dbPath": db_path.to_string_lossy(),
        })
        .to_string();
        let config_sent = backend
            .stdin
            .take()
            .map(|mut stdin| {
                stdin
                    .write_all(config_line.as_bytes())
                    .and_then(|_| stdin.write_all(b"\n"))
                    .and_then(|_| stdin.flush())
                    .is_ok()
            })
            .unwrap_or(false);
        if !config_sent {
            let mut running = Running {
                backend,
                runner: None,
                runner_stdin: None,
                #[cfg(windows)]
                job,
            };
            self.cleanup(&mut running);
            return Outcome::Failed {
                detail: "could not deliver backend configuration",
                ready_for: Duration::ZERO,
            };
        }

        // --- runner ---
        let mut runner_cmd = Command::new(&runner_path);
        runner_cmd
            .arg("serve")
            .env_clear()
            .envs(std::env::vars().filter(|(k, _)| {
                matches!(
                    k.as_str(),
                    "PATH" | "SystemRoot" | "TEMP" | "TMP" | "LANG" | "HOME" | "USERPROFILE"
                )
            }))
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        #[cfg(windows)]
        let runner = spawn_contained(&mut runner_cmd, &job);
        #[cfg(not(windows))]
        let runner = spawn_contained(&mut runner_cmd);
        let mut runner = match runner {
            Ok(child) => child,
            Err(_) => {
                let mut running = Running {
                    backend,
                    runner: None,
                    runner_stdin: None,
                    #[cfg(windows)]
                    job,
                };
                self.cleanup(&mut running);
                return Outcome::Failed {
                    detail: "runner sidecar failed to start",
                    ready_for: Duration::ZERO,
                };
            }
        };
        let (runner_tx, runner_rx) = mpsc::sync_channel::<String>(64); // bounded: flooding runner cannot grow host memory
        if let Some(stdout) = runner.stdout.take() {
            drain_stream(stdout, "runner", None, Some(runner_tx));
        }
        if let Some(stderr) = runner.stderr.take() {
            drain_stream(stderr, "runner", None, None);
        }
        let runner_stdin = runner.stdin.take();
        let mut running = Running {
            backend,
            runner: Some(runner),
            runner_stdin,
            #[cfg(windows)]
            job,
        };

        // --- ready gate: runner ready line, then backend health+auth ---
        if let Err(detail) = self.wait_runner_ready(&mut running, &runner_rx) {
            self.cleanup(&mut running);
            return if self.shutting_down() {
                Outcome::Shutdown
            } else {
                Outcome::Failed {
                    detail,
                    ready_for: Duration::ZERO,
                }
            };
        }
        if let Err(detail) = self.wait_backend_ready(&mut running, port, &secret) {
            self.cleanup(&mut running);
            return if self.shutting_down() {
                Outcome::Shutdown
            } else {
                Outcome::Failed {
                    detail,
                    ready_for: Duration::ZERO,
                }
            };
        }

        self.set_conn(Some(BackendConn {
            port,
            secret: Arc::from(secret.as_str()),
            owner_secret: Arc::from(owner_secret.as_str()),
        }));
        self.set_status(
            "ready",
            restarts,
            "backend health and authentication verified",
        );
        let ready_since = Instant::now();
        let outcome = self.monitor(&mut running, port, &secret, ready_since);
        self.cleanup(&mut running);
        outcome
    }

    fn wait_runner_ready(
        &self,
        running: &mut Running,
        runner_rx: &mpsc::Receiver<String>,
    ) -> Result<(), &'static str> {
        let deadline = Instant::now() + RUNNER_READY_TIMEOUT;
        loop {
            if self.shutting_down() {
                return Err("shutdown requested");
            }
            if runner_exited(running) {
                return Err("runner exited during startup");
            }
            if child_exited(&mut running.backend) {
                return Err("backend exited during startup");
            }
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                return Err("runner did not become ready in time");
            }
            match runner_rx.recv_timeout(remaining.min(Duration::from_millis(200))) {
                Ok(line) => {
                    let ready = serde_json::from_str::<serde_json::Value>(&line)
                        .map(|value| {
                            value.get("event").and_then(|v| v.as_str()) == Some("ready")
                                && value.get("service").and_then(|v| v.as_str())
                                    == Some("agentoria-runner")
                        })
                        .unwrap_or(false);
                    if ready {
                        return Ok(());
                    }
                    // Non-protocol runner output is already logged by the
                    // drain thread; keep waiting for the ready line.
                }
                Err(mpsc::RecvTimeoutError::Timeout) => continue,
                Err(mpsc::RecvTimeoutError::Disconnected) => {
                    return Err("runner output closed during startup");
                }
            }
        }
    }

    fn wait_backend_ready(
        &self,
        running: &mut Running,
        port: u16,
        secret: &Secret,
    ) -> Result<(), &'static str> {
        let deadline = Instant::now() + HEALTH_TIMEOUT;
        loop {
            if self.shutting_down() {
                return Err("shutdown requested");
            }
            if child_exited(&mut running.backend) {
                return Err("backend exited during startup");
            }
            if runner_exited(running) {
                return Err("runner exited during startup");
            }
            if backend_is_ready(port, secret) {
                return Ok(());
            }
            if Instant::now() >= deadline {
                return Err("backend health check timed out");
            }
            thread::sleep(HEALTH_POLL);
        }
    }

    fn monitor(
        &self,
        running: &mut Running,
        port: u16,
        secret: &Secret,
        ready_since: Instant,
    ) -> Outcome {
        let mut last_health_check = Instant::now();
        let mut consecutive_health_failures: u32 = 0;
        loop {
            if self.shutting_down() {
                return Outcome::Shutdown;
            }
            if child_exited(&mut running.backend) {
                return Outcome::Failed {
                    detail: "backend exited unexpectedly",
                    ready_for: ready_since.elapsed(),
                };
            }
            if runner_exited(running) {
                return Outcome::Failed {
                    detail: "runner exited unexpectedly",
                    ready_for: ready_since.elapsed(),
                };
            }
            if last_health_check.elapsed() >= HEALTH_RECHECK {
                last_health_check = Instant::now();
                if backend_is_ready(port, secret) {
                    consecutive_health_failures = 0;
                } else {
                    consecutive_health_failures += 1;
                    if consecutive_health_failures >= HEALTH_FAILURE_LIMIT {
                        return Outcome::Failed {
                            detail: "backend health check failed repeatedly",
                            ready_for: ready_since.elapsed(),
                        };
                    }
                }
            }
            thread::sleep(MONITOR_POLL);
        }
    }

    /// Graceful-then-forced tree cleanup. Always reaps both children.
    fn cleanup(&self, running: &mut Running) {
        // Proxy must stop forwarding before the backend goes away; a
        // restarted attempt publishes a fresh conn with fresh secrets.
        self.set_conn(None);
        if let Some(mut stdin) = running.runner_stdin.take() {
            let _ = stdin.write_all(b"shutdown\n");
            let _ = stdin.flush();
            drop(stdin);
        }
        terminate_backend(&running.backend);
        let deadline = Instant::now() + SHUTDOWN_GRACE;
        while Instant::now() < deadline {
            let backend_done = child_exited(&mut running.backend);
            let runner_done = runner_exited(running);
            if backend_done && runner_done {
                break;
            }
            thread::sleep(Duration::from_millis(50));
        }
        kill_tree(running);
        reap(&mut running.backend);
        if let Some(runner) = running.runner.as_mut() {
            reap(runner);
        }
        // Dropping `running` closes the Windows job handle, whose
        // kill-on-close flag is the final backstop.
    }
}

fn child_exited(child: &mut Child) -> bool {
    matches!(child.try_wait(), Ok(Some(_)) | Err(_))
}

fn runner_exited(running: &mut Running) -> bool {
    match running.runner.as_mut() {
        Some(runner) => child_exited(runner),
        None => true,
    }
}

fn reap(child: &mut Child) {
    let _ = child.wait();
}

// ---------------------------------------------------------------------------
// Contained spawn + tree termination per platform
// ---------------------------------------------------------------------------

#[cfg(unix)]
fn spawn_contained(cmd: &mut Command) -> io::Result<Child> {
    use std::os::unix::process::CommandExt;
    // Own process group: the PyInstaller onefile bootloader child stays
    // in the group, so signalling -pgid reaches the whole tree.
    cmd.process_group(0);
    cmd.spawn()
}

#[cfg(windows)]
fn spawn_contained(cmd: &mut Command, job: &JobObject) -> io::Result<Child> {
    use std::os::windows::process::CommandExt;
    use windows_sys::Win32::System::Threading::{CREATE_NO_WINDOW, CREATE_SUSPENDED};
    // Suspended first: the process cannot spawn children before it is
    // inside the job object. Any failure kills it (fail closed).
    cmd.creation_flags(CREATE_SUSPENDED | CREATE_NO_WINDOW);
    let mut child = cmd.spawn()?;
    if let Err(error) = job
        .assign(&child)
        .and_then(|_| resume_suspended_process(child.id()))
    {
        job.terminate();
        let _ = child.kill();
        let _ = child.wait();
        return Err(error);
    }
    Ok(child)
}

#[cfg(not(any(unix, windows)))]
fn spawn_contained(cmd: &mut Command) -> io::Result<Child> {
    cmd.spawn()
}

/// Graceful backend termination: SIGTERM to its process group on
/// Unix. On Windows there is no SIGTERM equivalent for console-less
/// sidecars, so the job is terminated in `kill_tree` after the grace
/// period (the runner still gets its stdin shutdown first).
fn terminate_backend(backend: &Child) {
    #[cfg(unix)]
    {
        let pgid = backend.id() as i32;
        unsafe {
            libc::kill(-pgid, libc::SIGTERM);
        }
    }
    #[cfg(not(unix))]
    {
        let _ = backend;
    }
}

fn kill_tree(running: &mut Running) {
    #[cfg(unix)]
    {
        let mut pgids = vec![running.backend.id() as i32];
        if let Some(runner) = running.runner.as_ref() {
            pgids.push(runner.id() as i32);
        }
        for pgid in pgids {
            unsafe {
                libc::kill(-pgid, libc::SIGKILL);
            }
        }
    }
    #[cfg(windows)]
    {
        running.job.terminate();
    }
    let _ = running.backend.kill();
    if let Some(runner) = running.runner.as_mut() {
        let _ = runner.kill();
    }
}

// ---------------------------------------------------------------------------
// Native Control Plane proxy (Batch 02)
//
// The WebView may only invoke this command with a method + path + JSON
// body. The native host validates the request shape, attaches the
// session secret (and the owner secret only for approval decisions,
// which is the human owner's click in the UI), and forwards to the
// loopback backend. Secrets and the backend port never reach WebView
// JavaScript, and arbitrary URLs/hosts cannot be expressed.
// ---------------------------------------------------------------------------

fn validate_cp_request(method: &str, path: &str) -> Result<(), String> {
    if !matches!(method, "GET" | "POST" | "PATCH") {
        return Err("method not allowed".to_string());
    }
    let path_only = path.split('?').next().unwrap_or("");
    if !path_only.starts_with("/api/v1/")
        || path.contains("..")
        || path.contains("//")
        || path.contains('\\')
        || path.chars().any(|c| c.is_control() || c == ' ' || c == '#')
        || path.len() > 512
    {
        return Err("path not allowed".to_string());
    }
    Ok(())
}

fn is_approval_decision(method: &str, path: &str) -> bool {
    if method != "POST" {
        return false;
    }
    let path_only = path.split('?').next().unwrap_or("");
    let parts: Vec<&str> = path_only.split('/').collect();
    parts.len() == 6
        && parts[1] == "api"
        && parts[2] == "v1"
        && parts[3] == "approvals"
        && !parts[4].is_empty()
        && matches!(parts[5], "approve" | "reject")
}

fn decode_chunked(body: &[u8]) -> Option<Vec<u8>> {
    let mut out = Vec::new();
    let mut rest = body;
    loop {
        let line_end = rest.windows(2).position(|w| w == b"\r\n")?;
        let size_str = std::str::from_utf8(&rest[..line_end]).ok()?.trim();
        let size = usize::from_str_radix(size_str.split(';').next()?, 16).ok()?;
        rest = &rest[line_end + 2..];
        if size == 0 {
            return Some(out);
        }
        if rest.len() < size + 2 {
            return None;
        }
        out.extend_from_slice(&rest[..size]);
        if &rest[size..size + 2] != b"\r\n" {
            return None;
        }
        rest = &rest[size + 2..];
    }
}

fn cp_forward(
    conn: &BackendConn,
    method: &str,
    path: &str,
    body: Option<&serde_json::Value>,
) -> Result<serde_json::Value, String> {
    validate_cp_request(method, path)?;
    let payload = match body {
        Some(value) if !value.is_null() => {
            serde_json::to_vec(value).map_err(|_| "request body is not serializable".to_string())?
        }
        _ => Vec::new(),
    };
    if payload.len() > MAX_PROXY_REQUEST_BYTES {
        return Err("request body too large".to_string());
    }
    let addr = SocketAddr::from(([127, 0, 0, 1], conn.port));
    let mut stream = TcpStream::connect_timeout(&addr, Duration::from_secs(2))
        .map_err(|_| "control plane unavailable".to_string())?;
    stream
        .set_read_timeout(Some(Duration::from_secs(5)))
        .map_err(|_| "control plane unavailable".to_string())?;
    stream
        .set_write_timeout(Some(Duration::from_secs(5)))
        .map_err(|_| "control plane unavailable".to_string())?;
    let mut request = format!(
        "{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{}\r\nConnection: close\r\nX-Agentoria-Session: {}\r\n",
        conn.port, conn.secret
    );
    if is_approval_decision(method, path) {
        request.push_str(&format!("X-Agentoria-Owner: {}\r\n", conn.owner_secret));
    }
    if !payload.is_empty() {
        request.push_str("Content-Type: application/json\r\n");
    }
    request.push_str(&format!("Content-Length: {}\r\n\r\n", payload.len()));
    stream
        .write_all(request.as_bytes())
        .and_then(|_| stream.write_all(&payload))
        .map_err(|_| "control plane unavailable".to_string())?;
    let mut response = Vec::new();
    stream
        .take(MAX_PROXY_RESPONSE_BYTES + 1)
        .read_to_end(&mut response)
        .map_err(|_| "control plane unavailable".to_string())?;
    if response.len() as u64 > MAX_PROXY_RESPONSE_BYTES {
        return Err("control plane response too large".to_string());
    }
    let split = response
        .windows(4)
        .position(|w| w == b"\r\n\r\n")
        .ok_or_else(|| "malformed control plane response".to_string())?;
    let head = String::from_utf8_lossy(&response[..split]).to_string();
    let raw_body = &response[split + 4..];
    let status: u16 = head
        .lines()
        .next()
        .and_then(|line| line.split_whitespace().nth(1))
        .and_then(|code| code.parse().ok())
        .ok_or_else(|| "malformed control plane response".to_string())?;
    let body_bytes = if head
        .to_ascii_lowercase()
        .contains("transfer-encoding: chunked")
    {
        decode_chunked(raw_body).ok_or_else(|| "malformed control plane response".to_string())?
    } else {
        raw_body.to_vec()
    };
    let value: serde_json::Value = serde_json::from_slice(&body_bytes)
        .map_err(|_| "control plane returned non-JSON body".to_string())?;
    if status >= 400 {
        let detail = value
            .get("error")
            .and_then(|v| v.as_str())
            .unwrap_or("request failed");
        let detail: String = detail
            .chars()
            .filter(|c| !c.is_control())
            .take(200)
            .collect();
        return Err(format!("control plane {status}: {detail}"));
    }
    Ok(value)
}

#[tauri::command]
fn control_plane_request(
    supervisor: tauri::State<'_, Arc<Supervisor>>,
    method: String,
    path: String,
    body: Option<serde_json::Value>,
) -> Result<serde_json::Value, String> {
    let conn = supervisor
        .conn()
        .ok_or_else(|| "control plane unavailable".to_string())?;
    cp_forward(&conn, &method, &path, body.as_ref())
}

// ---------------------------------------------------------------------------
// Tauri commands and entry point
// ---------------------------------------------------------------------------

#[tauri::command]
fn app_info(supervisor: tauri::State<'_, Arc<Supervisor>>) -> AppInfo {
    AppInfo {
        name: "Agentoria Validation",
        version: env!("CARGO_PKG_VERSION"),
        platform: std::env::consts::OS,
        native_runtime: true,
        backend_status: supervisor.status().state,
    }
}

#[tauri::command]
fn backend_status(supervisor: tauri::State<'_, Arc<Supervisor>>) -> StatusView {
    supervisor.status()
}

fn main() {
    let app = tauri::Builder::default()
        .setup(|app| {
            let resource_dir = app.path().resource_dir().ok();
            let data_dir = app.path().app_data_dir().ok();
            let supervisor = Supervisor::new(resource_dir, data_dir);
            app.manage(Arc::clone(&supervisor));
            supervisor.start();
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            app_info,
            backend_status,
            control_plane_request
        ])
        .build(tauri::generate_context!())
        .expect("error while building Agentoria validation host");

    app.run(|app_handle, event| match event {
        tauri::RunEvent::ExitRequested { .. } | tauri::RunEvent::Exit => {
            if let Some(supervisor) = app_handle.try_state::<Arc<Supervisor>>() {
                supervisor.shutdown_and_join();
            }
        }
        _ => {}
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn capped_line_truncates_but_consumes_to_newline() {
        let data = b"0123456789abcdef\nnext\n";
        let mut reader = BufReader::new(&data[..]);
        let mut buf = Vec::new();
        let total = read_capped_line(&mut reader, &mut buf, 8).unwrap();
        assert_eq!(total, 17);
        assert_eq!(buf.len(), 8);
        let total = read_capped_line(&mut reader, &mut buf, 8).unwrap();
        assert_eq!(total, 5);
        assert_eq!(&buf, b"next\n");
    }

    #[test]
    fn sanitize_redacts_secret_and_truncates() {
        let secret = "deadbeefcafe";
        let line = sanitize_line(format!("token {secret} leaked").as_bytes(), Some(secret));
        assert_eq!(line, "token [redacted] leaked");
        let long = sanitize_line(&vec![b'x'; 2000], None);
        assert_eq!(long.chars().count(), 512);
    }

    #[test]
    fn generated_secrets_are_64_hex_chars_and_distinct() {
        let first = Secret::generate().unwrap();
        let second = Secret::generate().unwrap();
        assert_eq!(first.as_str().len(), 64);
        assert!(first.as_str().chars().all(|c| c.is_ascii_hexdigit()));
        assert_ne!(first.as_str(), second.as_str());
        assert_eq!(format!("{first:?}"), "Secret([redacted])");
    }

    #[test]
    fn exe_file_name_matches_platform() {
        let name = exe_file_name("agentoria-backend");
        if cfg!(windows) {
            assert_eq!(name, "agentoria-backend.exe");
        } else {
            assert_eq!(name, "agentoria-backend");
        }
    }
    #[test]
    fn cp_request_validation_is_strict() {
        assert!(validate_cp_request("GET", "/api/v1/projects").is_ok());
        assert!(validate_cp_request("POST", "/api/v1/approvals?status=pending").is_ok());
        assert!(validate_cp_request("DELETE", "/api/v1/projects").is_err());
        assert!(validate_cp_request("GET", "/api/status").is_err());
        assert!(validate_cp_request("GET", "/api/v1/../health").is_err());
        assert!(validate_cp_request("GET", "//evil.example/api/v1/projects").is_err());
        assert!(validate_cp_request("GET", "/api/v1/projects\\@evil").is_err());
        assert!(validate_cp_request("GET", "/api/v1/projects x").is_err());
    }

    #[test]
    fn owner_secret_only_for_approval_decisions() {
        assert!(is_approval_decision(
            "POST",
            "/api/v1/approvals/abc/approve"
        ));
        assert!(is_approval_decision("POST", "/api/v1/approvals/abc/reject"));
        assert!(!is_approval_decision(
            "POST",
            "/api/v1/approvals/abc/cancel"
        ));
        assert!(!is_approval_decision(
            "GET",
            "/api/v1/approvals/abc/approve"
        ));
        assert!(!is_approval_decision("POST", "/api/v1/projects"));
        assert!(!is_approval_decision("POST", "/api/v1/approvals//approve"));
    }

    #[test]
    fn chunked_decoding_round_trip_and_rejects_truncation() {
        assert_eq!(
            decode_chunked(b"4\r\nWiki\r\n5\r\npedia\r\n0\r\n\r\n").unwrap(),
            b"Wikipedia"
        );
        assert!(decode_chunked(b"4\r\nWi").is_none());
        assert!(decode_chunked(b"zz\r\nWiki\r\n").is_none());
    }
}
