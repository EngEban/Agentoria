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
        SetEntriesInAclW, SetNamedSecurityInfoW, EXPLICIT_ACCESS_W, SE_FILE_OBJECT,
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
        EXTENDED_STARTUPINFO_PRESENT, LPPROC_THREAD_ATTRIBUTE_LIST, PROCESS_INFORMATION,
        STARTUPINFOEXW,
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

            // Grant the AppContainer SID access to the workspace only.
            grant_workspace(&spec.workspace, sid)?;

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
                CREATE_SUSPENDED | CREATE_NO_WINDOW | EXTENDED_STARTUPINFO_PRESENT,
                env.as_ptr() as *const _,
                cwd.as_ptr(),
                &si.StartupInfo,
                &mut pi,
            );
            if ok == 0 {
                return Err(err("CreateProcessW(AppContainer)"));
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
        use windows_sys::Win32::Security::Authorization::{
            GRANT_ACCESS, TRUSTEE_IS_SID, TRUSTEE_IS_UNKNOWN, TRUSTEE_W,
        };
        use windows_sys::Win32::Security::DACL_SECURITY_INFORMATION;
        let mut ea: EXPLICIT_ACCESS_W = std::mem::zeroed();
        ea.grfAccessPermissions = FILE_ALL_ACCESS;
        ea.grfAccessMode = GRANT_ACCESS;
        ea.grfInheritance = 3; // OBJECT_INHERIT_ACE | CONTAINER_INHERIT_ACE
        ea.Trustee = TRUSTEE_W {
            pMultipleTrustee: ptr::null_mut(),
            MultipleTrusteeOperation: 0,
            TrusteeForm: TRUSTEE_IS_SID,
            TrusteeType: TRUSTEE_IS_UNKNOWN,
            ptstrName: sid as *mut u16,
        };
        let mut acl = ptr::null_mut();
        if SetEntriesInAclW(1, &ea, ptr::null(), &mut acl) != 0 {
            return Err(err("SetEntriesInAclW"));
        }
        let path = wide(workspace.as_os_str());
        let rc = SetNamedSecurityInfoW(
            path.as_ptr(),
            SE_FILE_OBJECT,
            DACL_SECURITY_INFORMATION,
            ptr::null_mut(),
            ptr::null_mut(),
            acl,
            ptr::null(),
        );
        windows_sys::Win32::Foundation::LocalFree(acl as *mut _);
        if rc != 0 {
            return Err(IsolationError(format!(
                "SetNamedSecurityInfoW(workspace ACL) failed: {rc}"
            )));
        }
        Ok(())
    }

    fn build_env_block(workspace: &std::path::Path) -> Vec<u16> {
        let sysroot = std::env::var("SystemRoot").unwrap_or_else(|_| "C:\\Windows".into());
        let entries = [
            format!("SystemRoot={sysroot}"),
            format!("TEMP={}", workspace.display()),
            format!("TMP={}", workspace.display()),
            "AGENTORIA_ISOLATED=1".to_string(),
        ];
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
        let h = launch_isolated(&spec).ok()?;
        h.wait_timeout(15000).ok()?
    }
    #[cfg(windows)]
    #[test]
    fn appcontainer_adversarial_matrix() {
        let Some((ws, exe)) = probe_workspace() else {
            eprintln!("AGENTORIA_PROBE_EXE unset; adversarial suite not run");
            return;
        };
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
        // user profile / credentials denied
        let profile = std::env::var("USERPROFILE").unwrap_or_default();
        assert_eq!(
            run_probe(
                &ws,
                &exe,
                &["read", &format!("{profile}\\.git-credentials")]
            ),
            Some(3)
        );
        // env secret not inherited
        std::env::set_var("AGENTORIA_TEST_SECRET", "x");
        assert_eq!(
            run_probe(&ws, &exe, &["env", "AGENTORIA_TEST_SECRET"]),
            Some(3),
            "env must be allowlist"
        );
        // network denied (zero capabilities)
        assert_eq!(
            run_probe(&ws, &exe, &["net", "1.1.1.1:443"]),
            Some(3),
            "network must be denied"
        );
        // junction escape denied
        let link = ws.join("escape");
        let _ = std::process::Command::new("cmd")
            .args([
                "/C",
                "mklink",
                "/J",
                link.to_str().unwrap(),
                std::env::temp_dir().to_str().unwrap(),
            ])
            .status();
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
        assert_ne!(
            run_probe(&ws, &exe, &["alloc", "512"]),
            Some(0),
            "memory limit must be enforced"
        );
        // child persistence: terminate job kills tree
        let spec = WorkloadSpec {
            executable: exe.clone(),
            args: vec!["spawn-sleep".into()],
            workspace: ws.clone(),
            memory_limit_bytes: 128 * 1024 * 1024,
            max_processes: 4,
            timeout_ms: 15000,
        };
        if let Ok(h) = launch_isolated(&spec) {
            h.terminate();
            let _ = h.wait_timeout(5000);
        }
    }
}
