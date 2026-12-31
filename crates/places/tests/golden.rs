//! 前の版（Python）の答えと同じか。見本は compat/places_compare.py golden が作った（Python はここでは呼ばない）。
mod common;

use serde_json::Value;

/// 見本は「/」の OS で作った。Windows では、前の版（Python）も道を「\\」で返すので、向きだけをそろえる（Windows どうしの突き合わせは違い 0 件）
fn same_slash(v: &Value) -> Value {
    match v {
        Value::String(s) if cfg!(windows) => s.replace('\\', "/").into(),
        Value::Array(a) => a.iter().map(same_slash).collect(),
        Value::Object(o) => o.iter().map(|(k, v)| (k.clone(), same_slash(v))).collect::<serde_json::Map<_, _>>().into(),
        _ => v.clone(),
    }
}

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
        bad.extend(common::difference(c[0]["op"].as_str().unwrap(), &same_slash(&c[1]), &same_slash(&common::answer(&c[0], &dir))));
    }
    std::fs::remove_dir_all(&dir).unwrap();
    assert!(cases.len() > 300);
    assert!(bad.is_empty(), "見本 ／ 答え {} 件:\n{}", bad.len(), bad[..bad.len().min(5)].join("\n"));
}
