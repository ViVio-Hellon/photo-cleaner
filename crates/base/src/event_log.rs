//! 出来事の記録を書く・読む（決まりごとは event_rules、置き場所と名前は log_names）。
//!
//! PC ごと・日ごとのファイル（1 行 1 件の JSON）。読むときはフォルダの中を全部読むので、どの PC で起きたことも並ぶ。
//! 前の場所の 出来事_*・なぜなぜ_* は、1 件ずつ見分けて自分のものだけを読む（書かない・消さない）。

use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use chrono::{Datelike, Local, NaiveDate};
use serde_json::{json, Value};

use crate::errors::{Kind, PcError, Result};
use crate::event_rules::{self as rule, s, Rec};
use crate::{log_names as names, log_writer, py};

pub const MIN_KEEP_DAYS: i64 = 180;
pub const REPEAT: Duration = Duration::from_secs(60);
const READ_LIMIT: usize = 50_000;

pub const SCREEN_CLEAN: &str = "重複削除・GPS/EXIF削除";
pub const SCREEN_CONVERT: &str = "変換・修正";
pub const SCREEN_PRINT: &str = "印刷";
pub const SCREEN_FINDER: &str = "写真を探す";
pub const SCREEN_HOME: &str = "メニュー";
pub const SCREEN_AUDIO: &str = "音声の加工";
const OUR_SCREENS: [&str; 6] = [SCREEN_CLEAN, SCREEN_CONVERT, SCREEN_PRINT, SCREEN_FINDER, SCREEN_HOME, SCREEN_AUDIO];

fn run_screen(kind: &str) -> &'static str {
    match kind {
        "analyze" | "process" => SCREEN_CLEAN,
        "convert" | "convert-collect" => SCREEN_CONVERT,
        "print" | "print-add" => SCREEN_PRINT,
        "audio" | "audio-collect" | "audio-preview" => SCREEN_AUDIO,
        _ => "",
    }
}
const THREAD_SCREENS: [(&str, &str); 10] = [("audio", SCREEN_AUDIO), ("finder", SCREEN_FINDER), ("print", SCREEN_PRINT),
    ("enhance", SCREEN_PRINT), ("printers", SCREEN_PRINT), ("convert", SCREEN_CONVERT), ("collect", SCREEN_CONVERT),
    ("analyze", SCREEN_CLEAN), ("process", SCREEN_CLEAN), ("preview", SCREEN_CLEAN)];

#[derive(Clone, Default)]
struct State { dir: Option<PathBuf>, local: Option<PathBuf>, legacy: Vec<PathBuf>, keep_days: i64, version: String }
static STATE: Mutex<State> = Mutex::new(State { dir: None, local: None, legacy: Vec::new(), keep_days: MIN_KEEP_DAYS, version: String::new() });
fn st() -> State { STATE.lock().unwrap_or_else(|e| e.into_inner()).clone() }

pub fn terminal_name() -> String {
    std::env::var("COMPUTERNAME").ok().filter(|v| !v.is_empty())
        .or_else(|| std::fs::read_to_string("/proc/sys/kernel/hostname").ok().map(|h| h.trim().to_string()).filter(|h| !h.is_empty()))
        .unwrap_or_else(|| "PC".into())
}
pub fn user_name() -> String {
    ["USERNAME", "LOGNAME", "USER"].iter().find_map(|k| std::env::var(k).ok().filter(|v| !v.is_empty())).unwrap_or_default()
}
/// ファイル名に入れる PC の名前。
pub fn terminal_tag() -> String { rule::safe_name(&terminal_name()) }

pub fn configure(dir: &Path, local: &Path, keep_days: i64, version: &str, legacy: Vec<PathBuf>) {
    *STATE.lock().unwrap() = State { dir: Some(dir.into()), local: Some(local.into()), legacy, version: version.into(),
        keep_days: if keep_days <= 0 { 0 } else { keep_days.max(MIN_KEEP_DAYS) } };
}

pub fn disable() {
    log_writer::flush(Duration::from_secs(5));
    let mut g = STATE.lock().unwrap();
    g.dir = None;
    g.local = None;
    g.legacy.clear();
}

fn dedup(v: impl IntoIterator<Item = PathBuf>) -> Vec<PathBuf> {
    let mut out: Vec<PathBuf> = vec![];
    for p in v { if !out.contains(&p) { out.push(p); } }
    out
}
/// 読むフォルダ。設定の先と、逃げ先の両方（同じなら 1 つ）。
pub fn read_dirs() -> Vec<PathBuf> { let x = st(); dedup(x.dir.into_iter().chain(x.local)) }
/// 前の場所（読むだけ）。いまのフォルダと同じものは除く。
pub fn legacy_dirs() -> Vec<PathBuf> { let cur = read_dirs(); dedup(st().legacy).into_iter().filter(|d| !cur.contains(d)).collect() }

/// 前の名前のファイルにあった記録が、このツールのものか（日報の前の形と同じ名前のため）。
pub fn is_own_legacy_record(r: &Rec) -> bool {
    let app = s(r, "app");
    if !app.is_empty() { return app == names::TOOL_ID; }
    let v = s(r, "version");
    if !v.is_empty() { return names::LEGACY_VERSIONS.contains(&v.as_str()); }
    OUR_SCREENS.contains(&s(r, "screen").as_str())
}

/// いまどこへ書いているか。書けていないなら、そう言う。
pub fn status() -> Value {
    let x = st();
    let (reason, fallback) = log_writer::status();
    let want = x.dir.map(|d| py::disp(&d)).unwrap_or_default();
    json!({"dir": want, "local_dir": x.local.map(|d| py::disp(&d)).unwrap_or_default(),
        "writing_to": if fallback.is_empty() { want.clone() } else { fallback }, "fallback": reason,
        "keep_days": x.keep_days, "terminal": terminal_name(), "terminal_tag": terminal_tag()})
}

/// どの画面・どの実行の最中か（呼んだスレッドから決める）。
fn context() -> (String, String) {
    let run = crate::log::current_run_id();
    let mut screen = run_screen(&crate::log::current_run_kind());
    if screen.is_empty() {
        let t = std::thread::current();
        let n = t.name().unwrap_or("");
        screen = THREAD_SCREENS.iter().find(|(k, _)| n.contains(k)).map(|x| x.1).unwrap_or("");
    }
    (if run == "-" { String::new() } else { run }, screen.into())
}

fn base(fields: Rec) -> Rec {
    let mut b = Rec::new();
    b.insert("app".into(), json!(names::TOOL_ID));
    b.insert("terminal".into(), json!(terminal_name()));
    b.insert("user".into(), json!(user_name()));
    b.insert("version".into(), json!(st().version));
    let (run, screen) = context();
    if !run.is_empty() { b.insert("run_id".into(), json!(run)); }
    if !screen.is_empty() { b.insert("screen".into(), json!(screen)); }
    for (k, v) in fields {
        if !v.is_null() && v != json!("") { b.insert(k, v); }
    }
    b
}

/// 欄をまとめて作る：`fields(&[("label", "…".into())])`
pub fn fields(items: &[(&str, Value)]) -> Rec { items.iter().map(|(k, v)| (k.to_string(), v.clone())).collect() }

/// 1 件を列に置く。すぐ戻る（書くのは裏のスレッド）。
pub fn record(r: Rec) -> Rec {
    if st().dir.is_none() { return r; }
    let day = rule::parse_at(&s(&r, "at")).map(|a| a.date()).unwrap_or_else(|| Local::now().date_naive());
    let t = Some(s(&r, "terminal")).filter(|t| !t.is_empty()).unwrap_or_else(terminal_name);
    put(&names::event_file(day, &rule::safe_name(&t)), &r);
    r
}

fn put(name: &str, r: &Rec) {
    let x = st();
    if let (Some(d), Some(l)) = (x.dir, x.local) {
        log_writer::put(name, py::json_dumps(&Value::Object(r.clone())) + "\n", &d, &l);
    }
}

/// 操作（押した・開いた）を残す。エラーのときに「それまでの経過」になる。
pub fn operation(label: &str, screen: &str) -> Rec { operation_with(label, screen, Rec::new()) }
pub fn operation_with(label: &str, screen: &str, mut f: Rec) -> Rec {
    f.insert("label".into(), json!(label));
    f.insert("screen".into(), json!(screen));
    record(rule::make(rule::KIND_OP, Local::now(), base(f)))
}

/// 残しておく出来事（起動・終了・設定の変更など）。
pub fn note(message: &str, label: &str) -> Rec {
    record(rule::make(rule::KIND_INFO, Local::now(), base(fields(&[("message", json!(message)), ("label", json!(label))]))))
}

/// エラー 1 件を残し、その記録（番号つき）を返す。
pub fn failure(message: &str, exc: Option<&PcError>, kind: &str, extra: Rec) -> Rec {
    let mut f = exc.map(describe_exception).unwrap_or_default();
    f.insert("message".into(), json!(message));
    f.extend(extra);
    record(rule::make(kind, Local::now(), base(f)))
}

pub fn describe_exception(e: &PcError) -> Rec {
    fields(&[("cause", json!(format!("{}: {e}", e.type_name()))), ("where", json!(e.place())), ("trace", json!(e.trace()))])
}

/// なぜなぜを残す。上書きせず足していく（読むときは新しいものが勝つ）。
pub fn save_analysis(id: &str, body: &Rec) -> Rec {
    let mut r = rule::clean_analysis(body);
    r.insert("id".into(), json!(id));
    r.insert("at".into(), json!(rule::iso_s(Local::now())));
    r.insert("terminal".into(), json!(terminal_name()));
    r.insert("app".into(), json!(names::TOOL_ID));
    put(&names::note_file(&terminal_tag()), &r);
    log_writer::flush(Duration::from_secs(5));
    r
}

// ---------------------------------------------------------------- ログ（警告以上）から拾う

type Key = (String, String, bool);
static SEEN: Mutex<Option<HashMap<Key, (Instant, u32)>>> = Mutex::new(None);

/// 警告以上のログを出来事として残す。同じ警告（書式が同じもの）が続くときは 1 分に 1 度だけ残し、間引いた数を次の 1 件に添える。
pub(crate) fn from_log(error: bool, logger: &str, template: &str, message: &str, place: &str, event: Option<&Rec>) {
    if st().dir.is_none() || logger.starts_with("photo_cleaner.run") { return; }
    let skipped = {
        let mut g = SEEN.lock().unwrap_or_else(|e| e.into_inner());
        let m = g.get_or_insert_with(HashMap::new);
        let key = (logger.to_string(), template.to_string(), error);
        let mut n = 0;
        if let Some(x) = m.get_mut(&key) {
            if x.0.elapsed() < REPEAT { x.1 += 1; return; }
            n = x.1;
        }
        m.insert(key, (Instant::now(), 0));
        if m.len() > 500 { m.clear(); }
        n
    };
    let mut f = fields(&[("message", json!(message)), ("logger", json!(logger)), ("where", json!(place))]);
    if skipped > 0 { f.insert("count".into(), json!(format!("前の 1 分に同じものがほか {skipped} 件"))); }
    if let Some(ev) = event {
        for k in ["code", "stage", "path"] {
            if !s(ev, k).is_empty() { f.insert(k.into(), ev[k].clone()); }
        }
    }
    record(rule::make(if error { rule::KIND_ERROR } else { rule::KIND_WARN }, Local::now(), base(f)));
}

#[doc(hidden)]
pub fn forget_seen_for_test(expire: bool) {
    if let Some(m) = SEEN.lock().unwrap().as_mut() {
        if expire { for v in m.values_mut() { v.0 -= REPEAT; } } else { m.clear(); }
    }
}

// ---------------------------------------------------------------- 片付け・読む

fn list(dir: &Path, prefix: &str) -> Vec<PathBuf> {
    let mut v: Vec<PathBuf> = std::fs::read_dir(dir).into_iter().flatten().flatten().map(|e| e.path())
        .filter(|p| { let n = py::name(p); n.starts_with(prefix) && n.ends_with(".jsonl") }).collect();
    v.sort();
    v
}

/// 保存日数より前の、自分の PC の分（いまの名前）を消す。前の名前の 出来事_* は消さない。
pub fn purge(today: NaiveDate) -> usize {
    let keep = st().keep_days;
    if keep <= 0 { return 0; }
    let limit = today - chrono::Duration::days(keep);
    let tag = terminal_tag();
    let mut n = 0;
    for d in read_dirs() {
        for p in list(&d, names::EVENT_PREFIX) {
            if let Some(day) = names::event_file_day(&py::name(&p), false) {
                if py::name(&p) == names::event_file(day, &tag) && day < limit && std::fs::remove_file(&p).is_ok() { n += 1; }
            }
        }
    }
    n
}

fn read_lines(paths: &[PathBuf]) -> Vec<Rec> {
    let mut out = vec![];
    for p in paths {
        let Ok(b) = std::fs::read(p) else { continue };
        for line in py::splitlines(&String::from_utf8_lossy(&b)) {
            if let Ok(Value::Object(m)) = serde_json::from_str(line.trim()) { out.push(m); } // 書きかけで切れた行は読まない
        }
    }
    tail(out)
}
fn tail(mut v: Vec<Rec>) -> Vec<Rec> { let n = v.len().saturating_sub(READ_LIMIT); v.drain(..n); v }

/// 期間の出来事ぜんぶ（全 PC）。同じ番号は 1 件にする（逃げ先と二重のとき）。
pub fn load(start: NaiveDate, end: NaiveDate) -> Vec<Rec> {
    log_writer::flush(Duration::from_secs(1));
    let mut seen_files = HashSet::new();
    let mut files = |dirs: Vec<PathBuf>, legacy: bool| -> Vec<PathBuf> {
        dirs.iter().flat_map(|d| list(d, if legacy { names::LEGACY_EVENT_PREFIX } else { names::EVENT_PREFIX }))
            .filter(|p| names::event_file_day(&py::name(p), legacy).is_some_and(|d| d >= start && d <= end))
            .filter(|p| seen_files.insert(p.canonicalize().unwrap_or_else(|_| p.clone()))).collect()
    };
    let (now, old) = (files(read_dirs(), false), files(legacy_dirs(), true));
    let mut items = read_lines(&now);
    items.extend(read_lines(&old).into_iter().filter(is_own_legacy_record));
    let mut seen = HashSet::new();
    tail(items).into_iter().filter(|r| { let id = s(r, "id"); id.is_empty() || seen.insert(id) }).collect()
}

/// 番号の 1 件と、その日（と前後 1 日）の出来事（経過を作るため）。
pub fn find(id: &str) -> (Option<Rec>, Vec<Rec>) {
    let id = id.trim().to_uppercase();
    let today = Local::now().date_naive();
    let Some(mut day) = rule::id_day(&id).and_then(|(m, d)| NaiveDate::from_ymd_opt(today.year(), m, d)) else { return (None, vec![]) };
    let one = chrono::Duration::days(1);
    if day > today + one {
        day = NaiveDate::from_ymd_opt(today.year() - 1, day.month(), day.day()).unwrap_or(day);
    }
    let r = load(day - one, day + one);
    (r.iter().find(|x| s(x, "id") == id).cloned(), r)
}

/// 書いてもらったなぜなぜ。番号ごとに新しいもの（全 PC）。
pub fn analyses() -> HashMap<String, Rec> {
    log_writer::flush(Duration::from_secs(1));
    let mut paths: Vec<PathBuf> = read_dirs().iter().flat_map(|d| list(d, names::NOTE_PREFIX)).collect();
    paths.extend(legacy_dirs().iter().flat_map(|d| list(d, names::LEGACY_NOTE_PREFIX)));
    let mut latest: HashMap<String, Rec> = HashMap::new();
    for r in read_lines(&paths) {
        let (app, id) = (s(&r, "app"), s(&r, "id"));
        if (!app.is_empty() && app != names::TOOL_ID) || id.is_empty() { continue; } // ほかのツールのなぜなぜ
        if latest.get(&id).is_none_or(|o| s(&r, "at") >= s(o, "at")) { latest.insert(id, r); }
    }
    latest
}

/// まだなぜなぜを済ませていないエラーの数（この days 日・全 PC）。メニューに出す。
pub fn open_errors(days: i64) -> usize {
    let today = Local::now().date_naive();
    let notes = analyses();
    load(today - chrono::Duration::days(days - 1), today).iter().filter(|r| rule::is_open_error(r, notes.get(&s(r, "id")))).count()
}

pub fn terminals(records: &[Rec]) -> Vec<String> {
    let mut v: Vec<String> = records.iter().map(|r| s(r, "terminal")).filter(|t| !t.is_empty()).collect();
    v.sort();
    v.dedup();
    v
}

/// 一覧を CSV（BOM 付き UTF-8）にして、ログの保存先の「書き出し」に置く。
/// 前の版は文字モードで書いていたので、Windows では行末が CR CR LF になる（docs/Rust移行台帳.md の「Python の側の癖」）。
pub fn export_csv(records: &[Rec], notes: &HashMap<String, Rec>) -> Result<PathBuf> {
    let text = format!("\u{feff}{}", py::text_mode(&rule::csv_text(records, notes)));
    let name = names::report_file(names::REPORT_EVENTS, Local::now(), &terminal_tag());
    for d in read_dirs() {
        let p = d.join(names::EXPORT_DIR).join(&name);
        if std::fs::create_dir_all(p.parent().unwrap()).is_ok() && std::fs::write(&p, &text).is_ok() { return Ok(p); }
    }
    Err(PcError::new(Kind::Other("OSError"), "CSV を書けるフォルダがありません"))
}
