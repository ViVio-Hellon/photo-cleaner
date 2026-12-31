//! 変換・修正（形式の変換・サイズ変更）の画面。

use std::path::PathBuf;
use std::sync::Arc;

use pc_base::diagnostics::CATALOG;
use pc_base::event_log::{self, SCREEN_CONVERT};
use pc_base::file_utils::{describe_error, format_size, open_in_explorer};
use pc_base::models::FileIssue;
use pc_base::{log, plog_event, py, PcError};
use pc_imaging::batch::{self, BatchOptions, BatchResult, Collection, SizeRule};
use pc_imaging::converter::{self, SourceInfo};
use pc_imaging::{geometry, wic};
use serde_json::{json, Value};

use crate::{paths_json, state, App, Args, Win};

const LOGGER: &str = "gui.convert_window";

#[derive(Default)]
struct State { sources: Vec<PathBuf>, collection: Option<Arc<Collection>>, info: Option<SourceInfo>, result: Vec<FileIssue>, open: Option<(PathBuf, bool)> }

impl State {
    fn issues(&self) -> Vec<FileIssue> { self.collection.iter().flat_map(|c| &c.issues).chain(&self.result).cloned().collect() }
}

fn n(v: impl Into<i128>) -> String { py::comma(v) }

/// 数字だけの欄（全角の数字も読む）。数字でなければ None
pub fn number(text: &str) -> Option<i64> {
    let t = text.trim();
    if t.is_empty() { return None; }
    t.chars().try_fold(0i64, |v, c| {
        let d = c.to_digit(10).or_else(|| ('０'..='９').contains(&c).then(|| c as u32 - '０' as u32))?;
        Some((v * 10 + d as i64).min(1_000_000_000))
    })
}

fn rule_json(r: &SizeRule) -> Value { json!({"ratio": r.ratio.map(|r| [r.0, r.1]), "width": r.width, "height": r.height, "fit": r.fit}) }
fn rule_from(v: &Value) -> Option<SizeRule> {
    v.is_object().then(|| SizeRule { ratio: v["ratio"].as_array().map(|r| (r[0].as_i64().unwrap_or(1), r[1].as_i64().unwrap_or(1))), width: v["width"].as_i64(), height: v["height"].as_i64(), fit: v["fit"].as_str().unwrap_or("crop").into() })
}

/// 幅・高さのもう片方と、「出来上がり」の文、変換に使う大きさの決まり
fn size(info: Option<&SourceInfo>, a: &Args) -> Value {
    let source = info.map(|i| (i.width, i.height));
    let (count, last) = (a.i64("count"), a.str("last"));
    let ratio = if a.bool("free") { geometry::parse_ratio(&a.str("ratio")).map(Some) } else { Ok(geometry::ASPECT_RATIOS.iter().find(|r| r.0 == a.str("ratio")).and_then(|r| r.1)) };
    let by_width = last != "height";
    let typed = number(&a.str(if by_width { "width" } else { "height" }));
    let (mut width, mut height) = (Value::Null, Value::Null);
    if let (true, Ok(r), Some(v)) = (a.bool("fill"), &ratio, typed) {
        if r.is_some() || source.is_some() {
            if let Ok((w, h)) = geometry::size_from_ratio(*r, source.unwrap_or((1, 1)), by_width.then_some(v), (!by_width).then_some(v)) {
                if by_width { height = json!(h.to_string()); } else { width = json!(w.to_string()); }
            }
        }
    }
    let example = source.unwrap_or((1000, 1000));
    let made = (|| -> Result<Option<(SizeRule, (i64, i64))>, PcError> {
        if !a.bool("resize") { return Ok(None); }
        let ratio = ratio?;
        let v = typed.filter(|v| *v >= 1).ok_or_else(|| PcError::value("幅か高さを 1 以上の整数で入力してください"))?;
        let rule = SizeRule { ratio, width: by_width.then_some(v), height: (!by_width).then_some(v), fit: a.str("fit") };
        let target = rule.target(example)?; // 大きさが範囲内かを確かめる
        Ok(Some((rule, target)))
    })();
    let (text, rule) = match made {
        Err(e) => (format!("⚠ {e}"), Value::Null),
        Ok(None) => ("出来上がり：元の大きさのまま".into(), Value::Null),
        Ok(Some((rule, t))) => {
            let mut s;
            if rule.ratio.is_none() && count > 1 {
                let fixed = match (rule.width, rule.height) { (Some(w), _) => format!("幅{}px", n(w)), (_, h) => format!("高さ{}px", n(h.unwrap_or(0))) };
                s = format!("出来上がり：{fixed}（もう片方は画像ごとの元の比率で決まります）");
                if source.is_some() { s += &format!("　選んでいる画像なら {}×{}px", n(t.0), n(t.1)); }
            } else {
                s = format!("出来上がり：{}×{}px", n(t.0), n(t.1));
                if let Some(src) = source {
                    match geometry::plan(src, Some(t), &rule.fit) {
                        Ok(p) if p.needs_crop() => s += &format!("（選んでいる画像は{}×{}の範囲を使います）", n(p.crop.2 as i64), n(p.crop.3 as i64)),
                        Ok(p) if p.needs_pad() => s += &format!("（選んでいる画像は{}×{}、残りは白い余白）", n(p.scaled.0 as i64), n(p.scaled.1 as i64)),
                        Ok(_) => {}
                        Err(e) => return json!({"width": width, "height": height, "text": format!("⚠ {e}"), "rule": rule_json(&rule)}),
                    }
                    if t.0 > src.0 as i64 || t.1 > src.1 as i64 { s += "　※元より大きくするとぼやけます"; }
                }
            }
            (s, rule_json(&rule))
        }
    };
    json!({"width": width, "height": height, "text": text, "rule": rule})
}

/// 1 枚だけのときに出す、エラーの窓の文
pub fn failure_text(head: &str, issues: &[FileIssue]) -> Value {
    let Some(i) = issues.iter().find(|i| i.is_error()) else { return Value::Null };
    let title = CATALOG.iter().find(|c| c.0 == i.code).map(|c| c.1).unwrap_or("");
    let whys = i.whys.iter().take(3).enumerate().map(|(k, w)| format!("なぜ{}：{w}", k + 1)).collect::<Vec<_>>().join("\n");
    json!(format!("{head}\n\n[{}] {title}\n{whys}\n\n対処：{}\n\n{}\n実行ID：{}", i.code, i.remedy, i.number_text(), i.run_id))
}

fn done(r: &BatchResult, issues: usize) -> Value {
    let (ok, errors) = (r.results.len(), r.error_count());
    let text = if let (1, [x]) = (r.total, &r.results[..]) {
        let notes = if x.notes.is_empty() { String::new() } else { format!("（{}）", x.notes.join("・")) };
        format!("保存しました：{}　{}×{}px・{}{notes}", py::disp(&x.output), n(x.width as i64), n(x.height as i64), format_size(x.size_bytes as f64))
    } else {
        let mut t = format!("{}：{}枚中 {}枚を保存", if r.cancelled { "中止しました" } else { "変換が終わりました" }, n(r.total as i64), n(ok as i64));
        if errors > 0 { t += &format!("／エラー {}件（「対象外・エラーの一覧」と、なぜなぜ分析シートで確認できます）", n(errors as i64)); }
        if let Some(p) = &r.report_path { t += &format!("\n変換結果の一覧：{}", py::disp(p)); }
        t
    };
    json!({"cancelled": r.cancelled, "issues": issues, "seconds": r.seconds, "ok": ok, "text": text, "error": if r.total == 1 { failure_text("変換できませんでした。", &r.issues) } else { Value::Null }})
}

pub fn call(app: &Arc<App>, w: &Arc<Win>, name: &str, a: &Args) -> Result<Value, String> {
    let custom = a.0["output"].as_str().filter(|s| !s.is_empty()).map(PathBuf::from);
    Ok(match name {
        "convert.init" => json!({"formats": converter::OUTPUT_FORMATS.iter().map(|f| [f.0, f.1]).collect::<Vec<_>>(), "ratios": geometry::ASPECT_RATIOS.iter().map(|r| r.0).collect::<Vec<_>>(), "wic": wic::is_available()}),
        "convert.pick_files" => {
            let mut e: Vec<String> = converter::INPUT_EXTENSIONS.iter().map(|x| x.trim_start_matches('.').into()).collect();
            e.sort();
            paths_json(&app.host.pick_files(&w.label, "変換する画像を選択", &[("画像", e), ("すべてのファイル", vec!["*".into()])]))
        }
        "convert.pick_folder" => paths_json(&app.host.pick_folder(&w.label, "変換する画像のフォルダを選択", None).into_iter().collect::<Vec<_>>()),
        "convert.pick_output" => json!(app.host.pick_folder(&w.label, "保存先フォルダを選択", None).map(|p| py::disp(&p))),
        "convert.add" => {
            let (paths, how) = (a.paths("paths"), a.str("how"));
            plog_event!(log::Level::Info, LOGGER, json!({"type": "convert_sources", "how": how, "paths": paths_json(&paths)}), "変換する画像を指定（{}）: {} 件", how, paths.len());
            state(w, |s: &mut State| {
                if a.bool("fresh") { s.sources.clear(); }
                for p in paths { if !s.sources.contains(&p) { s.sources.push(p); } }
                json!(s.sources.len())
            })
        }
        "convert.clear" => { state(w, |s: &mut State| *s = State::default()); Value::Null }
        "convert.collect" => {
            let (win, recursive, sources) = (w.clone(), a.bool("recursive"), state(w, |s: &mut State| s.sources.clone()));
            event_log::operation("画像を集める", SCREEN_CONVERT);
            app.work(w, "collect", Some("convert-collect"), "変換", "変換全体が止まりました", LOGGER, move |_, cancel, progress, _| {
                let c = batch::collect_images(&sources, recursive, Some(cancel), Some(&mut |s, c, t, m| progress(s, c, t as f64, m)))?;
                let names: Vec<String> = c.items.iter().map(|i| py::disp(i.root.parent().and_then(|p| i.path.strip_prefix(p).ok()).unwrap_or(&i.path))).collect();
                let v = json!({"names": names, "issues": c.issues.len(), "skipped": c.skipped, "problems": c.issues.iter().filter(|i| i.level != pc_base::models::SKIPPED).count(),
                    "folders": c.folders, "files": sources.iter().filter(|s| !s.is_dir()).count()});
                state(&win, |s: &mut State| { s.collection = Some(Arc::new(c)); s.result.clear(); });
                Ok(v)
            });
            Value::Null
        }
        "convert.select" => {
            let item = state(w, |s: &mut State| s.collection.as_ref().and_then(|c| usize::try_from(a.i64("index")).ok().and_then(|i| c.items.get(i).cloned())));
            let Some(item) = item else { state(w, |s: &mut State| s.info = None); return Ok(Value::Null) };
            let (path, name) = (py::disp(&item.path), py::name(&item.path));
            match converter::probe(&item.path) {
                Err(e) => { state(w, |s: &mut State| s.info = None); json!({"path": path, "lines": [name, format!("大きさを読み取れません（{}）", describe_error(&e))], "width": null}) }
                Ok(i) => {
                    let lines = [name, format!("{}　{}×{}px{}", i.format_name(), n(i.width as i64), n(i.height as i64), if i.orientation > 1 { "（向きを補正した大きさ）" } else { "" }),
                        format_size(i.file_size as f64), format!("フォルダ：{}", item.path.parent().map(py::disp).unwrap_or_default())];
                    let v = json!({"path": path, "lines": lines, "width": i.width.to_string()});
                    state(w, |s: &mut State| s.info = Some(i));
                    v
                }
            }
        }
        "convert.size" => { let info = state(w, |s: &mut State| s.info.clone()); size(info.as_ref(), a) }
        "convert.output" => state(w, |s: &mut State| json!(match s.sources.iter().find(|p| p.is_dir()) {
            Some(d) => format!("（フォルダを含むため、{} の中に「{}_日時」を作ります）", py::disp(d), batch::OUTPUT_PREFIX),
            None => "（元の画像と同じフォルダ）".into(),
        })),
        "convert.where" => {
            let p = custom.or_else(|| state(w, |s: &mut State| batch::default_output_dir(&s.sources, chrono::Local::now())));
            json!({"text": p.as_ref().map(|p| py::disp(p)).unwrap_or_else(|| "それぞれ元の画像と同じフォルダ".into()), "path": p.map(|p| py::disp(&p))})
        }
        "convert.start" => {
            let (collection, sources) = state(w, |s: &mut State| (s.collection.clone(), s.sources.clone()));
            let Some(c) = collection else { return Err("画像がありません".into()) };
            let mut o = BatchOptions::new(&a.str("format"));
            (o.quality, o.size_rule, o.report_dir) = (a.i64("quality"), rule_from(&a.0["rule"]), log::current_dir());
            o.output_dir = custom.or_else(|| batch::default_output_dir(&sources, chrono::Local::now()));
            let win = w.clone();
            event_log::operation("変換を始める", SCREEN_CONVERT);
            app.work(w, "convert", Some("convert"), "変換", "変換全体が止まりました", LOGGER, move |_, cancel, progress, id| {
                o.run_id = id.into();
                let r = batch::convert_many(&c.items, &o, Some(cancel), Some(&mut |s, c, t, m| progress(s, c, t as f64, m)));
                Ok(state(&win, |s: &mut State| {
                    s.result = r.issues.clone();
                    s.open = r.results.last().map(|last| match &r.output_dir { Some(d) if d.exists() => (d.clone(), false), _ => (last.output.clone(), true) });
                    done(&r, s.issues().len())
                }))
            });
            Value::Null
        }
        "convert.cancel" => { app.cancelled(w, SCREEN_CONVERT); Value::Null }
        "convert.open_output" => {
            let Some((p, select)) = state(w, |s: &mut State| s.open.clone()) else { return Ok(Value::Null) };
            open_in_explorer(&p, select).err().map(|e| json!(format!("フォルダを開けませんでした。\n{}", describe_error(&e)))).unwrap_or(Value::Null)
        }
        "convert.issues" => { app.open_issues(&w.label, &state(w, |s: &mut State| s.issues())); Value::Null }
        _ => return Err(format!("知らない呼び出しです: {name}")),
    })
}
