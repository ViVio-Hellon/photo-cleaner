//! 土台の答えが、前の版（Python）の見本と同じか。見本は before-rust の Python から作ったもの（書き換えない）。
use pc_base::errors::*;
use pc_base::event_rules::{self as r, Rec};
use pc_base::{diagnostics as d, file_utils as fu, log_names as n, py};
use serde_json::{json, Value};
use std::collections::HashMap;

fn golden() -> Value { serde_json::from_str(include_str!("golden/base.json")).unwrap() }
fn recs(g: &Value) -> Vec<Rec> { g["records"].as_array().unwrap().iter().map(|x| x.as_object().unwrap().clone()).collect() }

#[test]
fn numbers_and_sizes() {
    let g = golden();
    for x in g["floats"].as_array().unwrap() {
        let v = x[0].as_f64().unwrap();
        assert_eq!(json!([v, py::float_repr(v), py::comma_f(v, 1), py::comma_f(v, 0), py::fmt_g(v), format!("{v:.1}")]), *x);
    }
    for x in g["sizes"].as_array().unwrap() { assert_eq!(fu::format_size(x[0].as_f64().unwrap()), x[1].as_str().unwrap()); }
}

#[test]
fn event_rules_match() {
    let g = golden();
    let rs = recs(&g);
    let notes: HashMap<String, Rec> = g["notes"].as_object().unwrap().iter().map(|(k, v)| (k.clone(), v.as_object().unwrap().clone())).collect();
    assert_eq!(r::csv_text(&rs, &notes), g["csv"].as_str().unwrap());
    for (i, x) in rs.iter().enumerate() {
        assert_eq!(json!(r::step_text(x)), g["steps"][i]);
        assert_eq!(json!(r::headline(x)), g["headlines"][i]);
        assert_eq!(json!(r::why_hints(x)), g["hints"][i]);
        assert_eq!(json!(r::detail_lines(x)), g["details"][i]);
        assert_eq!(json!(r::timeline(&rs, x).iter().map(|y| r::s(y, "id")).collect::<Vec<_>>()), g["timelines"][i]);
        assert_eq!(json!(py::json_dumps(&Value::Object(x.clone()))), g["dumps"][i]);
        // 欄の数・並びが同じ（番号と時刻は渡し直す）
        let at = chrono::Local::now();
        let again = r::make(&r::s(x, "kind"), at, x.clone());
        assert_eq!(again.keys().collect::<Vec<_>>(), x.keys().collect::<Vec<_>>());
        assert_eq!(r::s(&again, "trace"), r::s(x, "trace"));
    }
    for q in g["selects"].as_array().unwrap() {
        let got: Vec<String> = r::select(&rs, q[0].as_str().unwrap(), q[1].as_str().unwrap(), q[2].as_str().unwrap(), 20).iter().map(|x| r::s(x, "id")).collect();
        assert_eq!(json!(got), q[3]);
    }
    for x in g["safe"].as_array().unwrap() { assert_eq!(r::safe_name(x[0].as_str().unwrap()), x[1].as_str().unwrap()); }
}

#[test]
fn names_match() {
    for x in golden()["names"].as_array().unwrap() {
        let f = x[0].as_str().unwrap();
        let day = |l| n::event_file_day(f, l).map(|d| d.to_string()).unwrap_or_default();
        assert_eq!(json!([f, n::is_own_file(f, "PC1"), n::is_own_legacy_file(f, "PC1", false), n::is_own_legacy_file(f, "PC1", true), day(false), day(true)]), *x);
    }
}

fn info(e: &PcError) -> Value {
    let x = d::diagnose(e);
    json!([x.code, x.title, x.message, x.whys, x.remedy, x.exception, x.technical["type"], x.technical["chain"]])
}

#[test]
fn diagnosis_matches() {
    let g = golden();
    let kinds = [Kind::PhotoCleaner, Kind::Unsupported, Kind::Corrupt, Kind::MetadataWrite, Kind::Verification, Kind::FileChanged, Kind::Conversion,
        Kind::CodecUnavailable, Kind::ImageDecode, Kind::ImageTooLarge, Kind::Audio, Kind::AudioCodecUnavailable, Kind::AudioDecode, Kind::AudioEncode, Kind::Memory, Kind::Value];
    for (k, x) in kinds.into_iter().zip(g["errors"].as_array().unwrap()) { assert_eq!(info(&PcError::new(k, "だめ")), x[1], "{}", x[0]); }
    for x in g["oserrors"].as_array().unwrap() {
        let e = PcError::os_new(x[0].as_i64().unwrap() as i32, "strerror", std::path::Path::new("C:\\a'b.jpg"));
        assert_eq!(info(&e), x[1], "{}", x[0]);
    }
    let e = PcError::new(Kind::Conversion, "書けない").from(PcError::os_new(28, "full", std::path::Path::new("x")));
    assert_eq!(info(&e), g["chained"]);
    let c: serde_json::Map<String, Value> = d::CATALOG.iter().map(|e| (e.0.to_string(), json!([e.1, e.2, e.3]))).collect();
    assert_eq!(Value::Object(c), g["catalog"]);
}
