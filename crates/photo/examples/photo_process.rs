//! compat/photo_process_compare.py の相手。引数のファイル（場面の一覧 JSON）を順に処理し、答えを JSON 1 行ずつで返す。
use pc_base::config::Settings;
use pc_base::errors::Cancel;
use pc_base::models::{FileIssue, PhotoFile};
use pc_base::{log, py};
use pc_photo::photo_processor::{required_space, PhotoProcessor, ProcessOptions};
use serde_json::{json, Value};
use std::path::PathBuf;

fn issue(i: &FileIssue) -> Value {
    json!([i.path, i.stage, i.message, i.level, i.code, i.whys, i.remedy, i.exception, i.run_id, i.symptom, i.event_id])
}
fn photo(p: &PhotoFile) -> Value { json!([py::disp(&p.path), p.size, p.mtime, py::disp(&p.source_root), p.index, py::disp(&p.relative_path())]) }

fn run(c: &Value) -> Value {
    let path = |v: &Value| PathBuf::from(v.as_str().unwrap());
    let base = path(&c["base"]);
    log::setup(&base.join("log"), "詳細", 90, &base.join("local"), "t");
    let settings = Settings { duplicate_folder_name: c["dup"].as_str().unwrap().into(), hash_chunk_size_kb: c["chunk"].as_i64().unwrap(), ..Default::default() };
    let p = PhotoProcessor::new(settings);
    let sources: Vec<PathBuf> = c["sources"].as_array().unwrap().iter().map(path).collect();
    let cancel = Cancel::new();
    let mut calls = vec![];
    let stop = c["stop"].as_u64().unwrap();
    let mut progress = |s: &str, a: u64, b: u64, m: &str| {
        calls.push(json!([s, a, b, m]));
        if calls.len() as u64 == stop { cancel.set(); }
    };
    let a = match p.analyze(&sources, c["recursive"] == true, Some(&cancel), &mut progress) {
        Ok(a) => a,
        Err(e) => { log::shutdown(); return json!({"error": [e.type_name(), e.message], "calls": calls}) }
    };
    for x in c["actions"].as_array().unwrap() {
        let f = path(&x[1]);
        let set = |t| std::fs::File::options().write(true).open(&f)?.set_modified(std::time::UNIX_EPOCH + std::time::Duration::from_secs(t));
        let _ = match x[0].as_str().unwrap() {
            "write" => std::fs::write(&f, "changed").and_then(|_| set(99)),
            "touch" => set(0),
            _ => std::fs::remove_file(&f),
        };
    }
    let flag = |i: usize| c["options"][i] == true;
    let o = ProcessOptions { organize_duplicates: flag(0), remove_gps: flag(1), remove_exif: flag(2), output_dir: c["output"].as_str().map(PathBuf::from) };
    let space = required_space(&a, &o);
    let r = p.process(&a, &o, Some(&cancel), &mut progress, c["report"].as_str().map(PathBuf::from).as_deref());
    log::shutdown();
    let path = |p: &Option<PathBuf>| p.as_deref().map(py::disp);
    json!({"calls": calls, "space": space, "files": a.files.iter().map(photo).collect::<Vec<_>>(), "a_issues": a.issues.iter().map(issue).collect::<Vec<_>>(),
        "groups": a.groups.iter().map(|g| json!([g.sha256, g.size, photo(&g.representative), g.duplicates.iter().map(photo).collect::<Vec<_>>()])).collect::<Vec<_>>(),
        "a": [a.loaded(), a.duplicate_count(), a.gps_count(), a.exif_count(), a.error_count(), a.cancelled as usize],
        "r": match r {
            Err(e) => json!({"error": [e.type_name(), e.message]}),
            Ok(r) => json!({"n": [r.loaded, r.duplicates_found, r.duplicates_moved, r.kept, r.gps_found, r.gps_removed, r.exif_removed, r.saved, r.error_count(), r.cancelled as usize],
                "issues": r.issues.iter().map(issue).collect::<Vec<_>>(), "records": r.records.iter().map(|x| json!([x.action, x.result, x.source, x.destination, x.sha256, x.detail, x.code])).collect::<Vec<_>>(),
                "paths": [path(&r.output_dir), path(&r.report_path), path(&r.why_sheet_path)]}),
        }})
}

fn main() {
    let text = std::fs::read_to_string(std::env::args().nth(1).unwrap()).unwrap();
    for c in serde_json::from_str::<Vec<Value>>(&text).unwrap() { println!("{}", run(&c)); }
}
