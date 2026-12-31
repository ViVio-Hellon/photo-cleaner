//! 前の版（Python）の答えと同じか。見本は compat/print_compare_core.py golden が作った（Python はここでは呼ばない）。
mod common;

use serde_json::Value;

#[test]
fn same_answers_as_python() {
    let golden: Value = serde_json::from_str(include_str!("golden/print.json")).unwrap();
    let dir = std::env::temp_dir().join(format!("pc-print-golden-{}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    for (name, data) in golden["files"].as_object().unwrap() {
        std::fs::write(dir.join(name), common::unhex(data.as_str().unwrap())).unwrap();
    }
    let cases = golden["cases"].as_array().unwrap();
    // 写真の読み込みは、Windows では Windows の画像機能を使う（拡大縮小の画素が Python の標準ライブラリ版と違う）
    let comparable = |c: &Value| cfg!(not(windows)) || !matches!(c["op"].as_str(), Some("raster" | "print"));
    let bad: Vec<String> = cases.iter().filter(|c| comparable(&c[0]))
        .filter_map(|c| common::difference(c[0]["op"].as_str().unwrap(), &c[1], &common::answer(&c[0], &dir))).collect();
    std::fs::remove_dir_all(&dir).unwrap();
    assert!(cases.len() > 400);
    assert!(bad.is_empty(), "見本 ／ 答え {} 件:\n{}", bad.len(), bad[..bad.len().min(5)].join("\n"));
}
