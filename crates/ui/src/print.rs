//! 印刷（A4 に並べて印刷）の画面と、加工の見本。

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use chrono::{DateTime, Local};
use pc_base::diagnostics::record_failure;
use pc_base::event_log::{self, SCREEN_PRINT};
use pc_base::models::FileIssue;
use pc_base::{log, plog, plog_event, py, PcError};
use pc_imaging::raster::{self, Raster};
use pc_imaging::{batch, converter, enhance as en};
use pc_photo::photo_scanner::natural_key;
use pc_print::job::{self, PagePlan, Placed, PrintPhoto};
use pc_print::layout::{self as lay, PrintSettings, Rect};
use pc_print::win_printer::{self, PrintOutcome, PrinterInfo};
use serde_json::{json, Value};

use crate::{paths_json, picture, state, App, Args, Win};

const LOGGER: &str = "gui.print_window";
const NO_PHOTOS: &str = "写真を追加してください（ドラッグ＆ドロップ、「写真を探す」からも追加できます）";
/// 見本の 1 枚の大きさ
const SIZE: usize = 420;

type EdgesKey = (String, String, Vec<u8>);

#[derive(Default)]
struct State {
    photos: Vec<PrintPhoto>,
    issues: Vec<FileIssue>,
    pages: Vec<PagePlan>,
    printers: Vec<PrinterInfo>,
    /// プリンターごとの設定（メーカーの設定画面で変えたもの）
    devmodes: HashMap<String, Vec<u8>>,
    /// 印刷できない縁（プリンター・向き・設定ごと。None は調べられなかった）
    edges: HashMap<EdgesKey, Option<[f64; 4]>>,
    enhance: (String, i64),
}

fn n(v: usize) -> String { py::comma(v as i64) }

impl State {
    fn key(&self, a: &Value) -> Option<EdgesKey> {
        let p = a["printer"].as_str().filter(|p| self.printers.iter().any(|x| x.name == *p))?;
        Some((p.into(), a["orientation"].as_str().unwrap_or(lay::PORTRAIT).into(), self.devmodes.get(p).cloned().unwrap_or_default()))
    }
    fn settings(&self, a: &Value) -> PrintSettings {
        let mut v = a.clone();
        if lay::arrangement_by_key(a["arrangement"].as_str().unwrap_or("")).is_none() { v["arrangement"] = json!("4"); }
        let mut s = PrintSettings::from_json(&v);
        s.printer_edges_mm = self.key(a).and_then(|k| self.edges.get(&k).copied().flatten()).unwrap_or_default();
        s
    }
    fn margin_note(&self, a: &Value, s: &PrintSettings) -> String {
        let Some(k) = self.key(a) else { return "印刷のときに、プリンターが印刷できない縁を確かめて、余白の内側に収めます。".into() };
        match self.edges.get(&k) {
            None => return "プリンターが印刷できない縁を調べています…".into(),
            Some(None) => return "プリンターが印刷できない縁を調べられませんでした（印刷のときにもう一度確かめます）。".into(),
            Some(Some(_)) => {}
        }
        let (wide, m) = (lay::widened_sides(s), py::fmt_g(s.margin_mm));
        if wide.is_empty() {
            return format!("このプリンターの印刷できない縁は最大 {:.1}mm です。余白 {m}mm の内側に収まります。", s.printer_edges_mm.iter().copied().fold(0.0, f64::max));
        }
        let list = |f: &dyn Fn(&(&'static str, f64, f64)) -> String| wide.iter().map(f).collect::<Vec<_>>().join("、");
        format!("このプリンターは{} が印刷できないため、余白を{} にします（ほかの辺は {m}mm。プレビューにも反映）。", list(&|w| format!("{}の端から {:.1}mm", w.0, w.1)), list(&|w| format!("{} {:.1}mm", w.0, w.2)))
    }
    fn all_issues(&self, failures: &[FileIssue]) -> Vec<FileIssue> {
        let mut v = self.issues.clone();
        v.extend(failures.iter().cloned());
        for i in self.photos.iter().filter_map(|p| p.issue.as_ref()) { if !v.iter().any(|x| same(x, i)) { v.push(i.clone()); } }
        v
    }
    fn list(&self) -> Value {
        json!({"photos": self.photos.iter().map(|p| json!({"name": p.name(), "path": py::disp(&p.path), "ok": p.ok()})).collect::<Vec<_>>(), "issues": self.issues.len()})
    }
}
fn same(a: &FileIssue, b: &FileIssue) -> bool { (&a.path, &a.stage, &a.code, &a.message, &a.event_id, &a.time) == (&b.path, &b.stage, &b.code, &b.message, &b.event_id, &b.time) }

/// 並べ方を計算し直して、表示するページの位置（mm）を返す
fn layout(st: &mut State, a: &Args) -> Value {
    let v = &a.0["settings"];
    let s = st.settings(v);
    let (width, height) = s.page_size();
    let mut o = json!({"width": width, "height": height, "edges": s.printer_edges_mm, "fit": s.fit, "margin_note": st.margin_note(v, &s), "error": "", "pages": 0, "index": 0,
        "per_page": 0, "slots": [], "placed": [], "title": null, "footer": null, "edges_unknown": st.key(v).is_some_and(|k| !st.edges.contains_key(&k))});
    let planned = lay::page_frame(&s).and_then(|f| Ok((job::plan_pages(&st.photos, &s, Some(&f))?, f)));
    let (pages, frame) = match planned {
        Ok(x) => x,
        Err(e) => {
            st.pages.clear();
            o["error"] = json!(e.to_string());
            o["summary"] = json!(format!("この設定では並べられません：{e}"));
            return o;
        }
    };
    st.pages = pages;
    o["summary"] = json!(if st.photos.is_empty() { NO_PHOTOS.into() } else { lay::describe(&s, &frame, st.photos.len()) });
    o["pages"] = json!(st.pages.len());
    o["per_page"] = json!(frame.per_page());
    let index = (a.i64("index").max(0) as usize).min(st.pages.len().saturating_sub(1));
    o["index"] = json!(index);
    let Some(page) = st.pages.get(index) else { return o };
    if let (Some(r), false) = (&frame.title, page.title.is_empty()) { o["title"] = json!({"rect": r.to_json(), "mm": lay::TITLE_MM, "text": page.title}); }
    if let Some(r) = &frame.footer { o["footer"] = json!({"rect": r.to_json(), "text": page.footer_text()}); }
    o["slots"] = json!(frame.slots.iter().map(|x| x.photo.to_json()).collect::<Vec<_>>());
    o["placed"] = json!(page.placed.iter().enumerate().map(|(i, p)| json!({"ok": p.photo.ok(), "photo": index * frame.per_page() + i, "path": py::disp(&p.photo.path), "slot": p.slot.photo.to_json(), "drawn": p.drawn.to_json(),
        "rotate": p.rotate, "caption": p.slot.caption.filter(|_| !p.caption.is_empty()).map(|r| json!({"rect": r.to_json(), "text": p.caption}))})).collect::<Vec<_>>());
    o
}

/// プリンターが印刷できない縁を調べる（まだなら）
fn find_edges(w: &Win, v: &Value) {
    let Some(k) = state(w, |s: &mut State| s.key(v).filter(|k| !s.edges.contains_key(k))) else { return };
    let r = win_printer::printable_edges(&k.0, &k.1, (!k.2.is_empty()).then_some(&k.2[..]));
    let edges = match r {
        // プリンターが向きを変えなかった：どの辺か分からないので、いちばん広い縁を全部の辺に
        Ok((e, paper)) => {
            let e = if paper == k.1 { e } else { [e.iter().copied().fold(0.0, f64::max); 4] };
            plog!(log::Level::Info, LOGGER, "プリンターの印刷できない縁: {} 左 {:.1}・上 {:.1}・右 {:.1}・下 {:.1} mm", k.0, e[0], e[1], e[2], e[3]);
            Some(e)
        }
        Err(e) => { plog!(log::Level::Warning, LOGGER, "プリンターの印刷できない縁を調べられません: {}（{}）", k.0, e); None }
    };
    state(w, |s: &mut State| s.edges.insert(k, edges));
}

fn sort(photos: &mut [PrintPhoto], by_date: bool) -> Result<(), PcError> {
    // 撮影日が分からない写真は、ファイルの日時で並べる
    let taken = |p: &PrintPhoto| match p.taken() {
        Some(t) if !t.is_empty() => t.replace(':', ""),
        _ => std::fs::metadata(&p.path).and_then(|m| m.modified()).map(|t| DateTime::<Local>::from(t).format("%Y%m%d %H%M%S").to_string()).unwrap_or_else(|_| "99999999".into()),
    };
    let mut keys = Vec::with_capacity(photos.len());
    for p in photos.iter() { keys.push(natural_key(&p.name())?); }
    let mut v: Vec<_> = photos.iter().cloned().zip(keys).map(|(p, k)| {
        let (first, last) = if by_date { (taken(&p), String::new()) } else { (String::new(), py::disp(&p.path)) };
        ((first, k, last), p)
    }).collect();
    v.sort_by(|a, b| a.0.cmp(&b.0));
    for (slot, (_, p)) in photos.iter_mut().zip(v) { *slot = p; }
    Ok(())
}

fn printed(st: &mut State, r: PrintOutcome) -> Value {
    let mut t = format!("{}：「{}」 {}ページ・写真 {}枚", if r.cancelled { "印刷を中止しました" } else { "プリンターへ送りました" }, r.device, n(r.pages), n(r.photos));
    if !r.issues.is_empty() { t += &format!("／読み込めなかった写真 {}枚（「追加できなかった写真・エラー」で確認できます）", n(r.issues.len())); }
    for note in &r.notes { t += &format!("\n{note}"); }
    for i in r.issues { if !st.issues.iter().any(|x| same(x, &i)) { st.issues.push(i); } }
    json!({"cancelled": r.cancelled, "seconds": r.seconds, "text": t, "issues": st.issues.len()})
}

/// 印刷してよいかを確かめる（ページ・部数・PDF の保存先・確かめの文）
fn check(app: &App, w: &Win, a: &Args) -> Value {
    let (s, printer, pages) = state(w, |st: &mut State| { let v = &a.0["settings"]; (st.settings(v), st.printers.iter().find(|p| v["printer"].as_str() == Some(&p.name)).cloned(), st.pages.len() as i64) });
    let Some(p) = printer else { return json!({"info": "プリンターを選んでください。"}) };
    let index = a.i64("index") + 1;
    let (first, last) = match a.str("mode").as_str() {
        "current" => (index, index),
        "range" => match win_printer::parse_pages(&a.str("range"), pages) { Ok(x) => x, Err(e) => return json!({"warn": e.to_string()}) },
        _ => (1, pages),
    };
    let Some(copies) = crate::convert::number(&a.str("copies")).filter(|c| (1..=99).contains(c)) else { return json!({"warn": "部数は 1〜99 で入れてください。"}) };
    let mut output = None;
    if p.is_pdf() {
        let name = format!("写真_{}.pdf", Local::now().format("%Y%m%d_%H%M%S"));
        match app.host.save_file(&w.label, "PDF の保存先", &name, ("PDF", vec!["pdf".into()])) {
            Some(f) => output = Some(py::disp(&if f.extension().is_none() { f.with_extension("pdf") } else { f })),
            None => return json!({"none": true}),
        }
    }
    let mut enhance = en::mode_name(&s.enhance).unwrap_or("").to_string();
    if s.enhance != en::NONE { enhance += &format!("（強さ {}／5・{}）", s.enhance_level, en::level_name(s.enhance_level).unwrap_or("")); }
    let to = output.as_ref().map(|o| format!("\n保存先：{o}")).unwrap_or_default();
    let text = format!("「{}」で印刷します。\n\nページ：{first}〜{last}ページ（{}ページ）\n部数：{copies}部\n用紙：A4 {}\n加工：{enhance}{to}\n\nよろしいですか？",
        p.name, last - first + 1, if s.orientation == lay::LANDSCAPE { "横" } else { "縦" });
    json!({"text": text, "first": first, "last": last, "copies": copies, "output": output})
}

/// メーカーの設定画面（用紙トレイ・画質など）を出す
fn printer_settings(app: &App, w: &Win, v: &Value) -> Value {
    let Some((name, orientation, dm)) = state(w, |s: &mut State| s.key(v)) else { return Value::Null };
    let hwnd = app.host.hwnd(&w.label);
    let r = win_printer::printer_settings(&name, &orientation, (!dm.is_empty()).then_some(&dm[..])).and_then(|d| win_printer::edit_printer_settings(hwnd as _, &name, &d));
    let changed = match r {
        Err(e) => {
            let i = record_failure(LOGGER, Path::new(""), "印刷（プリンターの設定）", &e);
            return json!({"error": format!("プリンターの設定を開けませんでした。\n[{}] {}\n{}", i.code, i.message, i.number_text())});
        }
        Ok(None) => return Value::Null,
        Ok(Some(d)) => d,
    };
    let (paper, now, _) = win_printer::read_devmode(&changed);
    state(w, |s: &mut State| s.devmodes.insert(name.clone(), changed));
    let mut notes = vec![];
    if now != orientation { notes.push(format!("用紙の向きを「{}」にしました", if now == lay::LANDSCAPE { "横" } else { "縦" })); }
    if paper != 0 && paper != win_printer::DMPAPER_A4 { notes.push("用紙が A4 以外になっています（印刷のときは、その用紙に合わせて並べます）".into()); }
    json!({"orientation": now, "text": format!("「{name}」の設定を変えました。{}", notes.join("　"))})
}

fn choices() -> Value {
    json!({"modes": en::MODES, "level_names": en::LEVEL_NAMES.iter().map(|x| x.1).collect::<Vec<_>>(), "default_level": en::DEFAULT_LEVEL,
        "descriptions": en::DESCRIPTIONS.iter().map(|(k, v)| (k.to_string(), json!(v))).collect::<serde_json::Map<_, _>>()})
}

pub fn call(app: &Arc<App>, w: &Arc<Win>, name: &str, a: &Args) -> Result<Value, String> {
    let selected = || a.0["selected"].as_array().into_iter().flatten().filter_map(|x| x.as_u64()).map(|x| x as usize).collect::<Vec<_>>();
    Ok(match name {
        "print.init" => {
            let mut v = choices();
            let pick = |grid: bool| lay::ARRANGEMENTS.iter().filter(|x| x.grid.is_some() == grid).map(|x| [x.key, x.label.split("（大きく）").next().unwrap_or("").split("の大きさ").next().unwrap_or("")]).collect::<Vec<_>>();
            v["grids"] = json!(pick(true));
            v["sizes"] = json!(pick(false));
            v["captions"] = json!(lay::CAPTIONS);
            v["default_margin"] = json!(py::fmt_g(lay::DEFAULT_MARGIN_MM));
            v["available"] = json!(win_printer::is_available());
            v
        }
        "print.pick_files" => {
            let e = batch_extensions();
            paths_json(&app.host.pick_files(&w.label, "印刷する画像を選択", &[("画像", e), ("すべてのファイル", vec!["*".into()])]))
        }
        "print.pick_folder" => paths_json(&app.host.pick_folder(&w.label, "印刷する写真のフォルダを選択", None).into_iter().collect::<Vec<_>>()),
        "print.add" => {
            let (paths, how, win) = (a.paths("paths"), a.str("how"), w.clone());
            plog_event!(log::Level::Info, LOGGER, json!({"type": "print_sources", "how": how, "paths": paths_json(&paths)}), "印刷する写真を追加（{}）: {} 件", how, paths.len());
            event_log::operation("写真を追加する", SCREEN_PRINT);
            app.work(w, "add", Some("print-add"), "印刷（写真の追加）", "", LOGGER, move |_, cancel, progress, _| {
                let found = batch::collect_images(&paths, true, Some(cancel), Some(&mut |s, c, t, m| progress(s, c, t as f64, m)))?;
                let known: Vec<PathBuf> = state(&win, |s: &mut State| s.photos.iter().map(|p| p.path.clone()).collect());
                let new: Vec<PathBuf> = found.items.into_iter().map(|i| i.path).filter(|p| !known.contains(p)).collect();
                let photos = job::inspect_photos(&new, Some(cancel), Some(&mut |i, t, m| progress("inspect", i as f64, t as f64, m)))?;
                let bad = photos.iter().filter(|p| !p.ok()).count();
                let mut text = format!("{}枚を追加しました", n(photos.len()));
                if bad > 0 { text += &format!("（うち {}枚は読めないため「読み込めません」と印刷されます。外すこともできます）", n(bad)); }
                if !found.issues.is_empty() { text += &format!("／追加できなかったもの {}件", n(found.issues.len())); }
                Ok(state(&win, |s: &mut State| {
                    s.issues.extend(found.issues);
                    s.photos.extend(photos);
                    let mut v = s.list();
                    v["text"] = json!(text);
                    v
                }))
            });
            Value::Null
        }
        "print.move" => state(w, |s: &mut State| {
            let (mut v, step) = (selected(), a.i64("step"));
            if step > 0 { v.reverse(); }
            for i in v { if let Some(j) = i.checked_add_signed(step as isize).filter(|j| *j < s.photos.len() && i < s.photos.len()) { s.photos.swap(i, j); } }
            s.list()
        }),
        "print.remove" => state(w, |s: &mut State| { let v = selected(); let mut i = 0; s.photos.retain(|_| { i += 1; !v.contains(&(i - 1)) }); s.list() }),
        "print.clear" => { crate::lock(&w.failures).clear(); state(w, |s: &mut State| { s.photos.clear(); s.issues.clear(); s.list() }) }
        "print.sort" => state(w, |s: &mut State| sort(&mut s.photos, a.str("key") == "taken").map(|_| s.list())).map_err(|e| e.to_string())?,
        "print.layout" => state(w, |s: &mut State| layout(s, a)),
        "print.edges" => { find_edges(w, &a.0["settings"]); Value::Null }
        "print.preview" => {
            let Some(info) = state(w, |s: &mut State| s.photos.get(a.i64("photo") as usize).and_then(|p| p.info.clone())) else { return Ok(Value::Null) };
            match converter::load_fitted(&info, (a.i64("w").max(1) as usize, a.i64("h").max(1) as usize), &a.str("fit"), a.bool("rotate")) {
                Ok(r) => json!(picture::raster_url(&r)),
                Err(e) => { plog!(log::Level::Debug, LOGGER, "プレビューを作れません: {} ({})", info.path.display(), e); Value::Null }
            }
        }
        "print.printers" => {
            let v = win_printer::list_printers().unwrap_or_else(|e| { plog!(log::Level::Warning, LOGGER, "プリンターの一覧を取得できません: {}", e); vec![] });
            let out = json!(v.iter().map(PrinterInfo::to_json).collect::<Vec<_>>());
            state(w, |s: &mut State| s.printers = v);
            out
        }
        "print.printer_settings" => printer_settings(app, w, &a.0["settings"]),
        "print.check" => check(app, w, a),
        "print.start" => {
            let v = &a.0["settings"];
            let (s, photos, dm) = state(w, |s: &mut State| (s.settings(v), s.photos.clone(), v["printer"].as_str().and_then(|p| s.devmodes.get(p).cloned())));
            let (printer, first, last, copies, output, win) = (v["printer"].as_str().unwrap_or("").to_string(), a.i64("first"), a.i64("last"), a.i64("copies"), a.0["output"].as_str().map(str::to_string), w.clone());
            event_log::operation("印刷を始める", SCREEN_PRINT);
            app.work(w, "print", Some("print"), "印刷", "", LOGGER, move |_, cancel, progress, _| {
                let c = win_printer::prepare(&printer, &s.orientation, dm.as_deref(), first, last, copies, output.as_deref())?;
                let r = win_printer::print_photos(&c, &photos, &s, Some(cancel), Some(&mut |i, t, m| progress("print", i, t as f64, m)))?;
                Ok(state(&win, |s: &mut State| printed(s, r)))
            });
            Value::Null
        }
        "print.cancel" => { app.cancelled(w, SCREEN_PRINT); Value::Null }
        "print.issues" => {
            let failures = crate::lock(&w.failures).clone();
            let v = state(w, |s: &mut State| s.all_issues(&failures));
            if !v.is_empty() { app.open_issues(&w.label, &v); }
            Value::Null
        }
        "print.enhance" => {
            let now = (a.str("mode"), a.i64("level"));
            if state(w, |s: &mut State| std::mem::replace(&mut s.enhance, now.clone())) != now {
                let label = format!("sample-{}", w.label);
                if app.win(&label).is_some() { app.emit(&label, "enhance", a.0.clone()); }
            }
            Value::Null
        }
        // 選んでいる写真（なければ表示中のページの 1 枚目）で、加工の見本を出す
        "print.sample" => {
            let v = &a.0["settings"];
            let (placed, s) = state(w, |s: &mut State| {
                let all: Vec<&Placed> = s.pages.iter().flat_map(|p| &p.placed).collect();
                let p = usize::try_from(a.i64("selected")).ok().and_then(|i| all.get(i).copied()).or_else(|| s.pages.get(a.i64("index") as usize).and_then(|p| p.placed.first()));
                (p.cloned(), s.settings(v))
            });
            let Some(p) = placed else { return Ok(json!("写真を追加してください。")) };
            if !p.photo.ok() { return Ok(json!("この写真は読み込めません。別の写真を選んでください。")); }
            let label = format!("sample-{}", w.label);
            if app.win(&label).is_some() { app.host.close(&label); app.closed(&label); }
            let params = json!({"owner": w.label, "init": choices(), "mode": s.enhance, "level": s.enhance_level});
            let data = Sample { source: Some((p.clone(), s)), ..Default::default() };
            app.open(&label, "sample", &format!("加工の見本 - {}", p.photo.name()), (920.0, 700.0), (920.0, 700.0), true, Some(&w.label), params, Box::new(data));
            Value::Null
        }
        _ => return Err(format!("知らない呼び出しです: {name}")),
    })
}

fn batch_extensions() -> Vec<String> {
    let mut e: Vec<String> = converter::INPUT_EXTENSIONS.iter().map(|x| x.trim_start_matches('.').into()).collect();
    e.sort();
    e
}

// ---------------------------------------------------------------- 加工の見本
#[derive(Default)]
struct Sample { source: Option<(Placed, PrintSettings)>, made: Option<Arc<Made>> }

/// 読み込んだ写真（元の細かさと、印刷の細かさまで拡大したもの）
struct Made { native: Arc<Raster>, full: Arc<Raster>, rect: (usize, usize, usize, usize), scale: f64, cache: std::sync::Mutex<HashMap<(String, i64), (Option<en::Levels>, i64)>> }

/// 印刷のときと同じ、写真を読み込む大きさ（300dpi 相当）
fn render_size(p: &Placed, s: &PrintSettings, mode: &str) -> (i64, i64) {
    let r: Rect = p.drawn;
    let (_, _, w, h) = lay::to_device(&r, (lay::MAX_PRINT_DPI, lay::MAX_PRINT_DPI), (0, 0));
    lay::decode_size(p.photo.size(), (w, h), (r.w, r.h), &s.fit, p.rotate, lay::MAX_PRINT_DPI, en::needs_upscale(mode))
}

fn load(app: &App, w: &Win) -> Result<Made, PcError> {
    let Some((p, s)) = state(w, |s: &mut Sample| s.source.clone()) else { return Err(PcError::value("写真がありません")) };
    let info = p.photo.info.as_ref().ok_or_else(|| PcError::value("写真がありません"))?;
    let px = |s: (i64, i64)| (s.0 as usize, s.1 as usize);
    // 加工なし・輪郭を強める加工は「元の細かさ」で、滑らかには「印刷の細かさ」で読み込む
    let native = Arc::new(converter::load_fitted(info, px(render_size(&p, &s, en::NONE)), &s.fit, p.rotate)?);
    app.emit(&w.label, "step", json!("印刷の細かさまで拡大して読み込んでいます（2／2）"));
    let target = px(render_size(&p, &s, en::SMOOTH));
    let full = if (native.width, native.height) == target { native.clone() } else { Arc::new(converter::load_fitted(info, target, &s.fit, p.rotate)?) };
    let (wd, ht) = (SIZE.min(full.width), SIZE.min(full.height));
    let size = p.photo.size();
    let (sw, sh) = if p.rotate { (size.1, size.0) } else { size }; // 回したあとの元の写真の大きさ
    let scale = (full.width as f64 / sw.max(1) as f64).max(full.height as f64 / sh.max(1) as f64);
    Ok(Made { rect: ((full.width - wd) / 2, (full.height - ht) / 2, wd, ht), scale, native, full, cache: Default::default() })
}

impl Made {
    /// 表示する部分（印刷の細かさでの真ん中あたり）を、mode の加工をして作る
    fn view(&self, mode: &str, level: i64) -> Result<Raster, PcError> {
        let (x, y, w, h) = self.rect;
        let (nw, nh, fw, fh) = (self.native.width, self.native.height, self.full.width, self.full.height);
        let key = (mode.to_string(), level);
        let known = crate::lock(&self.cache).get(&key).copied();
        let (levels, threshold) = match known {
            Some(k) => k,
            None => { // 明るさの範囲・ざらつきは、写真全体から測る（表示する部分だけで測らない）
                let k = if mode == en::SMOOTH { (None, en::auto_threshold(&self.full, mode)) }
                    else if mode == en::CLEAR {
                        let l = en::measure_levels(&self.native, en::max_gain_for(level));
                        (l, en::auto_threshold(&en::apply_levels(&self.native, &l.unwrap_or([(0, 255); 3]), en::gamma_for(level)), mode))
                    } else { (None, en::auto_threshold(&self.native, mode)) };
                crate::lock(&self.cache).insert(key, k);
                k
            }
        };
        let options = |scale: f64| en::Options { levels, strength: level, scale, threshold: Some(threshold), ..Default::default() };
        if mode == en::SMOOTH { return en::enhance(&raster::crop(&self.full, x, y, w, h)?, mode, options(self.scale)); }
        // 元の細かさの写真のうち、表示する部分（＋加工が参照する周り）だけを加工する
        const MARGIN: usize = 20;
        let (sx, sy) = ((x * nw / fw).saturating_sub(MARGIN), (y * nh / fh).saturating_sub(MARGIN));
        let (ex, ey) = (nw.min((x + w) * nw / fw + MARGIN + 1), nh.min((y + h) * nh / fh + MARGIN + 1));
        let part = en::enhance(&raster::crop(&self.native, sx, sy, ex - sx, ey - sy)?, mode, options(1.0))?;
        Ok(nearest_view(&part, (sx, sy), (nw, nh), (fw, fh), self.rect))
    }
    fn text(&self, mode: &str) -> String {
        let (nw, nh, tw, th) = (self.native.width, self.native.height, self.full.width, self.full.height);
        let t = if mode == en::SMOOTH { format!("滑らかには、写真を {}×{} 画素（300dpi 相当）まで高画質に拡大してから、ギザギザをならします。", n(tw), n(th)) }
            else if (nw, nh) == (tw, th) { format!("この写真は印刷の細かさ（{}×{} 画素）で加工します。", n(nw), n(nh)) }
            else { format!("元の細かさ（{}×{} 画素）で加工し、プリンターが {}×{} 画素ほどに引き伸ばします。画面の表示は引き伸ばしの目安です（プリンターによって少し違います）。", n(nw), n(nh), n(tw), n(th)) };
        t + "　左は加工なし、右は選んだ加工です。"
    }
}

/// 元の細かさの画像（の一部 part。左上は origin）を target まで「画素を繰り返して」引き伸ばしたときの、rect の部分
fn nearest_view(part: &Raster, (ox, oy): (usize, usize), (nw, nh): (usize, usize), (tw, th): (usize, usize), (x, y, w, h): (usize, usize, usize, usize)) -> Raster {
    let mut data = Vec::with_capacity(w * h * 4);
    for ty in y..y + h {
        let sy = (nh - 1).min(ty * nh / th).saturating_sub(oy).min(part.height - 1);
        for tx in x..x + w {
            let sx = (nw - 1).min(tx * nw / tw).saturating_sub(ox).min(part.width - 1);
            data.extend_from_slice(&part.data[(sy * part.width + sx) * 4..][..4]);
        }
    }
    Raster { width: w, height: h, data }
}

pub fn sample(app: &Arc<App>, w: &Arc<Win>, name: &str, a: &Args) -> Result<Value, String> {
    Ok(match name {
        "sample.load" => {
            let (app, w) = (app.clone(), w.clone());
            std::thread::spawn(move || {
                let r = load(&app, &w);
                let error = r.as_ref().err().map(|e| e.to_string());
                state(&w, |s: &mut Sample| s.made = r.ok().map(Arc::new));
                app.emit(&w.label, "loaded", json!(error));
            });
            Value::Null
        }
        "sample.view" => {
            let Some(m) = state(w, |s: &mut Sample| s.made.clone()) else { return Err("まだ読み込んでいません".into()) };
            let (mode, level) = (a.str("mode"), a.i64("level"));
            let make = |mode: &str| m.view(mode, level).map(|r| picture::raster_url(&r)).map_err(|e| e.to_string());
            json!({"plain": make(en::NONE)?, "view": make(&mode)?, "text": m.text(&mode)})
        }
        // 見本で変えたら、印刷の画面も同じ選び方にする
        "sample.enhance" => {
            if let Some(o) = w.params["owner"].as_str().and_then(|o| app.win(o)) {
                state(&o, |s: &mut State| s.enhance = (a.str("mode"), a.i64("level")));
                app.emit(&o.label, "enhance", a.0.clone());
            }
            Value::Null
        }
        _ => return Err(format!("知らない呼び出しです: {name}")),
    })
}
