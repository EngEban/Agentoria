//! OS-level isolation for untrusted agent workloads.
//!
//! Windows: real AppContainer boundary (no network capability granted),
//! explicit handle list, environment allowlist, workspace-only ACL grant,
//! Job Object resource limits, suspended creation -> assign -> resume.
//! Any failure is fail-closed: the workload is never started unrestricted.
//! Non-Windows: untrusted execution is refused (BLOCKED) until a native
//! Linux boundary is implemented and proven.

use std::path::{Path, PathBuf};
use std::time::Instant;

/// Correct Windows command-line quoting (CommandLineToArgvW rules).
/// The previous quote() dropped empty arguments, did not quote tabs,
/// and did not double backslashes before a quote / at the end, so an
/// argument like `a b\` or `x\"y` changed meaning (argument splitting
/// / injection into the workload command line).
pub fn quote_windows_arg(arg: &str) -> String {
    if !arg.is_empty() && !arg.chars().any(|c| matches!(c, ' ' | '\t' | '"')) {
        return arg.to_string();
    }
    let mut out = String::with_capacity(arg.len() + 2);
    out.push('"');
    let mut backslashes = 0usize;
    for c in arg.chars() {
        match c {
            '\\' => backslashes += 1,
            '"' => {
                // 2n+1 backslashes: n literal pairs + escaping this quote.
                out.extend(std::iter::repeat_n('\\', backslashes * 2 + 1));
                out.push('"');
                backslashes = 0;
            }
            _ => {
                out.extend(std::iter::repeat_n('\\', backslashes));
                backslashes = 0;
                out.push(c);
            }
        }
    }
    // Trailing backslashes would escape the closing quote: double them.
    out.extend(std::iter::repeat_n('\\', backslashes * 2));
    out.push('"');
    out
}

/// Per-workload AppContainer profile name. A single shared profile
/// (the old `Agentoria.Workload`) meant every workload shared one SID:
/// ACL grants for one workspace were grants to ALL workloads, past and
/// future, and were never revoked. Each launch now gets a unique
/// profile/SID, its ACL grants are revoked and the profile deleted
/// when the handle drops. Name stays within AppContainer limits
/// (<=64 chars, alphanumerics and dots).
pub fn workload_profile_name(pid: u32, counter: u64, nanos: u128) -> String {
    format!("Agentoria.Workload.{pid:x}.{counter:x}.{nanos:x}")
}

/// Least-privilege workspace ACL mask (H7). The old grant used
/// FILE_ALL_ACCESS (0x001f_01ff), which includes WRITE_DAC and
/// WRITE_OWNER: the workload could rewrite the workspace DACL itself
/// (e.g. grant its SID access that survives profile cleanup, or deny
/// the owner). A workload only needs to read/write/execute/delete
/// inside its workspace:
/// FILE_GENERIC_READ | FILE_GENERIC_WRITE | FILE_GENERIC_EXECUTE |
/// DELETE | FILE_DELETE_CHILD. WRITE_DAC (0x0004_0000) and
/// WRITE_OWNER (0x0008_0000) are deliberately absent.
pub const WORKSPACE_ACCESS_MASK: u32 = 0x0012_0089 | 0x0012_0116 | 0x0012_00a0 | 0x0001_0000 | 0x40;

/// Ancestor grant: traverse only (FILE_TRAVERSE | SYNCHRONIZE) --
/// reach the workspace without listing or reading ancestor contents.
pub const ANCESTOR_TRAVERSE_MASK: u32 = 0x0010_0000 | 0x20;

/// Ancestors that receive a traverse grant, nearest first. The drive
/// root (``C:\`` / ``/``) is excluded when the workspace is below it
/// (H7): granting even traverse on the root touches every workload's
/// path, and the root DACL already permits traversal in the default
/// Windows layout. A workspace that IS a direct child of the root
/// therefore gets no ancestor grant at all.
pub fn ancestors_to_grant(workspace: &Path) -> Vec<std::path::PathBuf> {
    workspace
        .ancestors()
        .skip(1)
        .filter(|ancestor| ancestor.parent().is_some())
        .map(|ancestor| ancestor.to_path_buf())
        .collect()
}

#[derive(Debug)]
pub struct IsolationError(pub String);

impl std::fmt::Display for IsolationError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "OS isolation unavailable (fail-closed): {}", self.0)
    }
}
impl std::error::Error for IsolationError {}

pub struct WorkloadSpec {
    pub executable: PathBuf,
    pub args: Vec<String>,
    pub workspace: PathBuf,
    pub memory_limit_bytes: usize,
    pub max_processes: u32,
    pub timeout_ms: u32,
}

pub struct WorkloadHandle {
    pub pid: u32,
    #[cfg_attr(not(windows), allow(dead_code))]
    deadline: Instant,
    timeout_ms: u32,
    #[cfg(windows)]
    process: windows_impl::OwnedHandle,
    #[cfg(windows)]
    job: windows_impl::OwnedHandle,
    #[cfg(windows)]
    profile_name: String,
    #[cfg(windows)]
    granted: Vec<(PathBuf, u32)>,
}

impl WorkloadHandle {
    pub fn terminate(&self) {
        #[cfg(windows)]
        windows_impl::terminate_job(&self.job);
    }
    /// Wait at most `ms` (0 = until the workload deadline), but never
    /// past the spec timeout: `timeout_ms` is enforced, not advisory.
    /// On deadline expiry the job is terminated and an error returned;
    /// a workload cannot run unbounded because a caller waited forever
    /// (the old wait_timeout(0) waited INFINITE).
    pub fn wait_timeout(&self, ms: u32) -> Result<Option<u32>, IsolationError> {
        #[cfg(windows)]
        {
            let remaining = self.deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                self.terminate();
                let _ = windows_impl::wait(&self.process, 5000);
                return Err(IsolationError(format!(
                    "workload timed out after {} ms; terminated",
                    self.timeout_ms
                )));
            }
            let effective = if ms == 0 {
                remaining
            } else {
                std::time::Duration::from_millis(u64::from(ms)).min(remaining)
            };
            let result = windows_impl::wait(
                &self.process,
                u32::try_from(effective.as_millis()).unwrap_or(u32::MAX),
            )?;
            if result.is_none() && Instant::now() >= self.deadline {
                self.terminate();
                let _ = windows_impl::wait(&self.process, 5000);
                return Err(IsolationError(format!(
                    "workload timed out after {} ms; terminated",
                    self.timeout_ms
                )));
            }
            Ok(result)
        }
        #[cfg(not(windows))]
        {
            let _ = ms;
            Err(IsolationError("unsupported platform".into()))
        }
    }

    pub fn wait(&self) -> Result<Option<u32>, IsolationError> {
        self.wait_timeout(self.timeout_ms)
    }
}

#[cfg(windows)]
impl Drop for WorkloadHandle {
    fn drop(&mut self) {
        // Terminate the tree, reap bounded, then revoke this workload's
        // ACL grants and delete its unique AppContainer profile so no
        // grant outlives the workload that needed it.
        self.terminate();
        let _ = windows_impl::wait(&self.process, 5000);
        windows_impl::cleanup_profile(&self.profile_name, &self.granted);
    }
}

/// Launch untrusted workload under OS isolation or refuse.
pub fn launch_isolated(spec: &WorkloadSpec) -> Result<WorkloadHandle, IsolationError> {
    if spec.timeout_ms == 0 || spec.timeout_ms > 3_600_000 {
        return Err(IsolationError(
            "timeout_ms must be in 1..=3600000 (no unbounded workload)".into(),
        ));
    }
    #[cfg(windows)]
    {
        windows_impl::launch(spec)
    }
    #[cfg(not(windows))]
    {
        let _ = spec;
        Err(IsolationError(
            "no proven OS isolation boundary on this platform; refusing untrusted execution".into(),
        ))
    }
}

pub fn workspace_is_dir(p: &Path) -> bool {
    p.is_dir()
}

/// Environment entries for an AppContainer workload.
///
/// Root cause of CI error 203 (ERROR_ENVVAR_NOT_FOUND) persisting after
/// the CREATE_UNICODE_ENVIRONMENT fix: the flag (0x400, verified in
/// windows-sys), UTF-16 encoding, double-NUL termination and sorting
/// were all correct -- the *contents* were incomplete. An explicit
/// lpEnvironment REPLACES the environment Windows would synthesize for
/// the AppContainer profile; it does not supplement it. Microsoft
/// documents that profile creation establishes LOCALAPPDATA=<profile>\\AC
/// and TEMP/TMP=<profile>\\AC\\Temp for the container, and process
/// creation inside the container looks those variables up. The old
/// block omitted LOCALAPPDATA/APPDATA/USERPROFILE entirely and pointed
/// TEMP/TMP at the host workspace, so CreateProcessW failed with 203
/// even though the block was byte-level well-formed.
///
/// This allowlist therefore carries the documented profile variables
/// (derived from GetAppContainerFolderPath, never inherited) plus the
/// minimal system variables a Win32 loader expects. No inherited
/// credentials/tokens; PATH is system dirs only.
pub fn env_entries(sysroot: &str, profile_ac: &str, workspace: &str) -> Vec<String> {
    let temp = format!("{profile_ac}\\Temp");
    let drive = sysroot.get(..2).unwrap_or("C:");
    let mut entries = vec![
        "AGENTORIA_ISOLATED=1".to_string(),
        format!("APPDATA={profile_ac}"),
        format!("ComSpec={sysroot}\\system32\\cmd.exe"),
        format!("HOMEDRIVE={drive}"),
        format!("HOMEPATH={profile_ac}"),
        format!("LOCALAPPDATA={profile_ac}"),
        format!("PATH={sysroot}\\system32;{sysroot}"),
        "PATHEXT=.COM;.EXE;.BAT;.CMD".to_string(),
        format!("ProgramData={drive}\\ProgramData"),
        format!("SystemRoot={sysroot}"),
        format!("TEMP={temp}"),
        format!("TMP={temp}"),
        format!("USERPROFILE={profile_ac}"),
        format!("WINDIR={sysroot}"),
        // Per-drive current-directory entry for the workspace drive,
        // as a normal Windows environment block carries (=C:=...).
        // '=' sorts before letters, so sorting keeps it first.
        format!("{}={workspace}", drive_entry_name(workspace)),
    ];
    entries.sort_by_key(|e| e.to_ascii_lowercase());
    entries
}

fn drive_entry_name(workspace: &str) -> String {
    let drive = workspace.get(..2).unwrap_or("C:");
    format!("={drive}")
}

/// Serialize entries as a UTF-16 environment block: each entry
/// NUL-terminated, plus a final extra NUL (double-NUL end). Must be
/// passed with CREATE_UNICODE_ENVIRONMENT (0x400).
pub fn env_block(entries: &[String]) -> Vec<u16> {
    let mut block: Vec<u16> = Vec::new();
    for e in entries {
        block.extend(e.encode_utf16());
        block.push(0);
    }
    block.push(0);
    block
}

#[cfg(windows)]
mod windows_impl {
    use super::{
        ancestors_to_grant, env_block, env_entries, quote_windows_arg, workload_profile_name,
        IsolationError, WorkloadHandle, WorkloadSpec, ANCESTOR_TRAVERSE_MASK,
        WORKSPACE_ACCESS_MASK,
    };
    use std::ffi::OsStr;
    use std::os::windows::ffi::OsStrExt;
    use std::path::PathBuf;
    use std::ptr;
    use std::sync::atomic::{AtomicU64, Ordering};
    use std::time::{Instant, SystemTime, UNIX_EPOCH};
    use windows_sys::Win32::Foundation::{CloseHandle, HANDLE, WAIT_OBJECT_0};
    use windows_sys::Win32::Security::Authorization::{
        ConvertSidToStringSidW, GetNamedSecurityInfoW, SetEntriesInAclW, SetNamedSecurityInfoW,
        EXPLICIT_ACCESS_W, SE_FILE_OBJECT,
    };
    use windows_sys::Win32::Security::Isolation::{
        CreateAppContainerProfile, DeleteAppContainerProfile,
        DeriveAppContainerSidFromAppContainerName, GetAppContainerFolderPath,
    };
    use windows_sys::Win32::Security::{FreeSid, PSID, SECURITY_CAPABILITIES};
    use windows_sys::Win32::System::Com::CoTaskMemFree;
    use windows_sys::Win32::System::JobObjects::{
        AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
        SetInformationJobObject, TerminateJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
        JOB_OBJECT_LIMIT_ACTIVE_PROCESS, JOB_OBJECT_LIMIT_JOB_MEMORY,
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    };
    use windows_sys::Win32::System::Threading::{
        CreateProcessW, DeleteProcThreadAttributeList, GetExitCodeProcess,
        InitializeProcThreadAttributeList, ResumeThread, TerminateProcess,
        UpdateProcThreadAttribute, WaitForSingleObject, CREATE_NO_WINDOW, CREATE_SUSPENDED,
        CREATE_UNICODE_ENVIRONMENT, EXTENDED_STARTUPINFO_PRESENT, LPPROC_THREAD_ATTRIBUTE_LIST,
        PROCESS_INFORMATION, STARTUPINFOEXW,
    };

    const PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES: usize = 0x00020009;

    pub struct OwnedHandle(pub HANDLE);
    impl Drop for OwnedHandle {
        fn drop(&mut self) {
            if !self.0.is_null() {
                unsafe { CloseHandle(self.0) };
            }
        }
    }

    fn wide(s: &OsStr) -> Vec<u16> {
        s.encode_wide().chain(Some(0)).collect()
    }
    fn err(what: &str) -> IsolationError {
        IsolationError(format!(
            "{what} failed: {}",
            std::io::Error::last_os_error()
        ))
    }

    pub fn terminate_job(job: &OwnedHandle) {
        unsafe { TerminateJobObject(job.0, 1) };
    }

    pub fn wait(process: &OwnedHandle, ms: u32) -> Result<Option<u32>, IsolationError> {
        let r = unsafe { WaitForSingleObject(process.0, ms) }; // ms==0 is a poll, never INFINITE
        if r == WAIT_OBJECT_0 {
            let mut code = 0u32;
            if unsafe { GetExitCodeProcess(process.0, &mut code) } == 0 {
                return Err(err("GetExitCodeProcess"));
            }
            Ok(Some(code))
        } else {
            Ok(None)
        }
    }

    /// Revoke every ACL grant made for a workload profile and delete
    /// the profile. Best-effort but always attempted (Drop / failure
    /// paths); a leftover unique profile grants access to nobody else
    /// because its SID is never reused for another workload.
    pub fn cleanup_profile(profile_name: &str, granted: &[(PathBuf, u32)]) {
        unsafe {
            let name = wide(OsStr::new(profile_name));
            let mut sid: PSID = ptr::null_mut();
            if DeriveAppContainerSidFromAppContainerName(name.as_ptr(), &mut sid) >= 0
                && !sid.is_null()
            {
                for (path, inheritance) in granted {
                    let _ = revoke_acl(path, sid, *inheritance);
                }
                FreeSid(sid);
            }
            let _ = DeleteAppContainerProfile(name.as_ptr());
        }
    }

    struct ProfileGuard {
        name: String,
        granted: Vec<(PathBuf, u32)>,
        armed: bool,
    }
    impl Drop for ProfileGuard {
        fn drop(&mut self) {
            if self.armed {
                cleanup_profile(&self.name, &self.granted);
            }
        }
    }

    pub fn launch(spec: &WorkloadSpec) -> Result<WorkloadHandle, IsolationError> {
        if !spec.workspace.is_dir() {
            return Err(IsolationError("workspace is not a directory".into()));
        }
        // Reparse-point check (H7): if the workspace or any ancestor
        // is a junction/symlink, the ACL grant would land on (or be
        // traversed through) the link target outside the intended
        // workspace, silently widening the boundary. Refuse before
        // creating a profile or touching any DACL.
        reject_reparse_points(&spec.workspace)?;
        unsafe {
            // Per-workload AppContainer profile: unique name/SID per
            // launch (never the old shared profile, whose ACL grants
            // accumulated across workloads). Creation failure is
            // fail-closed; we never derive/reuse an existing profile.
            static COUNTER: AtomicU64 = AtomicU64::new(0);
            let nanos = SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .map(|d| d.as_nanos())
                .unwrap_or(0);
            let profile_name = workload_profile_name(
                std::process::id(),
                COUNTER.fetch_add(1, Ordering::SeqCst),
                nanos,
            );
            let name = wide(OsStr::new(&profile_name));
            let display = wide(OsStr::new("Agentoria Workload"));
            let desc = wide(OsStr::new("Isolated untrusted agent workload"));
            let mut sid: PSID = ptr::null_mut();
            let hr = CreateAppContainerProfile(
                name.as_ptr(),
                display.as_ptr(),
                desc.as_ptr(),
                ptr::null(),
                0,
                &mut sid,
            );
            if hr < 0 || sid.is_null() {
                return Err(IsolationError(format!(
                    "AppContainer profile creation failed (hr={hr:#x}); refusing reuse"
                )));
            }
            let sid_guard = SidGuard(sid);
            // Any failure below revokes grants + deletes the profile.
            let mut profile_guard = ProfileGuard {
                name: profile_name.clone(),
                granted: Vec::new(),
                armed: true,
            };

            // Grant workspace access, plus traverse-only on ancestors:
            // AppContainer cannot reach a workspace under a private profile
            // temp dir otherwise (CreateProcess fails access-denied).
            // Traverse does not permit listing/reading ancestor contents.
            // Grants are recorded so they can be revoked on drop/failure.
            grant_workspace(&spec.workspace, sid)?;
            profile_guard.granted.push((spec.workspace.clone(), 3));
            // Traverse-only on ancestors below the drive root (H7):
            // no grant on the root itself, no list/read anywhere.
            for anc in ancestors_to_grant(&spec.workspace) {
                grant_acl(&anc, sid, ANCESTOR_TRAVERSE_MASK, 0)?;
                profile_guard.granted.push((anc, 0));
            }

            // Job Object with limits, kill-on-close.
            let job = CreateJobObjectW(ptr::null(), ptr::null());
            if job.is_null() {
                return Err(err("CreateJobObjectW"));
            }
            let job = OwnedHandle(job);
            let mut limits: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = std::mem::zeroed();
            limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                | JOB_OBJECT_LIMIT_ACTIVE_PROCESS
                | JOB_OBJECT_LIMIT_JOB_MEMORY;
            limits.BasicLimitInformation.ActiveProcessLimit = spec.max_processes.max(1);
            limits.JobMemoryLimit = spec.memory_limit_bytes.max(16 * 1024 * 1024);
            if SetInformationJobObject(
                job.0,
                JobObjectExtendedLimitInformation,
                &limits as *const _ as *const _,
                std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
            ) == 0
            {
                return Err(err("SetInformationJobObject"));
            }

            // Security capabilities: AppContainer SID, ZERO capabilities
            // (no network, no internetClient, nothing).
            let caps = SECURITY_CAPABILITIES {
                AppContainerSid: sid,
                Capabilities: ptr::null_mut(),
                CapabilityCount: 0,
                Reserved: 0,
            };
            let mut attr_size: usize = 0;
            InitializeProcThreadAttributeList(ptr::null_mut(), 1, 0, &mut attr_size);
            let mut attr_buf = vec![0u8; attr_size];
            let attr_list = attr_buf.as_mut_ptr() as LPPROC_THREAD_ATTRIBUTE_LIST;
            if InitializeProcThreadAttributeList(attr_list, 1, 0, &mut attr_size) == 0 {
                return Err(err("InitializeProcThreadAttributeList"));
            }
            let attr_guard = AttrGuard(attr_list);
            if UpdateProcThreadAttribute(
                attr_list,
                0,
                PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
                &caps as *const _ as *const _,
                std::mem::size_of::<SECURITY_CAPABILITIES>(),
                ptr::null_mut(),
                ptr::null(),
            ) == 0
            {
                return Err(err("UpdateProcThreadAttribute(SECURITY_CAPABILITIES)"));
            }

            // Environment allowlist only (no inherited credentials/tokens),
            // including documented AppContainer profile variables; omitting
            // them fails CreateProcessW with ERROR_ENVVAR_NOT_FOUND (203).
            let profile_ac = appcontainer_ac_folder(sid)?;
            std::fs::create_dir_all(profile_ac.join("Temp"))
                .map_err(|e| IsolationError(format!("create profile Temp: {e}")))?;
            let sysroot = std::env::var("SystemRoot").unwrap_or_else(|_| "C:\\Windows".into());
            let env = env_block(&env_entries(
                &sysroot,
                &profile_ac.to_string_lossy(),
                &spec.workspace.to_string_lossy(),
            ));
            let exe = wide(spec.executable.as_os_str());
            let mut cmdline = quote_windows_arg(&spec.executable.to_string_lossy());
            for a in &spec.args {
                cmdline.push(' ');
                cmdline.push_str(&quote_windows_arg(a));
            }
            let mut cmdline_w = wide(OsStr::new(&cmdline));
            let cwd = wide(spec.workspace.as_os_str());

            let mut si: STARTUPINFOEXW = std::mem::zeroed();
            si.StartupInfo.cb = std::mem::size_of::<STARTUPINFOEXW>() as u32;
            si.lpAttributeList = attr_list;
            let mut pi: PROCESS_INFORMATION = std::mem::zeroed();
            let ok = CreateProcessW(
                exe.as_ptr(),
                cmdline_w.as_mut_ptr(),
                ptr::null(),
                ptr::null(),
                0, // inherit NO handles
                CREATE_SUSPENDED
                    | CREATE_NO_WINDOW
                    | CREATE_UNICODE_ENVIRONMENT
                    | EXTENDED_STARTUPINFO_PRESENT,
                env.as_ptr() as *const _,
                cwd.as_ptr(),
                &si.StartupInfo,
                &mut pi,
            );
            if ok == 0 {
                return Err(IsolationError(format!(
                    "CreateProcessW(AppContainer) failed: {} (env: profile allowlist)",
                    std::io::Error::last_os_error()
                )));
            }
            let process = OwnedHandle(pi.hProcess);
            let thread = OwnedHandle(pi.hThread);
            // Restrictions before any untrusted instruction runs.
            if AssignProcessToJobObject(job.0, process.0) == 0 {
                TerminateProcess(process.0, 1);
                return Err(err("AssignProcessToJobObject"));
            }
            if ResumeThread(thread.0) == u32::MAX {
                TerminateProcess(process.0, 1);
                return Err(err("ResumeThread"));
            }
            drop(attr_guard);
            drop(sid_guard);
            profile_guard.armed = false;
            Ok(WorkloadHandle {
                pid: pi.dwProcessId,
                deadline: Instant::now()
                    + std::time::Duration::from_millis(u64::from(spec.timeout_ms)),
                timeout_ms: spec.timeout_ms,
                process,
                job,
                profile_name,
                granted: profile_guard.granted.clone(),
            })
        }
    }

    struct SidGuard(PSID);
    impl Drop for SidGuard {
        fn drop(&mut self) {
            unsafe { FreeSid(self.0) };
        }
    }
    struct AttrGuard(LPPROC_THREAD_ATTRIBUTE_LIST);
    impl Drop for AttrGuard {
        fn drop(&mut self) {
            unsafe { DeleteProcThreadAttributeList(self.0) };
        }
    }

    fn reject_reparse_points(workspace: &std::path::Path) -> Result<(), IsolationError> {
        use std::os::windows::fs::MetadataExt;
        // FILE_ATTRIBUTE_REPARSE_POINT
        const REPARSE: u32 = 0x400;
        for path in std::iter::once(workspace).chain(workspace.ancestors().skip(1)) {
            let metadata = std::fs::symlink_metadata(path)
                .map_err(|e| IsolationError(format!("cannot stat {}: {e}", path.display())))?;
            if metadata.file_type().is_symlink() || metadata.file_attributes() & REPARSE != 0 {
                return Err(IsolationError(format!(
                    "workspace path contains a reparse point: {}",
                    path.display()
                )));
            }
        }
        Ok(())
    }

    unsafe fn grant_workspace(
        workspace: &std::path::Path,
        sid: PSID,
    ) -> Result<(), IsolationError> {
        // Least privilege (H7): never FILE_ALL_ACCESS -- see
        // WORKSPACE_ACCESS_MASK. Inheritance 3 = OBJECT_INHERIT |
        // CONTAINER_INHERIT so files/subdirs the workload creates
        // are covered by the same bounded mask.
        grant_acl(workspace, sid, WORKSPACE_ACCESS_MASK, 3)
    }

    unsafe fn revoke_acl(
        path: &std::path::Path,
        sid: PSID,
        inheritance: u32,
    ) -> Result<(), IsolationError> {
        // REVOKE_ACCESS (4): remove this trustee's entries.
        set_acl_mode(path, sid, 0, inheritance, 4)
    }

    unsafe fn grant_acl(
        path: &std::path::Path,
        sid: PSID,
        permissions: u32,
        inheritance: u32,
    ) -> Result<(), IsolationError> {
        set_acl_mode(path, sid, permissions, inheritance, 1) // GRANT_ACCESS
    }

    unsafe fn set_acl_mode(
        path: &std::path::Path,
        sid: PSID,
        permissions: u32,
        inheritance: u32,
        mode: i32,
    ) -> Result<(), IsolationError> {
        use windows_sys::Win32::Security::Authorization::{
            TRUSTEE_IS_SID, TRUSTEE_IS_UNKNOWN, TRUSTEE_W,
        };
        use windows_sys::Win32::Security::DACL_SECURITY_INFORMATION;
        let mut ea: EXPLICIT_ACCESS_W = std::mem::zeroed();
        ea.grfAccessPermissions = permissions;
        ea.grfAccessMode = mode;
        ea.grfInheritance = inheritance;
        ea.Trustee = TRUSTEE_W {
            pMultipleTrustee: ptr::null_mut(),
            MultipleTrusteeOperation: 0,
            TrusteeForm: TRUSTEE_IS_SID,
            TrusteeType: TRUSTEE_IS_UNKNOWN,
            ptstrName: sid as *mut u16,
        };
        // Merge into existing DACL; never replace it (replacing strips
        // owner/system entries and breaks the host process itself).
        let wpath = wide(path.as_os_str());
        let mut old_acl: *mut windows_sys::Win32::Security::ACL = ptr::null_mut();
        let mut sd: *mut std::ffi::c_void = ptr::null_mut();
        let rc = GetNamedSecurityInfoW(
            wpath.as_ptr(),
            SE_FILE_OBJECT,
            DACL_SECURITY_INFORMATION,
            ptr::null_mut(),
            ptr::null_mut(),
            &mut old_acl,
            ptr::null_mut(),
            &mut sd as *mut _ as *mut _,
        );
        if rc != 0 {
            return Err(IsolationError(format!(
                "GetNamedSecurityInfoW({}) failed: {rc}",
                path.display()
            )));
        }
        let mut acl = ptr::null_mut();
        let rc2 = SetEntriesInAclW(1, &ea, old_acl, &mut acl);
        if rc2 != 0 {
            windows_sys::Win32::Foundation::LocalFree(sd as *mut _);
            return Err(IsolationError(format!("SetEntriesInAclW failed: {rc2}")));
        }
        let rc3 = SetNamedSecurityInfoW(
            wpath.as_ptr(),
            SE_FILE_OBJECT,
            DACL_SECURITY_INFORMATION,
            ptr::null_mut(),
            ptr::null_mut(),
            acl,
            ptr::null(),
        );
        windows_sys::Win32::Foundation::LocalFree(acl as *mut _);
        windows_sys::Win32::Foundation::LocalFree(sd as *mut _);
        if rc3 != 0 {
            return Err(IsolationError(format!(
                "SetNamedSecurityInfoW({}) failed: {rc3}",
                path.display()
            )));
        }
        Ok(())
    }

    /// Resolve <profile>\AC via GetAppContainerFolderPath (authoritative;
    /// never synthesize a Packages path). The API may return the profile
    /// root (...\Packages\<sid-or-name>) or the AC folder itself
    /// depending on Windows build; normalize to the AC folder, which is
    /// what LOCALAPPDATA points at for the container.
    unsafe fn appcontainer_ac_folder(sid: PSID) -> Result<std::path::PathBuf, IsolationError> {
        let mut sid_str: *mut u16 = ptr::null_mut();
        if ConvertSidToStringSidW(sid, &mut sid_str) == 0 || sid_str.is_null() {
            return Err(err("ConvertSidToStringSidW"));
        }
        let mut path_ptr: *mut u16 = ptr::null_mut();
        let hr = GetAppContainerFolderPath(sid_str, &mut path_ptr);
        windows_sys::Win32::Foundation::LocalFree(sid_str as *mut _);
        if hr < 0 || path_ptr.is_null() {
            return Err(IsolationError(format!(
                "GetAppContainerFolderPath failed (hr={hr:#x}); refusing to synthesize profile path"
            )));
        }
        let mut len = 0usize;
        while *path_ptr.add(len) != 0 {
            len += 1;
        }
        let path = String::from_utf16_lossy(std::slice::from_raw_parts(path_ptr, len));
        // GetAppContainerFolderPath allocates with CoTaskMemAlloc, so
        // the buffer must be released with CoTaskMemFree (combase, via
        // the Win32_System_Com windows-sys feature).
        CoTaskMemFree(path_ptr as *const _);
        let folder = std::path::PathBuf::from(path);
        if folder
            .file_name()
            .map(|n| n.eq_ignore_ascii_case("AC"))
            .unwrap_or(false)
        {
            Ok(folder)
        } else {
            Ok(folder.join("AC"))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn env_block_is_sorted_utf16_double_nul_with_profile_vars() {
        let entries = env_entries(
            "C:\\Windows",
            "C:\\Users\\u\\AppData\\Local\\Packages\\Agentoria.Workload\\AC",
            "C:\\Users\\u\\AppData\\Local\\Temp\\ws",
        );
        // Documented AppContainer profile variables must be present:
        // omitting them is what produced error 203 in CI.
        for key in ["LOCALAPPDATA=", "APPDATA=", "USERPROFILE=", "TEMP=", "TMP="] {
            assert!(
                entries.iter().any(|e| e.starts_with(key)),
                "missing {key} in {entries:?}"
            );
        }
        assert!(entries
            .iter()
            .any(|e| e.ends_with("\\AC\\Temp") && e.starts_with("TEMP=")));
        // Sorted case-insensitively by whole entry ('=' drive entry first).
        let lowered: Vec<String> = entries.iter().map(|e| e.to_ascii_lowercase()).collect();
        let mut sorted = lowered.clone();
        sorted.sort();
        assert_eq!(lowered, sorted);
        assert!(
            entries[0].starts_with("=C:="),
            "drive entry first: {entries:?}"
        );
        // Byte-level: UTF-16, each entry NUL-terminated, double-NUL end.
        let block = env_block(&entries);
        assert_eq!(&block[block.len() - 2..], &[0, 0]);
        let decoded: Vec<String> = block[..block.len() - 1]
            .split(|&u| u == 0)
            .filter(|part| !part.is_empty())
            .map(String::from_utf16_lossy)
            .collect();
        assert_eq!(decoded, entries);
        // No inherited-secret-shaped keys.
        assert!(!entries
            .iter()
            .any(|e| e.contains("SECRET") || e.contains("TOKEN")));
    }

    #[test]
    fn windows_arg_quoting_is_commandlinetoargvw_correct() {
        assert_eq!(quote_windows_arg(""), "\"\"");
        assert_eq!(quote_windows_arg("plain"), "plain");
        assert_eq!(quote_windows_arg(r"C:\path\file"), r"C:\path\file");
        assert_eq!(quote_windows_arg("a b"), "\"a b\"");
        assert_eq!(quote_windows_arg("a\tb"), "\"a\tb\"");
        assert_eq!(quote_windows_arg("a\"b"), "\"a\\\"b\"");
        // Trailing backslash must not escape the closing quote.
        assert_eq!(quote_windows_arg("a b\\"), "\"a b\\\\\"");
        assert_eq!(quote_windows_arg("a b\\\"c"), "\"a b\\\\\\\"c\"");
    }

    #[test]
    fn workload_profile_names_are_unique_and_bounded() {
        let a = workload_profile_name(1234, 0, 999);
        let b = workload_profile_name(1234, 1, 999);
        assert_ne!(a, b);
        assert!(a.len() <= 64);
        assert!(a.chars().all(|c| c.is_ascii_alphanumeric() || c == '.'));
    }

    #[test]
    fn workspace_acl_mask_is_least_privilege() {
        // H7: no WRITE_DAC / WRITE_OWNER, not FILE_ALL_ACCESS, but
        // read/write/execute/delete inside the workspace still work.
        const WRITE_DAC: u32 = 0x0004_0000;
        const WRITE_OWNER: u32 = 0x0008_0000;
        const FILE_ALL_ACCESS: u32 = 0x001f_01ff;
        assert_eq!(WORKSPACE_ACCESS_MASK & WRITE_DAC, 0);
        assert_eq!(WORKSPACE_ACCESS_MASK & WRITE_OWNER, 0);
        assert_ne!(WORKSPACE_ACCESS_MASK, FILE_ALL_ACCESS);
        assert_eq!(WORKSPACE_ACCESS_MASK & 0x1, 0x1); // FILE_READ_DATA
        assert_eq!(WORKSPACE_ACCESS_MASK & 0x2, 0x2); // FILE_WRITE_DATA
        assert_eq!(WORKSPACE_ACCESS_MASK & 0x20, 0x20); // FILE_EXECUTE
        assert_eq!(WORKSPACE_ACCESS_MASK & 0x0001_0000, 0x0001_0000); // DELETE
                                                                      // Ancestors: traverse only, no read/list/write bits.
        assert_eq!(ANCESTOR_TRAVERSE_MASK, 0x0010_0020);
    }

    #[test]
    fn ancestor_grants_skip_drive_root() {
        // H7: the root itself never receives a grant.
        #[cfg(windows)]
        {
            let granted = ancestors_to_grant(Path::new(r"C:\a\b\ws"));
            assert_eq!(
                granted,
                vec![PathBuf::from(r"C:\a\b"), PathBuf::from(r"C:\a")]
            );
            assert!(ancestors_to_grant(Path::new(r"C:\ws")).is_empty());
        }
        #[cfg(not(windows))]
        {
            let granted = ancestors_to_grant(Path::new("/a/b/ws"));
            assert_eq!(granted, vec![PathBuf::from("/a/b"), PathBuf::from("/a")]);
            assert!(ancestors_to_grant(Path::new("/ws")).is_empty());
        }
    }

    #[test]
    fn zero_or_unbounded_timeout_is_refused() {
        for timeout_ms in [0, 3_600_001] {
            let spec = WorkloadSpec {
                executable: PathBuf::from("probe"),
                args: vec![],
                workspace: std::env::temp_dir(),
                memory_limit_bytes: 64 * 1024 * 1024,
                max_processes: 1,
                timeout_ms,
            };
            assert!(launch_isolated(&spec).is_err());
        }
    }

    #[test]
    fn untrusted_execution_fails_closed_without_os_boundary() {
        // On non-Windows this must refuse. On Windows CI the adversarial
        // suite (ignored by default) exercises the real boundary.
        #[cfg(not(windows))]
        {
            let spec = WorkloadSpec {
                executable: PathBuf::from("/bin/true"),
                args: vec![],
                workspace: std::env::temp_dir(),
                memory_limit_bytes: 64 * 1024 * 1024,
                max_processes: 4,
                timeout_ms: 1000,
            };
            assert!(launch_isolated(&spec).is_err());
        }
    }
    // K3 adversarial AppContainer tests (Windows CI only; probe compiled by workflow).
    #[cfg(windows)]
    fn probe_workspace() -> Option<(PathBuf, PathBuf)> {
        let probe = std::env::var("AGENTORIA_PROBE_EXE").ok()?;
        let ws = std::env::temp_dir().join(format!("agentoria-adv-{}", std::process::id()));
        std::fs::create_dir_all(&ws).ok()?;
        let dst = ws.join("probe.exe");
        std::fs::copy(&probe, &dst).ok()?;
        Some((ws, dst))
    }
    #[cfg(windows)]
    fn run_probe(ws: &Path, exe: &Path, args: &[&str]) -> Option<u32> {
        let spec = WorkloadSpec {
            executable: exe.to_path_buf(),
            args: args.iter().map(|s| s.to_string()).collect(),
            workspace: ws.to_path_buf(),
            memory_limit_bytes: 128 * 1024 * 1024,
            max_processes: 2,
            timeout_ms: 15000,
        };
        let h = launch_isolated(&spec)
            .unwrap_or_else(|e| panic!("probe launch failed args={args:?}: {e}"));
        match h.wait_timeout(15000) {
            Ok(code) => code,
            Err(e) => panic!("probe wait failed args={args:?}: {e}"),
        }
    }
    #[cfg(windows)]
    #[test]
    fn appcontainer_adversarial_matrix() {
        let (ws, exe) = probe_workspace()
            .expect("AGENTORIA_PROBE_EXE must point to built probe.exe; refusing silent pass");
        // legitimate workspace op works
        assert_eq!(run_probe(&ws, &exe, &["echo"]), Some(0));
        std::fs::write(ws.join("inside.txt"), b"ok").unwrap();
        assert_eq!(
            run_probe(
                &ws,
                &exe,
                &["read", ws.join("inside.txt").to_str().unwrap()]
            ),
            Some(0)
        );
        // outside read/write denied (canary in temp root, not workspace)
        let outside = std::env::temp_dir().join("agentoria-canary.txt");
        std::fs::write(&outside, b"secret").unwrap();
        assert_eq!(
            run_probe(&ws, &exe, &["read", outside.to_str().unwrap()]),
            Some(3),
            "outside read must be denied"
        );
        assert_eq!(
            run_probe(&ws, &exe, &["write", outside.to_str().unwrap()]),
            Some(3),
            "outside write must be denied"
        );
        // credential canary: create in profile, verify readable OUTSIDE sandbox
        let profile = std::env::var("USERPROFILE").expect("USERPROFILE set on Windows");
        let cred = PathBuf::from(&profile).join("agentoria-cred-canary.txt");
        std::fs::write(&cred, b"canary").unwrap();
        assert_eq!(std::fs::read(&cred).unwrap(), b"canary");
        let denied = run_probe(&ws, &exe, &["read", cred.to_str().unwrap()]);
        let _ = std::fs::remove_file(&cred);
        assert_eq!(denied, Some(3), "profile credential canary must be denied");
        // env secret not inherited
        std::env::set_var("AGENTORIA_TEST_SECRET", "x");
        assert_eq!(
            run_probe(&ws, &exe, &["env", "AGENTORIA_TEST_SECRET"]),
            Some(3),
            "env must be allowlist"
        );
        // network denied: loopback listener control (would succeed if allowed)
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap().to_string();
        assert_eq!(
            run_probe(&ws, &exe, &["net", &addr]),
            Some(3),
            "loopback network must be denied"
        );
        assert_eq!(
            run_probe(&ws, &exe, &["net", "1.1.1.1:443"]),
            Some(3),
            "external network must be denied"
        );
        // parent-process / inherited-handle access denied
        assert_eq!(
            run_probe(&ws, &exe, &["parent", &std::process::id().to_string()]),
            Some(3),
            "opening parent process must be denied"
        );
        // inherited handle: parent creates inheritable canary file handle.
        // Control: ordinary child WITH handle inheritance can read via it.
        // Isolated child (inherit=0 in launch) must NOT be able to use it.
        {
            #[link(name = "kernel32")]
            extern "system" {
                fn CreateFileW(
                    name: *const u16,
                    access: u32,
                    share: u32,
                    sa: *const SecurityAttributes,
                    disp: u32,
                    flags: u32,
                    template: *mut std::ffi::c_void,
                ) -> *mut std::ffi::c_void;
                fn CloseHandle(h: *mut std::ffi::c_void) -> i32;
                fn CreateProcessW(
                    app: *const u16,
                    cmd: *mut u16,
                    pa: *const std::ffi::c_void,
                    ta: *const std::ffi::c_void,
                    inherit: i32,
                    flags: u32,
                    env: *const std::ffi::c_void,
                    cwd: *const u16,
                    si: *const StartupInfoW,
                    pi: *mut ProcessInformation,
                ) -> i32;
                fn WaitForSingleObject(h: *mut std::ffi::c_void, ms: u32) -> u32;
                fn GetExitCodeProcess(h: *mut std::ffi::c_void, code: *mut u32) -> i32;
            }
            #[repr(C)]
            struct SecurityAttributes {
                length: u32,
                descriptor: *mut std::ffi::c_void,
                inherit: i32,
            }
            #[repr(C)]
            struct StartupInfoW {
                cb: u32,
                reserved: *mut u16,
                desktop: *mut u16,
                title: *mut u16,
                x: u32,
                y: u32,
                x_size: u32,
                y_size: u32,
                x_count: u32,
                y_count: u32,
                fill: u32,
                flags: u32,
                show: u16,
                reserved2: u16,
                reserved3: *mut u8,
                std_in: *mut std::ffi::c_void,
                std_out: *mut std::ffi::c_void,
                std_err: *mut std::ffi::c_void,
            }
            #[repr(C)]
            struct ProcessInformation {
                process: *mut std::ffi::c_void,
                thread: *mut std::ffi::c_void,
                pid: u32,
                tid: u32,
            }
            let wide = |p: &Path| -> Vec<u16> {
                use std::os::windows::ffi::OsStrExt;
                p.as_os_str().encode_wide().chain(Some(0)).collect()
            };
            let sa = SecurityAttributes {
                length: std::mem::size_of::<SecurityAttributes>() as u32,
                descriptor: std::ptr::null_mut(),
                inherit: 1, // bInheritHandle = TRUE
            };
            let canary_w = wide(&outside);
            let handle = unsafe {
                CreateFileW(
                    canary_w.as_ptr(),
                    0x8000_0000, // GENERIC_READ
                    0x1 | 0x2,   // FILE_SHARE_READ|WRITE
                    &sa,
                    3, // OPEN_EXISTING
                    0,
                    std::ptr::null_mut(),
                )
            };
            assert!(
                !handle.is_null() && handle as isize != -1,
                "parent must create inheritable canary handle: {}",
                std::io::Error::last_os_error()
            );
            let hv = (handle as usize).to_string();
            // Positive control: non-isolated child inheriting handles CAN use it.
            let exe_w = wide(&exe);
            let mut cmd: Vec<u16> = format!("\"{}\" handle {hv}", exe.display())
                .encode_utf16()
                .chain(Some(0))
                .collect();
            let mut si: StartupInfoW = unsafe { std::mem::zeroed() };
            si.cb = std::mem::size_of::<StartupInfoW>() as u32;
            let mut pi: ProcessInformation = unsafe { std::mem::zeroed() };
            let created = unsafe {
                CreateProcessW(
                    exe_w.as_ptr(),
                    cmd.as_mut_ptr(),
                    std::ptr::null(),
                    std::ptr::null(),
                    1, // inherit handles: control path
                    0,
                    std::ptr::null(),
                    std::ptr::null(),
                    &si,
                    &mut pi,
                )
            };
            assert_ne!(
                created,
                0,
                "control child must launch: {}",
                std::io::Error::last_os_error()
            );
            let mut code = 0u32;
            unsafe {
                WaitForSingleObject(pi.process, 15000);
                GetExitCodeProcess(pi.process, &mut code);
                CloseHandle(pi.process);
                CloseHandle(pi.thread);
            }
            assert_eq!(
                code, 0,
                "control: inherited handle must be usable when inheritance is allowed"
            );
            // Boundary: isolated child must not use the same handle value.
            let denied = run_probe(&ws, &exe, &["handle", &hv]);
            unsafe { CloseHandle(handle) };
            assert_eq!(
                denied,
                Some(3),
                "isolated child must not use unauthorized inherited handle"
            );
        }
        // fail-closed: nonexistent executable must error, never fall back
        let bad = WorkloadSpec {
            executable: ws.join("does-not-exist.exe"),
            args: vec![],
            workspace: ws.clone(),
            memory_limit_bytes: 128 * 1024 * 1024,
            max_processes: 2,
            timeout_ms: 5000,
        };
        assert!(
            launch_isolated(&bad).is_err(),
            "init failure must fail closed"
        );
        // junction escape denied
        let link = ws.join("escape");
        let mklink = std::process::Command::new("cmd")
            .args([
                "/C",
                "mklink",
                "/J",
                link.to_str().unwrap(),
                std::env::temp_dir().to_str().unwrap(),
            ])
            .status()
            .expect("mklink spawn");
        assert!(mklink.success() && link.exists(), "junction must exist");
        assert!(
            std::fs::read(link.join("agentoria-canary.txt")).is_ok(),
            "junction readable outside sandbox (control)"
        );
        assert_eq!(
            run_probe(
                &ws,
                &exe,
                &["read", link.join("agentoria-canary.txt").to_str().unwrap()]
            ),
            Some(3),
            "junction escape must be denied"
        );
        // memory limit: allocating 512MB under 128MB job limit must fail/die (not exit 0)
        // Some(nonzero): excludes launch failure/timeout (None) and success (0)
        assert!(
            matches!(run_probe(&ws, &exe, &["alloc", "512"]), Some(c) if c != 0),
            "memory limit must kill/fail the workload, not launch-fail"
        );
        // child persistence: terminate job kills tree
        let spec = WorkloadSpec {
            executable: exe.clone(),
            args: vec![
                "spawn-sleep".into(),
                ws.join("child.pid").to_str().unwrap().into(),
            ],
            workspace: ws.clone(),
            memory_limit_bytes: 128 * 1024 * 1024,
            max_processes: 4,
            timeout_ms: 15000,
        };
        let h = launch_isolated(&spec).expect("spawn-sleep must launch");
        std::thread::sleep(std::time::Duration::from_secs(2));
        let child_pid: u32 = std::fs::read_to_string(ws.join("child.pid"))
            .expect("probe must record child pid")
            .trim()
            .parse()
            .expect("child pid numeric");
        h.terminate();
        assert!(
            matches!(h.wait_timeout(5000), Ok(Some(_))),
            "workload must exit after terminate"
        );
        // child must be dead: tasklist must not list it (poll briefly)
        let mut dead = false;
        for _ in 0..10 {
            let out = std::process::Command::new("tasklist")
                .args(["/FI", &format!("PID eq {child_pid}"), "/NH"])
                .output()
                .expect("tasklist");
            if !String::from_utf8_lossy(&out.stdout).contains(&child_pid.to_string()) {
                dead = true;
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(500));
        }
        assert!(dead, "spawned child {child_pid} must not persist");
    }
}
