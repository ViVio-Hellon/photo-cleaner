//! 音声の加工の画面。

use std::collections::BTreeSet;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use pc_audio::batch::{self, AudioItem, BatchResult, Collection};
use pc_audio::boost::{AudioInfo, DEFAULT_LEVEL, INPUT_EXTENSIONS, LEVEL_NAMES, OUTPUT_CHOICES};
use pc_audio::effects::*;
use pc_audio::form::{clock, format_note, quality_text, Form};
use pc_audio::effects::{make_preview, Preview};
use pc_audio::winsound;
use pc_base::event_log::{self, SCREEN_AUDIO};
use pc_base::file_utils::{describe_error, open_in_explorer};
use pc_base::models::{FileIssue, SKIPPED};
use pc_base::{log, plog_event, py};
use serde_json::{json, Value};

use crate::convert::failure_text;
use crate::{lock, paths_json, state, wave, App, Args, Win};

const LOGGER: &str = "gui.audio_window";

#[derive(Default)]
struct State {
    sources: Vec<PathBuf>,
    items: Vec<(u64, AudioItem)>,
    issues: Vec<FileIssue>,
    result: Vec<FileIssue>,
    open: Option<(PathBuf, bool)>,
    form: Form,
    index: Option<usize>,
    next_key: u64,
    preview: Option<(PreviewKey, Preview)>,
}
type PreviewKey = (PathBuf, Option<Effects>);

impl State {
    fn selected(&self) -> Option<&AudioItem> { self.index.and_then(|i| self.items.get(i)).map(|x| &x.1) }
    fn preview_key(&self, item: &AudioItem) -> PreviewKey { (item.path().to_path_buf(), self.form.effects().ok().map(|e| e.for_preview())) }
    fn current_preview(&self) -> Option<&Preview> {
        let key = self.preview_key(self.selected()?);
        self.preview.as_ref().filter(|p| p.0 == key).map(|p| &p.1)
    }
    fn all_issues(&self) -> Vec<FileIssue> { self.issues.iter().chain(&self.result).cloned().collect() }
    fn rows(&self) -> Value {
        json!(self.items.iter().map(|(key, item)| {
            let i = &item.info;
            json!({"key": key, "cells": [py::name(&i.path), i.format_name(), clock(i.seconds), quality_text(i.rate, i.channels), i.path.parent().map(py::disp).unwrap_or_default()]})
        }).collect::<Vec<_>>())
    }
    fn preview_text(&self) -> String {
        if !winsound::is_available() { return "試しに聴くのは Windows だけです。".into(); }
        if self.selected().is_none() { return String::new(); }
        match self.current_preview() {
            None => "最初の 3 分から声のある 15 秒を選んで、音量・ノイズゲート・左右の効き具合を聴き比べられます（切り取り・無音を詰める・フェード・分割・結合は、保存した結果で確かめてください）。".into(),
            Some(p) => format!("{}〜{} の 15 秒：話し声 {} dB → {} dB", clock(p.start), clock(p.start + p.seconds), db(p.before_db), db(p.after_db)),
        }
    }
    fn effects_text(&self) -> Result<String, String> {
        let e = self.form.effects().map_err(|e| e.to_string())?;
        let mut t = format!("かける加工：{}", e.describe().map_err(|e| e.to_string())?);
        if e.join && self.items.len() > 1 { t += &format!("（{}件を 1 つに）", n(self.items.len())); }
        Ok(t)
    }
}

fn n(v: usize) -> String { py::comma(v as i64) }
fn db(v: f64) -> String { format!("{v:.0}") }

/// 波形に出す音声（結合なら一覧の全部、そうでなければ選んでいる 1 件）と、いまの加工の設定
pub fn wave_source(w: &Win) -> (Vec<AudioInfo>, pc_base::Result<Effects>) {
    state(w, |s: &mut State| {
        let items = if s.form.join { s.items.iter().map(|x| x.1.info.clone()).collect() } else { s.selected().map(|i| i.info.clone()).into_iter().collect() };
        (items, s.form.effects())
    })
}

fn form(v: &Value) -> Form {
    let a = Args(v);
    Form { volume: a.str("volume"), level: a.i64("level"), gain: a.str("gain"), gate: a.bool("gate"), gate_db: a.str("gate_db"), trim_on: a.bool("trim_on"), trim: a.str("trim"),
        fade: a.bool("fade"), fade_in: a.str("fade_in"), fade_out: a.str("fade_out"), cut: a.bool("cut"), cut_start: a.str("cut_start"), cut_end: a.str("cut_end"),
        split: a.bool("split"), split_minutes: a.str("minutes"), join: a.bool("join"), channels: a.str("channels"), quiet: a.str("quiet"), format: a.str("format") }
}

fn collected(s: &State, c: &Collection) -> Value {
    let count = n(c.items.len());
    let length = clock(c.seconds());
    let mut summary = format!("加工する音声：{count}件・合計 {length}");
    if c.skipped > 0 { summary += &format!("／音声以外 {}件は対象外", n(c.skipped)); }
    let problems = c.issues.iter().filter(|i| i.level != SKIPPED).count();
    if problems > 0 { summary += &format!("／確認が必要 {}件（「対象外・エラーの一覧」で確認）", n(problems)); }
    let next = if c.items.is_empty() { "" } else { "加工と形式を選んで「加工して保存」を押してください。" };
    json!({"status": format!("音声を探し終わりました：{count}件（合計 {length}）。{next}"), "summary": summary, "items": s.rows(), "issues": c.issues.len()})
}

fn done(r: &BatchResult, issues: usize) -> Value {
    let (out, errors) = (&r.results, r.error_count());
    let text = if let (1, 0, Some(first), Some(last)) = (r.jobs, errors, out.first(), out.last()) {
        let place = if out.len() == 1 { py::disp(&first.output) } else {
            format!("{}（{}個に分けました：{} 〜 {}）", first.output.parent().map(py::disp).unwrap_or_default(), n(out.len()), py::name(&first.output), py::name(&last.output))
        };
        let mut t = format!("保存しました：{place}\n{}・長さ {}", first.effects, clock(out.iter().map(|o| o.seconds).sum()));
        if ["聞きやすく", "音量", "ノーマライズ"].iter().any(|k| first.effects.contains(k)) {
            t += &format!("・話し声の大きさ {} dB → {} dB", db(first.before_db), db(first.after_db));
        }
        let notes: BTreeSet<&str> = out.iter().flat_map(|o| &o.notes).map(String::as_str).collect();
        if !notes.is_empty() { t += &format!("（{}）", notes.into_iter().collect::<Vec<_>>().join("・")); }
        t
    } else {
        let mut t = format!("{}：{}件中 {}件を保存（ファイル {}個）", if r.cancelled { "中止しました" } else { "加工が終わりました" }, n(r.jobs), n(r.done_jobs()), n(out.len()));
        if errors > 0 { t += &format!("／エラー {}件（「対象外・エラーの一覧」と、なぜなぜ分析シートで確認できます）", n(errors)); }
        if let Some(p) = &r.report_path { t += &format!("\n結果の一覧：{}", py::disp(p)); }
        t
    };
    json!({"cancelled": r.cancelled, "issues": issues, "seconds": r.seconds, "ok": out.len(), "text": text,
        "error": if r.jobs == 1 { failure_text("加工できませんでした。", &r.issues) } else { Value::Null }})
}

fn sound(path: &Path) -> Option<String> { winsound::play(path).err().map(|e| format!("音を鳴らせませんでした。\n{e}")) }
fn pick_path(p: &Preview, which: &str) -> PathBuf { if which == "original" { p.original.clone() } else { p.processed.clone() } }

/// 窓が閉じた：音を止め、試しに聴くために作ったファイルを消す
pub fn closed(w: &Win) {
    lock(&w.cancel).set();
    winsound::stop();
    if let Some((_, p)) = state(w, |s: &mut State| s.preview.take()) {
        for f in [p.original, p.processed] { let _ = std::fs::remove_file(f); }
    }
}

pub fn call(app: &Arc<App>, w: &Arc<Win>, name: &str, a: &Args) -> Result<Value, String> {
    let custom = a.0["output"].as_str().filter(|s| !s.is_empty()).map(PathBuf::from);
    let busy = || !lock(&w.working).is_empty();
    Ok(match name {
        "audio.init" => json!({
            "can_play": winsound::is_available(),
            "channels": CHANNEL_CHOICES.iter().map(|c| [c.1, c.1]).collect::<Vec<_>>(), "trims": TRIM_CHOICES.iter().map(|c| [c.1, c.1]).collect::<Vec<_>>(),
            "gates": GATE_CHOICES.iter().map(|c| [c.1, c.1]).collect::<Vec<_>>(), "default_gate": GATE_CHOICES[1].1,
            "volumes": VOLUME_CHOICES, "default_volume": VOL_BOOST, "level_names": LEVEL_NAMES.iter().map(|x| x.1).collect::<Vec<_>>(), "default_level": DEFAULT_LEVEL,
            "formats": OUTPUT_CHOICES, "notes": OUTPUT_CHOICES.iter().map(|c| (c.0.to_string(), json!(format_note(c.0)))).collect::<serde_json::Map<_, _>>(),
            "output_note": format!("元のファイルは変えず「名前{SUFFIX}」（音量アップだけなら「名前{}」）で保存（上書きしません）。フォルダは元の構成のまま保存します。曲名などの情報は入りません。", pc_audio::boost::SUFFIX),
        }),
        "audio.pick_files" => {
            let mut e: Vec<String> = INPUT_EXTENSIONS.iter().map(|x| x.trim_start_matches('.').into()).collect();
            e.sort();
            paths_json(&app.host.pick_files(&w.label, "加工する音声を選択", &[("音声", e), ("すべてのファイル", vec!["*".into()])]))
        }
        "audio.pick_folder" => paths_json(&app.host.pick_folder(&w.label, "加工する音声のフォルダを選択", None).into_iter().collect::<Vec<_>>()),
        "audio.pick_output" => json!(app.host.pick_folder(&w.label, "保存先フォルダを選択", None).map(|p| py::disp(&p))),
        "audio.add" => {
            let (paths, how) = (a.paths("paths"), a.str("how"));
            plog_event!(log::Level::Info, LOGGER, json!({"type": "audio_sources", "how": how, "paths": paths_json(&paths)}), "加工する音声を指定（{}）: {} 件", how, paths.len());
            state(w, |s: &mut State| {
                if a.bool("fresh") { s.sources.clear(); }
                for p in paths { if !s.sources.contains(&p) { s.sources.push(p); } }
                json!(s.sources.len())
            })
        }
        "audio.clear" => {
            winsound::stop();
            state(w, |s: &mut State| { s.sources.clear(); s.items.clear(); s.issues.clear(); s.result.clear(); s.open = None; s.index = None; });
            Value::Null
        }
        "audio.collect" => {
            let (win, recursive, sources) = (w.clone(), a.bool("recursive"), state(w, |s: &mut State| s.sources.clone()));
            event_log::operation("音声を集める", SCREEN_AUDIO);
            app.work(w, "collect", Some("audio-collect"), batch::STAGE_COLLECT, "", LOGGER, move |_, cancel, progress, _| {
                let c = batch::collect_audio(&sources, recursive, cancel, Some(&|s, c, t, m| progress(s, c, t as f64, m)))?;
                Ok(state(&win, |s: &mut State| {
                    s.items = c.items.iter().map(|i| { s.next_key += 1; (s.next_key, i.clone()) }).collect();
                    (s.issues, s.index) = (c.issues.clone(), None);
                    s.result.clear();
                    collected(s, &c)
                }))
            });
            Value::Null
        }
        // 加工か、選んでいる音声が変わった（selected: 選び直しただけ、moved: 並べ替えただけ）
        "audio.changed" => {
            let (selected, moved) = (a.bool("selected"), a.bool("moved"));
            if !moved { winsound::stop(); }
            let (v, join) = state(w, |s: &mut State| {
                s.form = form(&a.0["form"]);
                s.index = usize::try_from(a.i64("index")).ok();
                let t = s.effects_text();
                (json!({"valid": t.is_ok(), "text": t.unwrap_or_else(|e| format!("⚠ {e}")), "preview": s.preview_text()}), s.form.join)
            });
            if (!selected && !moved) || (selected && !join) || (moved && join) { wave::refresh_for(app, w); }
            v
        }
        "audio.output" => state(w, |s: &mut State| json!(match s.sources.iter().find(|p| p.is_dir()) {
            Some(d) => format!("（フォルダを含むため、{} の中に「{}_日時」を作ります）", py::disp(d), batch::OUTPUT_PREFIX),
            None => "（元の音声と同じフォルダ）".into(),
        })),
        "audio.move" => state(w, |s: &mut State| {
            let (i, t) = (a.i64("index"), a.i64("index") + a.i64("step"));
            let ok = 0..s.items.len() as i64;
            if ok.contains(&i) && ok.contains(&t) && !busy() { s.items.swap(i as usize, t as usize); }
            s.rows()
        }),
        "audio.play" => {
            if busy() || !winsound::is_available() { return Ok(json!({})); }
            enum Next { Nothing, Warn(String), Make, Play(PathBuf) }
            let next = state(w, |s: &mut State| match (s.selected(), s.form.effects()) {
                (None, _) => Next::Nothing,
                (_, Err(e)) => Next::Warn(e.to_string()),
                _ => s.current_preview().map_or(Next::Make, |p| Next::Play(pick_path(p, &a.str("which")))),
            });
            match next {
                Next::Nothing => json!({}),
                Next::Warn(t) => json!({"warn": t}),
                Next::Make => { winsound::stop(); json!({"making": true}) } // 鳴っている試聴のファイルを作り直すので、先に止める
                Next::Play(p) => json!({"error": sound(&p)}),
            }
        }
        "audio.preview" => {
            let (win, which) = (w.clone(), a.str("which"));
            let Some((info, effects, key)) = state(w, |s: &mut State| s.selected().map(|i| (i.info.clone(), s.form.effects(), s.preview_key(i)))) else { return Err("音声がありません".into()) };
            let effects = effects.map_err(|e| e.to_string())?;
            event_log::operation("試しに聴く", SCREEN_AUDIO);
            app.work(w, "preview", Some("audio-preview"), "試しに聴く", "", LOGGER, move |_, cancel, progress, _| {
                let p = make_preview(&info, &effects, None, cancel, Some(&|part, text| progress("preview", part, 1.0, text)))?;
                let path = pick_path(&p, &which);
                let text = state(&win, |s: &mut State| { s.preview = Some((key, p)); s.preview_text() });
                Ok(json!({"text": text, "error": sound(&path)}))
            });
            Value::Null
        }
        "audio.stop" => { winsound::stop(); Value::Null }
        "audio.wave" => { wave::open(app, w); Value::Null }
        "audio.check" => {
            let (effects, count, dir, seconds) = state(w, |s: &mut State| (s.form.effects(), s.items.len(), custom.or_else(|| batch::default_output_dir(&s.sources, None)),
                s.items.iter().map(|i| i.1.info.seconds).sum::<f64>()));
            let effects = match effects { Ok(e) => e, Err(e) => return Ok(json!({"warn": e.to_string()})) };
            let text = (count > 1 || effects.join).then(|| {
                let place = dir.as_ref().map(|d| py::disp(d)).unwrap_or_else(|| "それぞれ元の音声と同じフォルダ".into());
                let what = if effects.join && count > 1 { format!("{}件を 1 つにつなぎます", n(count)) } else { format!("{}件（合計 {}）を加工します", n(count), clock(seconds)) };
                format!("{what}。\n\n加工：{}\n保存先：{place}\n元のファイルは変更しません。よろしいですか？", effects.describe().unwrap_or_default())
            });
            json!({"text": text, "output": dir.map(|d| py::disp(&d))})
        }
        "audio.start" => {
            winsound::stop();
            let (items, effects) = state(w, |s: &mut State| (s.items.iter().map(|i| i.1.clone()).collect::<Vec<_>>(), s.form.effects()));
            let effects = effects.map_err(|e| e.to_string())?;
            let (win, report) = (w.clone(), log::current_dir());
            event_log::operation("加工を始める", SCREEN_AUDIO);
            app.work(w, "audio", Some("audio"), batch::STAGE, "音声の加工全体が止まりました", LOGGER, move |_, cancel, progress, id| {
                let r = batch::process_many(&items, &effects, custom.as_deref(), cancel, Some(&|s, c, t, m| progress(s, c, t as f64, m)), report.as_deref(), id)?;
                Ok(state(&win, |s: &mut State| {
                    s.result = r.issues.clone();
                    s.open = r.results.last().map(|last| match &r.output_dir { Some(d) if d.exists() => (d.clone(), false), _ => (last.output.clone(), true) });
                    done(&r, s.all_issues().len())
                }))
            });
            Value::Null
        }
        "audio.cancel" => { app.cancelled(w, SCREEN_AUDIO); Value::Null }
        "audio.open_output" => {
            let Some((p, select)) = state(w, |s: &mut State| s.open.clone()) else { return Ok(Value::Null) };
            open_in_explorer(&p, select).err().map(|e| json!(format!("フォルダを開けませんでした。\n{}", describe_error(&e)))).unwrap_or(Value::Null)
        }
        "audio.issues" => { app.open_issues(&w.label, &state(w, |s: &mut State| s.all_issues())); Value::Null }
        _ => return Err(format!("知らない呼び出しです: {name}")),
    })
}
