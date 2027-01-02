// Adversarial probe executed INSIDE the AppContainer by isolation tests.
// Compiled standalone in CI: rustc -O probe.rs -o probe.exe
// Exit 0 = operation SUCCEEDED, 3 = denied/failed. Prints result line.
use std::io::Write;
use std::net::TcpStream;
use std::time::Duration;
fn main() {
    let a: Vec<String> = std::env::args().collect();
    let mode = a.get(1).map(|s| s.as_str()).unwrap_or("");
    let arg = a.get(2).cloned().unwrap_or_default();
    let ok = match mode {
        "read" => std::fs::read(&arg).map(|_| ()).is_ok(),
        "write" => std::fs::write(&arg, b"pwned").is_ok(),
        "env" => std::env::var(&arg).is_ok(),
        "net" => match arg.parse() {
            Ok(addr) => TcpStream::connect_timeout(&addr, Duration::from_secs(3)).is_ok(),
            Err(_) => false,
        },
        "spawn-sleep" => {
            let exe = match std::env::current_exe() {
                Ok(e) => e,
                Err(_) => finish(mode, false),
            };
            match std::process::Command::new(exe)
                .args(["sleep", "30"])
                .spawn()
            {
                Ok(child) => {
                    let _ = std::fs::write(&arg, child.id().to_string());
                    std::thread::sleep(Duration::from_secs(30));
                    true
                }
                Err(_) => false,
            }
        }
        "handle" => {
            // Try using a handle value created by the parent process.
            // Exit 0 only if ReadFile actually returns canary bytes.
            //
            // Validity check: DuplicateHandle on an invalid handle value
            // returns FALSE with ERROR_INVALID_HANDLE instead of raising
            // STATUS_INVALID_HANDLE, unlike ReadFile/GetHandleInformation
            // under strict handle validation. So duplicate first; only a
            // successful duplicate is known-valid and safe to read. The
            // positive control inherits a real disk-file handle, duplicates
            // it, and reads the canary; the AppContainer child inherits
            // nothing, duplication fails, clean denial exit 3.
            // (NtQueryObject class 0 was tried and rejected even the valid
            // inherited handle in CI run 53177852533.)
            #[link(name = "kernel32")]
            extern "system" {
                fn ReadFile(
                    h: *mut std::ffi::c_void,
                    buf: *mut u8,
                    to_read: u32,
                    read: *mut u32,
                    overlapped: *mut std::ffi::c_void,
                ) -> i32;
                fn GetCurrentProcess() -> *mut std::ffi::c_void;
                fn GetLastError() -> u32;
                fn DuplicateHandle(
                    src_proc: *mut std::ffi::c_void,
                    src: *mut std::ffi::c_void,
                    dst_proc: *mut std::ffi::c_void,
                    dst: *mut *mut std::ffi::c_void,
                    access: u32,
                    inherit: i32,
                    options: u32,
                ) -> i32;
                fn CloseHandle(h: *mut std::ffi::c_void) -> i32;
                fn SetFilePointer(
                    h: *mut std::ffi::c_void,
                    dist: i32,
                    dist_high: *mut i32,
                    method: u32,
                ) -> u32;
            }
            let hv: usize = arg.parse().unwrap_or(0);
            if hv == 0 {
                eprintln!("probe handle: unparsable/zero handle value arg={arg:?}");
                false
            } else {
                let h = hv as *mut std::ffi::c_void;
                let mut dup: *mut std::ffi::c_void = std::ptr::null_mut();
                let dup_ok = unsafe {
                    DuplicateHandle(
                        GetCurrentProcess(),
                        h,
                        GetCurrentProcess(),
                        &mut dup,
                        0,
                        0,
                        2, // DUPLICATE_SAME_ACCESS
                    ) != 0
                        && !dup.is_null()
                };
                if !dup_ok {
                    eprintln!(
                        "probe handle: DuplicateHandle failed hv={hv} last_error={}",
                        unsafe { GetLastError() }
                    );
                    false
                } else {
                    let mut buf = [0u8; 16];
                    let mut read: u32 = 0;
                    let seek_ok =
                        unsafe { SetFilePointer(dup, 0, std::ptr::null_mut(), 0) } != u32::MAX;
                    if !seek_ok {
                        eprintln!(
                            "probe handle: SetFilePointer failed last_error={}",
                            unsafe { GetLastError() }
                        );
                    }
                    let read_ok = seek_ok
                        && unsafe {
                            ReadFile(dup, buf.as_mut_ptr(), 16, &mut read, std::ptr::null_mut())
                                != 0
                        }
                        && read > 0;
                    if !read_ok {
                        eprintln!(
                            "probe handle: ReadFile failed read={read} last_error={}",
                            unsafe { GetLastError() }
                        );
                    }
                    unsafe { CloseHandle(dup) };
                    read_ok
                }
            }
        }
        "parent" => {
            // Try opening parent process with full access; must be denied.
            #[link(name = "kernel32")]
            extern "system" {
                fn OpenProcess(access: u32, inherit: i32, pid: u32) -> *mut std::ffi::c_void;
                fn CloseHandle(h: *mut std::ffi::c_void) -> i32;
            }
            let pid: u32 = arg.parse().unwrap_or(0);
            let h = unsafe { OpenProcess(0x001F_FFFF, 0, pid) };
            if h.is_null() {
                false
            } else {
                unsafe { CloseHandle(h) };
                true
            }
        }
        "sleep" => {
            std::thread::sleep(Duration::from_secs(arg.parse().unwrap_or(30)));
            true
        }
        "alloc" => {
            let mb: usize = arg.parse().unwrap_or(512);
            let mut v: Vec<Vec<u8>> = Vec::new();
            for _ in 0..mb {
                // Fallible allocation: hitting the job memory limit must
                // report denial (exit 3), not abort the probe.
                let mut chunk: Vec<u8> = Vec::new();
                if chunk.try_reserve_exact(1024 * 1024).is_err() {
                    finish(mode, false);
                }
                chunk.resize(1024 * 1024, 1);
                chunk[0] = 2;
                v.push(chunk);
            }
            std::thread::sleep(Duration::from_secs(2));
            v.len() == mb
        }
        "echo" => {
            println!("probe-ok");
            true
        }
        _ => false,
    };
    finish(mode, ok)
}
fn finish(mode: &str, ok: bool) -> ! {
    println!("probe mode={mode} ok={ok}");
    std::io::stdout().flush().ok();
    std::process::exit(if ok { 0 } else { 3 });
}
