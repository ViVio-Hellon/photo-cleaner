//! Python 版と直に比べる道具の、Rust 側（compat/imaging_compare.py が呼ぶ）。
//! 使い方: imaging_run 指示.jsonl 画素.bin 答え.txt
#[path = "../tests/common/mod.rs"]
mod common;

use serde_json::Value;
use std::path::Path;

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let blob = std::fs::read(&args[2]).unwrap();
    let mut out = String::new();
    for line in std::fs::read_to_string(&args[1]).unwrap().lines() {
        let c: Value = serde_json::from_str(line).unwrap();
        let root = Path::new(c["root"].as_str().unwrap_or(""));
        out += &match c["op"].as_str().unwrap() {
            "convert" => pc_base::py::json_dumps(&common::convert(root, &c)),
            "fitted" => pc_base::py::json_dumps(&common::fitted(root, &c)),
            "batch" => pc_base::py::json_dumps(&common::run_batch(root, &c)),
            _ => common::answer(&c, &blob),
        }.replace('\n', "\\n");
        out.push('\n');
    }
    std::fs::write(&args[3], out).unwrap();
}
