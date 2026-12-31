#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]
use serde::Serialize;
#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct AppInfo { name: &'static str, version: &'static str, platform: &'static str, native_runtime: bool, backend_status: &'static str }
#[tauri::command]
fn app_info() -> AppInfo { AppInfo { name: "Agentoria Validation", version: env!("CARGO_PKG_VERSION"), platform: std::env::consts::OS, native_runtime: true, backend_status: "placeholder-until-sidecar-proof" } }
#[tauri::command]
fn backend_status() -> &'static str { "placeholder-until-sidecar-proof" }
fn main() {
    tauri::Builder::default()
        .invoke_handler(tauri::generate_handler![app_info, backend_status])
        .run(tauri::generate_context!())
        .expect("error while running Agentoria validation host");
}
