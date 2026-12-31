//! 画面の裏側。窓の土台（Tauri）には依存しない：窓を開く・知らせる・ファイルを選ぶは `Host` に頼む。
//!
//! 画面（web/）からは `App::call(窓, 名前, 引数)` の 1 か所だけを通る。時間のかかる処理は `App::work` で
//! 裏のスレッドにし、進み具合と結果を窓へ知らせる。

pub mod events;
pub mod home;
mod audio;
mod clean;
mod convert;
mod finder;
mod picture;
mod print;
mod wave;

use std::any::Any;
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};

use pc_base::config::Settings;
use pc_base::diagnostics::record_failure_with;
use pc_base::errors::{Kind, PcError};
use pc_base::models::FileIssue;
use pc_base::{config, event_log, file_utils, log, plog, plog_event, py, Cancel, Result};
use serde_json::{json, Value};

/// 開く窓の決まり（大きさは前の版と同じ）
#[derive(Clone, Debug)]
pub struct Spec { pub label: String, pub kind: String, pub title: String, pub size: (f64, f64), pub min: (f64, f64), pub resizable: bool, pub parent: Option<String>,
    /// 開いているあいだ、親の窓を触れなくする（設定・処理結果）
    pub modal: bool }

pub trait Host: Send + Sync {
    /// 窓（label）へ知らせる
    fn emit(&self, label: &str, event: &str, payload: Value);
    fn open(&self, spec: &Spec);
    fn focus(&self, label: &str);
    fn close(&self, label: &str);
    fn set_title(&self, label: &str, title: &str);
    /// filters: (名前, 拡張子（点なし）の並び)
    fn pick_files(&self, label: &str, title: &str, filters: &[(&str, Vec<String>)]) -> Vec<PathBuf>;
    fn pick_folder(&self, label: &str, title: &str, initial: Option<&Path>) -> Option<PathBuf>;
    fn save_file(&self, label: &str, title: &str, name: &str, filter: (&str, Vec<String>)) -> Option<PathBuf>;
    /// 窓の番号（プリンターの設定画面の親にする。Windows 以外は 0）
    fn hwnd(&self, label: &str) -> isize;
    /// 画面をすべて閉じて終わる
    fn quit(&self);
}

pub struct Win {
    pub label: String,
    pub kind: String,
    pub title: Mutex<String>,
    pub params: Value,
    pub modal: bool,
    pub cancel: Mutex<Cancel>,
    /// 動いている処理の種類（無ければ空）
    pub working: Mutex<String>,
    /// 止まった処理のエラー（印刷の「エラー」の一覧に足す）
    pub failures: Mutex<Vec<FileIssue>>,
    pub dirty: AtomicBool,
    pub alive: AtomicBool,
    /// 窓ごとの状態（解析の結果など）。形は窓の種類が決める
    pub data: Mutex<Box<dyn Any + Send>>,
}

pub fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> { m.lock().unwrap_or_else(|e| e.into_inner()) }

pub struct App {
    pub host: Box<dyn Host>,
    pub settings: Mutex<Settings>,
    pub log_dir: Mutex<PathBuf>,
    pub windows: Mutex<BTreeMap<String, Arc<Win>>>,
    /// 機能を選ぶまで預かっている写真・フォルダ
    pub pending: Mutex<Vec<PathBuf>>,
    pub previous_exit: Mutex<Option<String>>,
    pub quitting: AtomicBool,
    counter: Mutex<u64>,
    previews: Mutex<BTreeMap<String, u64>>,
}

/// 呼び出しの引数を読む
pub struct Args<'a>(pub &'a Value);
impl Args<'_> {
    pub fn str(&self, k: &str) -> String { py::text(self.0.get(k)) }
    pub fn bool(&self, k: &str) -> bool { self.0[k].as_bool().unwrap_or(false) }
    pub fn i64(&self, k: &str) -> i64 { self.0[k].as_i64().or(self.0[k].as_f64().map(|f| f as i64)).unwrap_or(0) }
    pub fn f64(&self, k: &str) -> f64 { self.0[k].as_f64().unwrap_or(0.0) }
    pub fn path(&self, k: &str) -> PathBuf { PathBuf::from(self.str(k)) }
    pub fn paths(&self, k: &str) -> Vec<PathBuf> { self.0[k].as_array().into_iter().flatten().filter_map(|v| v.as_str()).filter(|s| !s.is_empty()).map(PathBuf::from).collect() }
}

/// 窓ごとの状態を使う（まだ無ければ作る）
pub fn state<S: Default + Send + 'static, T>(w: &Win, f: impl FnOnce(&mut S) -> T) -> T {
    let mut d = lock(&w.data);
    if !d.is::<S>() { *d = Box::<S>::default(); }
    f(d.downcast_mut::<S>().expect("窓の状態"))
}

pub fn paths_json(p: &[PathBuf]) -> Value { json!(p.iter().map(|x| py::disp(x)).collect::<Vec<_>>()) }

pub type Progress<'a> = &'a (dyn Fn(&str, f64, f64, &str) + Sync);

impl App {
    pub fn new(host: Box<dyn Host>, settings: Settings, log_dir: PathBuf, previous_exit: Option<String>) -> Arc<App> {
        Arc::new(App { host, settings: Mutex::new(settings), log_dir: Mutex::new(log_dir), windows: Mutex::default(), pending: Mutex::default(),
            previous_exit: Mutex::new(previous_exit), quitting: AtomicBool::new(false), counter: Mutex::new(0), previews: Mutex::default() })
    }

    // ---------------------------------------------------------------- 窓
    pub fn open(&self, label: &str, kind: &str, title: &str, size: (f64, f64), min: (f64, f64), resizable: bool, parent: Option<&str>, params: Value, data: Box<dyn Any + Send>) -> String {
        let modal = ["settings", "result"].contains(&kind);
        let label = if label.is_empty() {
            let mut c = lock(&self.counter);
            *c += 1;
            format!("{kind}-{c}")
        } else { label.to_string() };
        lock(&self.windows).insert(label.clone(), Arc::new(Win { label: label.clone(), kind: kind.into(), title: Mutex::new(title.into()), params, modal,
            cancel: Mutex::default(), working: Mutex::default(), failures: Mutex::default(), dirty: AtomicBool::new(false), alive: AtomicBool::new(true), data: Mutex::new(data) }));
        self.host.open(&Spec { label: label.clone(), kind: kind.into(), title: title.into(), size, min, resizable, parent: parent.map(str::to_string), modal });
        label
    }

    pub fn win(&self, label: &str) -> Option<Arc<Win>> { lock(&self.windows).get(label).cloned() }

    /// 窓が閉じた。その窓から開いた窓（一覧・写真を探す など）も閉じる
    pub fn closed(&self, label: &str) {
        let Some(w) = lock(&self.windows).remove(label) else { return };
        w.alive.store(false, Ordering::SeqCst);
        match w.kind.as_str() { "finder" => lock(&w.cancel).set(), "audio" => audio::closed(&w), "wave" => wave::closed(&w), _ => {} }
        let children: Vec<String> = lock(&self.windows).values().filter(|c| c.params["owner"].as_str() == Some(label)).map(|c| c.label.clone()).collect();
        for c in children { self.host.close(&c); }
    }

    /// 処理中の窓（終了のとき・ランチャーからの停止で確かめる）。写真を探す窓・一覧の窓は数えない
    pub fn working(&self) -> Vec<Arc<Win>> {
        lock(&self.windows).values().filter(|w| ["print", "convert", "clean", "audio"].contains(&w.kind.as_str()) && match lock(&w.working).as_str() { "" => false, k => w.kind != "audio" || k == "audio" }).cloned().collect()
    }
    pub fn dirty(&self) -> bool { lock(&self.windows).values().any(|w| w.dirty.load(Ordering::SeqCst)) }

    pub fn emit(&self, label: &str, event: &str, payload: Value) { self.host.emit(label, event, payload); }

    // ---------------------------------------------------------------- 裏のスレッドの処理
    /// 処理を裏のスレッドで動かし、progress / done / cancelled / failed を窓へ知らせる。
    /// 動いている処理があれば始めない（false）。
    #[allow(clippy::too_many_arguments)]
    pub fn work<F>(self: &Arc<Self>, win: &Arc<Win>, kind: &str, run_kind: Option<&str>, stage: &str, symptom: &str, logger: &'static str, f: F) -> bool
    where F: FnOnce(&App, &Cancel, Progress, &str) -> Result<Value> + Send + 'static {
        {
            let mut w = lock(&win.working);
            if !w.is_empty() { return false; }
            *w = kind.into();
        }
        let cancel = Cancel::new();
        *lock(&win.cancel) = cancel.clone();
        let (app, win, kind, run, stage, symptom) = (self.clone(), win.clone(), kind.to_string(), run_kind.map(str::to_string), stage.to_string(), symptom.to_string());
        let name = format!("photo-cleaner-{kind}");
        std::thread::Builder::new().name(name).spawn(move || {
            let context = run.map(|r| log::RunContext::new(&r, None));
            let id = context.as_ref().map(|c| c.id.clone()).unwrap_or_default();
            // 進み具合は 30 分の 1 秒に 1 度まで（手順が変わったら必ず知らせる）
            let last: Mutex<(std::time::Instant, String)> = Mutex::new((std::time::Instant::now() - std::time::Duration::from_secs(1), String::new()));
            let progress = |st: &str, cur: f64, total: f64, msg: &str| {
                let mut l = lock(&last);
                if l.1 == st && l.0.elapsed().as_millis() < 33 && cur < total { return; }
                *l = (std::time::Instant::now(), st.to_string());
                app.emit(&win.label, "progress", json!([kind, st, cur, total, msg]));
            };
            let r = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| f(&app, &cancel, &progress, &id)))
                .unwrap_or_else(|_| Err(PcError::new(Kind::Other("RuntimeError"), "処理が内部のエラーで止まりました")));
            let message = match r {
                Ok(v) => ("done", json!([kind, v])),
                Err(e) if e.is_cancelled() => ("cancelled", json!([kind])),
                Err(e) => {
                    let issue = record_failure_with(logger, Path::new(""), &stage, &e, &symptom, json!({}));
                    lock(&win.failures).push(issue.clone());
                    ("failed", json!([kind, issue.to_json()]))
                }
            };
            log::note_activity("待機中");
            drop(context);
            lock(&win.working).clear();
            app.emit(&win.label, message.0, message.1);
        }).is_ok()
    }

    // ---------------------------------------------------------------- 窓口
    pub fn call(self: &Arc<Self>, label: &str, name: &str, args: &Value) -> std::result::Result<Value, String> {
        let win = self.win(label).ok_or("窓が閉じています")?;
        let a = Args(args);
        match name.split_once('.').map(|x| x.0).unwrap_or(name) {
            "home" => home::home(self, name, &a),
            "settings" => home::settings(self, &win, name, &a),
            "events" => events::call(self, &win, name, &a),
            "clean" | "result" => clean::call(self, &win, name, &a),
            "convert" => convert::call(self, &win, name, &a),
            "audio" => audio::call(self, &win, name, &a),
            "wave" => wave::call(self, &win, name, &a),
            "finder" => finder::call(self, &win, name, &a),
            "print" => print::call(self, &win, name, &a),
            "sample" => print::sample(self, &win, name, &a),
            _ => self.common(&win, name, &a),
        }
    }

    fn common(self: &Arc<Self>, win: &Arc<Win>, name: &str, a: &Args) -> std::result::Result<Value, String> {
        Ok(match name {
            "preview" => return Ok(picture::preview(self, win, a)),
            "thumb" => picture::thumb(&a.path("path")),
            "window.params" => json!({"kind": win.kind, "label": win.label, "params": win.params}),
            "window.ready" | "window.ack" => Value::Null, // 窓の土台が見る
            "window.title" => { let t = a.str("title"); *lock(&win.title) = t.clone(); self.host.set_title(&win.label, &t); Value::Null }
            "window.close" => { self.host.close(&win.label); Value::Null }
            "window.dirty" => { win.dirty.store(a.bool("dirty"), Ordering::SeqCst); Value::Null }
            "window.cancel" => { lock(&win.cancel).set(); Value::Null }
            "ui.error" => {
                let e = PcError::new(Kind::Other("RuntimeError"), a.str("text"));
                let i = record_failure_with("gui.home_window", Path::new(""), "画面の操作", &e, "画面の操作中にエラーが起きました", json!({"window": win.kind}));
                json!(format!("エラーが発生しました。\n\n[{}] {}\n{}\n\nログフォルダ（{}）に詳しい記録があります。", i.code, i.message, i.number_text(), lock(&self.log_dir).display()))
            }
            "open.folder" => file_utils::open_in_explorer(&a.path("path"), a.bool("select")).err()
                .map(|e| json!(format!("フォルダを開けませんでした。\n{}", file_utils::describe_error(&e)))).unwrap_or(Value::Null),
            "open.file" => file_utils::open_file(&a.path("path")).err().map(|e| json!(file_utils::describe_error(&e))).unwrap_or(Value::Null),
            "why.sheet" => {
                let issues: Vec<FileIssue> = win.params["issues"].as_array().into_iter().flatten().map(issue_from).collect();
                let dir = log::current_dir().unwrap_or_else(|| std::env::current_dir().unwrap_or_default());
                match pc_base::diagnostics::write_why_sheet(&issues, &dir, "").and_then(|p| file_utils::open_file(&p)) {
                    Ok(()) => Value::Null,
                    Err(e) => json!(format!("なぜなぜ分析シートを作れませんでした。\n{}", file_utils::describe_error(&e))),
                }
            }
            _ => return Err(format!("知らない呼び出しです: {name}")),
        })
    }

    /// 一覧の窓（エラー・対象外）。中身は開いた時のもの
    pub fn open_issues(&self, owner: &str, issues: &[FileIssue]) {
        self.open("", "issues", "エラー・対象外の一覧", (1220.0, 640.0), (900.0, 600.0), true, Some(owner), json!({"owner": owner, "issues": issues_json(issues), "why": true}), Box::new(()));
    }
    /// 「中止」が押された
    pub fn cancelled(&self, win: &Win, screen: &str) {
        let kind = lock(&win.working).clone();
        if kind.is_empty() { return; }
        plog!(log::Level::Info, "gui", "中止ボタンが押されました（{}・{}）", screen, kind);
        event_log::operation("中止を押した", screen);
        lock(&win.cancel).set();
    }

    /// 同じ枠の新しい依頼が来たら、古い依頼はやめる（一覧の選択を素早く切り替えたとき）
    pub fn latest(&self, key: &str) -> impl Fn() -> bool + '_ {
        let n = { let mut m = lock(&self.previews); let v = m.entry(key.into()).or_insert(0); *v += 1; *v };
        let key = key.to_string();
        move || lock(&self.previews).get(&key) == Some(&n)
    }
}

pub fn issue_from(v: &Value) -> FileIssue {
    let a = Args(v);
    FileIssue { path: a.str("path"), stage: a.str("stage"), message: a.str("message"), level: a.str("level"), code: a.str("code"),
        whys: v["whys"].as_array().into_iter().flatten().map(|x| py::text(Some(x))).collect(), remedy: a.str("remedy"), exception: a.str("exception"),
        run_id: a.str("run_id"), time: a.str("time"), symptom: a.str("symptom"), event_id: a.str("event_id") }
}
pub fn issues_json(v: &[FileIssue]) -> Value { json!(v.iter().map(|i| {
    let mut x = i.to_json();
    x["title"] = json!(pc_base::diagnostics::CATALOG.iter().find(|c| c.0 == i.code).map(|c| c.1).unwrap_or(""));
    x
}).collect::<Vec<_>>()) }

/// 起動の準備：設定・ログ・前回の異常終了。戻り値は (設定, ログのフォルダ, 前回の知らせ)
pub fn prepare() -> (Settings, PathBuf, Option<String>) {
    let s = config::load_settings();
    let app = config::app_dir();
    let dir = log::setup(&log::log_root(&s.log_dir, &app), &s.log_level, s.log_keep_days, &log::local_log_dir(&app), config::APP_VERSION);
    log::install_hooks();
    log::log_environment(s.to_json(), &config::settings_path());
    for w in lock(&config::LOAD_WARNINGS).iter() { plog!(log::Level::Warning, "photo_cleaner", "{}", w); }
    let previous = log::check_previous_run();
    (s, dir, previous)
}

/// 起動時に渡された写真・フォルダ（start.bat や EXE のアイコンに落としたもの）
pub fn startup_paths(v: &[PathBuf]) -> Vec<PathBuf> {
    if !v.is_empty() {
        plog_event!(log::Level::Info, "photo_cleaner", json!({"type": "startup_paths", "paths": paths_json(v)}), "起動時に指定された写真・フォルダ: {} 件", v.len());
    }
    v.to_vec()
}
