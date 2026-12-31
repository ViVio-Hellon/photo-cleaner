//! 画像の答えが、前の版（Python）の見本と同じか。見本は before-rust の Python から作ったもの（書き換えない）。
mod common;

use pc_base::file_utils::{mtime, set_times, sha256_bytes};
use pc_imaging::wic;
use serde_json::{json, Value};
use std::path::{Path, PathBuf};
use std::sync::atomic::Ordering;

#[test]
fn pixels_and_codecs() {
    let blob = include_bytes!("golden/blob.bin");
    for line in include_str!("golden/cases.jsonl").lines() {
        let c: Value = serde_json::from_str(line).unwrap();
        assert_eq!(common::answer(&c, blob), c["answer"].as_str().unwrap(), "{line:.300}");
    }
}

fn unhex(s: &str) -> Vec<u8> { (0..s.len()).step_by(2).map(|i| u8::from_str_radix(&s[i..i + 2], 16).unwrap()).collect() }

fn listing(root: &Path, folder: &Path, out: &mut Vec<Value>) {
    let mut paths: Vec<PathBuf> = std::fs::read_dir(folder).unwrap().map(|e| e.unwrap().path()).collect();
    paths.sort();
    for p in paths {
        let name = p.strip_prefix(root).unwrap().to_string_lossy().replace('\\', "/");
        if name == "logs" { continue; }
        if p.is_dir() { listing(root, &p, out); } else {
            out.push(json!([name, sha256_bytes(&std::fs::read(&p).unwrap()), mtime(&p).unwrap()]));
        }
    }
}

#[test]
fn files() {
    wic::DISABLED.store(true, Ordering::Relaxed);
    let work = std::env::temp_dir().join(format!("pc-imaging-golden-{}", std::process::id()));
    let list: Vec<Value> = serde_json::from_str(include_str!("golden/files.json")).unwrap();
    for (i, x) in list.iter().enumerate() {
        let root = work.join(i.to_string());
        for (j, (name, data)) in x["files"].as_object().unwrap().iter().enumerate() {
            let p = root.join(name);
            std::fs::create_dir_all(p.parent().unwrap()).unwrap();
            std::fs::write(&p, unhex(data.as_str().unwrap())).unwrap();
            set_times(&p, 1.6e9 + j as f64, 1.5e9 + j as f64 + 0.5).unwrap();
        }
        let c = &x["case"];
        let got = match c["op"].as_str().unwrap() {
            "convert" => common::convert(&root, c),
            "fitted" => common::fitted(&root, c),
            _ => common::run_batch(&root, c),
        };
        assert_eq!(got, x["answer"], "{i}: {c}");
        let mut made = Vec::new();
        listing(&root, &root, &mut made);
        made.sort_by_key(|m| m[0].as_str().unwrap().to_string());
        assert_eq!(json!(made), x["made"], "{i}: {c}");
    }
    std::fs::remove_dir_all(work).unwrap();
}
