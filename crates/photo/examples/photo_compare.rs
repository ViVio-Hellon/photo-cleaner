//! compat/photo_compare.py の相手。標準入力の [種類 1 バイト][長さ 4 バイト][中身] ごとに、答えを JSON 1 行で返す。
#[path = "../tests/common/answer.rs"]
mod answer;
use std::io::{Read, Write};

fn main() {
    let mut input = vec![];
    std::io::stdin().read_to_end(&mut input).unwrap();
    let tmp = std::env::args().nth(1).unwrap();
    let mut out = std::io::BufWriter::new(std::io::stdout().lock());
    for (i, (kind, d)) in answer::cases(&input).into_iter().enumerate() {
        writeln!(out, "{}", answer::answer(i + 1, kind, d, tmp.as_ref())).unwrap();
    }
}
