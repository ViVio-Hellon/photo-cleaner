//! メニュー（使う機能を選ぶ・写真を預かる・終了）と、設定。

use std::path::{Path, PathBuf};
use std::sync::atomic::Ordering;
use std::sync::Arc;

use pc_base::event_log::{self, SCREEN_HOME};
use pc_base::{config, log, log_names, plog, plog_event, py};
use serde_json::{json, Value};

use crate::{lock, paths_json, App, Args, Win};

type Out = std::result::Result<Value, String>;

const OPEN_ERROR_DAYS: i64 = 7;
/// (キー, 窓の題名, 操作の記録に残す名前, 大きさ, 最小)
const WINDOWS: [(&str, &str, &str, (f64, f64), (f64, f64)); 4] = [
    ("print", "印刷（A4 に並べて印刷）", "印刷", (1240.0, 990.0), (1100.0, 920.0)),
    ("convert", "変換・修正（形式の変換・サイズ変更）", "変換・修正", (1160.0, 960.0), (1040.0, 900.0)),
    ("clean", "重複削除・GPS/EXIF削除 - Photo Cleaner", "重複削除・GPS/EXIF削除", (780.0, 800.0), (680.0, 740.0)),
    ("audio", "音声の加工", "音声の加工", (1180.0, 980.0), (1080.0, 900.0)),
];

/// メニューの窓を開く
pub fn show(app: &Arc<App>) {
    let params = json!({"version": config::APP_VERSION, "pending": lock(&app.pending).len(), "previous_exit": lock(&app.previous_exit).take()});
    app.open("home", "home", &format!("{} {}", config::APP_NAME, config::APP_VERSION), (700.0, 800.0), (620.0, 760.0), true, None, params, Box::new(()));
}

/// 写真を預かる（起動時の指定・メニューへのドロップ・2 つ目の起動）
pub fn hold(app: &App, paths: Vec<PathBuf>, how: &str) {
    if paths.is_empty() { return; }
    let n = {
        let mut p = lock(&app.pending);
        for x in &paths { if !p.contains(x) { p.push(x.clone()); } }
        p.len()
    };
    event_log::operation(&format!("写真を預かった（{how}・{}件）", py::comma(paths.len() as i64)), SCREEN_HOME);
    plog_event!(log::Level::Info, "gui.home_window", json!({"type": "home_hold", "how": how, "paths": paths_json(&paths)}), "写真を預かりました（{}）: {} 件", how, paths.len());
    app.emit("home", "pending", json!(n));
}

pub fn home(app: &Arc<App>, name: &str, a: &Args) -> Out {
    Ok(match name {
        "home.open" => {
            open(app, &a.str("key"));
            Value::Null
        }
        "home.hold" => { hold(app, a.paths("paths"), &a.str("how")); Value::Null }
        "home.clear" => { lock(&app.pending).clear(); app.emit("home", "pending", json!(0)); Value::Null }
        "home.count" => json!(event_log::open_errors(OPEN_ERROR_DAYS)),
        "home.logdir" => json!(py::disp(&lock(&app.log_dir))),
        "home.events" => { open_events(app, &a.str("find")); Value::Null }
        "home.settings" => {
            if app.win("settings").is_some() { app.host.focus("settings"); return Ok(Value::Null); }
            let p = json!({"owner": "home", "settings": lock(&app.settings).to_json(), "levels": config::LOG_LEVELS, "status": event_log::status()});
            app.open("settings", "settings", "設定", (720.0, 620.0), (600.0, 480.0), false, Some("home"), p, Box::new(()));
            Value::Null
        }
        "home.working" => json!(app.working().iter().map(|w| lock(&w.title).clone()).collect::<Vec<_>>()),
        "home.stop_all" => {
            for w in app.working() { lock(&w.cancel).set(); }
            event_log::operation("終了を押した（処理中の画面を止めて終了）", SCREEN_HOME);
            Value::Null
        }
        "home.quit" => { app.quitting.store(true, Ordering::SeqCst); app.host.quit(); Value::Null }
        "home.force" => {
            // 止まらない処理を残したまま終える（画面も裏のスレッドも残さない）
            log::mark_forced_exit(&format!("止まらなかった画面：{}（{} 秒待った）", a.str("names"), a.i64("waited")));
            std::process::exit(3)
        }
        _ => return Err(format!("知らない呼び出しです: {name}")),
    })
}

/// 機能の画面を開く（開いていれば手前に出す）。預かっている写真があれば渡す。
fn open(app: &Arc<App>, key: &str) {
    let paths = std::mem::take(&mut *lock(&app.pending));
    app.emit("home", "pending", json!(0));
    if app.win(key).is_some() {
        app.host.focus(key);
        if !paths.is_empty() { app.emit(key, "add", json!({"paths": paths_json(&paths), "how": "メニューから"})); }
        return;
    }
    let Some(&(_, title, shown, size, min)) = WINDOWS.iter().find(|w| w.0 == key) else { return };
    plog!(log::Level::Info, "gui.home_window", "機能を開きました: {}（預かっていた写真 {} 件）", key, paths.len());
    event_log::operation(&format!("「{shown}」を開いた"), SCREEN_HOME);
    log::note_activity(&format!("画面: {key}"));
    app.open(key, key, title, size, min, true, (key != "clean").then_some("home"), json!({"initial": paths_json(&paths)}), Box::new(()));
}

pub fn open_events(app: &Arc<App>, find: &str) {
    event_log::operation("「エラーの記録（なぜなぜ）」を開いた", SCREEN_HOME);
    if app.win("events").is_some() {
        app.host.focus("events");
        if !find.is_empty() { app.emit("events", "find", json!(find)); }
        return;
    }
    app.open("events", "events", "エラーの記録（なぜなぜ）", (1240.0, 900.0), (980.0, 700.0), true, None, json!({"find": find, "user": event_log::user_name()}), Box::<crate::events::State>::default());
}

// ---------------------------------------------------------------- 設定

pub fn settings(app: &Arc<App>, win: &Arc<Win>, name: &str, a: &Args) -> Out {
    let base = config::app_dir();
    let text = |k: &str| a.str(k).trim().trim_matches('"').to_string();
    Ok(match name {
        "settings.resolve" => {
            let t = a.str("text");
            let example = log_names::log_file(chrono::Local::now().date_naive(), &log::terminal_tag());
            json!(format!("{}書く場所：\n　{}\nファイルの例：\n　{example}", if t.trim().is_empty() { "（空：この端末の logs）\n" } else { "" }, log::tool_log_dir(&t, &base).display()))
        }
        "settings.browse" => {
            let cur = log::log_root(&a.str("text"), &base);
            app.host.pick_folder(&win.label, "ログの出力パスを選択", Some(if cur.exists() { &cur } else { &base })).map(|p| json!(py::disp(&p))).unwrap_or(Value::Null)
        }
        // 書けなければ、それでもよいかを聞く文（空：この端末の logs は、書けなければ自動で逃げるので聞かない）
        "settings.check" => {
            let t = text("log_dir");
            let dir = log::tool_log_dir(&t, &base);
            match if t.is_empty() { None } else { log::cannot_write(&dir) } {
                Some(e) => json!(format!("このフォルダには、いま書き込めません。\n{}\n\n{e}\n\nそれでもこの出力パスにしますか？\n（書けないあいだは、この端末の中のlogs（{}）に書き、5 分ごとに出力パスを試し直します）", dir.display(), log::tool_log_dir("", &base).display())),
                None => Value::Null,
            }
        }
        "settings.save" => {
            let up = json!({"log_dir": text("log_dir"), "log_level": a.str("log_level"), "log_keep_days": a.i64("log_keep_days")});
            if let Err(e) = config::save_settings(up.as_object().unwrap(), &[config::LEGACY_LOG_KEY]) { return Ok(json!(e.to_string())); }
            let s = {
                let mut s = lock(&app.settings);
                s.log_dir = text("log_dir");
                s.log_level = a.str("log_level");
                s.log_keep_days = a.i64("log_keep_days");
                s.clone()
            };
            let mut ev = up.clone();
            ev["type"] = json!("settings_changed");
            plog_event!(log::Level::Info, "gui.settings_dialog", ev, "設定を変更しました: {}", py::json_dumps(&up));
            event_log::operation("設定を保存した", SCREEN_HOME);
            let dir = log::setup(&log::log_root(&s.log_dir, &base), &s.log_level, s.log_keep_days, &log::local_log_dir(&base), config::APP_VERSION);
            *lock(&app.log_dir) = dir.clone();
            log::note_activity("待機中");
            app.emit("home", "saved", json!(saved_text(app, &dir, &log::tool_log_dir(&s.log_dir, &base))));
            Value::Null
        }
        _ => return Err(format!("知らない呼び出しです: {name}")),
    })
}

fn saved_text(app: &App, dir: &Path, want: &Path) -> String {
    let mut m = format!("設定を保存しました。\n\nログの書き先：{}", dir.display());
    if dir != want { m.push_str("\n（指定のフォルダに書き込めないため、この PC の中のフォルダを使っています）"); }
    if app.win("clean").is_some() { m.push_str("\n\n重複削除・GPS/EXIF削除の画面には、次に開いたときから反映されます。"); }
    m
}
