//! 前の版（Python）が出した答えと、いまの答えを比べる（見本は compat/photo_golden.py で作ったもの）。
#[path = "common/answer.rs"]
mod answer;
#[allow(dead_code)]
#[path = "common/mod.rs"]
mod common;

use common::{fixture, golden, names_under, Folder};
use pc_base::config::Settings;
use pc_base::errors::Cancel;
use pc_base::models::{FileIssue, PhotoFile};
use pc_base::{file_utils::sha256_bytes, log, py};
use pc_photo::photo_processor::{required_space, PhotoProcessor, ProcessOptions};
use serde_json::{json, Value};
use std::path::{Path, PathBuf};

#[test]
fn cases_match_python() {
    let dir = Folder::new("cases");
    let input = std::fs::read(golden("cases.bin")).unwrap();
    let answers = std::fs::read_to_string(golden("answers.jsonl")).unwrap();
    let cases = answer::cases(&input);
    assert_eq!(cases.len(), answers.lines().count());
    for (i, ((kind, d), want)) in cases.into_iter().zip(answers.lines()).enumerate() {
        let want: Value = serde_json::from_str(want).unwrap();
        assert_eq!(answer::answer(i + 1, kind, d, &dir.join("p")), want, "見本 {}（種類 {kind}）", i + 1);
    }
}

/// 日時・番号・実行 ID・置き場所を除く
fn norm(text: &str, base: &Path) -> String {
    let slash = |s: &str| s.replace("\\\\", "/").replace('\\', "/");
    let mut t = slash(text).replace(&slash(&py::disp(base)), "BASE");
    for (re, to) in [(r"\d{8}-\d{6}-(analyze|process)-[0-9a-f]{4}", "RUN-$1"), (r"\b[A-Z]\d{4}-\d{4}-[0-9A-Z]{3}", "EVENT"),
        (r"\b2\d{3}-\d\d-\d\dT\d\d:\d\d:\d\d", "TIME"), (r"(photocleaner_[^/_]+)_\d{8}_\d{6}_", "${1}_DATE_")] {
        t = regex::Regex::new(re).unwrap().replace_all(&t, to).into_owned();
    }
    t
}

fn issue(i: &FileIssue) -> Value { json!([i.path, i.stage, i.message, i.level, i.code, i.whys, i.remedy, i.exception, i.run_id, i.symptom, i.event_id]) }
fn photo(p: &PhotoFile) -> Value { json!([py::disp(&p.path), p.size, p.mtime, py::disp(&p.source_root), p.index, py::disp(&p.relative_path())]) }
fn walk(v: &Value, base: &Path) -> Value {
    match v {
        Value::String(s) => json!(norm(s, base)),
        Value::Array(a) => a.iter().map(|x| walk(x, base)).collect(),
        Value::Object(m) => Value::Object(m.iter().map(|(k, x)| (k.clone(), walk(x, base))).collect()),
        x => x.clone(),
    }
}

/// 読み込み → 重複の退避 → GPS / EXIF 削除 → 結果 CSV・なぜなぜ分析シート
#[test]
fn whole_process_matches_python() {
    let g: Value = serde_json::from_str(&std::fs::read_to_string(golden("process.json")).unwrap()).unwrap();
    for scene in g["scenes"].as_array().unwrap() {
        let base = Folder::new("scene");
        for f in g["files"].as_array().unwrap() {
            let name = f[0].as_str().unwrap();
            let data = match f[1].as_str() { Some(x) => fixture(x), None if name == "memo.txt" => b"memo".to_vec(), None => vec![] };
            base.write(&format!("photos/{name}"), &data);
        }
        log::setup(&base.join("log"), "詳細", 90, &base.join("local"), "t");
        let p = PhotoProcessor::new(Settings::default());
        let mut calls = vec![];
        let mut progress = |s: &str, a: u64, b: u64, m: &str| calls.push(json!([s, a, b, m]));
        let cancel = Cancel::new();
        let a = p.analyze(&[base.join("photos"), base.join("無い.jpg")], true, Some(&cancel), &mut progress).unwrap();
        let flag = |i: usize| scene["options"][i] == true;
        let o = ProcessOptions { organize_duplicates: flag(0), remove_gps: flag(1), remove_exif: flag(2), output_dir: Some(base.join("out")) };
        let space = required_space(&a, &o);
        let r = p.process(&a, &o, Some(&cancel), &mut progress, Some(&base.join("rep"))).unwrap();
        log::shutdown();
        let path = |p: &Option<PathBuf>| p.as_deref().map(py::disp);
        let got = json!({"calls": calls, "space": space, "files": a.files.iter().map(photo).collect::<Vec<_>>(), "a_issues": a.issues.iter().map(issue).collect::<Vec<_>>(),
            "groups": a.groups.iter().map(|g| json!([g.sha256, g.size, photo(&g.representative), g.duplicates.iter().map(photo).collect::<Vec<_>>()])).collect::<Vec<_>>(),
            "a": [a.loaded(), a.duplicate_count(), a.gps_count(), a.exif_count(), a.error_count(), a.cancelled as usize],
            "r": {"n": [r.loaded, r.duplicates_found, r.duplicates_moved, r.kept, r.gps_found, r.gps_removed, r.exif_removed, r.saved, r.error_count(), r.cancelled as usize],
                "issues": r.issues.iter().map(issue).collect::<Vec<_>>(), "records": r.records.iter().map(|x| json!([x.action, x.result, x.source, x.destination, x.sha256, x.detail, x.code])).collect::<Vec<_>>(),
                "paths": [path(&r.output_dir), path(&r.report_path), path(&r.why_sheet_path)]}});
        let got = walk(&got, &base);
        let tag = regex::Regex::new(r"(_DATE_)[^/]+\.csv$").unwrap(); // PC の名前
        for (k, want) in scene["answer"].as_object().unwrap() {
            if k != "r" { assert_eq!(&got[k], want, "{k} {}", scene["options"]); continue; }
            for (k, want) in want.as_object().unwrap() {
                let plain = |v: &Value| v.as_array().unwrap().iter().map(|x| x.as_str().map_or(x.clone(), |s| json!(tag.replace(s, "$1")))).collect::<Vec<_>>();
                assert_eq!(plain(&got["r"][k]), plain(want), "{k} {}", scene["options"]);
            }
        }
        let tree: serde_json::Map<String, Value> = names_under(&base).into_iter().filter(|n| n.starts_with("photos/") || n.starts_with("out/"))
            .map(|n| { let d = std::fs::read(base.join(&n)).unwrap(); (n, json!(sha256_bytes(&d))) }).collect();
        assert_eq!(&Value::Object(tree), &scene["tree"]);
        for (kind, want) in scene["csv"].as_object().unwrap() {
            let file = if kind == "処理結果" { &r.report_path } else { &r.why_sheet_path };
            assert_eq!(&norm(&std::fs::read_to_string(file.as_ref().unwrap()).unwrap(), &base), want.as_str().unwrap(), "{kind}");
        }
    }
}
