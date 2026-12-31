//! ログ出力（エラーを後から追いかけ、なぜなぜ分析できるようにする）。Python の logging と utils/logging_utils.py。
//!
//! すべての行に「実行 ID」を付ける。画面・CSV・ログで同じ ID を使うので、どの操作で起きたかをたどれる。
//! 書くのは裏のスレッド（log_writer）。書けなければこの PC の中へ書き、5 分後にもう一度保存先を試す。

use std::cell::RefCell;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::time::{Duration, Instant, SystemTime};

use chrono::Local;
use serde_json::{json, Value};

use crate::errors::PcError;
use crate::event_rules::{iso_ms, iso_s, random_u64, s, Rec, KIND_ERROR};
use crate::{event_log, log_names as names, log_writer, process, py};

pub use event_log::terminal_tag;

#[derive(Clone, Copy, PartialEq, PartialOrd, Debug)]
pub enum Level { Debug = 10, Info = 20, Warning = 30, Error = 40, Critical = 50 }

impl Level {
    fn name(self) -> &'static str {
        match self { Level::Debug => "DEBUG", Level::Info => "INFO", Level::Warning => "WARNING", Level::Error => "ERROR", Level::Critical => "CRITICAL" }
    }
}

/// 1 行に添えるもの：jsonl にそのまま入れる欄・出来事の番号・技術情報
#[derive(Default)]
pub struct Extra { pub event: Option<Rec>, pub event_id: String, pub traceback: Option<String> }

/// `plog!(Level::Info, "名前", "文 {}", 値)`。同じ警告をまとめるときの鍵は、値を入れる前の書式。
#[macro_export]
macro_rules! plog {
    ($lv:expr, $name:expr, $fmt:literal $(, $a:expr)* $(,)?) => {
        $crate::log::write($lv, $name, $fmt, &format!($fmt $(, $a)*), $crate::log::Extra::default(), concat!(file!(), ":", line!()))
    };
}
/// jsonl に入れる欄つき：`plog_event!(Level::Info, "名前", json!({...}), "文 {}", 値)`
#[macro_export]
macro_rules! plog_event {
    ($lv:expr, $name:expr, $ev:expr, $fmt:literal $(, $a:expr)* $(,)?) => {
        $crate::log::write($lv, $name, $fmt, &format!($fmt $(, $a)*),
            $crate::log::Extra { event: $ev.as_object().cloned(), ..Default::default() }, concat!(file!(), ":", line!()))
    };
}

struct State { dir: Option<PathBuf>, local: Option<PathBuf>, level: Level, crash: Option<PathBuf>, marker_owner: bool, started: Option<String> }
static STATE: Mutex<State> = Mutex::new(State { dir: None, local: None, level: Level::Info, crash: None, marker_owner: true, started: None });
fn state() -> std::sync::MutexGuard<'static, State> { STATE.lock().unwrap_or_else(|e| e.into_inner()) }

thread_local! { static RUN: RefCell<Option<(String, String)>> = const { RefCell::new(None) }; }

/// 例: 20261001-143012-analyze-3f9a
pub fn now_text() -> String { Local::now().format("%Y-%m-%d %H:%M:%S").to_string() }
pub fn new_run_id(kind: &str) -> String { format!("{}-{kind}-{:04x}", Local::now().format("%Y%m%d-%H%M%S"), random_u64() & 0xffff) }
pub fn current_run_id() -> String { RUN.with(|r| r.borrow().as_ref().map(|x| x.0.clone())).unwrap_or_else(|| "-".into()) }
pub fn current_run_kind() -> String { RUN.with(|r| r.borrow().as_ref().map(|x| x.1.clone())).unwrap_or_default() }

/// この中で出したログに実行 ID を付ける（スレッドごと）。
pub struct RunContext { pub id: String, previous: Option<(String, String)>, started: Instant }
impl RunContext {
    pub fn new(kind: &str, id: Option<String>) -> Self {
        let id = id.unwrap_or_else(|| new_run_id(kind));
        let previous = RUN.with(|r| r.replace(Some((id.clone(), kind.into()))));
        RunContext { id, previous, started: Instant::now() }
    }
}
impl Drop for RunContext {
    fn drop(&mut self) {
        plog!(Level::Debug, "photo_cleaner.run", "実行 {} の所要時間 {:.2} 秒", self.id, self.started.elapsed().as_secs_f64());
        RUN.with(|r| *r.borrow_mut() = self.previous.take());
    }
}

pub fn write(level: Level, logger: &str, template: &str, message: &str, extra: Extra, place: &str) {
    let (dir, local, min) = { let g = state(); (g.dir.clone(), g.local.clone(), g.level) };
    let place = place.replace('\\', "/");
    if let (Some(dir), Some(local)) = (dir, local) {
        if level >= min {
            let now = Local::now();
            let (run, tag) = (current_run_id(), terminal_tag());
            let mut line = format!("{} [{}] [{run}] {logger}: {message}", now.format("%Y-%m-%d %H:%M:%S%.3f"), level.name());
            if let Some(t) = &extra.traceback { line.push('\n'); line.push_str(t.trim_end()); }
            log_writer::put(&names::log_file(now.date_naive(), &tag), line + "\n", &dir, &local);
            let mut data = json!({"time": iso_ms(now), "level": level.name(), "run_id": run, "logger": logger,
                "thread": std::thread::current().name().unwrap_or("Thread"), "message": message}).as_object().cloned().unwrap();
            if let Some(ev) = &extra.event { for (k, v) in ev { data.insert(k.clone(), v.clone()); } }
            if !extra.event_id.is_empty() { data.insert("event_id".into(), json!(extra.event_id)); }
            if let Some(t) = &extra.traceback { if !data.contains_key("technical") { data.insert("traceback".into(), json!(t)); } }
            log_writer::put(&names::record_file(now.date_naive(), &tag), py::json_dumps(&Value::Object(data)) + "\n", &dir, &local);
        }
    }
    if level >= Level::Warning && extra.event_id.is_empty() {
        event_log::from_log(level >= Level::Error, logger, template, message, &place, extra.event.as_ref());
    }
}

// ---------------------------------------------------------------- 設定

/// `os.path.expandvars`（$NAME・${NAME}・Windows では %NAME%。無い名前はそのまま）と `expanduser`
fn expand(text: &str) -> String {
    let mut t = text.to_string();
    if t == "~" || t.starts_with("~/") || (cfg!(windows) && t.starts_with("~\\")) {
        if let Some(h) = home() { t = format!("{}{}", h.display(), &t[1..]); }
    }
    let var = |re: &str, t: String| regex::Regex::new(re).unwrap().replace_all(&t, |c: &regex::Captures| {
        let n = c.get(1).or(c.get(2)).map(|m| m.as_str()).unwrap_or("");
        std::env::var(n).unwrap_or_else(|_| c[0].to_string())
    }).into_owned();
    if cfg!(windows) { t = var("%([^%]+)%", t); }
    var(r"\$(?:([A-Za-z0-9_]+)|\{([^}]*)\})", t)
}

pub fn home() -> Option<PathBuf> {
    std::env::var_os(if cfg!(windows) { "USERPROFILE" } else { "HOME" }).filter(|h| !h.is_empty()).map(PathBuf::from)
}

/// 設定の文字列から、ログの出力パスを決める。相対パスはアプリのフォルダから。
pub fn resolve_log_dir(setting: &str, app_dir: &Path) -> PathBuf {
    let t = if setting.is_empty() { "logs" } else { setting }.trim().trim_matches('"');
    let p = PathBuf::from(expand(t));
    if p.is_absolute() { p } else { app_dir.join(p) }
}

/// 設定の「ログの出力パス」。空ならこの端末の logs。
pub fn log_root(setting: &str, app_dir: &Path) -> PathBuf {
    if setting.trim().trim_matches('"').is_empty() { local_log_dir(app_dir) } else { resolve_log_dir(setting, app_dir) }
}

/// 設定の出力パスの中の、このツールのフォルダ（実際に書く場所）。
pub fn tool_log_dir(setting: &str, app_dir: &Path) -> PathBuf { names::tool_dir(&log_root(setting, app_dir)) }

/// 書けるか試す。書けなければ理由
pub fn cannot_write(folder: &Path) -> Option<PcError> {
    let probe = folder.join(format!(".write_test_{}", std::process::id()));
    std::fs::create_dir_all(folder).map_err(|e| PcError::os(&e, folder))
        .and_then(|_| std::fs::write(&probe, b"").map_err(|e| PcError::open(&e, &probe)))
        .and_then(|_| std::fs::remove_file(&probe).map_err(|e| PcError::os(&e, &probe))).err()
}

/// %LOCALAPPDATA%\PhotoCleaner
pub fn local_data_dir() -> PathBuf {
    std::env::var_os("LOCALAPPDATA").filter(|v| !v.is_empty()).map(PathBuf::from)
        .unwrap_or_else(|| home().unwrap_or_default().join(".local").join("share")).join("PhotoCleaner")
}
pub fn fallback_log_dir() -> PathBuf { local_data_dir().join("logs") }

/// この PC の中のログの出力パス。アプリのフォルダの logs。書けなければ %LOCALAPPDATA%。
pub fn local_log_dir(app_dir: &Path) -> PathBuf {
    let d = app_dir.join("logs");
    if cannot_write(&names::tool_dir(&d)).is_none() { d } else { fallback_log_dir() }
}

/// ログ出力を設定する（保存先を変えたときも呼び直す）。戻り値は実際に書くフォルダ。
pub fn setup(log_dir: &Path, level: &str, keep_days: i64, local_dir: &Path, version: &str) -> PathBuf {
    let mut local_root = local_dir.to_path_buf();
    let mut local = names::tool_dir(&local_root);
    if cannot_write(&local).is_some() {
        local_root = fallback_log_dir();
        local = names::tool_dir(&local_root);
        let _ = std::fs::create_dir_all(&local);
    }
    let requested = names::tool_dir(log_dir);
    let folder = if cannot_write(&requested).is_none() { requested.clone() } else { local.clone() };
    // 前の場所（出力パスの直下・この PC の logs の直下）。読む・片付けるときだけ見る（書かない）
    let mut legacy = vec![(log_dir.to_path_buf(), false)];
    if local_root != log_dir { legacy.push((local_root, true)); }
    log_writer::reset();
    let previous = {
        let mut g = state();
        g.level = if level == "詳細" { Level::Debug } else { Level::Info };
        g.local = Some(local.clone());
        g.dir.replace(folder.clone())
    };
    event_log::configure(&folder, &local, keep_days, version, legacy.iter().map(|x| x.0.clone()).collect());
    event_log::purge(Local::now().date_naive());
    enable_crash_log(&local);
    if folder != requested {
        plog!(Level::Warning, "photo_cleaner", "設定のログフォルダ {} に書き込めないため、{} に保存します", requested.display(), folder.display());
    }
    if let Some(p) = previous.filter(|p| *p != folder) {
        event_log::note(&format!("ログの書き先を移しました: {} → {}", p.display(), folder.display()), "ログの出力パスを変えた");
    }
    let removed = cleanup_old_logs(&[folder.clone(), local], &legacy, keep_days);
    if removed > 0 {
        plog!(Level::Info, "photo_cleaner", "保存日数（{} 日）を過ぎたログを {} 件削除しました", keep_days, removed);
    }
    folder
}

/// 書き残しを書いてから、ログの出力を外す。
pub fn shutdown() {
    log_writer::flush(Duration::from_secs(5));
    event_log::disable();
    let mut g = state();
    g.dir = None;
    g.local = None;
    g.crash = None;
}

pub fn current_dir() -> Option<PathBuf> { state().dir.clone() }

fn append(path: &Path, text: &str) -> std::io::Result<()> {
    std::fs::OpenOptions::new().append(true).create(true).open(path)?.write_all(py::text_mode(text).as_bytes())
}

/// 落ちたときの記録（panic と、Windows の機能を呼ぶ所での異常終了）。
fn enable_crash_log(folder: &Path) {
    let path = folder.join(names::crash_file(&terminal_tag()));
    let _ = append(&path, &format!("\n=== {} 起動 (pid {}) ===\n", Local::now().format("%Y-%m-%d %H:%M:%S"), std::process::id()));
    state().crash = Some(path);
}

fn crash_path() -> Option<PathBuf> { STATE.try_lock().ok().and_then(|g| g.crash.clone()) }

/// どこでも捕まえられなかったエラーも、ログに残す。
pub fn install_hooks() {
    std::panic::set_hook(Box::new(|info| {
        let t = std::thread::current();
        let text = info.payload().downcast_ref::<String>().cloned().or_else(|| info.payload().downcast_ref::<&str>().map(|x| x.to_string())).unwrap_or_default();
        let place = info.location().map(|l| format!("{}:{}", l.file(), l.line())).unwrap_or_default();
        let trace = std::backtrace::Backtrace::force_capture().to_string();
        if let Some(p) = crash_path() { let _ = append(&p, &format!("panic: スレッド {} {place}: {text}\n{trace}\n", t.name().unwrap_or("?"))); }
        write(Level::Critical, "photo_cleaner.uncaught", "スレッドで捕捉されなかったエラー",
            &format!("スレッド {} で捕捉されなかったエラー: {text}", t.name().unwrap_or("?")),
            Extra { traceback: Some(format!("{place}: {text}\n{trace}")), ..Default::default() }, &place);
    }));
    #[cfg(windows)]
    {
        #[link(name = "kernel32")]
        extern "system" { fn SetUnhandledExceptionFilter(f: extern "system" fn(*const *const [u32; 4]) -> i32) -> isize; }
        extern "system" fn on_crash(p: *const *const [u32; 4]) -> i32 {
            let code = unsafe { if p.is_null() || (*p).is_null() { 0 } else { (**p)[0] } };
            if let Some(path) = crash_path() { let _ = append(&path, &format!("Windows fatal exception: code 0x{code:08x}\n")); }
            0 // EXCEPTION_CONTINUE_SEARCH
        }
        unsafe { SetUnhandledExceptionFilter(on_crash) };
    }
}

/// 保存日数を過ぎたログ・レポートを削除する（このツールが、この PC で作ったファイルだけ。フォルダの直下だけを見る）。
pub fn cleanup_old_logs(dirs: &[PathBuf], legacy: &[(PathBuf, bool)], keep_days: i64) -> usize {
    if keep_days <= 0 { return 0; }
    let limit = SystemTime::now() - Duration::from_secs(keep_days as u64 * 86400);
    let tag = terminal_tag();
    let mut seen = std::collections::HashSet::new();
    let mut removed = 0;
    let targets = dirs.iter().map(|d| (d, None)).chain(legacy.iter().map(|(d, only)| (d, Some(*only))));
    for (dir, old) in targets {
        for e in std::fs::read_dir(dir).into_iter().flatten().flatten() {
            let n = e.file_name().to_string_lossy().into_owned();
            let mine = match old { None => names::is_own_file(&n, &tag), Some(only) => names::is_own_legacy_file(&n, &tag, only) };
            if !mine || !e.file_type().is_ok_and(|t| t.is_file()) || !seen.insert(py::path_key(&e.path())) { continue; }
            if e.metadata().and_then(|m| m.modified()).is_ok_and(|t| t < limit) && std::fs::remove_file(e.path()).is_ok() { removed += 1; }
        }
    }
    removed
}

// ---------------------------------------------------------------- 起動・終了の記録

/// 起動時に、動作環境と設定を記録する。
pub fn log_environment(settings: Value, settings_file: &Path) {
    let app = format!("{} {}", crate::config::APP_NAME, crate::config::APP_VERSION);
    let platform = platform();
    let (dir, local) = { let g = state(); (g.dir.clone(), g.local.clone()) };
    let show = |p: Option<PathBuf>| p.map(|x| py::disp(&x)).unwrap_or_default();
    let info = json!({"app": app, "runtime": "Rust", "executable": std::env::current_exe().map(|p| py::disp(&p)).unwrap_or_default(),
        "platform": platform, "machine": std::env::consts::ARCH, "cwd": std::env::current_dir().map(|p| py::disp(&p)).unwrap_or_default(),
        "log_dir": show(dir), "local_log_dir": show(local), "terminal": event_log::terminal_name(), "user": event_log::user_name(),
        "settings_file": py::disp(settings_file), "settings": settings});
    plog_event!(Level::Info, "photo_cleaner.env", json!({"type": "startup", "environment": info}), "起動: {} / Rust / {}", app, platform);
    event_log::note(&format!("起動しました（{app}・Rust）"), "起動");
}

fn platform() -> String {
    #[cfg(windows)]
    {
        #[link(name = "ntdll")]
        extern "system" { fn RtlGetVersion(v: *mut u32) -> i32; }
        let mut v = [0u32; 71]; // OSVERSIONINFOW（284 バイト）
        v[0] = 284;
        if unsafe { RtlGetVersion(v.as_mut_ptr()) } >= 0 {
            return format!("Windows-{}-{}.{}.{}", if v[3] >= 22000 { 11 } else { v[1] }, v[1], v[2], v[3]);
        }
    }
    std::env::consts::OS.into()
}

fn marker(folder: &Path) -> PathBuf { folder.join(names::running_file(&terminal_tag())) }
fn marker_dir() -> Option<PathBuf> { let g = state(); g.local.clone().or(g.dir.clone()) }

/// 印を書いたプロセスがまだ動いているか。番号と起動時刻の両方が合うときだけ「動いている」。
/// 起動時刻の無い前の版の印は、「印を書いた時刻より後に起動したプロセスは、書いた本人ではない」とみなす。
pub fn still_running(m: &Value, written: Option<f64>) -> bool {
    let pid = m["pid"].as_i64().or_else(|| m["pid"].as_str().and_then(|x| x.trim().parse().ok())).unwrap_or(0);
    if pid <= 0 || pid == std::process::id() as i64 { return false; }
    let Some(started) = process::start_time(pid as u32) else { return false };
    match m["process_started"].as_f64() {
        Some(r) => (started - r).abs() <= 2.0,
        None => written.is_some_and(|w| started <= w + 2.0),
    }
}

/// 前回が異常終了していたら、その説明を返す。今回の起動の印も作る（印はこの PC の中のログフォルダ）。
pub fn check_previous_run() -> Option<String> {
    let folder = marker_dir()?;
    let path = marker(&folder);
    state().marker_owner = true;
    let mut message = None;
    if path.exists() {
        let previous: Value = std::fs::read_to_string(&path).ok().and_then(|t| serde_json::from_str(&t).ok()).filter(Value::is_object).unwrap_or(json!({}));
        if still_running(&previous, crate::file_utils::mtime(&path).ok()) {
            // 前の版（Python）がまだ動いている。異常終了ではないので知らせない。その印は書き換えない・消さない
            state().marker_owner = false;
            plog!(Level::Info, "photo_cleaner", "ほかの Photo Cleaner が動いています（pid {}）", previous["pid"]);
            return None;
        }
        let p = previous.as_object().unwrap();
        let get = |k: &str| p.get(k).map(|v| py::text(Some(v))).unwrap_or_else(|| "不明".into());
        let mut m = format!("前回（{} 起動）の Photo Cleaner は正常に終了しませんでした。最後の操作: {}", get("started"), get("activity"));
        let crash = folder.join(names::crash_file(&terminal_tag()));
        let tail = tail(&crash, 4000);
        let ev = event_log::failure(&m, None, KIND_ERROR, event_log::fields(&[("label", json!("前回の異常終了")), ("stage", json!(s(p, "activity"))),
            ("run_id", json!(s(p, "run_id"))), ("trace", json!(tail)), ("where", json!(format!("{}（異常終了の記録）", crash.display())))]));
        let id = s(&ev, "id");
        m.push_str(&format!("\n番号：{id}"));
        write(Level::Warning, "photo_cleaner", "前回の異常終了", &m, Extra { event_id: id, traceback: None,
            event: json!({"type": "previous_abnormal_exit", "previous": previous, "crash_log_tail": tail}).as_object().cloned() }, concat!(file!(), ":", line!()));
        message = Some(m);
    }
    write_marker(&folder, "起動");
    message
}

fn write_marker(folder: &Path, activity: &str) {
    let now = iso_s(Local::now());
    let started = {
        let mut g = state();
        if !g.marker_owner { return; }
        g.started.get_or_insert_with(|| now.clone()).clone()
    };
    let v = json!({"pid": std::process::id(), "process_started": process::start_time(std::process::id()), "started": started,
        "activity": activity, "updated": now, "run_id": current_run_id()});
    let _ = std::fs::write(marker(folder), py::json_dumps(&v));
}

/// いま何をしているかを印に書く（異常終了したときに「最後の操作」として分かる）。
pub fn note_activity(activity: &str) { if let Some(d) = marker_dir() { write_marker(&d, activity); } }

fn remove_marker() {
    if !state().marker_owner { return; }
    if let Some(d) = marker_dir() { let _ = std::fs::remove_file(marker(&d)); }
}

pub fn mark_clean_exit() {
    remove_marker();
    plog!(Level::Info, "photo_cleaner", "正常終了");
    event_log::note("終了しました", "終了");
    log_writer::flush(Duration::from_secs(5));
}

/// 処理が止まらないため、強制的に終える前に呼ぶ。戻り値は出来事の番号。
pub fn mark_forced_exit(reason: &str) -> String {
    let ev = event_log::failure(&format!("処理が止まらないため、強制的に終了しました（{reason}）"), None, KIND_ERROR, event_log::fields(&[
        ("label", json!("強制終了")), ("stage", json!("終了")),
        ("remedy", json!("止まらなかった処理（それまでの経過）を確かめてください。元の写真は変わっていません（書きかけの一時ファイル .~名前.partial が残ることがあります）。"))]));
    let id = s(&ev, "id");
    write(Level::Warning, "photo_cleaner", "強制終了", &format!("処理が止まらないため、強制的に終了します: {reason}（番号 {id}）"),
        Extra { event_id: id.clone(), ..Default::default() }, concat!(file!(), ":", line!()));
    remove_marker();
    log_writer::flush(Duration::from_secs(5));
    id
}

/// 起動に失敗したとき：印を消し、ログを書き終えて閉じる。
pub fn release_files() {
    remove_marker();
    shutdown();
}

fn tail(path: &Path, size: usize) -> String {
    let b = std::fs::read(path).unwrap_or_default();
    String::from_utf8_lossy(&b[b.len().saturating_sub(size)..]).into_owned()
}
