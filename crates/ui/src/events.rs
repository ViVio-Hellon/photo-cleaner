//! エラーの記録（なぜなぜ）。読んだ記録は窓ごとに持つ。

use std::collections::HashMap;
use std::sync::Arc;

use chrono::{Duration, Local};
use pc_base::event_rules::{self as rule, s, Rec};
use pc_base::{event_log, file_utils, log, plog, py};
use serde_json::{json, Value};

use crate::{lock, App, Args, Win};

#[derive(Default)]
pub struct State { records: Vec<Rec>, shown: Vec<Rec>, notes: HashMap<String, Rec> }

fn with<T>(w: &Win, f: impl FnOnce(&mut State) -> T) -> T { f(lock(&w.data).downcast_mut::<State>().expect("エラーの記録の状態")) }

fn status_label(n: &Rec) -> &'static str { let t = s(n, "status"); rule::STATUS_LABELS.iter().find(|x| x.0 == t).map(|x| x.1).unwrap_or("") }

/// 一覧を作り直す。select（番号）を選ぶときは、文字では絞らない
fn filter(st: &mut State, scope: &str, terminal: &str, text: &str, select: &str, mut out: Value) -> Value {
    let pcs = event_log::terminals(&st.records);
    let terminal = if pcs.iter().any(|p| p == terminal) { terminal } else { "" };
    st.shown = rule::select(&st.records, scope, terminal, if select.is_empty() { text } else { "" }, 1000);
    let mut open = 0;
    let rows: Vec<Value> = st.shown.iter().map(|r| {
        let note = st.notes.get(&s(r, "id"));
        if rule::is_open_error(r, note) { open += 1; }
        let label = note.map(status_label).unwrap_or("");
        let kind = s(r, "kind");
        let at = rule::parse_at(&s(r, "at")).map(|t| t.format("%m/%d %H:%M:%S").to_string()).unwrap_or_default();
        let shown_kind = if ["error", "warn", "op", "info"].contains(&kind.as_str()) { rule::kind_label(&kind) } else { "" };
        json!({"id": s(r, "id"), "tag": if note.is_some_and(|n| s(n, "status") == rule::STATUS_DONE) { "done" } else { &kind },
            "cells": [s(r, "id"), at, shown_kind, s(r, "terminal"), s(r, "screen"), s(r, "label"), rule::clip(&rule::headline(r), 160),
                if label.is_empty() && kind == rule::KIND_ERROR { "未着手" } else { label }]})
    }).collect();
    out["rows"] = json!(rows);
    out["open"] = json!(open);
    out["terminals"] = json!(pcs);
    out["terminal"] = json!(terminal);
    out
}

pub fn call(app: &Arc<App>, w: &Arc<Win>, name: &str, a: &Args) -> std::result::Result<Value, String> {
    let (scope, terminal, text, select) = (a.str("scope"), a.str("terminal"), a.str("text"), a.str("select"));
    Ok(match name {
        "events.where" => {
            let x = event_log::status();
            let mut t = format!("記録の置き場所：{}　（この PC：{}）", py::text(x.get("dir")), py::text(x.get("terminal")));
            if !py::text(x.get("fallback")).is_empty() {
                t.push_str(&format!("\n※ {}。いまはこの PC の中（{}）に書いています。一覧には両方の記録が並びます。", py::text(x.get("fallback")), py::text(x.get("writing_to"))));
            }
            json!(t)
        }
        "events.load" => {
            let current = app.latest(&format!("events:{}", w.label));
            let today = Local::now().date_naive();
            let (records, notes) = (event_log::load(today - Duration::days(a.i64("days").max(1) - 1), today), event_log::analyses());
            if !current() { return Ok(Value::Null); }
            with(w, |st| {
                st.records = records;
                st.notes = notes;
                filter(st, &scope, &terminal, &text, &select, json!({}))
            })
        }
        "events.has" => { let id = a.str("id"); with(w, |st| json!(st.records.iter().any(|r| s(r, "id") == id))) }
        "events.find" => {
            let current = app.latest(&format!("events:{}", w.label));
            let (target, records) = event_log::find(&a.str("id"));
            let notes = event_log::analyses();
            if !current() { return Ok(Value::Null); }
            with(w, |st| {
                st.notes = notes;
                let Some(t) = target else { return json!({"not_found": true}) };
                st.records = records;
                let k = s(&t, "kind");
                let seen = scope == "all" || k == rule::KIND_ERROR || (scope == "problems" && k == rule::KIND_WARN);
                let scope = if seen { scope.as_str() } else { "all" };
                filter(st, scope, "", "", &s(&t, "id"), json!({"scope": scope}))
            })
        }
        "events.filter" => with(w, |st| filter(st, &scope, &terminal, &text, &select, json!({}))),
        "events.detail" => {
            let id = a.str("id");
            with(w, |st| {
                let Some(r) = st.shown.iter().find(|r| s(r, "id") == id) else { return Value::Null };
                let note = st.notes.get(&id);
                let saved = note.and_then(|n| rule::parse_at(&s(n, "at")).map(|t| format!("前回の保存：{}（{}）", t.format("%Y/%m/%d %H:%M"), s(n, "terminal")))).unwrap_or_default();
                let steps: Vec<Value> = rule::timeline(&st.records, r).iter().map(|x| json!([rule::step_text(x), s(x, "id") == id])).collect();
                json!({"id": id, "kind": s(r, "kind"), "detail": rule::detail_lines(r), "hints": rule::why_hints(r), "steps": steps, "trace": s(r, "trace"), "note": note, "saved": saved})
            })
        }
        "events.save" => {
            let id = a.str("id");
            let note = event_log::save_analysis(&id, a.0["body"].as_object().ok_or("中身がありません")?);
            let label = status_label(&note);
            plog!(log::Level::Info, "gui.event_log_window", "なぜなぜを保存しました: {}（{}）", id, label);
            with(w, |st| st.notes.insert(id, note));
            app.emit("home", "recount", Value::Null);
            json!(label)
        }
        "events.export" => {
            let (r, n) = with(w, |st| (st.shown.clone(), st.notes.clone()));
            let p = event_log::export_csv(&r, &n).map_err(|e| file_utils::describe_error(&e))?;
            plog!(log::Level::Info, "gui.event_log_window", "エラーの記録を CSV にしました: {}（{} 件）", p.display(), r.len());
            json!(py::disp(&p))
        }
        _ => return Err(format!("知らない呼び出しです: {name}")),
    })
}
