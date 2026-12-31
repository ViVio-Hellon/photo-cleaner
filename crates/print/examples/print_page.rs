//! Windows での突き合わせ用（compat/print_compare.py が使う）：`print_page 指示.json 答え.json`
//!
//! 指示の mode が printer なら本物のプリンターへ、emf なら EMF（CreateEnhMetaFile）へ印刷し、
//! printers ならプリンターの一覧と設定を調べる。GDI の呼び出しの列も答えに入れる。
#[path = "../tests/common/mod.rs"]
mod common;

#[cfg(not(windows))]
fn main() {
    eprintln!("Windows でだけ動きます");
    std::process::exit(2);
}

#[cfg(windows)]
fn main() {
    use common::{run_print, Fake, Trace};
    use pc_base::file_utils::sha256_bytes;
    use pc_print::gdi::real::Win32;
    use pc_print::layout::{PrintSettings, LANDSCAPE, PORTRAIT};
    use pc_print::win_printer as wp;
    use serde_json::{json, Value};
    use std::cell::Cell;
    use windows::core::PCWSTR;
    use windows::Win32::Graphics::Gdi::{CloseEnhMetaFile, CreateEnhMetaFileW, DeleteEnhMetaFile, GetEnhMetaFileBits};

    let args: Vec<String> = std::env::args().collect();
    let case: Value = serde_json::from_slice(&std::fs::read(&args[1]).unwrap()).unwrap();
    let dir = std::path::Path::new(case["folder"].as_str().unwrap());
    let settings = PrintSettings::from_json(&case["settings"]);
    let mut out;
    match case["mode"].as_str().unwrap() {
        "printer" => {
            let api = Trace::new(Win32);
            out = run_print(&api, &case, &settings, None, dir);
            out["calls"] = json!(api.log.take());
        }
        "emf" => {
            let hdc = unsafe { CreateEnhMetaFileW(None, PCWSTR::null(), None, PCWSTR::null()) };
            let fake = Fake { config: case["printer"].clone(), next: Cell::new(100), draws: Cell::new(0), draw: Some((Box::new(Win32), hdc.0 as isize)) };
            let api = Trace::new(fake);
            out = run_print(&api, &case, &settings, None, dir);
            out["calls"] = json!(api.log.take());
            unsafe {
                let emf = CloseEnhMetaFile(hdc);
                let mut bits = vec![0u8; GetEnhMetaFileBits(emf, None) as usize];
                GetEnhMetaFileBits(emf, Some(&mut bits));
                let _ = DeleteEnhMetaFile(Some(emf));
                std::fs::write(case["emf"].as_str().unwrap(), bits).unwrap();
            }
        }
        _ => {
            let show = |r: pc_base::Result<Value>| r.unwrap_or_else(|e| json!({"error": [e.type_name(), e.message]}));
            let printers = wp::list_printers().unwrap();
            out = printers.iter().map(|p| {
                let each = [PORTRAIT, LANDSCAPE].map(|o| json!([
                    show(wp::printer_settings(&p.name, o, None).map(|d| json!([sha256_bytes(&d), wp::read_devmode(&d)]))),
                    show(wp::printable_edges(&p.name, o, None).map(|e| json!(e)))]));
                json!([p.name, p.label(), p.is_pdf(), each, show(wp::max_copies(&p.name, None).map(|n| json!(n)))])
            }).collect();
        }
    }
    std::fs::write(&args[2], serde_json::to_vec(&out).unwrap()).unwrap();
}
