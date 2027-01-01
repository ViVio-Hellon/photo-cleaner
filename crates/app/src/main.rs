//! Photo Cleaner（EXE は 1 つ。Python は使わない。窓だけで、ポートは開かない）
//!
//! PhotoCleaner.exe [写真・フォルダ…]      起動。渡した写真・フォルダはメニューが預かる
//! PhotoCleaner.exe --status [--text]     状態（0 = 使える / 2 = 準備中 / 1 = 動いていない）
//! PhotoCleaner.exe --stop [--force]      停止（0 = 止めた / 3 = 処理中・未保存なので止めなかった / 1 = 失敗）
//! … --launcher-protocol 1               ランチャー管理下（docs/連携契約_v1.md）
//!
//! 画面は web/ を EXE に埋め込んだもの。画面の裏側は crates/ui。ここは窓・ファイルの選択・起動と終了だけを持つ。
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod control;
mod instance;

use std::collections::HashMap;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::atomic::Ordering;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use pc_base::config::{self, APP_NAME, APP_VERSION};
use pc_base::{log, log_names, plog};
use pc_ui::{lock, App, Host, Spec};
use serde_json::{json, Value};
use tauri::{AppHandle, DragDropEvent, Emitter, Manager, WebviewUrl, WebviewWindow, WebviewWindowBuilder, WindowEvent};

/// 窓の × を画面が受け取ったか（窓 → 押した回と受け取った回）
#[derive(Default)]
struct Closing(Mutex<HashMap<String, (u64, u64)>>);

struct Gui(AppHandle);

impl Gui {
    fn win(&self, label: &str) -> Option<WebviewWindow> { self.0.get_webview_window(label) }
    #[cfg(windows)]
    fn dialog(&self, label: &str, title: &str) -> rfd::FileDialog {
        let d = rfd::FileDialog::new().set_title(title);
        match self.win(label) { Some(w) => d.set_parent(&w), None => d }
    }
}

fn front(w: &WebviewWindow) {
    let _ = w.unminimize();
    let _ = w.show();
    let _ = w.set_focus();
}

impl Host for Gui {
    fn emit(&self, label: &str, event: &str, payload: Value) { let _ = self.0.emit_to(label, "pc", json!({"event": event, "payload": payload})); }
    fn open(&self, s: &Spec) {
        let mut b = WebviewWindowBuilder::new(&self.0, &s.label, WebviewUrl::App("index.html".into())).title(&s.title)
            .inner_size(s.size.0, s.size.1).min_inner_size(s.min.0, s.min.1).resizable(s.resizable);
        let parent = s.parent.as_deref().and_then(|p| self.win(p));
        if let Some(p) = &parent {
            b = match b.parent(p) { Ok(b) => b, Err(e) => { plog!(log::Level::Error, "photo_cleaner", "親の窓を決められませんでした: {}（{}）", s.label, e); return } };
        }
        match b.build() {
            Ok(_) => if s.modal { if let Some(p) = &parent { let _ = p.set_enabled(false); } },
            Err(e) => plog!(log::Level::Error, "photo_cleaner", "窓を開けませんでした: {}（{}）", s.label, e),
        }
    }
    fn focus(&self, label: &str) { if let Some(w) = self.win(label) { front(&w); } }
    fn close(&self, label: &str) { if let Some(w) = self.win(label) { release_parent(&self.0, label); let _ = w.destroy(); } }
    fn set_title(&self, label: &str, title: &str) { if let Some(w) = self.win(label) { let _ = w.set_title(title); } }
    #[cfg(windows)]
    fn pick_files(&self, label: &str, title: &str, filters: &[(&str, Vec<String>)]) -> Vec<PathBuf> {
        filters.iter().fold(self.dialog(label, title), |d, (n, e)| d.add_filter(*n, e)).pick_files().unwrap_or_default()
    }
    #[cfg(windows)]
    fn pick_folder(&self, label: &str, title: &str, initial: Option<&Path>) -> Option<PathBuf> {
        let d = self.dialog(label, title);
        match initial { Some(i) => d.set_directory(i), None => d }.pick_folder()
    }
    #[cfg(windows)]
    fn save_file(&self, label: &str, title: &str, name: &str, filter: (&str, Vec<String>)) -> Option<PathBuf> {
        self.dialog(label, title).set_file_name(name).add_filter(filter.0, &filter.1).save_file()
    }
    #[cfg(not(windows))]
    fn pick_files(&self, _: &str, _: &str, _: &[(&str, Vec<String>)]) -> Vec<PathBuf> { Vec::new() }
    #[cfg(not(windows))]
    fn pick_folder(&self, _: &str, _: &str, _: Option<&Path>) -> Option<PathBuf> { None }
    #[cfg(not(windows))]
    fn save_file(&self, _: &str, _: &str, _: &str, _: (&str, Vec<String>)) -> Option<PathBuf> { None }
    #[cfg(windows)]
    fn hwnd(&self, label: &str) -> isize { self.win(label).and_then(|w| w.hwnd().ok()).map(|h| h.0 as isize).unwrap_or(0) }
    #[cfg(not(windows))]
    fn hwnd(&self, _: &str) -> isize { 0 }
    fn quit(&self) { control::closing(); self.0.exit(0); }
}

/// 設定・処理結果のように、開いているあいだ親の窓を触れなくしていたものを戻す（閉じる前に。後だと別のアプリが手前に出る）
fn release_parent(app: &AppHandle, label: &str) {
    let parent = app.state::<Arc<App>>().win(label).filter(|w| w.modal).and_then(|w| w.params["owner"].as_str().map(str::to_string));
    if let Some(p) = parent.and_then(|p| app.get_webview_window(&p)) { let _ = p.set_enabled(true); }
}

/// 画面からの呼び出し（この 1 つだけ）。画面を待たせないよう、裏で動かす
#[tauri::command]
async fn api(window: WebviewWindow, name: String, args: Value) -> Result<Value, String> {
    let label = window.label().to_string();
    let app = window.state::<Arc<App>>().inner().clone();
    match name.as_str() {
        "window.ready" if label == "home" => control::ready(),
        "window.ack" => { if let Some(c) = lock(&window.state::<Closing>().0).get_mut(&label) { c.1 = c.0; } }
        _ => {}
    }
    tauri::async_runtime::spawn_blocking(move || app.call(&label, &name, &args)).await.map_err(|e| format!("処理が止まりました: {e}"))?
}

/// 窓の ×：画面に任せる（処理中なら聞く）。画面が受け取らなければ、処理が終わるのを待って閉じる
fn close_requested(app: &AppHandle, label: &str) {
    let turn = {
        let state = app.state::<Closing>();
        let mut m = lock(&state.0);
        let c = m.entry(label.into()).or_default();
        c.0 += 1;
        c.0
    };
    let _ = app.emit_to(label, "pc", json!({"event": "close", "payload": null}));
    let (app, label) = (app.clone(), label.to_string());
    std::thread::spawn(move || {
        std::thread::sleep(Duration::from_secs(5));
        if lock(&app.state::<Closing>().0).get(&label).is_none_or(|c| c.1 >= turn) || app.get_webview_window(&label).is_none() { return; }
        plog!(log::Level::Warning, "photo_cleaner", "画面が答えないため、処理を止めて閉じます: {}", label);
        let ui = app.state::<Arc<App>>().inner().clone();
        let all = label == "home";
        for w in ui.working().iter().filter(|w| all || w.label == label) { lock(&w.cancel).set(); }
        while ui.working().iter().any(|w| all || w.label == label) { std::thread::sleep(Duration::from_millis(200)); }
        if all { app.exit(0) } else { ui.host.close(&label) }
    });
}

// ---------------------------------------------------------------------- 起動の失敗・知らせ
/// 窓がまだ無いときの知らせ。ランチャー管理下では出さない（通知の error で伝える）
fn notice(text: &str) {
    eprintln!("{text}");
    if control::launcher() || std::env::var("PHOTO_CLEANER_QUIET").is_ok_and(|v| v == "1") { return; }
    #[cfg(windows)]
    unsafe {
        #[link(name = "user32")]
        extern "system" { fn MessageBoxW(hwnd: *mut std::ffi::c_void, text: *const u16, caption: *const u16, kind: u32) -> i32; }
        let w = |s: &str| s.encode_utf16().chain([0]).collect::<Vec<u16>>();
        MessageBoxW(std::ptr::null_mut(), w(text).as_ptr(), w(APP_NAME).as_ptr(), 0x10);
    }
}

/// 起動できなかった理由を、この PC の中に書く。書いた場所を返す（書けなければ空）
fn write_startup_failure(what: &str, reason: &str) -> String {
    let app = config::app_dir();
    let text = format!("=== {} 起動できませんでした（{what}）\nRust {APP_VERSION} / {} / {}\nアプリのフォルダ: {}\n{reason}\n\n",
        log::now_text(), std::env::consts::OS, std::env::current_exe().map(|p| p.display().to_string()).unwrap_or_default(), app.display());
    for d in [log_names::tool_dir(&app.join("logs")), log_names::tool_dir(&log::fallback_log_dir())] {
        let p = d.join(log_names::startup_failed_file(&log::terminal_tag()));
        let ok = std::fs::create_dir_all(&d).and_then(|_| std::fs::OpenOptions::new().create(true).append(true).open(&p)).and_then(|mut f| f.write_all(text.as_bytes()));
        if ok.is_ok() { return p.display().to_string(); }
    }
    String::new()
}

fn startup_failed(what: &str, reason: &str) -> i32 {
    let written = write_startup_failure(what, reason);
    log::release_files();
    control::finish();
    for k in ["LOCALAPPDATA", "TEMP", "HOME"] { // 理由を出しているあいだも、アプリのフォルダを消せるように
        if std::env::var_os(k).is_some_and(|d| std::env::set_current_dir(d).is_ok()) { break; }
    }
    control::emit_error("desktop", "internal", &format!("{APP_NAME} を起動できませんでした（{what}）：{reason}"));
    let more = if written.is_empty() { String::new() } else { format!("\n詳しい記録：{written}\n") };
    notice(&format!("{APP_NAME} を起動できませんでした（{what}）。\n\n理由：{reason}\n{more}\nこの画面を閉じると、Photo Cleaner は終わります。"));
    1
}

/// コンソールから起こされたとき、そこへ書けるようにする（標準出力がパイプ・ファイルなら付け替えない）
fn attach_console() {
    #[cfg(windows)]
    unsafe {
        #[link(name = "kernel32")]
        extern "system" {
            fn GetStdHandle(n: u32) -> *mut std::ffi::c_void;
            fn AttachConsole(pid: u32) -> i32;
        }
        let h = GetStdHandle(-11i32 as u32);
        if h.is_null() || h as isize == -1 { AttachConsole(u32::MAX); }
    }
}

// ---------------------------------------------------------------------- 起動
fn run(paths: Vec<PathBuf>) -> i32 {
    let _held = loop {
        if let Some(h) = instance::acquire() { break h; }
        if let Some(code) = control::reuse(&paths) { return code; }
        std::thread::sleep(Duration::from_millis(100));
    };
    control::begin();
    let (settings, dir, previous) = match std::panic::catch_unwind(pc_ui::prepare) {
        Ok(x) => x,
        Err(_) => return startup_failed("設定とログの準備ができませんでした", "内部のエラー"),
    };
    let built = tauri::Builder::default()
        .manage(Closing::default())
        .invoke_handler(tauri::generate_handler![api])
        .setup(move |app| {
            let h = app.handle().clone();
            let ui = App::new(Box::new(Gui(h.clone())), settings, dir, previous);
            app.manage(ui.clone());
            pc_ui::home::hold(&ui, pc_ui::startup_paths(&paths), "起動時の指定");
            pc_ui::home::show(&ui);
            if h.get_webview_window("home").is_none() { return Err("メニューの窓を開けませんでした（WebView2 が入っていないか、壊れている可能性があります）".into()); }
            let (a, b, c) = (ui.clone(), h.clone(), ui.clone());
            control::watch(control::Hooks {
                busy: Box::new(move || {
                    let w = a.working();
                    if !w.is_empty() { return Some(format!("処理中です（{}）。終わってから止めてください。", w.iter().map(|w| lock(&w.title).clone()).collect::<Vec<_>>().join("・"))); }
                    a.dirty().then(|| "保存していない入力があります（エラーの記録のなぜなぜ）。保存してから止めてください。".to_string())
                }),
                quit: Box::new(move |force| {
                    if force {
                        // 処理中の 1 枚の区切りまで少しだけ待つ（元の写真は、途中で終わっても変わらない）
                        let ui = b.state::<Arc<App>>().inner().clone();
                        for w in ui.working() { lock(&w.cancel).set(); }
                        for _ in 0..20 { if ui.working().is_empty() { break; } std::thread::sleep(Duration::from_millis(100)); }
                        let left = ui.working();
                        if !left.is_empty() {
                            log::mark_forced_exit(&format!("停止の頼み（強制）：{}", left.iter().map(|w| lock(&w.title).clone()).collect::<Vec<_>>().join("・")));
                            std::process::exit(0);
                        }
                    }
                    b.exit(0);
                }),
                open: Box::new(move |paths| {
                    c.host.focus("home");
                    pc_ui::home::hold(&c, paths, "起動時の指定");
                }),
            });
            Ok(())
        })
        .on_window_event(|window, event| {
            let app = window.app_handle();
            match event {
                WindowEvent::CloseRequested { api, .. } => { api.prevent_close(); close_requested(app, window.label()); }
                WindowEvent::DragDrop(DragDropEvent::Drop { paths, .. }) if !paths.is_empty() =>
                    app.state::<Arc<App>>().emit(window.label(), "drop", pc_ui::paths_json(paths)),
                WindowEvent::Destroyed => {
                    let (ui, label) = (app.state::<Arc<App>>().inner().clone(), window.label().to_string());
                    if label == "home" && !ui.quitting.load(Ordering::SeqCst) { control::closing(); app.exit(0); }
                    std::thread::spawn(move || ui.closed(&label));
                }
                _ => {}
            }
        })
        .build(tauri::generate_context!());
    let app = match built { Ok(a) => a, Err(e) => return startup_failed("画面を組み立てられませんでした", &e.to_string()) };
    app.run(|app, event| if let tauri::RunEvent::Exit = event {
        app.state::<Arc<App>>().quitting.store(true, Ordering::SeqCst);
        log::mark_clean_exit();
        control::finish();
    });
    0
}

fn main() {
    let args: Vec<std::ffi::OsString> = std::env::args_os().skip(1).collect();
    let has = |f: &str| args.iter().any(|a| a == f);
    let protocol = args.iter().position(|a| a == "--launcher-protocol");
    control::set_launcher(protocol.and_then(|i| args.get(i + 1)).is_some_and(|v| v == "1"));
    if has("--version") || has("--status") || has("--stop") { attach_console(); }
    if has("--version") { return control::out_line(&format!("{APP_NAME} {APP_VERSION}")); }
    if has("--status") || has("--stop") {
        let (line, code) = if has("--status") { control::status(has("--text")) } else { control::stop(has("--force")) };
        control::out_line(&line);
        std::process::exit(code);
    }
    if has("--browser") {
        let text = "Photo Cleaner は窓だけのツールで、ブラウザ版はありません。";
        control::emit_error("browser", "internal", text);
        notice(text);
        std::process::exit(1);
    }
    let paths = args.iter().enumerate().filter(|(i, a)| !a.to_string_lossy().starts_with("--") && Some(*i) != protocol.map(|p| p + 1)).map(|(_, a)| {
        let p = PathBuf::from(a.to_string_lossy().trim().trim_matches('"'));
        std::path::absolute(&p).unwrap_or(p)
    }).filter(|p| !p.as_os_str().is_empty()).collect();
    std::process::exit(run(paths));
}
