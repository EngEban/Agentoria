//! Build script: expose the exact target triple to the host code (for
//! dev-layout sidecar resolution), generate the placeholder icon set
//! deterministically if missing, then run the Tauri build step.
//!
//! Icons are generated from committed code instead of committed as
//! binaries so local builds, CI, and the bundler always find them and
//! the placeholder is reproducible byte-for-byte. Existing files are
//! never overwritten: drop real artwork with the same names into
//! `icons/` to replace the placeholder.

use std::env;
use std::fs;
use std::path::{Path, PathBuf};

fn main() {
    let target = env::var("TARGET").expect("TARGET is set by cargo for build scripts");
    println!("cargo:rustc-env=AGENTORIA_TARGET_TRIPLE={target}");
    println!("cargo:rerun-if-env-changed=TARGET");

    let manifest_dir =
        PathBuf::from(env::var("CARGO_MANIFEST_DIR").expect("CARGO_MANIFEST_DIR is set by cargo"));
    // Regenerate if an icon is deleted between builds (a missing
    // rerun-if-changed path counts as changed).
    for icon in ["32x32.png", "128x128.png", "128x128@2x.png", "icon.ico"] {
        println!("cargo:rerun-if-changed=icons/{icon}");
    }
    generate_icons_if_missing(&manifest_dir.join("icons"));

    tauri_build::try_build(tauri_build::Attributes::new().app_manifest(
        tauri_build::AppManifest::new().commands(&[
            "app_info",
            "backend_status",
            "control_plane_request",
        ]),
    ))
    .expect("failed to build Tauri app manifest");
}

fn generate_icons_if_missing(icons_dir: &Path) {
    let pngs: [(&str, u32); 3] = [
        ("32x32.png", 32),
        ("128x128.png", 128),
        ("128x128@2x.png", 256),
    ];
    let ico_path = icons_dir.join("icon.ico");
    if pngs.iter().all(|(name, _)| icons_dir.join(name).exists()) && ico_path.exists() {
        return;
    }
    fs::create_dir_all(icons_dir).expect("failed to create src-tauri/icons directory");
    for (name, size) in pngs {
        let path = icons_dir.join(name);
        if !path.exists() {
            fs::write(&path, encode_png(size)).expect("failed to write placeholder icon png");
        }
    }
    if !ico_path.exists() {
        fs::write(&ico_path, encode_ico(&[16, 32, 48, 256]))
            .expect("failed to write placeholder icon.ico");
    }
}

/// Placeholder artwork: dark rounded square, teal "A", amber dot.
fn pixel(x: u32, y: u32, size: u32) -> [u8; 4] {
    let n = size as f32;
    let (u, v) = ((x as f32 + 0.5) / n, (y as f32 + 0.5) / n);
    let r = 0.125f32;
    let cx = u.clamp(r, 1.0 - r);
    let cy = v.clamp(r, 1.0 - r);
    if (u - cx).powi(2) + (v - cy).powi(2) > r * r {
        return [0, 0, 0, 0];
    }
    let background = [16u8, 24, 32, 255];
    let teal = [45u8, 212, 191, 255];
    let amber = [245u8, 176, 65, 255];
    let stroke = 0.045f32;
    let left = distance_to_segment(u, v, 0.50, 0.20, 0.27, 0.76);
    let right = distance_to_segment(u, v, 0.50, 0.20, 0.73, 0.76);
    let crossbar = (0.565..=0.625).contains(&v) && (0.375..=0.625).contains(&u);
    if left < stroke || right < stroke || crossbar {
        return teal;
    }
    if (u - 0.50).powi(2) + (v - 0.865).powi(2) < 0.045f32.powi(2) {
        return amber;
    }
    background
}

fn distance_to_segment(px: f32, py: f32, ax: f32, ay: f32, bx: f32, by: f32) -> f32 {
    let (dx, dy) = (bx - ax, by - ay);
    let len_sq = dx * dx + dy * dy;
    let t = if len_sq == 0.0 {
        0.0
    } else {
        (((px - ax) * dx + (py - ay) * dy) / len_sq).clamp(0.0, 1.0)
    };
    let (qx, qy) = (ax + t * dx, ay + t * dy);
    ((px - qx).powi(2) + (py - qy).powi(2)).sqrt()
}

/// Minimal PNG encoder (RGBA8, stored-deflate zlib stream).
fn encode_png(size: u32) -> Vec<u8> {
    let mut raw = Vec::with_capacity((size * (1 + size * 4)) as usize);
    for y in 0..size {
        raw.push(0);
        for x in 0..size {
            raw.extend_from_slice(&pixel(x, y, size));
        }
    }
    let mut png = Vec::new();
    png.extend_from_slice(b"\x89PNG\r\n\x1a\n");
    let mut ihdr = Vec::new();
    ihdr.extend_from_slice(&size.to_be_bytes());
    ihdr.extend_from_slice(&size.to_be_bytes());
    ihdr.extend_from_slice(&[8, 6, 0, 0, 0]);
    write_chunk(&mut png, b"IHDR", &ihdr);
    write_chunk(&mut png, b"IDAT", &zlib_stored(&raw));
    write_chunk(&mut png, b"IEND", &[]);
    png
}

fn write_chunk(out: &mut Vec<u8>, kind: &[u8; 4], data: &[u8]) {
    out.extend_from_slice(&(data.len() as u32).to_be_bytes());
    out.extend_from_slice(kind);
    out.extend_from_slice(data);
    let mut crc_data = Vec::with_capacity(4 + data.len());
    crc_data.extend_from_slice(kind);
    crc_data.extend_from_slice(data);
    out.extend_from_slice(&crc32(&crc_data).to_be_bytes());
}

fn zlib_stored(data: &[u8]) -> Vec<u8> {
    let mut out = vec![0x78, 0x01];
    if data.is_empty() {
        out.extend_from_slice(&[0x01, 0x00, 0x00, 0xFF, 0xFF]);
    }
    let mut chunks = data.chunks(65535).peekable();
    while let Some(chunk) = chunks.next() {
        let last = chunks.peek().is_none();
        out.push(if last { 0x01 } else { 0x00 });
        let len = chunk.len() as u16;
        out.extend_from_slice(&len.to_le_bytes());
        out.extend_from_slice(&(!len).to_le_bytes());
        out.extend_from_slice(chunk);
    }
    out.extend_from_slice(&adler32(data).to_be_bytes());
    out
}

fn crc32(data: &[u8]) -> u32 {
    let mut crc: u32 = 0xFFFF_FFFF;
    for &byte in data {
        crc ^= byte as u32;
        for _ in 0..8 {
            let mask = (crc & 1).wrapping_neg();
            crc = (crc >> 1) ^ (0xEDB8_8320 & mask);
        }
    }
    !crc
}

fn adler32(data: &[u8]) -> u32 {
    const MOD: u32 = 65521;
    let (mut a, mut b) = (1u32, 0u32);
    for &byte in data {
        a = (a + byte as u32) % MOD;
        b = (b + a) % MOD;
    }
    (b << 16) | a
}

/// ICO container with PNG-compressed entries (Windows Vista+).
fn encode_ico(sizes: &[u32]) -> Vec<u8> {
    let images: Vec<Vec<u8>> = sizes.iter().map(|&size| encode_png(size)).collect();
    let header_len = 6 + 16 * sizes.len();
    let mut ico = Vec::new();
    ico.extend_from_slice(&0u16.to_le_bytes());
    ico.extend_from_slice(&1u16.to_le_bytes());
    ico.extend_from_slice(&(sizes.len() as u16).to_le_bytes());
    let mut offset = header_len as u32;
    for (size, image) in sizes.iter().zip(&images) {
        let dim = if *size >= 256 { 0 } else { *size as u8 };
        ico.push(dim);
        ico.push(dim);
        ico.push(0);
        ico.push(0);
        ico.extend_from_slice(&1u16.to_le_bytes());
        ico.extend_from_slice(&32u16.to_le_bytes());
        ico.extend_from_slice(&(image.len() as u32).to_le_bytes());
        ico.extend_from_slice(&offset.to_le_bytes());
        offset += image.len() as u32;
    }
    for image in &images {
        ico.extend_from_slice(image);
    }
    ico
}
