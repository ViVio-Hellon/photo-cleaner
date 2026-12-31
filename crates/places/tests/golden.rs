//! 前の版（Python）の答えと同じか。見本は compat/places_compare.py golden が作った（Python はここでは呼ばない）。
mod common;

use serde_json::Value;

#[test]
fn same_answers_as_python() {
    let golden: Value = serde_json::from_str(include_str!("golden/places.json")).unwrap();
    let dir = common::temp("golden");
    let cases = golden.as_array().unwrap();
    let mut bad = vec![];
    for c in cases {
        if c[0]["op"] == "find" {
            common::build(&dir.join(c[0]["tree"].as_str().unwrap()), &c[0]["files"]);
        }
        bad.extend(common::difference(c[0]["op"].as_str().unwrap(), &c[1], &common::answer(&c[0], &dir)));
    }
    std::fs::remove_dir_all(&dir).unwrap();
    assert!(cases.len() > 300);
    assert!(bad.is_empty(), "見本 ／ 答え {} 件:\n{}", bad.len(), bad[..bad.len().min(5)].join("\n"));
}
