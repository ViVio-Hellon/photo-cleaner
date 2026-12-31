//! 出来事の記録 ── あとから「なぜ」を辿れる形に残す（決まりごとだけ。ファイルも時計も触らない）。
//! 1 件ずつに番号（E1016-1253-7KX）を付け、画面のエラーにも同じ番号を出す。書く・読むのは event_log。

use chrono::{DateTime, Duration, Local, NaiveDateTime};
use regex::Regex;
use serde_json::{json, Map, Value};

use crate::py::{self, head, text};

pub type Rec = Map<String, Value>;

pub const KIND_ERROR: &str = "error";
pub const KIND_WARN: &str = "warn";
pub const KIND_OP: &str = "op";
pub const KIND_INFO: &str = "info";

pub fn kind_label(kind: &str) -> &str {
    match kind { KIND_ERROR => "エラー", KIND_WARN => "警告", KIND_OP => "操作", KIND_INFO => "記録", k => k }
}

/// 番号の末尾に使う文字。見間違えるもの（0/O・1/I/L・5/S・8/B）を除く
const ALPHABET: &[u8] = b"234679ACDEFGHJKMNPQRTUVWXYZ";

pub const SCOPE_LABELS: [(&str, &str); 3] = [("errors", "エラーだけ"), ("problems", "エラーと警告"), ("all", "操作も全部")];
pub const STATUS_LABELS: [(&str, &str); 3] = [("open", "未着手"), ("doing", "対策中"), ("done", "対策済")];
pub const STATUS_DONE: &str = "done";

pub const WHY_COUNT: usize = 5;
pub const NOTE_MAX: usize = 400;
pub const MESSAGE_MAX: usize = 500;
pub const TRACE_MAX: usize = 8000;

/// 記録の欄。この順で書く
pub const FIELDS: [&str; 22] = ["id", "at", "kind", "app", "terminal", "user", "screen", "label", "message", "code", "title", "stage",
    "path", "cause", "where", "run_id", "whys", "remedy", "logger", "version", "trace", "count"];

pub fn random_u64() -> u64 {
    use std::hash::{BuildHasher, Hasher};
    std::collections::hash_map::RandomState::new().build_hasher().finish()
}

pub fn new_id(kind: &str, now: DateTime<Local>) -> String {
    let mut r = random_u64();
    let tail: String = (0..3).map(|_| { let c = ALPHABET[(r % 27) as usize] as char; r /= 27; c }).collect();
    let p = match kind { KIND_ERROR => 'E', KIND_WARN => 'W', KIND_OP => 'O', KIND_INFO => 'I', _ => 'X' };
    format!("{p}{}-{tail}", now.format("%m%d-%H%M"))
}

/// 番号の (月, 日)。番号の形でなければ None
pub fn id_day(id: &str) -> Option<(u32, u32)> {
    let m = Regex::new(r"^[A-Z]([0-9]{2})([0-9]{2})-[0-9]{4}-[0-9A-Z]{3}$").unwrap().captures(id)?;
    Some((m[1].parse().ok()?, m[2].parse().ok()?))
}

pub fn is_id(t: &str) -> bool { id_day(&t.trim().to_uppercase()).is_some() }

/// ファイル名に使える形（PC の名前など）。
pub fn safe_name(name: &str) -> String {
    let s = Regex::new(r#"[\\/:*?"<>|\s]+"#).unwrap().replace_all(name, "_").trim_matches('_').to_string();
    if s.is_empty() { "PC".into() } else { s }
}

pub fn clip(t: &str, limit: usize) -> String {
    if t.chars().count() <= limit { t.into() } else { head(t, limit) + "…" }
}

pub fn iso_ms(at: DateTime<Local>) -> String { at.format("%Y-%m-%dT%H:%M:%S%.3f").to_string() }
pub fn iso_s(at: DateTime<Local>) -> String { at.format("%Y-%m-%dT%H:%M:%S").to_string() }

/// 出来事 1 件。欄が欠けていても読めるよう、空で埋める。
pub fn make(kind: &str, at: DateTime<Local>, fields: Rec) -> Rec {
    let mut r = Rec::new();
    for f in FIELDS { r.insert(f.into(), json!("")); }
    r.insert("whys".into(), json!([]));
    r.insert("id".into(), json!(new_id(kind, at)));
    r.insert("at".into(), json!(iso_ms(at)));
    r.insert("kind".into(), json!(kind));
    for (k, v) in fields {
        if r.contains_key(&k) && !v.is_null() { r.insert(k, v); }
    }
    let m = clip(&s(&r, "message"), MESSAGE_MAX);
    r.insert("message".into(), json!(m));
    let t = clip(&s(&r, "trace"), TRACE_MAX);
    r.insert("trace".into(), json!(t));
    if !r["whys"].is_array() {
        let w = s(&r, "whys");
        r.insert("whys".into(), if w.is_empty() { json!([]) } else { json!([w]) });
    }
    r
}

/// 欄の文字（無ければ ""）
pub fn s(r: &Rec, key: &str) -> String { text(r.get(key)) }

pub fn whys(r: &Rec) -> Vec<String> {
    r.get("whys").and_then(|w| w.as_array()).map(|a| a.iter().map(|x| text(Some(x))).collect()).unwrap_or_default()
}

pub fn parse_at(t: &str) -> Option<NaiveDateTime> {
    ["%Y-%m-%dT%H:%M:%S%.f", "%Y-%m-%d %H:%M:%S%.f"].iter().find_map(|f| NaiveDateTime::parse_from_str(t, f).ok())
        .or_else(|| chrono::NaiveDate::parse_from_str(t, "%Y-%m-%d").ok().and_then(|d| d.and_hms_opt(0, 0, 0)))
}

/// 一覧に出すもの。新しい順。
pub fn select(records: &[Rec], scope: &str, terminal: &str, needle: &str, limit: usize) -> Vec<Rec> {
    let kinds: &[&str] = match scope { "problems" => &[KIND_ERROR, KIND_WARN], "all" => &[KIND_ERROR, KIND_WARN, KIND_OP, KIND_INFO], _ => &[KIND_ERROR] };
    let needle = needle.trim().to_lowercase();
    let mut out: Vec<&Rec> = records.iter().filter(|r| {
        kinds.contains(&s(r, "kind").as_str())
            && (terminal.is_empty() || s(r, "terminal") == terminal)
            && (needle.is_empty() || ["id", "message", "cause", "label", "screen", "path", "code", "stage", "where", "run_id"]
                .map(|k| s(r, k)).join(" ").to_lowercase().contains(&needle))
    }).collect();
    out.sort_by(|a, b| s(b, "at").cmp(&s(a, "at")));
    out.into_iter().take(limit).cloned().collect()
}

/// それまでの経過。同じ PC の、その前 30 分（最大 30 件）と、その後 5 分（最大 5 件）。
pub fn timeline(records: &[Rec], target: &Rec) -> Vec<Rec> {
    let Some(at) = parse_at(&s(target, "at")) else { return vec![target.clone()] };
    let (start, end) = (at - Duration::minutes(30), at + Duration::minutes(5));
    let terminal = s(target, "terminal");
    let (mut before, mut after) = (vec![], vec![]);
    for r in records {
        let t = s(r, "terminal");
        if s(r, "id") == s(target, "id") || (!terminal.is_empty() && !t.is_empty() && t != terminal) { continue; }
        let Some(w) = parse_at(&s(r, "at")) else { continue };
        if w < start || w > end { continue; }
        if w <= at { before.push((w, r)) } else { after.push((w, r)) }
    }
    before.sort_by_key(|p| p.0);
    after.sort_by_key(|p| p.0);
    let skip = before.len().saturating_sub(30);
    before.into_iter().skip(skip).map(|p| p.1.clone()).chain([target.clone()]).chain(after.into_iter().take(5).map(|p| p.1.clone())).collect()
}

/// 経過の 1 行。12:53:01 印刷：印刷する → エラー：[E101] 印刷に失敗 …
pub fn step_text(r: &Rec) -> String {
    let when = parse_at(&s(r, "at")).map(|a| a.format("%H:%M:%S").to_string()).unwrap_or_default();
    let (kind, screen, label) = (s(r, "kind"), s(r, "screen"), s(r, "label"));
    let place = if screen.is_empty() { String::new() } else { format!("{screen}：") };
    if kind == KIND_OP {
        return format!("{when} {place}{}", if label.is_empty() { s(r, "message") } else { label }).trim().into();
    }
    let h = if label.is_empty() { place } else { format!("{place}{label} → ") };
    format!("{when} {h}{}：{}", kind_label(&kind), clip(&headline(r), 160)).trim().into()
}

/// 一覧の「何と出た」。コードがあれば頭に付ける。
pub fn headline(r: &Rec) -> String {
    let m = Some(s(r, "message")).filter(|m| !m.is_empty()).unwrap_or_else(|| s(r, "cause"));
    let code = s(r, "code");
    if !code.is_empty() && !m.contains(&format!("[{code}]")) { format!("[{code}] {m}") } else { m }
}

/// なぜの手がかり（記録から言えることだけ。書くのは人）。
pub fn why_hints(r: &Rec) -> Vec<String> {
    let mut h: Vec<String> = whys(r).into_iter().filter(|w| !w.is_empty()).collect();
    let cause = s(r, "cause");
    if !cause.is_empty() && !h.iter().any(|x| x.contains(&cause)) { h.push(format!("直接には {}", clip(&cause, 160))); }
    let w = s(r, "where");
    if !w.is_empty() { h.push(format!("コードの場所：{w}")); }
    h
}

/// 詳しい内容（見出しごとの「項目：値」）。
pub fn detail_lines(r: &Rec) -> Vec<(&'static str, Vec<(&'static str, String)>)> {
    let at = parse_at(&s(r, "at")).map(|a| a.format("%Y/%m/%d %H:%M:%S").to_string()).unwrap_or_else(|| s(r, "at"));
    let g = |k| s(r, k);
    let all = vec![
        ("起きたこと", vec![("番号", g("id")), ("いつ", at), ("種類", kind_label(&g("kind")).to_string()), ("どの PC", g("terminal")),
            ("だれ", g("user")), ("どの画面", g("screen")), ("何をした", g("label")), ("何と出た", g("message"))]),
        ("直接の原因", vec![("エラーコード", format!("{} {}", g("code"), g("title")).trim().to_string()), ("例外", g("cause")),
            ("コードの場所", g("where")), ("記録した所", g("logger")), ("対処の目安", g("remedy"))]),
        ("そのときの状態", vec![("段階", g("stage")), ("写真・フォルダ", g("path")), ("実行 ID", g("run_id")), ("版", g("version")), ("まとめた数", g("count"))]),
    ];
    all.into_iter().map(|(t, rows)| (t, rows.into_iter().filter(|(_, v)| !v.is_empty()).collect())).collect()
}

fn clean_note(v: Option<&Value>) -> String { head(text(v).trim(), NOTE_MAX) }

/// 書いてもらったなぜなぜ。欄の数と長さをここで揃える。
pub fn clean_analysis(body: &Rec) -> Rec {
    let mut w: Vec<String> = body.get("whys").and_then(|x| x.as_array()).map(|a| a.iter().take(WHY_COUNT).map(|x| clean_note(Some(x))).collect()).unwrap_or_default();
    w.resize(WHY_COUNT, String::new());
    let st = s(body, "status");
    let st = if STATUS_LABELS.iter().any(|x| x.0 == st) { st } else { "open".into() };
    let mut r = Rec::new();
    r.insert("whys".into(), json!(w));
    r.insert("measure".into(), json!(clean_note(body.get("measure"))));
    r.insert("status".into(), json!(st));
    r.insert("by".into(), json!(head(&clean_note(body.get("by")), 40)));
    r
}

/// まだなぜなぜを済ませていないエラーか。
pub fn is_open_error(r: &Rec, note: Option<&Rec>) -> bool {
    s(r, "kind") == KIND_ERROR && note.map(|n| s(n, "status")).as_deref() != Some(STATUS_DONE)
}

pub fn csv_header() -> Vec<String> {
    let mut h: Vec<String> = ["番号", "日時", "種類", "PC", "だれ", "画面", "操作", "何と出た", "エラーコード", "分類", "段階",
        "写真・フォルダ", "例外", "コードの場所", "実行ID", "版", "対処の目安"].map(String::from).to_vec();
    h.extend((1..=WHY_COUNT).map(|i| format!("手がかり{i}")));
    h.extend((1..=WHY_COUNT).map(|i| format!("なぜ{i}")));
    h.extend(["対策", "状態", "書いた人", "書いた日時"].map(String::from));
    h
}

pub fn csv_row(r: &Rec, note: Option<&Rec>) -> Vec<String> {
    let empty = Rec::new();
    let n = note.unwrap_or(&empty);
    let five = |mut v: Vec<String>| { v.resize(WHY_COUNT, String::new()); v };
    let at = parse_at(&s(r, "at")).map(|a| a.format("%Y/%m/%d %H:%M:%S").to_string()).unwrap_or_else(|| s(r, "at"));
    let mut out = vec![s(r, "id"), at, kind_label(&s(r, "kind")).to_string()];
    out.extend(["terminal", "user", "screen", "label", "message", "code", "title", "stage", "path", "cause", "where", "run_id", "version", "remedy"].map(|k| s(r, k)));
    out.extend(five(whys(r)));
    out.extend(five(whys(n)));
    out.push(s(n, "measure"));
    let st = s(n, "status");
    out.push(STATUS_LABELS.iter().find(|x| x.0 == st).map(|x| x.1.to_string()).unwrap_or_default());
    out.push(s(n, "by"));
    out.push(s(n, "at"));
    out
}

/// CSV ぜんぶの文字（BOM なし）。
pub fn csv_text(records: &[Rec], notes: &std::collections::HashMap<String, Rec>) -> String {
    let mut out = py::csv_row(&csv_header());
    for r in records { out.push_str(&py::csv_row(&csv_row(r, notes.get(&s(r, "id"))))); }
    out
}
