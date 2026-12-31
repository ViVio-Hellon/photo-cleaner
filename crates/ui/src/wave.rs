//! 波形（編集前・編集後）の窓。音声の加工の画面（owner）の、音声と加工の設定を映す。

use std::path::PathBuf;
use std::sync::Arc;
use std::time::{Duration, Instant};

use pc_audio::boost::AudioInfo;
use pc_audio::effects::*;
use pc_audio::view::{self, View};
use pc_audio::waveform::{self as wf, Waveform};
use pc_audio::winsound;
use pc_base::errors::Kind;
use pc_base::event_log::{self, SCREEN_AUDIO};
use pc_base::file_utils::describe_error;
use pc_base::{log, plog, py, Cancel, PcError};
use serde_json::{json, Value};

use crate::{audio, lock, state, App, Args, Win};

const LOGGER: &str = "gui.waveform_window";
const REPLAN_DELAY: Duration = Duration::from_millis(250);

#[derive(Clone, PartialEq)]
struct Key { paths: Vec<PathBuf>, mode: String, rate: u32, channels: u32, rates: Vec<Option<u32>> }
#[derive(Clone)]
struct Playing { processed: bool, start: i64, began: Instant, length: f64 }

#[derive(Default)]
struct State {
    /// 古い計算の結果を捨てるための番号
    generation: u64,
    replan: u64,
    play: u64,
    cancel: Cancel,
    key: Option<Key>,
    items: Vec<AudioInfo>,
    rates: Vec<Option<u32>>,
    stats: Option<Arc<Stats>>,
    wave: Option<Arc<Waveform>>,
    plan: Option<Arc<Plan>>,
    effects: Option<Effects>,
    message: String,
    view: View,
    cursor: Option<i64>,
    playing: Option<Playing>,
}

impl State {
    fn blocks(&self) -> i64 { self.stats.as_ref().map_or(0, |s| s.peaks.len() as i64) }
    fn block_seconds(&self) -> f64 { self.wave.as_ref().map(|w| w.block_seconds).or(self.stats.as_ref().map(|s| s.block_seconds())).unwrap_or(0.005) }
    fn drop_wave(&mut self) { (self.stats, self.wave) = (None, None); }
}

fn none() -> Effects { Effects { volume: VOL_NONE.into(), ..Default::default() } }
/// 入力の誤りはそのままの文、それ以外は理由の文にする
fn reason(e: &PcError) -> String { if e.kind == Kind::Value { e.to_string() } else { describe_error(e) } }
fn label_of(owner: &str) -> String { format!("wave-{owner}") }

fn tell(app: &App, w: &Win, text: &str) { app.emit(&w.label, "info", json!(text)); }
fn redraw(app: &App, w: &Win) { app.emit(&w.label, "redraw", Value::Null); }
fn status(app: &App, w: &Win, text: &str) { app.emit(&w.label, "play", json!(text)); }

fn spawn(name: &str, f: impl FnOnce() + Send + 'static) {
    let _ = std::thread::Builder::new().name(format!("photo-cleaner-audio-{name}")).spawn(f);
}

pub fn open(app: &Arc<App>, owner: &Arc<Win>) {
    let label = label_of(&owner.label);
    if app.win(&label).is_some() {
        app.host.focus(&label);
        return refresh_for(app, owner);
    }
    event_log::operation("波形を見る", SCREEN_AUDIO);
    app.open(&label, "wave", "波形（編集前・編集後）", (1240.0, 780.0), (900.0, 680.0), true, Some(&owner.label), json!({"owner": owner.label}), Box::<State>::default());
}

/// 音声の加工の画面で、音声か加工が変わった
pub fn refresh_for(app: &Arc<App>, owner: &Win) {
    if let Some(w) = app.win(&label_of(&owner.label)) { refresh(app, &w); }
}

fn refresh(app: &Arc<App>, w: &Arc<Win>) {
    let Some(owner) = w.params["owner"].as_str().and_then(|o| app.win(o)) else { return };
    let (items, effects) = audio::wave_source(&owner);
    let (effects, message) = match effects { Ok(e) => (Some(e), String::new()), Err(e) => (None, format!("⚠ {e}")) };
    if items.is_empty() {
        state(w, |s: &mut State| { s.message = message; s.drop_wave(); s.key = None; });
        tell(app, w, "音声の加工の画面で、一覧から音声を選んでください。");
        return redraw(app, w);
    }
    let base = effects.clone().unwrap_or_else(none);
    let settled = match decide(&items, &base) {
        Ok(s) => s,
        Err(e) => {
            state(w, |s: &mut State| { s.message = message; s.drop_wave(); });
            tell(app, w, &format!("波形を作れません：{}", describe_error(&e)));
            return redraw(app, w);
        }
    };
    let key = Key { paths: items.iter().map(|i| i.path.clone()).collect(), mode: base.channels.clone(), rate: settled.rate, channels: settled.channels, rates: settled.rates.clone() };
    let title = format!("波形（編集前・編集後） - {}{}", py::name(&items[0].path), if items.len() > 1 { format!(" ほか {} 件（結合）", items.len() - 1) } else { String::new() });
    enum Next { Keep, Load, Replan }
    let next = state(w, |s: &mut State| {
        s.message = message.clone();
        (s.items, s.rates) = (items.clone(), settled.rates);
        if effects.is_some() { s.effects = effects; } else if s.stats.is_some() && s.key.as_ref() == Some(&key) { return Next::Keep; }
        if s.key.as_ref() == Some(&key) { return Next::Replan; }
        s.key = Some(key.clone());
        s.drop_wave();
        (s.plan, s.cursor) = (None, None);
        Next::Load
    });
    if matches!(next, Next::Keep) {
        return tell(app, w, &format!("{message}（いまの入力では描けないため、前の加工のまま表示しています）"));
    }
    *lock(&w.title) = title.clone();
    app.host.set_title(&w.label, &title);
    match next {
        Next::Load => { stop(w); load(app, w, items, base, key); }
        _ => schedule(app, w),
    }
}

fn load(app: &Arc<App>, w: &Arc<Win>, items: Vec<AudioInfo>, base: Effects, key: Key) {
    let cancel = Cancel::new();
    let generation = state(w, |s: &mut State| {
        s.cancel.set();
        s.cancel = cancel.clone();
        s.generation += 1;
        s.generation
    });
    tell(app, w, "波形を作っています…（音声を最初から最後まで読みます）");
    redraw(app, w);
    let (app, w) = (app.clone(), w.clone());
    spawn("waveform", move || {
        let current = || state(&w, |s: &mut State| s.generation == generation);
        let last = std::cell::Cell::new(Instant::now() - Duration::from_secs(1));
        let step = |part: f64, text: &str| if last.get().elapsed().as_millis() >= 100 && current() {
            last.set(Instant::now());
            tell(&app, &w, &view::loading_text(part, text));
        };
        match measure(&items, &base, &cancel, Some(&step), 1.0) {
            Ok(m) => {
                let ok = state(&w, |s: &mut State| {
                    let ok = s.generation == generation && s.key.as_ref() == Some(&key);
                    if ok { s.view = (0, m.stats.peaks.len() as i64); s.stats = Some(Arc::new(m.stats)); }
                    ok
                });
                if ok { app.emit(&w.label, "loaded", Value::Null); replan(&app, &w); }
            }
            Err(e) if e.is_cancelled() => {}
            Err(e) => {
                plog!(log::Level::Warning, LOGGER, "波形を作れませんでした: {}", e);
                if current() { tell(&app, &w, &format!("波形を作れませんでした：{}", describe_error(&e))); }
            }
        }
    });
}

/// 続けて変わるあいだは待ち、落ち着いてから計画を作り直す
fn schedule(app: &Arc<App>, w: &Arc<Win>) {
    let n = state(w, |s: &mut State| { s.replan += 1; s.replan });
    let (app, w) = (app.clone(), w.clone());
    spawn("waveplan", move || {
        std::thread::sleep(REPLAN_DELAY);
        if state(&w, |s: &mut State| s.replan == n) { replan(&app, &w); }
    });
}

fn replan(app: &App, w: &Win) {
    let Some((generation, stats, effects)) = state(w, |s: &mut State| {
        let stats = s.stats.clone()?;
        s.generation += 1;
        s.message.clear();
        Some((s.generation, stats, s.effects.clone().unwrap_or_else(none)))
    }) else { return };
    let made = make_plan(&stats.peaks, &stats.squares, &stats.frames, stats.rate, &effects).and_then(|plan| {
        let wave = wf::build(&stats, &plan);
        Ok((view::info_text(&wave, &plan, &effects, "")?, wave, plan))
    });
    let text = state(w, |s: &mut State| {
        if s.generation != generation { return None; }
        Some(match made {
            Ok((text, wave, plan)) => { (s.wave, s.plan) = (Some(Arc::new(wave)), Some(Arc::new(plan))); text }
            Err(e) => {
                if e.kind != Kind::Value { plog!(log::Level::Warning, LOGGER, "波形の計画を作れませんでした: {}", e); }
                s.wave = None;
                s.message = format!("⚠ {}", reason(&e));
                s.message.clone()
            }
        })
    });
    if let Some(t) = text { tell(app, w, &t); redraw(app, w); }
}

fn stop(w: &Win) {
    state(w, |s: &mut State| { s.play += 1; s.playing = None; });
    winsound::stop();
}

fn play(app: &Arc<App>, w: &Arc<Win>, processed: bool, seconds: f64) {
    if !winsound::is_available() { return; }
    stop(w);
    let Some((items, rates, stats, plan, wave, mode, cursor, v, cancel, generation, number)) = state(w, |s: &mut State| {
        let (stats, plan) = (s.stats.clone()?, s.plan.clone()?);
        let wave = s.wave.clone()?;
        Some((s.items.clone(), s.rates.clone(), stats, plan, wave, s.effects.clone().unwrap_or_else(none).channels, s.cursor, s.view, s.cancel.clone(), s.generation, s.play))
    }) else { return };
    status(app, w, "再生の準備をしています…");
    let (app, w) = (app.clone(), w.clone());
    spawn("clip", move || {
        let current = |s: &State| s.generation == generation && s.play == number;
        let made = view::prepare_clip(&items, &rates, &stats, &plan, &wave, &mode, cursor, v, seconds, processed, &view::clip_path(), &cancel);
        if !state(&w, |s: &mut State| current(s)) { return; }
        match made {
            Err(e) if e.is_cancelled() => {}
            Err(e) => status(&app, &w, &format!("再生できませんでした：{}", reason(&e))),
            Ok((path, start, length)) => match winsound::play(&path) {
                Err(e) => status(&app, &w, &format!("音を鳴らせませんでした：{e}")),
                Ok(()) => {
                    let bs = state(&w, |s: &mut State| { s.playing = Some(Playing { processed, start, began: Instant::now(), length }); s.block_seconds() });
                    status(&app, &w, &format!("{}を {} から {} 再生しています", if processed { "編集後" } else { "編集前" }, format_time(start as f64 * bs), format_time(length)));
                    app.emit(&w.label, "playing", Value::Null);
                }
            },
        }
    });
}

fn heads(s: &State, w: i64) -> Value {
    let Some(wave) = &s.wave else { return json!([null, null]) };
    let at = s.playing.as_ref().and_then(|p| view::play_position(wave, p.processed, p.start, p.length, p.began.elapsed().as_secs_f64()));
    let (a, b) = view::playhead(wave, at, s.cursor, s.view, w);
    json!([a, b])
}

/// 描くものを全部まとめる（w・h は絵の大きさ。目盛りを除く）
fn draw(s: &State, w: i64, h: i64, scale: &str) -> Value {
    let (a, b) = s.view;
    let bs = s.block_seconds();
    let bars = |p: &[i32], q: &[f64], a, b| json!(view::bars(p, q, a, b, w, h, scale));
    let before = match &s.stats {
        None => json!({"note": if s.key.is_some() { "波形を作っています…" } else { "音声を選んでください" }}),
        Some(st) => {
            let mut v = json!({"bars": bars(&st.peaks, &st.squares, a, b), "ruler": view::ruler(a as f64 * bs, (b - a) as f64 * bs, w)});
            if let Some(wave) = &s.wave {
                v["removed"] = json!(view::removed_runs(wave, s.view, w));
                v["quiet"] = quiet(wave.quiet_db, h, scale);
                v["curve"] = json!(view::gain_curve(wave, s.view, w, h));
                v["cuts"] = json!(s.effects.as_ref().map(|e| view::cut_marks(wave, e, s.view, w)).unwrap_or_default());
            }
            v
        }
    };
    let after = match &s.wave {
        None => json!({"note": if !s.message.is_empty() { &s.message } else if s.stats.is_some() { "加工した結果を計算しています…" } else { "" }}),
        Some(wave) => {
            let (j0, j1) = wave.after_range(a, b);
            if j1 <= j0 { json!({"note": "（この範囲は、加工すると残りません）", "ruler": []}) } else {
                json!({"bars": bars(&wave.after_peaks, &wave.after_squares, j0, j1), "ceiling": view::hline(-1.0, h, scale), "splits": view::split_marks(wave, s.view, w),
                    "ruler": view::ruler(j0 as f64 * bs, (j1 - j0) as f64 * bs, w)})
            }
        }
    };
    json!({"before": before, "after": after, "view": [a, b], "blocks": s.blocks(), "heads": heads(s, w), "ready": winsound::is_available() && s.plan.is_some() && s.stats.is_some()})
}
fn quiet(db: f64, h: i64, scale: &str) -> Value { json!({"db": db, "lines": view::hline(db, h, scale), "text": format!("無音とみなす大きさ {db:.0} dB")}) }

/// 窓が閉じた：音を止め、再生のために作ったファイルを消す
pub fn closed(w: &Win) {
    stop(w);
    let _ = std::fs::remove_file(view::clip_path());
    state(w, |s: &mut State| { s.cancel.set(); s.generation += 1; s.replan += 1; });
}

pub fn call(app: &Arc<App>, w: &Arc<Win>, name: &str, a: &Args) -> Result<Value, String> {
    let owner = w.params["owner"].as_str().unwrap_or("").to_string();
    let (width, height, scale, x) = (a.i64("w").max(50), a.i64("h").max(60), a.str("scale"), a.f64("x"));
    Ok(match name {
        "wave.init" => json!({"can_play": winsound::is_available(), "lengths": view::PLAY_LENGTHS.iter().map(|l| [l.0, l.0]).collect::<Vec<_>>()}),
        "wave.refresh" => { refresh(app, w); Value::Null }
        "wave.draw" => state(w, |s: &mut State| draw(s, width, height, &scale)),
        "wave.all" => state(w, |s: &mut State| { s.view = (0, s.blocks()); Value::Null }),
        "wave.zoom" => state(w, |s: &mut State| {
            if s.stats.is_some() { s.view = view::zoom(s.blocks(), s.view, a.f64("factor"), a.0["x"].as_f64().map(|x| x as i64), width, view::min_blocks(s.wave.as_deref())); }
            Value::Null
        }),
        "wave.scroll" => state(w, |s: &mut State| { if s.stats.is_some() { s.view = view::scroll_to(s.blocks(), s.view, a.f64("to")); } Value::Null }),
        // 押した所：無音の線をつかんだか、範囲を選び始めたか
        "wave.press" => state(w, |s: &mut State| match &s.wave {
            Some(wave) if view::grabs_quiet_line(wave, a.f64("y"), height, &scale) => json!({"mode": "quiet"}),
            _ => json!({"mode": "select", "block": view::block_at(s.view, width, x)}),
        }),
        "wave.quiet" => { let db = view::drag_quiet(a.f64("y"), height, &scale); json!({"quiet": quiet(db, height, &scale), "text": format!("無音とみなす大きさ：{db:.0} dB（離すと加工に使います）")}) }
        "wave.select" => state(w, |s: &mut State| {
            let (from, k) = (a.i64("from"), view::block_at(s.view, width, x));
            let r = (from.min(k), from.max(k));
            json!({"range": [r.0, r.1], "x": [view::x_of(s.view, width, r.0 as f64), view::x_of(s.view, width, r.1 as f64)], "text": view::selection_text(r, s.block_seconds())})
        }),
        "wave.cursor" => state(w, |s: &mut State| {
            let k = a.i64("block");
            s.cursor = Some(k);
            json!(format!("再生位置：{}（編集前）", format_time(k as f64 * s.block_seconds())))
        }),
        "wave.after_click" => state(w, |s: &mut State| match s.wave.as_ref().and_then(|wave| view::after_click(wave, s.view, width, x)) {
            Some((k, text)) => { s.cursor = Some(k); json!(text) }
            None => Value::Null,
        }),
        "wave.hover" => state(w, |s: &mut State| json!(s.stats.as_ref().map(|st| view::hover_text(st, s.wave.as_deref(), s.view, width, x)))),
        "wave.use_quiet" => { app.emit(&owner, "quiet", json!(a.0["db"].as_f64().map(|v| format!("{v:.0}")).unwrap_or_default())); Value::Null }
        "wave.use_cut" => {
            let bs = state(w, |s: &mut State| s.block_seconds());
            app.emit(&owner, "cut", json!([format_time(a.i64("from") as f64 * bs), format_time(a.i64("to") as f64 * bs)]));
            Value::Null
        }
        "wave.play" => { play(app, w, a.bool("processed"), view::play_length(&a.str("length"))); Value::Null }
        "wave.stop" => { stop(w); Value::Null }
        // 鳴っているあいだの青い線
        "wave.tick" => state(w, |s: &mut State| {
            let over = s.playing.as_ref().is_some_and(|p| p.began.elapsed().as_secs_f64() > p.length);
            if over { s.playing = None; }
            json!({"heads": heads(s, width), "playing": s.playing.is_some(), "over": over})
        }),
        _ => return Err(format!("知らない呼び出しです: {name}")),
    })
}
