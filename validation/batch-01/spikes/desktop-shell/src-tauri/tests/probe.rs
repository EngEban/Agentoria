// Adversarial probe executed INSIDE the AppContainer by isolation tests.
// Compiled standalone in CI: rustc -O probe.rs -o probe.exe
// Exit 0 = operation SUCCEEDED, 3 = denied/failed. Prints result line.
use std::io::{Read, Write};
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
        "net" => {
            let addr = arg.parse().unwrap();
            TcpStream::connect_timeout(&addr, Duration::from_secs(3)).is_ok()
        }
        "spawn-sleep" => {
            match std::process::Command::new(std::env::current_exe().unwrap())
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
                let mut chunk = vec![1u8; 1024 * 1024];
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
    println!("probe mode={mode} ok={ok}");
    std::io::stdout().flush().ok();
    std::process::exit(if ok { 0 } else { 3 });
}
