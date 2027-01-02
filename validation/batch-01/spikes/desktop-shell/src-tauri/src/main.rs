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

mod approval_detail;
#[allow(dead_code)]
mod isolation;

#[cfg(windows)]
use approval_detail::dialog_pages;
use approval_detail::{
    escape_dialog_text, full_field, is_native_approval_detail_fetch, now_epoch,
    parse_owner_action_body, render_agent_approval_detail, valid_id,
    validate_agent_approval_detail, AgentApprovalDetail, OwnerActionBody,
};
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
const REAP_TIMEOUT: Duration = Duration::from_secs(5);
const REAP_KILL_TIMEOUT: Duration = Duration::from_secs(2);
const MAX_CHILD_LINE_BYTES: usize = 8192;
const MAX_HTTP_RESPONSE_BYTES: u64 = 8192;
const MAX_PROXY_RESPONSE_BYTES: u64 = 1_048_576;
const MAX_PROXY_REQUEST_BYTES: usize = 65_536;
/// Total wall-clock deadlines for loopback HTTP (H3). Per-read socket
/// timeouts alone are reset by every dripped byte, so a slow-drip
/// backend could hold a health check / proxy call open indefinitely;
/// every connect/write/read below is bounded by one shared deadline.
const HTTP_TOTAL_TIMEOUT: Duration = Duration::from_secs(6);
const PROXY_TOTAL_TIMEOUT: Duration = Duration::from_secs(30);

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

fn sanitize_line(raw: &[u8], redact: &[&str]) -> String {
    let mut line = String::from_utf8_lossy(raw).trim_end().to_string();
    for secret in redact {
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
    redact: Vec<Arc<str>>,
    forward: Option<mpsc::SyncSender<String>>,
) {
    thread::spawn(move || {
        let mut reader = BufReader::new(stream);
        let mut buf: Vec<u8> = Vec::new();
        loop {
            match read_capped_line(&mut reader, &mut buf, MAX_CHILD_LINE_BYTES) {
                Ok(0) | Err(_) => break,
                Ok(_) => {
                    let secrets: Vec<&str> = redact.iter().map(|s| s.as_ref()).collect();
                    let line = sanitize_line(&buf, &secrets);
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

fn remaining(deadline: Instant) -> io::Result<Duration> {
    let left = deadline.saturating_duration_since(Instant::now());
    if left.is_zero() {
        Err(io::Error::new(
            io::ErrorKind::TimedOut,
            "loopback HTTP total deadline exceeded",
        ))
    } else {
        Ok(left)
    }
}

fn connect_deadline(addr: &SocketAddr, deadline: Instant, cap: Duration) -> io::Result<TcpStream> {
    TcpStream::connect_timeout(addr, cap.min(remaining(deadline)?))
}

fn write_all_deadline(stream: &mut TcpStream, bytes: &[u8], deadline: Instant) -> io::Result<()> {
    let mut written = 0;
    while written < bytes.len() {
        stream.set_write_timeout(Some(remaining(deadline)?))?;
        match stream.write(&bytes[written..]) {
            Ok(0) => {
                return Err(io::Error::new(
                    io::ErrorKind::WriteZero,
                    "loopback HTTP write closed",
                ))
            }
            Ok(n) => written += n,
            Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
            Err(error) => return Err(error),
        }
    }
    Ok(())
}

/// Read until EOF, at most `cap` bytes, but never past `deadline`:
/// the socket timeout is re-armed to the *remaining* total budget
/// before every read, so dripped bytes cannot extend the call (H3).
fn read_to_end_deadline(
    stream: &mut TcpStream,
    cap: u64,
    deadline: Instant,
) -> io::Result<Vec<u8>> {
    let mut out = Vec::new();
    let mut chunk = [0u8; 8192];
    loop {
        if out.len() as u64 >= cap {
            break;
        }
        stream.set_read_timeout(Some(remaining(deadline)?))?;
        let want = ((cap - out.len() as u64).min(chunk.len() as u64)) as usize;
        match stream.read(&mut chunk[..want]) {
            Ok(0) => break,
            Ok(n) => out.extend_from_slice(&chunk[..n]),
            Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
            Err(error) => return Err(error),
        }
    }
    Ok(out)
}

fn http_get_json(port: u16, path: &str, secret: Option<&Secret>) -> io::Result<serde_json::Value> {
    let deadline = Instant::now() + HTTP_TOTAL_TIMEOUT;
    let addr = SocketAddr::from(([127, 0, 0, 1], port));
    let mut stream = connect_deadline(&addr, deadline, Duration::from_secs(2))?;
    // The session header goes only to the loopback backend that owns the
    // secret; it is never logged.
    let mut request =
        format!("GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n");
    if let Some(secret) = secret {
        request.push_str(&format!("X-Agentoria-Session: {}\r\n", secret.as_str()));
    }
    request.push_str("\r\n");
    write_all_deadline(&mut stream, request.as_bytes(), deadline)?;
    let response = read_to_end_deadline(&mut stream, MAX_HTTP_RESPONSE_BYTES, deadline)?;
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

        // Fail closed on the data directory: never fall back to a
        // predictable shared temp DB (another local process could
        // pre-create/symlink it, and data would silently vanish or be
        // shared across installs). No app data dir => no backend.
        let db_path = match self.data_dir.as_ref() {
            Some(dir) => dir.join("agentoria.db"),
            None => {
                return Outcome::Failed {
                    detail: "app data directory unavailable; refusing temp DB fallback",
                    ready_for: Duration::ZERO,
                };
            }
        };
        if let Some(parent) = db_path.parent() {
            if std::fs::create_dir_all(parent).is_err() {
                return Outcome::Failed {
                    detail: "could not create app data directory",
                    ready_for: Duration::ZERO,
                };
            }
        }

        // --- backend ---
        let mut backend_cmd = Command::new(&backend_path);
        backend_cmd
            .arg("--stdio-config")
            .env_clear()
            .envs(std::env::vars().filter(|(k, _)| {
                // Windows env names are case-insensitive ("Path" is
                // common); match accordingly and keep the variables
                // the sidecars legitimately need.
                matches!(
                    k.to_ascii_uppercase().as_str(),
                    "PATH"
                        | "SYSTEMROOT"
                        | "WINDIR"
                        | "TEMP"
                        | "TMP"
                        | "LANG"
                        | "HOME"
                        | "USERPROFILE"
                        | "APPDATA"
                        | "LOCALAPPDATA"
                        | "PATHEXT"
                        | "COMSPEC"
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
        // Both secrets are redacted from child output: a backend log
        // line echoing its config must not leak either credential.
        let redact: Vec<Arc<str>> =
            vec![Arc::from(secret.as_str()), Arc::from(owner_secret.as_str())];
        if let Some(stdout) = backend.stdout.take() {
            drain_stream(stdout, "backend", redact.clone(), None);
        }
        if let Some(stderr) = backend.stderr.take() {
            drain_stream(stderr, "backend", redact, None);
        }
        // Deliver port + secret over stdin only, then close it. The
        // backend reads exactly one JSON line (see backend.py).
        let config_line = serde_json::json!({
            "port": port,
            "sessionSecret": secret.as_str(),
            "ownerSecret": owner_secret.as_str(),
            "dbPath": match db_path.to_str() {
                Some(path) => path,
                None => {
                    return Outcome::Failed {
                        detail: "app data path is not valid UTF-8; refusing lossy DB path",
                        ready_for: Duration::ZERO,
                    };
                }
            },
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
                // Windows env names are case-insensitive ("Path" is
                // common); match accordingly and keep the variables
                // the sidecars legitimately need.
                matches!(
                    k.to_ascii_uppercase().as_str(),
                    "PATH"
                        | "SYSTEMROOT"
                        | "WINDIR"
                        | "TEMP"
                        | "TMP"
                        | "LANG"
                        | "HOME"
                        | "USERPROFILE"
                        | "APPDATA"
                        | "LOCALAPPDATA"
                        | "PATHEXT"
                        | "COMSPEC"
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
            drain_stream(stdout, "runner", Vec::new(), Some(runner_tx));
        }
        if let Some(stderr) = runner.stderr.take() {
            drain_stream(stderr, "runner", Vec::new(), None);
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

/// Bounded reap: a child that ignores SIGKILL/job termination (or a
/// wedged wait) must not hang shutdown forever. Poll `try_wait` until
/// the deadline, kill once more, poll briefly, then give up loudly
/// (the OS reaps on host exit; the job kill-on-close is the backstop).
fn reap(child: &mut Child) {
    reap_bounded(child, REAP_TIMEOUT, REAP_KILL_TIMEOUT);
}

fn reap_bounded(child: &mut Child, timeout: Duration, kill_timeout: Duration) -> bool {
    let deadline = Instant::now() + timeout;
    loop {
        match child.try_wait() {
            Ok(Some(_)) => return true,
            Ok(None) => {
                if Instant::now() >= deadline {
                    break;
                }
                thread::sleep(Duration::from_millis(25));
            }
            Err(_) => return true, // already reaped / no longer waitable
        }
    }
    let _ = child.kill();
    let deadline = Instant::now() + kill_timeout;
    loop {
        match child.try_wait() {
            Ok(Some(_)) => return true,
            Ok(None) => {
                if Instant::now() >= deadline {
                    eprintln!(
                        "[agentoria:supervisor] reap timed out for pid {}; not blocking shutdown",
                        child.id()
                    );
                    return false;
                }
                thread::sleep(Duration::from_millis(25));
            }
            Err(_) => return true,
        }
    }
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
// session secret (and the owner secret only for approval decisions
// after native owner confirmation outside the WebView), and forwards to the
// loopback backend. Secrets and the backend port never reach WebView
// JavaScript, and arbitrary URLs/hosts cannot be expressed.
// ---------------------------------------------------------------------------

fn validate_cp_request(method: &str, path: &str) -> Result<(), String> {
    if !matches!(method, "GET" | "POST" | "PATCH") {
        return Err("method not allowed".to_string());
    }
    // Allowlist, not denylist (H5): the old checks rejected literal
    // ".." / "//" / "\" but let percent-encoded traversal and CRLF
    // through (%2e%2e%2f, ..%2f, %5c, %0d%0a, double-encoded %252e),
    // which the backend's URL decoding could reinterpret after this
    // validation. Legitimate Control Plane paths are plain ASCII
    // segments (ids, roles, verbs) plus simple query pairs, so '%'
    // and every other non-allowlisted byte is rejected outright --
    // there is no encoding layer left to disagree with the backend.
    if path.len() > 512 || !path.is_ascii() {
        return Err("path not allowed".to_string());
    }
    let (path_only, query) = match path.split_once('?') {
        Some((path_only, query)) => (path_only, Some(query)),
        None => (path, None),
    };
    let segment_ok = |segment: &str| {
        !segment.is_empty()
            && segment != "."
            && segment != ".."
            && segment
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'~'))
    };
    let mut segments = path_only.split('/');
    // Leading empty segment (the initial '/'), then exactly api/v1/<...>.
    if segments.next() != Some("")
        || segments.next() != Some("api")
        || segments.next() != Some("v1")
    {
        return Err("path not allowed".to_string());
    }
    let rest: Vec<&str> = segments.collect();
    if rest.is_empty() || !rest.iter().all(|segment| segment_ok(segment)) {
        return Err("path not allowed".to_string());
    }
    // Route allowlist (audit 3): shape validation alone let any
    // /api/v1/* path through with the session secret, including
    // runner registration/claim and every future route. Only the
    // routes the desktop UI actually uses may pass.
    let route_ok = matches!(
        (method, rest.as_slice()),
        ("GET", ["projects"])
            | ("POST", ["projects"])
            | ("GET", ["projects", _, "tasks"])
            | ("GET", ["approvals"])
            | ("POST", ["approvals", _, "approve" | "reject"])
            | ("GET", ["activity"])
            | ("GET", ["executions"])
            | ("GET", ["executions", _])
            | ("GET", ["executions", _, "timeline"])
            | ("POST", ["executions", _, "cancel" | "review" | "retry"])
            | ("GET", ["agent-runs"])
            | ("GET", ["agent-runs", _])
            | ("POST", ["agent-runs", "recover"])
            | ("POST", ["agent-runs", _, "resume" | "cancel"])
            | (
                "POST",
                ["agent-runs", _, "approvals", _, "approve" | "reject"]
            )
    );
    if !route_ok {
        return Err("path not allowed".to_string());
    }
    if let Some(query) = query {
        // Simple key[=value] pairs only; no '%', '+', ';', '#', or a
        // second '?' smuggled into a value.
        let pair_ok = |pair: &str| {
            let (key, value) = match pair.split_once('=') {
                Some((key, value)) => (key, Some(value)),
                None => (pair, None),
            };
            segment_ok(key)
                && value.is_none_or(|value| {
                    !value.is_empty()
                        && value.bytes().all(|b| {
                            b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'~')
                        })
                })
        };
        if query.is_empty() || !query.split('&').all(pair_ok) {
            return Err("path not allowed".to_string());
        }
    }
    Ok(())
}

fn approval_decision(method: &str, path: &str) -> Option<(String, &'static str)> {
    // Both approval surfaces require native owner confirmation before
    // the owner secret is attached: Batch 02 control-plane approvals
    // (/api/v1/approvals/{id}/approve|reject) and Batch 04 agent tool
    // approvals (/api/v1/agent-runs/{run}/approvals/{id}/approve|reject).
    // The returned subject names exactly what the dialog asks about.
    if method != "POST" {
        return None;
    }
    let path_only = path.split('?').next().unwrap_or("");
    let parts: Vec<&str> = path_only.split('/').collect();
    let id_ok = |id: &str| {
        !id.is_empty()
            && id.len() <= 128
            && id
                .chars()
                .all(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '_'))
    };
    let decision = match *parts.last()? {
        "approve" => "approve",
        "reject" => "reject",
        "cancel" => "cancel",
        "resume" => "resume",
        "recover" => "recover",
        "review" => "review",
        "retry" => "retry",
        _ => return None,
    };
    // Owner-only agent-run lifecycle actions reachable from the desktop:
    // cancel/resume may spend or stop external work, recover is
    // owner-only in the backend. Without native confirmation the
    // desktop session (service actor) could never perform them.
    if decision == "recover"
        && parts.len() == 5
        && parts[1] == "api"
        && parts[2] == "v1"
        && parts[3] == "agent-runs"
        && parts[4] == "recover"
    {
        return Some(("stale agent runs".to_string(), decision));
    }
    if matches!(decision, "cancel" | "resume")
        && parts.len() == 6
        && parts[1] == "api"
        && parts[2] == "v1"
        && parts[3] == "agent-runs"
        && id_ok(parts[4])
    {
        return Some((format!("agent run {}", parts[4]), decision));
    }
    if matches!(parts.last(), Some(&"review") | Some(&"retry"))
        && parts.len() == 6
        && parts[1] == "api"
        && parts[2] == "v1"
        && parts[3] == "executions"
        && id_ok(parts[4])
    {
        let verb = if parts[5] == "review" {
            "review"
        } else {
            "retry"
        };
        return Some((format!("execution {}", parts[4]), verb));
    }
    if !matches!(decision, "approve" | "reject") {
        return None;
    }
    if parts.len() == 6
        && parts[1] == "api"
        && parts[2] == "v1"
        && parts[3] == "approvals"
        && id_ok(parts[4])
    {
        Some((format!("approval {}", parts[4]), decision))
    } else if parts.len() == 8
        && parts[1] == "api"
        && parts[2] == "v1"
        && parts[3] == "agent-runs"
        && id_ok(parts[4])
        && parts[5] == "approvals"
        && id_ok(parts[6])
    {
        Some((
            format!("agent tool approval {} on run {}", parts[6], parts[4]),
            decision,
        ))
    } else {
        None
    }
}

fn is_approval_decision(method: &str, path: &str) -> bool {
    approval_decision(method, path).is_some()
}

/// The owner secret may be attached ONLY after an explicit owner
/// action outside the WebView. A click handler in JavaScript is not
/// proof of the human owner: any script running in the WebView could
/// invoke the proxy. So approval decisions require a native OS
/// confirmation dialog (default: No) that WebView code cannot answer.
/// Platforms without a native dialog implementation fail closed:
/// the decision is refused rather than auto-approved.
fn should_attach_owner_secret(method: &str, path: &str, owner_confirmed: bool) -> bool {
    owner_confirmed && is_approval_decision(method, path)
}

#[cfg(windows)]
fn confirm_owner_action(prompt: &str, decision: &str) -> bool {
    // MessageBoxW via direct user32 link: no extra plugin/capability
    // is granted to the WebView for this; only native code can show it.
    // The full prompt is shown across sequential pages (H-02): a long
    // exact action is paged, never truncated, and every page must be
    // acknowledged before the final confirmation page.
    #[link(name = "user32")]
    extern "system" {
        fn MessageBoxW(
            hwnd: *mut std::ffi::c_void,
            text: *const u16,
            caption: *const u16,
            flags: u32,
        ) -> i32;
    }
    const MB_YESNO: u32 = 0x0000_0004;
    const MB_ICONWARNING: u32 = 0x0000_0030;
    const MB_DEFBUTTON2: u32 = 0x0000_0100; // default = No
    const MB_TOPMOST: u32 = 0x0004_0000;
    const MB_SETFOREGROUND: u32 = 0x0001_0000;
    const IDYES: i32 = 6;
    const PAGE_CHARS: usize = 1200;
    let pages = dialog_pages(prompt, PAGE_CHARS);
    let total = pages.len();
    for (index, page) in pages.iter().enumerate() {
        let last = index + 1 == total;
        let instruction = if last {
            format!(
                "Confirm this exact decision ({decision})? Only confirm if you \
                 personally requested it."
            )
        } else {
            "Choose Yes to continue reading the exact action. Choosing No \
             cancels; nothing is sent."
                .to_string()
        };
        let text: Vec<u16> = format!(
            "Agentoria owner confirmation (page {} of {total})\n\n{page}\n\n{instruction}",
            index + 1
        )
        .encode_utf16()
        .chain(Some(0))
        .collect();
        let caption: Vec<u16> = "Agentoria \u{2014} owner confirmation"
            .encode_utf16()
            .chain(Some(0))
            .collect();
        let result = unsafe {
            MessageBoxW(
                std::ptr::null_mut(),
                text.as_ptr(),
                caption.as_ptr(),
                MB_YESNO | MB_ICONWARNING | MB_DEFBUTTON2 | MB_TOPMOST | MB_SETFOREGROUND,
            )
        };
        if result != IDYES {
            return false;
        }
    }
    true
}

#[cfg(not(windows))]
fn confirm_owner_action(_approval_id: &str, _decision: &str) -> bool {
    // Fail closed until a native dialog is implemented/proven on this
    // platform. Approval decisions are refused, never auto-approved.
    false
}

fn decode_chunked(body: &[u8]) -> Option<Vec<u8>> {
    let mut out = Vec::new();
    let mut rest = body;
    loop {
        let line_end = rest.windows(2).position(|w| w == b"\r\n")?;
        let size_str = std::str::from_utf8(&rest[..line_end]).ok()?.trim();
        let size = usize::from_str_radix(size_str.split(';').next()?, 16).ok()?;
        rest = &rest[line_end.checked_add(2)?..];
        if size == 0 {
            return Some(out);
        }
        // Checked math (H4): a chunk size near usize::MAX made
        // `size + 2` overflow -- panic in debug, wrap to a small
        // value in release and slice out of bounds. The decoded
        // total is also capped at the proxy response limit.
        let chunk_end = size.checked_add(2)?;
        if rest.len() < chunk_end
            || out.len().checked_add(size)? > MAX_PROXY_RESPONSE_BYTES as usize
        {
            return None;
        }
        if &rest[size..chunk_end] != b"\r\n" {
            return None;
        }
        out.extend_from_slice(&rest[..size]);
        rest = &rest[chunk_end..];
    }
}

fn cp_forward(
    conn: &BackendConn,
    method: &str,
    path: &str,
    body: Option<&serde_json::Value>,
    owner_confirmed: bool,
) -> Result<serde_json::Value, String> {
    validate_cp_request(method, path)?;
    cp_forward_unchecked(conn, method, path, body, owner_confirmed, false)
}

/// Forward without the WebView route allowlist. Native-internal only:
/// callers are cp_forward (which validates first) and the native
/// approval-detail fetch (path constructed from validated ids).
fn cp_forward_unchecked(
    conn: &BackendConn,
    method: &str,
    path: &str,
    body: Option<&serde_json::Value>,
    owner_confirmed: bool,
    native_detail_fetch: bool,
) -> Result<serde_json::Value, String> {
    let payload = match body {
        Some(value) if !value.is_null() => {
            serde_json::to_vec(value).map_err(|_| "request body is not serializable".to_string())?
        }
        _ => Vec::new(),
    };
    if payload.len() > MAX_PROXY_REQUEST_BYTES {
        return Err("request body too large".to_string());
    }
    // One total deadline for connect + write + read (H3): per-read
    // timeouts alone let a slow-drip response hold the proxy call
    // (and the WebView invoke behind it) open indefinitely.
    let deadline = Instant::now() + PROXY_TOTAL_TIMEOUT;
    let addr = SocketAddr::from(([127, 0, 0, 1], conn.port));
    let mut stream = connect_deadline(&addr, deadline, Duration::from_secs(2))
        .map_err(|_| "control plane unavailable".to_string())?;
    let mut request = format!(
        "{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{}\r\nConnection: close\r\nX-Agentoria-Session: {}\r\n",
        conn.port, conn.secret
    );
    // The owner credential is attached in exactly two native-controlled
    // cases: a decision the owner just confirmed in the native dialog,
    // or the native-only read of the authoritative approval detail that
    // the dialog is about to show. Never for a WebView-chosen route.
    if should_attach_owner_secret(method, path, owner_confirmed)
        || (native_detail_fetch && is_native_approval_detail_fetch(method, path))
    {
        request.push_str(&format!("X-Agentoria-Owner: {}\r\n", conn.owner_secret));
    }
    if !payload.is_empty() {
        request.push_str("Content-Type: application/json\r\n");
    }
    request.push_str(&format!("Content-Length: {}\r\n\r\n", payload.len()));
    write_all_deadline(&mut stream, request.as_bytes(), deadline)
        .and_then(|_| write_all_deadline(&mut stream, &payload, deadline))
        .map_err(|_| "control plane unavailable".to_string())?;
    let response = read_to_end_deadline(&mut stream, MAX_PROXY_RESPONSE_BYTES + 1, deadline)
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

fn fetch_agent_approval_detail(
    conn: &BackendConn,
    run_id: &str,
    approval_id: &str,
    expected_statuses: &[&str],
) -> Option<AgentApprovalDetail> {
    if !valid_id(run_id) || !valid_id(approval_id) {
        return None;
    }
    let path = format!("/api/v1/agent-runs/{run_id}/approvals/{approval_id}");
    let value = cp_forward_unchecked(conn, "GET", &path, None, false, true).ok()?;
    validate_agent_approval_detail(&value, run_id, approval_id, expected_statuses, now_epoch())
}

/// Same backend instance that produced the shown details: a restart
/// during the dialog (new port and/or fresh secrets) invalidates the
/// confirmation, even if the new instance serves the same database.
fn same_backend(a: &BackendConn, b: &BackendConn) -> bool {
    a.port == b.port && a.secret == b.secret && a.owner_secret == b.owner_secret
}

/// What the dialog shows plus, for agent tool decisions, the validated
/// detail that must still match exactly after the dialog closes.
struct OwnerPrompt {
    text: String,
    agent_approval: Option<(AgentApprovalDetail, Vec<&'static str>)>,
}

/// Human-readable detail for the native owner dialog, fetched natively
/// so the owner confirms an informed decision -- for agent tool
/// approvals the exact persisted action (see approval_detail), for
/// other owner actions the named target/requester and the exact
/// request body being sent -- not a bare UUID. The body is parsed
/// natively first (H-02): a review decision, retry risk flag, or
/// decision reason that the dialog does not show is never forwarded,
/// and a body of any other shape is refused before any dialog.
/// Fields are shown in full (the dialog pages long text); a field
/// longer than the backend's own bound refuses the confirmation
/// instead of being truncated. Any fetch or validation failure
/// refuses the decision (fail closed). The rendered text is
/// deterministic, so the caller re-renders after the dialog and
/// requires an identical prompt: a status or field that changed
/// while the dialog was open is never sent.
fn owner_prompt(
    conn: &BackendConn,
    method: &str,
    path: &str,
    body: Option<&serde_json::Value>,
) -> Option<OwnerPrompt> {
    let (subject, decision) = approval_decision(method, path)?;
    let parsed_body = parse_owner_action_body(decision, body)?;
    let path_only = path.split('?').next()?;
    let parts: Vec<&str> = path_only.split('/').collect();
    let plain = |text: String| OwnerPrompt {
        text,
        agent_approval: None,
    };
    let reason_line = match &parsed_body {
        OwnerActionBody::Reason { reason } => {
            format!("\nDecision reason sent: {}", escape_dialog_text(reason))
        }
        _ => String::new(),
    };
    // Agent tool approve/reject: exact persisted action or nothing.
    if parts.len() == 8 && parts[3] == "agent-runs" && matches!(decision, "approve" | "reject") {
        let expected = vec!["awaiting_approval"];
        let detail = fetch_agent_approval_detail(conn, parts[4], parts[6], &expected)?;
        let context = format!(
            "{subject}\nDecision: {decision} this exact tool action. Nothing executes until the run is also resumed.{reason_line}"
        );
        return Some(OwnerPrompt {
            text: render_agent_approval_detail(&detail, &context),
            agent_approval: Some((detail, expected)),
        });
    }
    // Resume: the body names the approval; native code revalidates the
    // exact bound action and whether resume executes it (approved) or
    // terminates the run without executing it (rejected). A pending,
    // consumed, cancelled, expired-approved, or mismatched approval
    // never reaches the dialog.
    if parts.len() == 6 && parts[3] == "agent-runs" && decision == "resume" {
        let OwnerActionBody::Resume { approval_id } = &parsed_body else {
            return None;
        };
        let expected = vec!["approved_approval", "rejected_approval"];
        let detail = fetch_agent_approval_detail(conn, parts[4], approval_id, &expected)?;
        let context = if detail.approval_status == "approved_approval" {
            format!(
                "{subject}\nDecision: resume and EXECUTE this exact approved tool action, then continue the run."
            )
        } else {
            format!(
                "{subject}\nDecision: resume after rejection. The tool below will NOT execute; the run terminates as approval_rejected."
            )
        };
        return Some(OwnerPrompt {
            text: render_agent_approval_detail(&detail, &context),
            agent_approval: Some((detail, expected)),
        });
    }
    // Control-plane approval approve/reject: the pending item exactly
    // as persisted, including the full execution input and both the
    // stored reason and the decision reason being sent.
    if parts.len() == 6 && parts[3] == "approvals" {
        let list = cp_forward(
            conn,
            "GET",
            "/api/v1/approvals?status=pending&limit=100",
            None,
            false,
        )
        .ok()?;
        let item = list
            .get("items")?
            .as_array()?
            .iter()
            .find(|i| i.get("id").and_then(|v| v.as_str()) == Some(parts[4]))?;
        if item.get("status").and_then(|v| v.as_str()) != Some("pending") {
            return None;
        }
        let target_name = match item.get("target_name") {
            Some(serde_json::Value::Null) | None => String::new(),
            Some(value) => format!(" {}", escape_dialog_text(&full_field(value, 300)?)),
        };
        let mut detail = format!(
            "{subject}\nDecision: {decision} this approval.\nAction: {}\nTarget: {}{target_name} ({})\nRequested by: {}",
            escape_dialog_text(&full_field(item.get("action")?, 200)?),
            escape_dialog_text(&full_field(item.get("target_type")?, 50)?),
            escape_dialog_text(&full_field(item.get("target_id")?, 128)?),
            escape_dialog_text(&full_field(item.get("requested_by")?, 100)?),
        );
        if let Some(exec) = item.get("execution").filter(|e| !e.is_null()) {
            detail.push_str(&format!(
                "\nExecution: operation={} timeout={}s input={}",
                escape_dialog_text(&full_field(exec.get("operation")?, 50)?),
                exec.get("timeout_seconds")?.as_u64()?,
                escape_dialog_text(&full_field(exec.get("input_text")?, 2000)?),
            ));
        }
        if let Some(reason) = item.get("reason").filter(|r| !r.is_null()) {
            detail.push_str(&format!(
                "\nStored reason: {}",
                escape_dialog_text(&full_field(reason, 1000)?)
            ));
        }
        detail.push_str(&reason_line);
        return Some(plain(detail));
    }
    // Execution review/retry: the exact body decision/risk flag and
    // the execution's current status, which must be a status the
    // backend transition actually allows from.
    if parts.len() == 6 && parts[3] == "executions" {
        let exec = cp_forward(
            conn,
            "GET",
            &format!("/api/v1/executions/{}", parts[4]),
            None,
            false,
        )
        .ok()?;
        let status = full_field(exec.get("status")?, 50)?;
        let decision_line = match &parsed_body {
            OwnerActionBody::Review { decision: review } => {
                if status != "awaiting_review" {
                    return None;
                }
                format!(
                    "Decision: review this execution as \"{review}\" (the exact decision sent)."
                )
            }
            OwnerActionBody::Retry {
                confirm_unknown_risk,
            } => {
                if !matches!(status.as_str(), "failed" | "interrupted" | "unknown") {
                    return None;
                }
                if status == "unknown" && !confirm_unknown_risk {
                    return None;
                }
                format!(
                    "Decision: retry this execution. confirm_unknown_risk sent: {confirm_unknown_risk}{}",
                    if status == "unknown" {
                        " -- the previous outcome is UNKNOWN and may already have taken effect; retrying can duplicate it."
                    } else {
                        ""
                    }
                )
            }
            _ => return None,
        };
        return Some(plain(format!(
            "{subject}\n{decision_line}\nOperation: {} status: {} requested by: {} timeout: {}s input hash: {}",
            escape_dialog_text(&full_field(exec.get("operation")?, 50)?),
            escape_dialog_text(&status),
            escape_dialog_text(&full_field(exec.get("requested_by")?, 100)?),
            exec.get("timeout_seconds")?.as_u64()?,
            escape_dialog_text(&full_field(exec.get("input_hash")?, 128)?),
        )));
    }
    if parts.len() == 6 && parts[3] == "agent-runs" && decision == "cancel" {
        // Cancel: generic run detail is proportionate; no tool executes.
        let run = cp_forward(
            conn,
            "GET",
            &format!("/api/v1/agent-runs/{}", parts[4]),
            None,
            false,
        )
        .ok()?;
        return Some(plain(format!(
            "{subject}\nDecision: cancel this agent run.\nRun status: {} classification: {} provider: {}",
            escape_dialog_text(&full_field(run.get("status")?, 50)?),
            escape_dialog_text(&full_field(run.get("classification")?, 50)?),
            escape_dialog_text(&full_field(run.get("provider")?, 100)?),
        )));
    }
    if decision == "recover" {
        return Some(plain(format!(
            "{subject}\nDecision: recover stale agent runs (mark interrupted/cancelled per backend rules; nothing is resumed or executed)."
        )));
    }
    None
}

#[tauri::command]
fn control_plane_request(
    supervisor: tauri::State<'_, Arc<Supervisor>>,
    method: String,
    path: String,
    body: Option<serde_json::Value>,
) -> Result<serde_json::Value, String> {
    // Validate shape/route/body size BEFORE any dialog: a malformed
    // or oversized request must never prompt the owner.
    validate_cp_request(&method, &path)?;
    if let Some(value) = body.as_ref().filter(|v| !v.is_null()) {
        let len = serde_json::to_vec(value)
            .map_err(|_| "request body is not serializable".to_string())?
            .len();
        if len > MAX_PROXY_REQUEST_BYTES {
            return Err("request body too large".to_string());
        }
    }
    let conn = supervisor
        .conn()
        .ok_or_else(|| "control plane unavailable".to_string())?;
    // Explicit owner action gate: approval decisions need native
    // confirmation outside the WebView before the owner secret is
    // attached. Declined/unavailable confirmation refuses the request.
    // Single-flight: stacked dialogs from concurrent invokes are
    // refused. The guard is held until cp_forward below completes
    // (M-09), not only until the dialog closes: a second owner
    // action must not interleave between confirmation and sending.
    static OWNER_DIALOG: std::sync::Mutex<()> = std::sync::Mutex::new(());
    let mut _dialog_guard = None;
    let owner_confirmed = match approval_decision(&method, &path) {
        Some((_subject, decision)) => {
            _dialog_guard = Some(
                OWNER_DIALOG
                    .try_lock()
                    .map_err(|_| "another owner confirmation is already open".to_string())?,
            );
            let prompt = owner_prompt(&conn, &method, &path, body.as_ref()).ok_or_else(|| {
                "could not load decision details; refusing blind confirmation".to_string()
            })?;
            if confirm_owner_action(&prompt.text, decision) {
                // Backend may have restarted during the dialog: the
                // confirmed decision must go to the same backend
                // instance whose details were shown.
                let current = supervisor
                    .conn()
                    .ok_or_else(|| "control plane unavailable".to_string())?;
                if !same_backend(&conn, &current) {
                    return Err(
                        "backend restarted during confirmation; decision not sent".to_string()
                    );
                }
                // Re-render the prompt from fresh backend state and
                // require it identical to what was shown (H-02):
                // execution status, approval fields, run status, or
                // the parsed body changing during the dialog refuses
                // the send. Agent approvals additionally require the
                // byte-identical validated detail below.
                let fresh_prompt =
                    owner_prompt(&conn, &method, &path, body.as_ref()).ok_or_else(|| {
                        "decision details changed during confirmation; decision not sent"
                            .to_string()
                    })?;
                if fresh_prompt.text != prompt.text {
                    return Err(
                        "decision details changed during confirmation; decision not sent"
                            .to_string(),
                    );
                }
                // The exact agent action must still be the persisted
                // one: re-fetch and require byte-identical validated
                // detail (same run/approval/tool/input/hash/status/
                // expiry). A decision made, consumed, cancelled,
                // expired, or altered while the dialog was open is
                // never sent.
                if let Some((shown, expected)) = &prompt.agent_approval {
                    let fresh = fetch_agent_approval_detail(
                        &conn,
                        &shown.run_id,
                        &shown.approval_id,
                        expected,
                    )
                    .ok_or_else(|| {
                        "approval details changed during confirmation; decision not sent"
                            .to_string()
                    })?;
                    if fresh != *shown {
                        return Err(
                            "approval details changed during confirmation; decision not sent"
                                .to_string(),
                        );
                    }
                }
                true
            } else {
                return Err(
                    "owner confirmation declined or unavailable; approval decision not sent"
                        .to_string(),
                );
            }
        }
        None => false,
    };
    cp_forward(&conn, &method, &path, body.as_ref(), owner_confirmed)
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
        let line = sanitize_line(format!("token {secret} leaked").as_bytes(), &[secret]);
        assert_eq!(line, "token [redacted] leaked");
        let long = sanitize_line(&vec![b'x'; 2000], &[]);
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
        assert!(validate_cp_request("GET", "/api/v1/approvals?status=pending").is_ok());
        assert!(validate_cp_request("DELETE", "/api/v1/projects").is_err());
        assert!(validate_cp_request("GET", "/api/status").is_err());
        assert!(validate_cp_request("GET", "/api/v1/../health").is_err());
        assert!(validate_cp_request("GET", "//evil.example/api/v1/projects").is_err());
        assert!(validate_cp_request("GET", "/api/v1/projects\\@evil").is_err());
        assert!(validate_cp_request("GET", "/api/v1/projects x").is_err());
        // H5: encoded traversal / CRLF must not slip past validation
        // to be reinterpreted by backend URL decoding.
        for path in [
            "/api/v1/%2e%2e/health",
            "/api/v1/%2e%2e%2fhealth",
            "/api/v1/..%2fhealth",
            "/api/v1/projects%2f..%2fhealth",
            "/api/v1/%252e%252e/health",
            "/api/v1/projects%5c@evil",
            "/api/v1/projects%0d%0aX-Injected: 1",
            "/api/v1/projects\r\nX-Injected: 1",
            "/api/v1/projects?status=pending%0d%0aX-Injected: 1",
            "/api/v1/projects?status=%2e%2e",
            "/api/v1/./projects",
            "/api/v1/projects;admin",
            "/api/v1/projects@evil",
            "/api/v1/projects:8080",
            "/api/v1/projects#fragment",
            "/api/v1/projects?",
            "/api/v1/projects?limit=1?offset=2",
            "/api/v1/",
            "/api/v1",
        ] {
            assert!(validate_cp_request("GET", path).is_err(), "{path}");
        }
        assert!(validate_cp_request("GET", "/api/v1/executions?limit=100&offset=0").is_ok());
        // Route allowlist: non-UI routes never pass, even well-formed.
        assert!(validate_cp_request("POST", "/api/v1/agents/backend_developer/disable").is_err());
        assert!(validate_cp_request("POST", "/api/v1/runners").is_err());
        assert!(validate_cp_request("POST", "/api/v1/executions/abc/claim").is_err());
        assert!(validate_cp_request("POST", "/api/v1/executions/abc/review").is_ok());
        assert!(validate_cp_request("POST", "/api/v1/agent-runs/abc/resume").is_ok());
        assert!(validate_cp_request("PATCH", "/api/v1/projects/abc").is_err());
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
    fn owner_secret_requires_explicit_native_confirmation() {
        // WebView invocation alone (owner_confirmed=false) must never
        // attach the owner secret, even on an approval-decision path.
        assert!(!should_attach_owner_secret(
            "POST",
            "/api/v1/approvals/abc/approve",
            false
        ));
        assert!(should_attach_owner_secret(
            "POST",
            "/api/v1/approvals/abc/approve",
            true
        ));
        assert!(!should_attach_owner_secret(
            "POST",
            "/api/v1/projects",
            true
        ));
        assert_eq!(
            approval_decision("POST", "/api/v1/approvals/abc-123/reject"),
            Some(("approval abc-123".to_string(), "reject"))
        );
        // Batch 04 agent tool approvals are owner decisions too.
        assert!(is_approval_decision(
            "POST",
            "/api/v1/agent-runs/run-1/approvals/appr-1/approve"
        ));
        assert!(should_attach_owner_secret(
            "POST",
            "/api/v1/agent-runs/run-1/approvals/appr-1/reject",
            true
        ));
        assert!(!is_approval_decision(
            "POST",
            "/api/v1/agent-runs/run-1/approvals/appr-1/resume"
        ));
        assert!(!is_approval_decision(
            "POST",
            "/api/v1/agent-runs/run-1/extra/approvals/appr-1/approve"
        ));
        assert_eq!(
            approval_decision("POST", "/api/v1/agent-runs/run-1/approvals/a%0Ab/approve"),
            None
        );
        // IDs that could smuggle dialog/header content are not decisions.
        assert_eq!(
            approval_decision("POST", "/api/v1/approvals/a%0Ab/approve"),
            None
        );
        // Owner-only lifecycle actions also need native confirmation.
        assert!(is_approval_decision(
            "POST",
            "/api/v1/agent-runs/run-1/cancel"
        ));
        assert!(is_approval_decision(
            "POST",
            "/api/v1/agent-runs/run-1/resume"
        ));
        assert!(is_approval_decision("POST", "/api/v1/agent-runs/recover"));
        assert!(!is_approval_decision(
            "POST",
            "/api/v1/executions/exec-1/cancel"
        ));
    }

    #[test]
    fn reap_bounded_reaps_exited_child() {
        #[cfg(unix)]
        let mut child = Command::new("true").spawn().unwrap();
        #[cfg(windows)]
        let mut child = Command::new("cmd")
            .args(["/C", "exit", "0"])
            .spawn()
            .unwrap();
        assert!(reap_bounded(
            &mut child,
            Duration::from_secs(5),
            Duration::from_secs(1)
        ));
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

    #[test]
    fn chunked_decoding_rejects_overflowing_chunk_size() {
        // H4: usize::MAX / MAX-1 chunk sizes overflowed `size + 2`.
        assert!(decode_chunked(b"ffffffffffffffff\r\nWiki\r\n0\r\n\r\n").is_none());
        assert!(decode_chunked(b"fffffffffffffffe\r\nWiki\r\n0\r\n\r\n").is_none());
        assert!(decode_chunked(b"7fffffffffffffff\r\nWiki\r\n").is_none());
    }

    #[test]
    fn http_read_total_deadline_bounds_slow_drip() {
        // H3: bytes arriving faster than any per-read timeout must
        // still hit the shared total deadline.
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = thread::spawn(move || {
            let (mut socket, _) = listener.accept().unwrap();
            for _ in 0..50 {
                if socket.write_all(b"x").is_err() {
                    break;
                }
                thread::sleep(Duration::from_millis(50));
            }
        });
        let deadline = Instant::now() + Duration::from_millis(300);
        let addr = SocketAddr::from(([127, 0, 0, 1], port));
        let mut stream = connect_deadline(&addr, deadline, Duration::from_secs(2)).unwrap();
        let started = Instant::now();
        let result = read_to_end_deadline(&mut stream, MAX_HTTP_RESPONSE_BYTES, deadline);
        assert!(result.is_err(), "slow drip must exceed the total deadline");
        assert!(
            started.elapsed() < Duration::from_secs(2),
            "deadline must bound the read, took {:?}",
            started.elapsed()
        );
        drop(stream);
        let _ = server.join();
    }

    #[test]
    fn backend_restart_during_confirmation_invalidates_it() {
        let conn = |port: u16, secret: &str, owner: &str| BackendConn {
            port,
            secret: Arc::from(secret),
            owner_secret: Arc::from(owner),
        };
        let shown = conn(4100, "session-a", "owner-a");
        assert!(same_backend(&shown, &conn(4100, "session-a", "owner-a")));
        // Restart: new port and/or fresh secrets -> decision not sent.
        assert!(!same_backend(&shown, &conn(4200, "session-a", "owner-a")));
        assert!(!same_backend(&shown, &conn(4100, "session-b", "owner-a")));
        assert!(!same_backend(&shown, &conn(4100, "session-a", "owner-b")));
    }

    #[test]
    fn approval_detail_route_is_not_webview_reachable() {
        // The exact-action detail endpoint is owner-only and native-only:
        // the WebView proxy allowlist must never forward it, so frontend
        // code can neither read it nor bypass the native dialog.
        assert!(validate_cp_request("GET", "/api/v1/agent-runs/run-1/approvals/appr-1").is_err());
        assert!(is_native_approval_detail_fetch(
            "GET",
            "/api/v1/agent-runs/run-1/approvals/appr-1"
        ));
        // Decision routes still pass shape validation (dialog gates them).
        assert!(
            validate_cp_request("POST", "/api/v1/agent-runs/run-1/approvals/appr-1/approve")
                .is_ok()
        );
    }
}
