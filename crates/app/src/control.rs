//! 連携契約 v1（docs/連携契約_v1.md）の、ツール側の仕組み。
//!
//! 動いている EXE  … %LOCALAPPDATA%\PhotoCleaner\runtime\state.json に pid・起動時刻・状態を書き、同じフォルダの
//!                   stop_request.json（停止の頼み）と open_*.json（2 つ目の起動で渡された写真）を 0.3 秒ごとに見る
//! 別に起こした EXE … --status は state.json と錠と pid で答える。--stop は頼みを置いて答えを待つ
//!
//! 窓だけのツールなのでポートは開かない。標準出力には通知だけを書き、書けなくても止まらない。

use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

use pc_base::config::{APP_ID, APP_VERSION};
use pc_base::process::started_raw as started;
use pc_base::{log, plog};
use serde_json::{json, Value};

use crate::instance;

pub const PROTOCOL: i64 = 1;
const MODE: &str = "desktop";
/// 画面から知らせが来なくても、これだけ経てば ready を出す
const READY_FALLBACK: Duration = Duration::from_secs(20);

pub fn out_line(text: &str) {
    let mut o = std::io::stdout().lock();
    let _ = o.write_all(format!("{text}\n").as_bytes());
    let _ = o.flush();
}

static LAUNCHER: AtomicBool = AtomicBool::new(false);
/// --launcher-protocol 1 で起こされたか（エラーの窓を自分で出さない）
pub fn launcher() -> bool { LAUNCHER.load(Ordering::SeqCst) }
pub fn set_launcher(on: bool) { LAUNCHER.store(on, Ordering::SeqCst); }

/// ランチャーへの通知（JSON Lines）。ランチャー管理下のときだけ書く
pub fn emit(event: &str, pid: u32, extra: Value) { emit_as(MODE, event, pid, extra) }
fn emit_as(mode: &str, event: &str, pid: u32, extra: Value) {
    if !launcher() { return; }
    let mut m = json!({"protocol": PROTOCOL, "event": event, "app_id": APP_ID, "mode": mode, "pid": pid, "version": APP_VERSION});
    for (k, v) in extra.as_object().into_iter().flatten() { m[k] = v.clone(); }
    out_line(&m.to_string());
}
pub fn emit_error(mode: &str, code: &str, message: &str) { emit_as(mode, "error", std::process::id(), json!({"code": code, "message": message})); }

// ---------------------------------------------------------------------- 置き場所
fn dir() -> PathBuf {
    let d = log::local_data_dir().join("runtime");
    let _ = std::fs::create_dir_all(&d);
    d
}
fn state_file() -> PathBuf { dir().join("state.json") }
fn request_file() -> PathBuf { dir().join("stop_request.json") }
fn reply_file() -> PathBuf { dir().join("stop_reply.json") }

fn write_json(path: &Path, v: &Value) {
    let tmp = path.with_extension("tmp");
    if std::fs::write(&tmp, v.to_string()).is_ok() { let _ = std::fs::rename(&tmp, path); }
}
fn read_json(path: &Path) -> Option<Value> { serde_json::from_slice(&std::fs::read(path).ok()?).ok() }
fn new_id() -> String { format!("{:x}-{:x}", std::process::id(), std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_nanos()).unwrap_or(0)) }

/// 確かめた pid を落とす（--stop --force）
#[cfg(windows)]
fn kill(pid: u32) -> bool {
    use std::ffi::c_void;
    #[link(name = "kernel32")]
    extern "system" {
        fn OpenProcess(access: u32, inherit: i32, pid: u32) -> *mut c_void;
        fn TerminateProcess(h: *mut c_void, code: u32) -> i32;
        fn CloseHandle(h: *mut c_void) -> i32;
    }
    unsafe {
        let h = OpenProcess(0x0001, 0, pid); // PROCESS_TERMINATE
        if h.is_null() { return false; }
        let ok = TerminateProcess(h, 1) != 0;
        CloseHandle(h);
        ok
    }
}
#[cfg(not(windows))]
fn kill(pid: u32) -> bool {
    extern "C" { fn kill(pid: i32, sig: i32) -> i32; }
    unsafe { kill(pid as i32, 9) == 0 }
}

// ---------------------------------------------------------------------- 動いている側
struct Live { nonce: String, started: u64, ready: bool, began: Instant, test_busy: bool, stopping: bool, written: String }
static LIVE: OnceLock<Mutex<Live>> = OnceLock::new();

/// 画面の側に聞くこと・頼むこと
pub struct Hooks {
    /// 止めてはいけない理由（無ければ None）
    pub busy: Box<dyn Fn() -> Option<String> + Send + Sync>,
    /// 終わる（true：強制）
    pub quit: Box<dyn Fn(bool) + Send + Sync>,
    /// 2 つ目の起動：窓を前に出し、渡された写真・フォルダを預かる
    pub open: Box<dyn Fn(Vec<PathBuf>) + Send + Sync>,
}

/// 起動を始めた（錠を握ったあと）
pub fn begin() {
    let test_busy = launcher() && std::env::var("LAUNCHER_CONTRACT_TEST_BUSY").is_ok_and(|v| v.trim() == "1");
    let _ = LIVE.set(Mutex::new(Live { nonce: new_id(), started: started(std::process::id()).unwrap_or(0), ready: false, began: Instant::now(), test_busy, stopping: false, written: String::new() }));
    for f in [request_file(), reply_file()] { let _ = std::fs::remove_file(f); }
    for (f, _) in opened() { let _ = std::fs::remove_file(f); }
    write_state(false);
}

fn live() -> Option<std::sync::MutexGuard<'static, Live>> { LIVE.get().map(|m| m.lock().unwrap_or_else(|e| e.into_inner())) }

/// 業務の画面を使える状態になった（1 回だけ知らせる）
pub fn ready() {
    match live() {
        Some(mut l) if !l.ready => l.ready = true,
        _ => return,
    }
    write_state(false);
    emit("ready", std::process::id(), json!({"reused": false}));
}

fn write_state(busy: bool) {
    let Some(mut l) = live() else { return };
    if l.stopping { return; }
    let state = if !l.ready { "starting" } else if busy || l.test_busy { "busy" } else { "ready" };
    let v = json!({"app_id": APP_ID, "pid": std::process::id(), "started": l.started, "mode": MODE, "state": state, "nonce": l.nonce, "version": APP_VERSION});
    if v.to_string() != l.written {
        write_json(&state_file(), &v);
        l.written = v.to_string();
    }
}

/// 終わるときに状態を片付ける（この EXE が書いたものだけ）
pub fn finish() {
    if read_json(&state_file()).is_some_and(|v| v["pid"].as_u64() == Some(std::process::id() as u64)) { let _ = std::fs::remove_file(state_file()); }
}

/// 終わると決めたとき：もう頼みを受け取らない（次に起動したものは、これが消えるのを待って自分で開く）
pub fn closing() {
    if let Some(mut l) = live() { l.stopping = true; }
    finish();
}

/// 見回り（0.3 秒ごと）
pub fn watch(h: Hooks) {
    std::thread::spawn(move || loop {
        std::thread::sleep(Duration::from_millis(300));
        let (late, stopping, test) = match live() { Some(l) => (!l.ready && l.began.elapsed() > READY_FALLBACK, l.stopping, l.test_busy), None => return };
        if stopping { continue; }
        if late { ready(); }
        for (f, v) in opened() {
            let _ = std::fs::remove_file(f);
            (h.open)(v["paths"].as_array().into_iter().flatten().filter_map(|p| p.as_str()).map(PathBuf::from).collect());
        }
        let why = if test { Some("処理中です（契約確認の試験）。終わってから止めてください。".to_string()) } else { (h.busy)() };
        write_state(why.is_some());
        let Some(r) = read_json(&request_file()) else { continue };
        let _ = std::fs::remove_file(request_file());
        let reply = |code: i64, message: &str| write_json(&reply_file(), &json!({"id": r["id"], "code": code, "message": message}));
        if live().is_some_and(|l| r["nonce"].as_str() != Some(&l.nonce)) {
            reply(1, "停止の頼みが、いま動いているものへの頼みではありません。");
            continue;
        }
        let force = r["force"].as_bool().unwrap_or(false);
        if let (Some(w), false) = (&why, force) {
            plog!(log::Level::Info, "control", "停止の頼みを断りました: {}", w);
            reply(3, w);
            continue;
        }
        plog!(log::Level::Info, "control", "停止の頼みを受けて終わります（強制: {}）", force);
        reply(0, "終了します。");
        closing();
        (h.quit)(force && why.is_some());
    });
}

fn opened() -> Vec<(PathBuf, Value)> {
    let mut v: Vec<PathBuf> = std::fs::read_dir(dir()).into_iter().flatten().flatten().map(|e| e.path())
        .filter(|p| p.extension().is_some_and(|e| e == "json") && p.file_name().is_some_and(|n| n.to_string_lossy().starts_with("open_"))).collect();
    v.sort();
    v.into_iter().map(|p| { let j = read_json(&p).unwrap_or(Value::Null); (p, j) }).collect()
}

// ---------------------------------------------------------------------- 別に起こした EXE の側
struct Seen { state: String, pid: Option<u32>, started: Option<u64>, nonce: String }

/// いま動いているもの（錠・state.json・pid と起動時刻で確かめる）
fn seen() -> Seen {
    let file = read_json(&state_file());
    if let Some(v) = &file {
        let (pid, at) = (v["pid"].as_u64().unwrap_or(0) as u32, v["started"].as_u64());
        if at.is_some() && started(pid) == at {
            return Seen { state: v["state"].as_str().unwrap_or("starting").into(), pid: Some(pid), started: at, nonce: v["nonce"].as_str().unwrap_or("").into() };
        }
    }
    let held = instance::running();
    if !held && file.is_some() { let _ = std::fs::remove_file(state_file()); } // 前に落ちた残り
    Seen { state: if held { "starting" } else { "stopped" }.into(), pid: None, started: None, nonce: String::new() }
}

fn wait_ready(limit: Duration) -> Seen {
    let end = Instant::now() + limit;
    loop {
        let s = seen();
        if s.state != "starting" || Instant::now() > end { return s; }
        std::thread::sleep(Duration::from_millis(200));
    }
}

/// もう動いている：渡された写真を預けて窓を前に出してもらい、動いている方の ready（reused）を出す。
/// 終わるところだった（いま消えた）ときは None。呼んだ側が自分で起動する
pub fn reuse(paths: &[PathBuf]) -> Option<i32> {
    let s = wait_ready(Duration::from_secs(30));
    if s.state == "stopped" { return None; }
    let Some(pid) = s.pid.filter(|_| s.state != "starting") else {
        emit_error(MODE, "internal", "もう動いている方の準備が終わりません。");
        return Some(1);
    };
    #[cfg(windows)]
    unsafe { // 動いている方の窓が、手前に出られるようにする
        #[link(name = "user32")]
        extern "system" { fn AllowSetForegroundWindow(pid: u32) -> i32; }
        AllowSetForegroundWindow(pid);
    }
    let file = dir().join(format!("open_{}.json", new_id()));
    write_json(&file, &json!({"paths": paths.iter().map(|p| pc_base::py::disp(p)).collect::<Vec<_>>()}));
    // 受け取った（ファイルが消えた）のを確かめる。受け取らずに終わったら、自分で起動する
    let end = Instant::now() + Duration::from_secs(5);
    while file.exists() && Instant::now() < end {
        if started(pid) != s.started { let _ = std::fs::remove_file(&file); return None; }
        std::thread::sleep(Duration::from_millis(50));
    }
    emit("ready", pid, json!({"reused": true}));
    Some(0)
}

/// --status。（標準出力の 1 行, 終了コード）
pub fn status(text: bool) -> (String, i32) {
    let s = seen();
    let (message, code) = match s.state.as_str() {
        "ready" => ("Photo Cleaner が使えます", 0),
        "busy" => ("Photo Cleaner が使えます（処理中か、保存していない入力があります）", 0),
        "starting" => ("Photo Cleaner の準備中です", 2),
        _ => ("動いていません", 1),
    };
    if text { return (message.into(), code); }
    let mode = if s.state == "stopped" { Value::Null } else { json!(MODE) };
    (json!({"protocol": PROTOCOL, "app_id": APP_ID, "state": s.state, "mode": mode, "pid": s.pid, "message": message}).to_string(), code)
}

fn wait_gone(pid: u32, at: Option<u64>, limit: Duration) -> bool {
    let end = Instant::now() + limit;
    while Instant::now() < end {
        if started(pid) != at || at.is_none() { return true; }
        std::thread::sleep(Duration::from_millis(100));
    }
    false
}

/// --stop。（標準出力の 1 行, 終了コード 0 / 3 / 1）
pub fn stop(force: bool) -> (String, i32) {
    let s = wait_ready(Duration::from_secs(if force { 3 } else { 10 }));
    if s.state == "stopped" { return ("動いていません（止める必要はありません）。".into(), 0); }
    let Some(pid) = s.pid else { return ("起動の途中で、止める相手を確かめられませんでした。少し待ってからもう一度止めてください。".into(), 1) };
    let id = new_id();
    let _ = std::fs::remove_file(reply_file());
    write_json(&request_file(), &json!({"id": id, "force": force, "nonce": s.nonce}));
    let end = Instant::now() + Duration::from_secs(if force { 5 } else { 10 });
    let mut reply = None;
    while Instant::now() < end && started(pid) == s.started {
        if let Some(r) = read_json(&reply_file()).filter(|r| r["id"] == json!(id)) {
            let _ = std::fs::remove_file(reply_file());
            reply = Some(r);
            break;
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    let _ = std::fs::remove_file(request_file());
    if let Some(r) = reply.as_ref().filter(|r| r["code"] != json!(0)) {
        return (r["message"].as_str().unwrap_or("止められませんでした。").into(), r["code"].as_i64().unwrap_or(1) as i32);
    }
    if wait_gone(pid, s.started, Duration::from_secs(if force { 8 } else { 20 })) { return ("Photo Cleaner を終了しました。".into(), 0); }
    if force && kill(pid) && wait_gone(pid, s.started, Duration::from_secs(10)) { return ("Photo Cleaner が答えないので強制終了しました。".into(), 0); }
    if reply.is_some() { ("Photo Cleaner は終了の手続きをしましたが、まだ動いています。".into(), 1) }
    else { ("Photo Cleaner が答えません（固まっているかもしれません）。強制終了するときは --stop --force で止めてください。".into(), 1) }
}
