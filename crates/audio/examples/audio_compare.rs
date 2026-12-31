//! compat/audio_compare.py が作った指示を読み、答えを 1 行ずつ書く：audio_compare <基準のフォルダ> <作業のフォルダ> <指示> <答え>
#[path = "../tests/common/mod.rs"]
mod common;

use std::io::{BufRead, BufReader, Write};
use std::path::Path;

fn main() {
    let a: Vec<String> = std::env::args().skip(1).collect();
    let mut out = std::io::BufWriter::new(std::fs::File::create(&a[3]).unwrap());
    for line in BufReader::new(std::fs::File::open(&a[2]).unwrap()).lines() {
        let job = serde_json::from_str(&line.unwrap()).unwrap();
        let answer = std::panic::catch_unwind(|| common::run(&job, Path::new(&a[0]), Path::new(&a[1])));
        writeln!(out, "{}", answer.unwrap_or_else(|_| serde_json::json!("PANIC"))).unwrap();
    }
}
