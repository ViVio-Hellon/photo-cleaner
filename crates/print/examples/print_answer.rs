//! 突き合わせ用：問い（1 行 1 件の JSON）に答える。`print_answer 問い.jsonl 写真のフォルダ`（compat/print_compare_core.py が使う）
#[path = "../tests/common/mod.rs"]
mod common;

use std::io::{BufRead, BufReader, Write};

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let input = BufReader::new(std::fs::File::open(&args[1]).unwrap());
    let mut out = std::io::BufWriter::new(std::io::stdout().lock());
    for line in input.lines() {
        let case = serde_json::from_str(&line.unwrap()).unwrap();
        writeln!(out, "{}", common::answer(&case, args[2].as_ref())).unwrap();
    }
}
