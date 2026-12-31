//! 写真を探す（ドライブ → 写真のあるフォルダ → 写真）。写真は読むだけ。

use std::path::{Path, PathBuf};
use std::sync::Arc;

use chrono::{DateTime, Local};
use pc_base::diagnostics::record_failure;
use pc_base::errors::Cancel;
use pc_base::event_log::{self, SCREEN_FINDER};
use pc_base::file_utils::format_size;
use pc_base::{log, plog_event, py};
use pc_places::drive_watch::{place_note, row_text, DriveWatch, Select, Update};
use pc_places::photo_finder::{self, FinderResult, PhotoFolder};
use serde_json::{json, Value};

use crate::{lock, paths_json, state, App, Args, Win};

const LOGGER: &str = "gui.photo_finder_window";

#[derive(Default)]
struct State { watch: DriveWatch, scan: u64, scanning: Option<PathBuf> }

fn n(v: impl Into<i128>) -> String { py::comma(v) }

fn places_json(u: Update) -> Value {
    let (select, keep) = match &u.select { Select::None => (None, false), Select::Keep(p) => (Some(p), true), Select::Scan(p) | Select::NotReady(p, _) => (Some(p), false) };
    json!({"groups": u.groups.iter().map(|g| json!({"name": g.name, "places": g.places.iter().map(|p| json!({"path": py::disp(&p.path), "text": row_text(p)})).collect::<Vec<_>>()})).collect::<Vec<_>>(),
        "found": u.message, "select": select.map(|p| py::disp(p)), "keep": keep})
}

fn folder_json(f: &PhotoFolder, root: &Path) -> Value {
    let label = py::disp(f.path.strip_prefix(root).unwrap_or(&f.path));
    let raw = if f.raw_count > 0 { format!("・RAW {}", n(f.raw_count as i64)) } else { String::new() };
    json!({"path": py::disp(&f.path), "label": if label.is_empty() || label == "." { "（この場所の直下）".into() } else { label }, "count": f.count, "count_text": format!("{}{raw}", n(f.count as i64)), "period": f.period(), "camera": f.is_camera()})
}

fn done_json(r: &FinderResult, root: &Path) -> Value {
    let head = if r.cancelled { "探すのを中止しました" } else { "探し終わりました" };
    let text = if r.folders.is_empty() {
        format!("{head}：写真は見つかりませんでした（{}フォルダを調べました）。", n(r.scanned_dirs as i64))
    } else {
        let cameras = r.folders.iter().filter(|f| f.is_camera()).count() as i64;
        let mut t = format!("{head}：写真のあるフォルダ{}か所\n写真{}枚", n(r.folders.len() as i64), n(r.photo_count() as i64));
        if cameras > 0 { t += &format!("\n（うちカメラ・スマホのフォルダ{}か所）", n(cameras)); }
        if r.unreadable_dirs > 0 { t += &format!("\n開けないフォルダ{}か所", n(r.unreadable_dirs as i64)); }
        t
    };
    json!({"folders": r.folders.iter().map(|f| folder_json(f, root)).collect::<Vec<_>>(), "text": text, "cancelled": r.cancelled})
}

fn scan(app: &Arc<App>, w: &Arc<Win>, id: u64, root: PathBuf) {
    event_log::operation(&format!("写真を探す：{}", py::disp(&root)), SCREEN_FINDER);
    let cancel = Cancel::new();
    std::mem::replace(&mut *lock(&w.cancel), cancel.clone()).set(); // 前の検索を止める（結果は番号で見分けて捨てる）
    let (app, w) = (app.clone(), w.clone());
    let _ = std::thread::Builder::new().name("photo-cleaner-finder".into()).spawn(move || {
        let r = photo_finder::find_photo_folders(&root, Some(&cancel),
            Some(&mut |dirs, photos, path, part| app.emit(&w.label, "scan", json!([id, part, format!("探しています（%は目安）… {}フォルダを調べ、写真 {}枚\n{path}", n(dirs as i64), n(photos as i64))]))),
            Some(&mut |f| app.emit(&w.label, "found", json!([id, folder_json(f, &root)]))));
        state(&w, |s: &mut State| if s.scan == id { s.scanning = None; });
        match r {
            Ok(r) => app.emit(&w.label, "scan_done", json!([id, done_json(&r, &root)])),
            Err(e) => app.emit(&w.label, "scan_failed", json!([id, record_failure(LOGGER, &root, "写真を探す", &e).to_json()])),
        }
    });
}

pub fn call(app: &Arc<App>, w: &Arc<Win>, name: &str, a: &Args) -> Result<Value, String> {
    Ok(match name {
        // 元の窓（重複削除・変換・印刷・音声）から開く
        "finder.open" => {
            app.open("", "finder", "写真を探す（ドライブ・SDカード）", (1320.0, 860.0), (1120.0, 760.0), true, Some(&w.label), json!({"owner": w.label, "action": a.str("action")}), Box::<State>::default());
            Value::Null
        }
        "finder.places" => state(w, |s: &mut State| { let on = s.scanning.is_some(); places_json(s.watch.load(a.bool("first"), on)) }),
        "finder.watch" => state(w, |s: &mut State| { let on = s.scanning.is_some(); s.watch.watch(on).map(places_json).unwrap_or(Value::Null) }),
        "finder.choose" => {
            let path = a.path("path");
            let (note, title, select, id) = state(w, |s: &mut State| {
                let Some(place) = s.watch.places().find(|p| p.path == path).cloned() else { return (String::new(), String::new(), Select::None, 0) };
                let select = s.watch.select(&path, s.scanning.as_ref() == Some(&path));
                if let Select::Scan(p) = &select { s.scan += 1; s.scanning = Some(p.clone()); }
                (place_note(&place), place.title(), select, s.scan)
            });
            match select {
                Select::None => Value::Null,
                Select::NotReady(_, m) => json!({"note": note, "empty": m}),
                Select::Keep(_) => json!({"note": note, "same": true}),
                Select::Scan(_) => json!({"note": note, "scan": id, "title": title}),
            }
        }
        // 画面の用意ができてから探し始める（すぐ終わる検索の知らせを、画面が取りこぼさないように）
        "finder.scan" => {
            let root = state(w, |s: &mut State| s.scanning.clone().filter(|_| s.scan as i64 == a.i64("scan")));
            if let Some(root) = root { scan(app, w, a.i64("scan") as u64, root); }
            Value::Null
        }
        "finder.photos" => match photo_finder::list_photos(&a.path("path")) {
            Err(e) => json!({"photos": [], "error": e.to_string()}),
            Ok(v) => json!({"error": null, "photos": v.iter().map(|p| {
                let name = py::name(p);
                let hover = match std::fs::metadata(p) {
                    Ok(m) => format!("{name}　{}　{}　（ダブルクリックで大きく見る）", format_size(m.len() as f64), m.modified().map(|t| DateTime::<Local>::from(t).format("%Y/%m/%d %H:%M").to_string()).unwrap_or_default()),
                    Err(_) => name.clone(),
                };
                json!({"path": py::disp(p), "name": name, "folder": p.parent().map(py::disp), "hover": hover})
            }).collect::<Vec<_>>()}),
        },
        "finder.use" => {
            let paths = a.paths("paths");
            let action = w.params["action"].as_str().unwrap_or("");
            plog_event!(log::Level::Info, LOGGER, json!({"type": "finder_action", "action": action, "count": paths.len()}), "写真を探す: {} 枚を「{}」へ", paths.len(), action);
            if let Some(o) = w.params["owner"].as_str() { app.emit(o, "add", json!({"paths": paths_json(&paths), "how": "写真を探す"})); }
            Value::Null
        }
        _ => return Err(format!("知らない呼び出しです: {name}")),
    })
}
