//! OS-level isolation for untrusted agent workloads.
//!
//! Windows: real AppContainer boundary (no network capability granted),
//! explicit handle list, environment allowlist, workspace-only ACL grant,
//! Job Object resource limits, suspended creation -> assign -> resume.
//! Any failure is fail-closed: the workload is never started unrestricted.
//! Non-Windows: untrusted execution is refused (BLOCKED) until a native
//! Linux boundary is implemented and proven.

use std::path::{Path, PathBuf};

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
    #[cfg(windows)]
    process: windows_impl::OwnedHandle,
    #[cfg(windows)]
    job: windows_impl::OwnedHandle,
}

impl WorkloadHandle {
    pub fn terminate(&self) {
        #[cfg(windows)]
        windows_impl::terminate_job(&self.job);
    }
    pub fn wait_timeout(&self, _ms: u32) -> Result<Option<u32>, IsolationError> {
        #[cfg(windows)]
        {
            windows_impl::wait(&self.process, _ms)
        }
        #[cfg(not(windows))]
        {
            Err(IsolationError("unsupported platform".into()))
        }
    }
}

/// Launch untrusted workload under OS isolation or refuse.
pub fn launch_isolated(spec: &WorkloadSpec) -> Result<WorkloadHandle, IsolationError> {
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

#[cfg(windows)]
mod windows_impl {
    use super::{IsolationError, WorkloadHandle, WorkloadSpec};
    use std::ffi::OsStr;
    use std::os::windows::ffi::OsStrExt;
    use std::ptr;
    use windows_sys::Win32::Foundation::{CloseHandle, HANDLE, WAIT_OBJECT_0};
    use windows_sys::Win32::Security::Authorization::{
        GetNamedSecurityInfoW, SetEntriesInAclW, SetNamedSecurityInfoW, EXPLICIT_ACCESS_W,
        SE_FILE_OBJECT,
    };
    use windows_sys::Win32::Security::Isolation::{
        CreateAppContainerProfile, DeriveAppContainerSidFromAppContainerName,
    };
    use windows_sys::Win32::Security::{FreeSid, PSID, SECURITY_CAPABILITIES};
    use windows_sys::Win32::Storage::FileSystem::FILE_ALL_ACCESS;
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
    const INFINITE: u32 = 0xFFFF_FFFF;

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
        let r = unsafe { WaitForSingleObject(process.0, if ms == 0 { INFINITE } else { ms }) };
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

    pub fn launch(spec: &WorkloadSpec) -> Result<WorkloadHandle, IsolationError> {
        if !spec.workspace.is_dir() {
            return Err(IsolationError("workspace is not a directory".into()));
        }
        unsafe {
            // AppContainer profile (idempotent-ish: derive SID if exists).
            let name = wide(OsStr::new("Agentoria.Workload"));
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
                // Profile may already exist: derive its SID.
                let hr2 = DeriveAppContainerSidFromAppContainerName(name.as_ptr(), &mut sid);
                if hr2 < 0 || sid.is_null() {
                    return Err(IsolationError(format!(
                        "AppContainer profile unavailable (hr={hr:#x}/{hr2:#x})"
                    )));
                }
            }
            let sid_guard = SidGuard(sid);

            // Grant workspace access, plus traverse-only on ancestors:
            // AppContainer cannot reach a workspace under a private profile
            // temp dir otherwise (CreateProcess fails access-denied).
            // Traverse does not permit listing/reading ancestor contents.
            grant_workspace(&spec.workspace, sid)?;
            for anc in spec.workspace.ancestors().skip(1) {
                grant_acl(anc, sid, 0x0010_0020, 0)?; // SYNCHRONIZE|FILE_TRAVERSE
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

            // Environment allowlist only (no inherited credentials/tokens).
            let env = build_env_block(&spec.workspace);
            let exe = wide(spec.executable.as_os_str());
            let mut cmdline = quote(&spec.executable.to_string_lossy());
            for a in &spec.args {
                cmdline.push(' ');
                cmdline.push_str(&quote(a));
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
                return Err(IsolationError(format!("CreateProcessW(AppContainer) failed: {} (env keys: AGENTORIA_ISOLATED,PATH,SystemRoot,TEMP,TMP,WINDIR)", std::io::Error::last_os_error())));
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
            Ok(WorkloadHandle {
                pid: pi.dwProcessId,
                process,
                job,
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

    unsafe fn grant_workspace(
        workspace: &std::path::Path,
        sid: PSID,
    ) -> Result<(), IsolationError> {
        grant_acl(workspace, sid, FILE_ALL_ACCESS, 3)
    }

    unsafe fn grant_acl(
        path: &std::path::Path,
        sid: PSID,
        permissions: u32,
        inheritance: u32,
    ) -> Result<(), IsolationError> {
        use windows_sys::Win32::Security::Authorization::{
            GRANT_ACCESS, TRUSTEE_IS_SID, TRUSTEE_IS_UNKNOWN, TRUSTEE_W,
        };
        use windows_sys::Win32::Security::DACL_SECURITY_INFORMATION;
        let mut ea: EXPLICIT_ACCESS_W = std::mem::zeroed();
        ea.grfAccessPermissions = permissions;
        ea.grfAccessMode = GRANT_ACCESS;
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

    fn build_env_block(workspace: &std::path::Path) -> Vec<u16> {
        let sysroot = std::env::var("SystemRoot").unwrap_or_else(|_| "C:\\Windows".into());
        // Windows requires the block sorted alphabetically
        // (case-insensitive) and CREATE_UNICODE_ENVIRONMENT for a
        // UTF-16 block; without either, CreateProcessW fails with
        // ERROR_ENVVAR_NOT_FOUND (203). Allowlist only: no inherited
        // credentials/tokens; PATH is system dirs only.
        let mut entries = vec![
            "AGENTORIA_ISOLATED=1".to_string(),
            format!("PATH={sysroot}\\system32;{sysroot}"),
            format!("SystemRoot={sysroot}"),
            format!("TEMP={}", workspace.display()),
            format!("TMP={}", workspace.display()),
            format!("WINDIR={sysroot}"),
        ];
        entries.sort_by_key(|e| e.to_ascii_lowercase());
        let mut block: Vec<u16> = Vec::new();
        for e in entries {
            block.extend(e.encode_utf16());
            block.push(0);
        }
        block.push(0);
        block
    }

    fn quote(s: &str) -> String {
        if s.contains(' ') || s.contains('"') {
            format!("\"{}\"", s.replace('"', "\\\""))
        } else {
            s.to_string()
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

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
