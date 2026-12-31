//! 重複削除・GPS/EXIF 削除の画面と、重複一覧・処理結果。

use std::path::{Path, PathBuf};
use std::sync::Arc;

use pc_base::config::Settings;
use pc_base::event_log::{self, SCREEN_CLEAN};
use pc_base::file_utils::format_size;
use pc_base::models::{FileIssue, PhotoFile};
use pc_base::{log, plog_event, py};
use pc_photo::metadata_cleaner::MetadataInfo;
use pc_photo::photo_processor::{default_output_dir, free_space, required_space, AnalysisResult, PhotoProcessor, ProcessOptions, ProcessResult};
use serde_json::{json, Value};

use crate::{lock, paths_json, state, App, Args, Win};

const LOGGER: &str = "gui.main_window";

#[derive(Default)]
struct State { settings: Option<Settings>, sources: Vec<PathBuf>, analysis: Option<Arc<AnalysisResult>>, result: Vec<FileIssue> }

impl State {
    fn issues(&self) -> Vec<FileIssue> { self.analysis.iter().flat_map(|a| &a.issues).chain(&self.result).cloned().collect() }
    fn output(&self) -> String {
        let prefix = self.settings.as_ref().map(|s| s.output_folder_prefix.as_str()).unwrap_or("");
        default_output_dir(&self.sources, prefix, None).map(|p| py::disp(&p)).unwrap_or_default()
    }
}

fn options(a: &Args) -> ProcessOptions {
    let dir = a.str("output_dir");
    ProcessOptions { organize_duplicates: a.bool("organize_duplicates"), remove_gps: a.bool("remove_gps") || a.bool("remove_exif"), remove_exif: a.bool("remove_exif"), output_dir: (!dir.is_empty()).then(|| dir.into()) }
}

fn n(v: usize) -> String { py::comma(v as i64) }
fn folder(p: &Path) -> String { p.parent().map(py::disp).unwrap_or_default() }

fn confirm_text(a: &AnalysisResult, o: &ProcessOptions, s: &Settings) -> String {
    let mut t = vec!["以下の内容で処理を開始します。".to_string(), String::new(), format!("・読み込み：{} 枚", n(a.loaded()))];
    if o.organize_duplicates {
        t.push(if a.duplicate_count() > 0 { format!("・重複写真 {} 枚を「{}」フォルダへ移動します（削除はしません）", n(a.duplicate_count()), s.duplicate_folder_name) } else { "・重複写真はありません".into() });
    }
    if let (true, Some(out)) = (o.clean_metadata(), &o.output_dir) {
        t.push(format!("・{}を削除したコピー {} 枚を次の場所へ保存します：", if o.remove_exif { "EXIF・GPS" } else { "GPS位置情報" }, n(a.kept_files(o.organize_duplicates).len())));
        t.push(format!("    {}", py::disp(out)));
        let (need, free) = (required_space(a, o), free_space(out));
        t.push(format!("・必要な空き容量：約 {}{}", format_size(need as f64), free.map(|f| format!("（空き：{}）", format_size(f as f64))).unwrap_or_default()));
        if free.is_some_and(|f| f < need) { t.extend([String::new(), "※ 空き容量が足りない可能性があります。保存できなかった写真はエラーとして表示されます。".into()]); }
    }
    t.extend(["・元の写真の中身は変更・削除しません", "", "よろしいですか？"].map(String::from));
    t.join("\n")
}

fn photo_lines(p: &PhotoFile, status: &str, info: Option<&MetadataInfo>) -> Vec<String> {
    let mut v = vec![format!("状態：{status}"), p.name()];
    if let Some(i) = info {
        let size = match (i.width, i.height) { (Some(w), Some(h)) if w > 0 && h > 0 => format!("　{} × {}", py::comma(w as i64), py::comma(h as i64)), _ => String::new() };
        v.push(format!("形式：{}{size}", i.format_name()));
    }
    v.push(format!("サイズ：{}", format_size(p.size as f64)));
    if let Some(i) = info { v.push(if i.has_gps { format!("GPS：あり（{}）", i.gps_places.join("・")) } else { "GPS：なし".into() }); }
    v.push(format!("フォルダ：{}", folder(&p.path)));
    v
}

fn duplicates(a: &AnalysisResult) -> Value {
    let groups: Vec<Value> = a.groups.iter().map(|g| {
        let r = &g.representative;
        let files: Vec<Value> = g.all_files().enumerate().map(|(i, f)| {
            let status = if i == 0 { "残す" } else { "退避" };
            json!({"path": py::disp(&f.path), "status": status, "name": f.name(), "size": format_size(f.size as f64), "folder": folder(&f.path), "lines": photo_lines(f, status, a.infos.get(&f.path))})
        }).collect();
        json!({"files": files, "size": format_size(g.size as f64), "show": py::disp(&r.path), "lines": photo_lines(r, "残す（グループの代表）", a.infos.get(&r.path))})
    }).collect();
    json!({"groups": groups, "count": a.duplicate_count()})
}

fn result_params(owner: &str, r: &ProcessResult, s: &Settings) -> Value {
    let sheets = |v: usize| format!("{} 枚", n(v));
    let mut rows = vec![("読み込み", sheets(r.loaded)), ("重複検出", sheets(r.duplicates_found)), ("重複を退避", sheets(r.duplicates_moved)), ("残した写真", sheets(r.kept))];
    if r.output_dir.is_some() {
        rows.push(("GPS削除", sheets(r.gps_removed)));
        if r.exif_removed > 0 { rows.push(("EXIF削除", sheets(r.exif_removed))); }
        rows.push(("出力先へ保存", sheets(r.saved)));
    }
    rows.push(("エラー", format!("{} 件", n(r.error_count()))));
    rows.push(("実行ID", if r.run_id.is_empty() { "-".into() } else { r.run_id.clone() }));
    let moved = if r.duplicates_moved > 0 { format!("\n重複写真は各フォルダの「{}」フォルダにあります。", s.duplicate_folder_name) } else { String::new() };
    json!({"owner": owner, "cancelled": r.cancelled, "rows": rows, "note": format!("元の写真は削除・変更していません。{moved}"),
        "output": r.output_dir.as_ref().filter(|p| p.exists()).map(|p| py::disp(p)), "report": r.report_path.as_ref().map(|p| py::disp(p)),
        "why": r.why_sheet_path.as_ref().map(|p| py::disp(p)), "errors": r.error_count()})
}

pub fn call(app: &Arc<App>, w: &Arc<Win>, name: &str, a: &Args) -> Result<Value, String> {
    let settings = state(w, |s: &mut State| s.settings.get_or_insert_with(|| lock(&app.settings).clone()).clone());
    let get = |f: fn(&State) -> Option<Arc<AnalysisResult>>| state(w, |s: &mut State| f(s));
    Ok(match name {
        "clean.init" => json!({"settings": settings.to_json()}),
        "clean.pick_files" => {
            let mut e = settings.extensions();
            e.sort();
            paths_json(&app.host.pick_files(&w.label, "写真を選択", &[("写真", e.iter().map(|x| x.trim_start_matches('.').into()).collect()), ("すべてのファイル", vec!["*".into()])]))
        }
        "clean.pick_folder" => paths_json(&app.host.pick_folder(&w.label, "写真のフォルダを選択", None).into_iter().collect::<Vec<_>>()),
        "clean.add" => {
            let (paths, how) = (a.paths("paths"), a.str("how"));
            plog_event!(log::Level::Info, LOGGER, json!({"type": "sources_added", "how": how, "paths": paths_json(&paths)}), "写真を指定（{}）: {} 件", how, paths.len());
            state(w, |s: &mut State| {
                if a.bool("fresh") { s.sources.clear(); s.result.clear(); }
                for p in paths { if !s.sources.contains(&p) { s.sources.push(p); } }
                json!({"sources": s.sources.iter().map(|p| json!({"path": py::disp(p), "dir": p.is_dir()})).collect::<Vec<_>>(), "output": s.output()})
            })
        }
        "clean.clear" => { state(w, |s: &mut State| *s = State { settings: s.settings.take(), ..Default::default() }); Value::Null }
        "clean.pick_output" => {
            let current = a.path("current");
            let Some(dir) = app.host.pick_folder(&w.label, "出力先フォルダを選択", current.parent().filter(|p| p.is_dir())) else { return Ok(Value::Null) };
            let same = state(w, |s: &mut State| s.sources.iter().any(|x| if x.is_dir() { *x == dir } else { x.parent() == Some(&dir) }));
            if same { json!({"same": true}) } else { json!({"path": py::disp(&dir)}) }
        }
        "clean.analyze" => {
            let sources = state(w, |s: &mut State| { s.analysis = None; s.result.clear(); s.sources.clone() });
            let (win, recursive) = (w.clone(), a.bool("recursive"));
            event_log::operation("写真を読み込む（重複・GPS を調べる）", SCREEN_CLEAN);
            app.work(w, "analyze", None, "読み込み", "処理全体が止まりました", LOGGER, move |_, cancel, progress, _| {
                let r = PhotoProcessor::new(settings).analyze(&sources, recursive, Some(cancel), &mut |s, c, t, m| progress(s, c as f64, t as f64, m))?;
                let v = json!({"loaded": r.loaded(), "dups": r.duplicate_count(), "gps": r.gps_count(), "errors": r.error_count(), "groups": r.groups.len(), "issues": r.issues.len(), "cancelled": r.cancelled});
                state(&win, |s: &mut State| s.analysis = Some(Arc::new(r)));
                Ok(v)
            });
            Value::Null
        }
        "clean.confirm" => {
            let (Some(x), o) = (get(|s| s.analysis.clone()), options(a)) else { return Err("写真を読み込んでいません".into()) };
            json!({"text": confirm_text(&x, &o, &settings), "move": if o.organize_duplicates { x.duplicate_count() } else { 0 },
                "clean": if o.clean_metadata() { x.kept_files(o.organize_duplicates).len() } else { 0 }})
        }
        "clean.process" => {
            let (Some(x), o, win) = (get(|s| s.analysis.clone()), options(a), w.clone()) else { return Err("写真を読み込んでいません".into()) };
            let (dir, me) = (lock(&app.log_dir).clone(), app.clone());
            event_log::operation("処理を始める", SCREEN_CLEAN);
            app.work(w, "process", None, "処理", "処理全体が止まりました", LOGGER, move |_, cancel, progress, _| {
                let r = PhotoProcessor::new(settings.clone()).process(&x, &o, Some(cancel), &mut |s, c, t, m| progress(s, c as f64, t as f64, m), Some(&dir))?;
                let v = state(&win, |s: &mut State| {
                    s.result = r.issues.clone();
                    json!({"issues": s.issues().len(), "next_output": s.output(), "cancelled": r.cancelled}) // 次回の既定の出力先は新しい日時のフォルダにする
                });
                let p = result_params(&win.label, &r, &settings);
                let height = 250.0 + 24.0 * p["rows"].as_array().map(Vec::len).unwrap_or(0) as f64;
                if win.alive.load(std::sync::atomic::Ordering::SeqCst) { me.open("", "result", "処理結果", (720.0, height), (720.0, height), false, Some(&win.label), p, Box::new(())); }
                Ok(v)
            });
            Value::Null
        }
        "clean.cancel" => { app.cancelled(w, SCREEN_CLEAN); Value::Null }
        "clean.dups" => {
            if let Some(x) = get(|s| s.analysis.clone()).filter(|x| !x.groups.is_empty()) {
                let mut p = duplicates(&x);
                p["owner"] = json!(w.label);
                app.open("", "dups", "重複一覧", (1220.0, 640.0), (900.0, 600.0), true, Some(&w.label), p, Box::new(()));
            }
            Value::Null
        }
        "clean.issues" => { app.open_issues(&w.label, &state(w, |s: &mut State| s.issues())); Value::Null }
        // 処理結果の「エラー一覧」。元の窓の一覧を開く
        "result.issues" => {
            if let Some(owner) = w.params["owner"].as_str().and_then(|o| app.win(o)) { app.open_issues(&owner.label, &state(&owner, |s: &mut State| s.issues())); }
            Value::Null
        }
        _ => return Err(format!("知らない呼び出しです: {name}")),
    })
}
