//! 前の版（Python 3.12）の答えと、1 件ずつ比べる。見本は tests/golden/（compat/audio_golden.py で作った）。
mod common;

use std::path::Path;

use serde_json::Value;

/// Linux で作った見本なので、C の log10・pow の最後の桁が違う Windows では、小数は 1 兆分の 1 まで同じならよいとする
/// （書き出したファイル・倍率・残す所は、Windows でも完全に同じであること）。Windows の Python とは compat/audio_compare.py で比べる。
fn same(want: &Value, got: &Value) -> bool {
    if cfg!(target_os = "linux") || want == got {
        return want == got;
    }
    match (want, got) {
        (Value::Array(a), Value::Array(b)) => a.len() == b.len() && a.iter().zip(b).all(|(a, b)| same(a, b)),
        (Value::String(a), Value::String(b)) if a.starts_with("f:") => b.starts_with("f:"),
        (Value::String(a), Value::String(b)) if a.len() == 16 && b.len() == 16 => {
            let f = |s: &str| u64::from_str_radix(s, 16).map(f64::from_bits);
            matches!((f(a), f(b)), (Ok(x), Ok(y)) if (x - y).abs() <= 1e-12 * x.abs().max(1.0))
        }
        _ => false,
    }
}

#[test]
fn answers_are_the_same_as_the_previous_version() {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/golden");
    let top = std::env::temp_dir().join(format!("pc-audio-golden-{}", std::process::id()));
    let text = std::fs::read_to_string(dir.join("audio.jsonl")).unwrap();
    let mut bad = vec![];
    for (n, line) in text.lines().enumerate() {
        let case: Value = serde_json::from_str(line).unwrap();
        let work = top.join(n.to_string());
        std::fs::create_dir_all(&work).unwrap();
        common::place(&case[0], &dir.join("in"), &work);
        let got = common::run(&case[0], &dir.join("in"), &work);
        if !same(&case[1], &got) {
            bad.push(format!("{}\n  見本 {}\n  答え {got}", case[0], case[1]).chars().take(3000).collect::<String>());
        }
        std::fs::remove_dir_all(&work).unwrap();
    }
    let _ = std::fs::remove_dir_all(&top);
    assert!(text.lines().count() > 350);
    assert!(bad.is_empty(), "{} 件違う\n{}", bad.len(), bad[..bad.len().min(3)].join("\n"));
}
