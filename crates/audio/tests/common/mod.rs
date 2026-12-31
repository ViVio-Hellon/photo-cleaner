//! 指示（JSON 1 行）を 1 つ実行して、答え（JSON）を返す。compat/audio_jobs.py と同じ形にする。
//! 見本の試験（tests/golden.rs）と、Python との直の比べ（examples/audio_compare.rs）で使う。

use std::path::{Path, PathBuf};

use pc_audio::effects::{self as fx, Effects};
use pc_audio::{batch, boost, form, mf, pcm, pynum, view, wav, waveform as wf, winsound};
use pc_base::errors::{Cancel, Result};
use pc_base::file_utils::sha256_bytes;
use pc_base::py;
use serde_json::{json, Value};

fn bits(v: f64) -> String { if v.is_nan() { "nan".into() } else { format!("{:016x}", v.to_bits()) } }
/// 小数の並び（"f:" 付き。C の関数の最後の桁は Windows と Linux で違うので、見本の試験では Windows のとき比べない）
fn floats(v: &[f64]) -> String { format!("f:{}", digest(v.iter().map(|x| if x.is_nan() { f64::NAN.abs() } else { *x }.to_bits()))) }
fn ints<T: Copy + Into<i64>>(v: &[T]) -> String { digest(v.iter().map(|&x| x.into() as u64)) }
fn digest(v: impl Iterator<Item = u64>) -> String { sha256_bytes(&v.flat_map(u64::to_le_bytes).collect::<Vec<u8>>()) }
fn hex(v: &[u8]) -> String { v.iter().map(|b| format!("{b:02x}")).collect() }
fn unhex(s: &str) -> Vec<u8> { (0..s.len() / 2).map(|i| u8::from_str_radix(&s[2 * i..2 * i + 2], 16).unwrap()).collect() }

struct Job<'a>(&'a Value);
impl<'a> Job<'a> {
    fn s(&self, k: &str) -> &'a str { self.0[k].as_str().unwrap_or("") }
    fn i(&self, k: &str) -> i64 { self.0[k].as_i64().unwrap_or(0) }
    fn b(&self, k: &str) -> bool { self.0[k].as_bool().unwrap_or(false) }
    fn f(&self, k: &str) -> f64 { self.opt(k).unwrap_or(0.0) }
    /// 数（JSON の数か、16 進のビット）
    fn opt(&self, k: &str) -> Option<f64> { number(&self.0[k]) }
    fn list(&self, k: &str) -> &'a [Value] { self.0[k].as_array().map(Vec::as_slice).unwrap_or(&[]) }
    fn data(&self) -> Vec<u8> { unhex(self.s("data")) }
    fn effects(&self) -> Effects {
        let (j, d) = (Job(&self.0["fx"]), Effects::default());
        let text = |k: &str, d: &str| j.0[k].as_str().unwrap_or(d).to_string();
        Effects { volume: text("volume", &d.volume), level: j.0["level"].as_i64().unwrap_or(d.level), gain_db: j.opt("gain_db").unwrap_or(d.gain_db),
            gate: j.b("gate"), gate_db: j.opt("gate_db").unwrap_or(d.gate_db), trim: text("trim", ""), fade_in: j.f("fade_in"), fade_out: j.f("fade_out"),
            cut_start: j.opt("cut_start"), cut_end: j.opt("cut_end"), split_minutes: j.f("split_minutes"), join: j.b("join"),
            channels: text("channels", &d.channels), output: text("output", &d.output), quiet_db: j.opt("quiet_db") }
    }
}
fn number(v: &Value) -> Option<f64> {
    match v { Value::String(s) if s == "nan" => Some(f64::NAN), Value::String(s) => Some(f64::from_bits(u64::from_str_radix(s, 16).unwrap())), v => v.as_f64() }
}

/// base は相対パスの基準（見本の入力の場所）、work は書き出してよいフォルダ
pub fn run(job: &Value, base: &Path, work: &Path) -> Value {
    match answer(&Job(job), base, work) {
        Ok(v) => v,
        Err(e) => json!({"err": [e.type_name(), e.message.replace(&py::disp(base), "<BASE>").replace(&py::disp(work), "<WORK>")]}),
    }
}

/// ファイルの中身。M4A は、入れ物に入っている作成日時を 0 にしてから比べる
fn sha(path: &Path) -> String {
    fn hide_dates(d: &mut [u8]) {
        let mut at = 0;
        while at + 8 <= d.len() {
            let size = u32::from_be_bytes(d[at..at + 4].try_into().unwrap()) as usize;
            let end = if size < 8 { d.len() } else { d.len().min(at + size) };
            let body = at + 8;
            match &d[at + 4..body] {
                b"moov" | b"trak" | b"mdia" => hide_dates(&mut d[body..end]),
                b"mvhd" | b"tkhd" | b"mdhd" if end > body + 20 => {
                    let n = if d[body] == 1 { 16 } else { 8 };
                    d[body + 4..body + 4 + n].fill(0);
                }
                _ => {}
            }
            at = end;
        }
    }
    let mut d = std::fs::read(path).unwrap();
    if py::suffix(path) == ".m4a" {
        hide_dates(&mut d);
    }
    sha256_bytes(&d)
}

/// パスの区切りは / にそろえる
fn show(p: &Path) -> String { py::disp(p).replace('\\', "/") }

/// job["files"]（置く場所 → 入力の名前）を、作業フォルダに用意する
#[allow(dead_code)]
pub fn place(job: &Value, base: &Path, work: &Path) {
    let Some(files) = job["files"].as_object() else { return };
    let root = work.join(job["root"].as_str().unwrap());
    std::fs::create_dir_all(&root).unwrap();
    for (to, from) in files {
        let to = root.join(to);
        std::fs::create_dir_all(to.parent().unwrap()).unwrap();
        std::fs::copy(base.join(from.as_str().unwrap()), to).unwrap();
    }
}

fn outputs(list: &[fx::Output], work: &Path) -> Value {
    list.iter().map(|o| json!([show(o.output.strip_prefix(work).unwrap_or(&o.output)), o.kind, bits(o.seconds), bits(o.before_db), bits(o.after_db),
        bits(o.peak_db), bits(o.gain_db), o.effects, o.part, o.notes, o.sources.iter().map(|s| py::name(s)).collect::<Vec<_>>(), sha(&o.output)])).collect()
}

fn answer(j: &Job, base: &Path, work: &Path) -> Result<Value> {
    let cancel = Cancel::new();
    let steps = std::cell::RefCell::new(String::new());
    let step = |part: f64, text: &str| steps.borrow_mut().push_str(&format!("{}{text}\n", bits(part)));
    let path = |s: &str| base.join(s);
    let probe_all = || j.list("items").iter().map(|p| boost::probe(&path(p.as_str().unwrap()), None)).collect::<Result<Vec<_>>>();
    Ok(match j.s("op") {
        "pcm" => {
            let (d, n) = (j.data(), j.i("n") as usize);
            json!(hex(&match j.s("fn") {
                "gain" => pcm::apply_gain(&d, j.i("gain") as i32, j.i("peak") as i32)?,
                "u8" => pcm::from_u8(&d), "s24" => pcm::from_s24(&d), "s32" => pcm::from_s32(&d),
                "f32" => pcm::from_float(&d, 4), "f64" => pcm::from_float(&d, 8),
                "channel" => pcm::channel(&d, n, j.i("index") as usize), "mono" => pcm::mix_mono(&d, n), "stereo" => pcm::to_stereo(&d),
                "two" => pcm::first_two(&d, n, j.b("swap")),
                "convert" => fx::convert(&d, n as u32, j.s("mode"), j.i("target") as u32)?.into_owned(),
                "stats" => { let (p, s) = pcm::block_stats(&d); return Ok(json!([p, bits(s)])) }
                f => panic!("{f}"),
            }))
        }
        "math" => { // log10 と pow の最後の桁まで
            let (mut a, mut b) = (vec![], vec![]);
            let mut x = j.i("seed") as u64;
            for _ in 0..j.i("n") {
                x = x.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
                let u = (x >> 11) as f64 / (1u64 << 53) as f64;
                a.push(pynum::log10(u * if x & 1 == 0 { 1.0 } else { 40000.0 } + 1e-12));
                b.push(pynum::pow10((u * 240.0 - 120.0) / 20.0));
                b.push(pynum::pow(((x >> 40) as f64) / 4096.0, 2.0));
            }
            json!([floats(&a), floats(&b)])
        }
        "mfread" => { // Windows の音声機能で読む
            let r = mf::Reader::new(&path(j.s("path")), j.0["rate"].as_u64().map(|r| r as u32))?;
            let head = json!([r.rate, r.channels, bits(r.seconds)]);
            let start = j.opt("start");
            if let Some(s) = start { r.seek(s)?; }
            let (mut all, mut sizes) = (vec![], vec![]);
            for c in r.chunks(start) {
                let c = c?;
                sizes.push(c.len() as i64);
                all.extend(c);
            }
            json!([head, all.len(), sizes.len(), ints(&sizes), sha256_bytes(&all)])
        }
        "mfwrite" => { // Windows の音声機能で書く（書けない組み合わせのエラーも比べる）
            let p = work.join(j.s("out"));
            let mut w = mf::Writer::new(&p, j.s("kind"), j.i("rate") as u32, j.i("n") as u32)?;
            for c in j.data().chunks(j.i("chunk") as usize) { w.write(c)?; }
            w.close()?;
            json!([sha(&p), mf::probe_seconds(&p)?.map(bits)])
        }
        "play" => { // 鳴らして、すぐ止める
            let r = winsound::play(&path(j.s("path")));
            winsound::stop();
            r?;
            json!("ok")
        }
        "detect" => json!(boost::detect(&j.data())),
        "wav" => {
            let p = path(j.s("path"));
            let i = wav::probe(&p)?;
            let mut all = vec![];
            for c in wav::read_chunks(&p, &i, j.i("chunk") as usize, j.i("start"))? { all.extend(c?); }
            json!([i.rate, i.channels, i.bits, i.is_float, i.data_offset, i.data_size, bits(i.seconds()), all.len(), sha256_bytes(&all)])
        }
        "text" => {
            let e = j.effects();
            let mut out = vec![json!(e.suffix()), json!(e.is_boost_only()), json!(e.describe()?)];
            e.validate()?;
            out.push(json!(e.for_preview().describe()?));
            json!(out)
        }
        "time" => json!(fx::parse_time(j.s("text"))?.map(|t| (bits(t), fx::format_time(t)))),
        "format" => json!([fx::format_time(j.f("v")), form::clock(j.f("v")), fx::is_output_name(j.s("text")), form::quality_text(j.i("rate") as u32, j.i("n") as u32)]),
        "form" => {
            let f = Job(&j.0["form"]);
            let t = |k: &str| f.s(k).to_string();
            let e = form::Form { volume: t("volume"), level: f.i("level"), gain: t("gain"), gate: f.b("gate"), gate_db: t("gate_db"), trim_on: f.b("trim_on"),
                trim: t("trim"), fade: f.b("fade"), fade_in: t("fade_in"), fade_out: t("fade_out"), cut: f.b("cut"), cut_start: t("cut_start"),
                cut_end: t("cut_end"), split: f.b("split"), split_minutes: t("split_minutes"), join: f.b("join"), channels: t("channels"),
                quiet: t("quiet"), format: t("format") }.effects()?;
            json!([e.volume, e.level, bits(e.gain_db), e.gate, bits(e.gate_db), e.trim, bits(e.fade_in), bits(e.fade_out), e.cut_start.map(bits), e.cut_end.map(bits),
                bits(e.split_minutes), e.join, e.channels, e.output, e.quiet_db.map(bits), e.describe()?])
        }
        "plan" => {
            let peaks: Vec<i32> = j.list("peaks").iter().map(|v| v.as_i64().unwrap() as i32).collect();
            let squares: Vec<f64> = j.list("squares").iter().map(|v| number(v).unwrap()).collect();
            let frames: Vec<u32> = j.list("frames").iter().map(|v| v.as_i64().unwrap() as u32).collect();
            plan_json(&fx::make_plan(&peaks, &squares, &frames, j.i("rate") as u32, &j.effects())?)
        }
        "process" => {
            let out = fx::process(&probe_all()?, &work.join(j.s("out")), &j.effects(), &cancel, Some(&step));
            let left = names(&work.join(j.s("out")));
            match out { Ok(o) => json!([outputs(&o, work), sha256_bytes(steps.borrow().as_bytes()), left]), Err(e) => json!([e.type_name(), e.message, left]) }
        }
        "preview" => {
            let dir = work.join(j.s("out"));
            std::fs::create_dir_all(&dir).unwrap();
            let p = fx::make_preview(&probe_all()?[0], &j.effects(), Some(&dir), &cancel, Some(&step))?;
            json!([bits(p.start), bits(p.seconds), bits(p.before_db), bits(p.after_db), sha(&p.original), sha(&p.processed), sha256_bytes(steps.borrow().as_bytes())])
        }
        "wave" => wave(j, &probe_all()?, work)?,
        "batch" => run_batch(j, work)?,
        op => panic!("{op}"),
    })
}

fn names(dir: &Path) -> Vec<String> {
    let mut v: Vec<String> = std::fs::read_dir(dir).map(|d| d.map(|e| e.unwrap().file_name().to_string_lossy().into_owned()).collect()).unwrap_or_default();
    v.sort();
    v
}

fn plan_json(p: &fx::Plan) -> Value {
    json!([sha256_bytes(&p.keep), ints(&p.gains), floats(&p.gains_db), bits(p.noise_db), bits(p.speech_db), sha256_bytes(&p.active), p.segment_frames, p.notes,
        bits(p.quiet_db), bits(p.typical_gain_db()), p.kept_blocks()])
}

/// 波形・途中からの再生・画面の計算
fn wave(j: &Job, items: &[boost::AudioInfo], work: &Path) -> Result<Value> {
    let (e, cancel) = (j.effects(), Cancel::new());
    let m = fx::measure(items, &e, &cancel, None, 1.0)?;
    let s = &m.stats;
    let plan = fx::make_plan(&s.peaks, &s.squares, &s.frames, s.rate, &e)?;
    let w = wf::build(s, &plan);
    let n = w.blocks();
    let mut out = vec![json!([m.kind, m.notes, s.starts, s.total_frames(), ints(&s.peaks), floats(&s.squares), bits(s.block_seconds())]), plan_json(&plan),
        json!([ints(&w.keep_prefix), ints(&w.after_index), ints(&w.after_peaks), floats(&w.after_squares), floats(&w.gains_db), w.segment_blocks, bits(w.quiet_db), bits(w.noise_db)])];
    for q in j.list("views") {
        let q = Job(q);
        let (at, width, height, scale) = (|k: &str| ((q.f(k) * n as f64) as i64).min(n), q.i("w"), q.i("h"), q.s("scale"));
        let v = (at("a").min(at("b")), at("a").max(at("b")).max(at("a").min(at("b")) + 1).min(n));
        let (x, y) = (q.f("x") * width as f64, q.f("y") * height as f64);
        let (cp, cs) = wf::columns(&w.peaks, &w.squares, v.0, v.1, width);
        let (j0, j1) = w.after_range(v.0, v.1);
        let (ap, asq) = wf::columns(&w.after_peaks, &w.after_squares, j0, j1, width);
        let flat = |v: Vec<(f64, f64)>| floats(&v.into_iter().flat_map(|p| [p.0, p.1]).collect::<Vec<_>>());
        let marks = |v: Vec<(f64, String)>| v.into_iter().map(|(x, t)| json!([bits(x), t])).collect::<Vec<_>>();
        let min_blocks = view::min_blocks(Some(&w));
        let start = view::start_block(&w, Some(view::block_at(v, width, x)), v, true);
        let (el, len) = (q.f("elapsed"), q.f("length"));
        let position = start.as_ref().ok().and_then(|&st| view::play_position(&w, true, st, len, el));
        let before = view::play_position(&w, false, v.0, len, el);
        let xs = |p: (Option<f64>, Option<f64>)| json!([p.0.map(bits), p.1.map(bits)]);
        out.push(json!([ints(&cp), floats(&cs), ints(&ap), floats(&asq), flat(view::bars(&w.peaks, &w.squares, v.0, v.1, width, height, scale)),
            marks(view::ruler(v.0 as f64 * w.block_seconds, (v.1 - v.0) as f64 * w.block_seconds, width)), flat(vec![view::hline(w.quiet_db, height, scale)]),
            view::removed_runs(&w, v, width), view::gain_curve(&w, v, width, height).iter().map(|l| floats(l)).collect::<Vec<_>>(),
            marks(view::cut_marks(&w, &e, v, width).into_iter().map(|(x, t)| (x, t.to_string())).collect()), marks(view::split_marks(&w, v, width)),
            view::zoom(n, v, q.f("factor"), q.b("mouse").then_some(x as i64), width + 2, min_blocks), view::scroll_to(n, v, q.f("x")), view::scroll_by(n, v, q.i("amount"), q.b("pages")),
            view::grabs_quiet_line(&w, y, height, scale), bits(view::drag_quiet(y, height, scale)), view::hover_text(s, Some(&w), v, width, x), view::hover_text(s, None, v, width, x),
            view::after_click(&w, v, width, x)]));
        out.push(json!([view::info_text(&w, &plan, &e, q.s("message"))?, match &start { Ok(b) => json!(b), Err(e) => json!(e.message) }, position, before,
            xs(view::playhead(&w, position, None, v, width)), xs(view::playhead(&w, before, None, v, width)), xs(view::playhead(&w, None, Some(v.0), v, width)),
            view::selection_text(v, w.block_seconds)]));
    }
    for c in j.list("clips") {
        let c = Job(c);
        let at = (c.f("at") * n as f64) as i64;
        let clip = work.join("clip.wav");
        let one = |r: Result<Value>| r.unwrap_or_else(|e| json!([e.type_name(), e.message]));
        out.push(one(fx::render_clip(items, &m.rates, s, &plan, &e.channels, at, c.f("seconds"), c.b("after"), &cancel).map(|d| json!([d.len(), sha256_bytes(&d)]))));
        out.push(one(view::prepare_clip(items, &m.rates, s, &plan, &w, &e.channels, Some(at.max(0)), (0, n), c.f("seconds"), c.b("after"), &clip, &cancel)
            .map(|(p, k, len)| json!([k, bits(len), sha(&p)]))));
    }
    Ok(json!(out))
}

fn run_batch(j: &Job, work: &Path) -> Result<Value> {
    let root = work.join(j.s("root"));
    let sources: Vec<PathBuf> = j.list("sources").iter().map(|s| if s == "" { root.clone() } else { root.join(s.as_str().unwrap()) }).collect();
    let (cancel, progress) = (Cancel::new(), std::cell::RefCell::new(vec![]));
    let c = batch::collect_audio(&sources, j.b("recursive"), &cancel, None)?;
    let clean = |s: &str| s.replace(&py::disp(&root), "<ROOT>").replace(&py::str_repr(&py::disp(&root)).trim_matches('\''), "<ROOT>").replace("\\\\", "/").replace('\\', "/");
    let issue = |i: &pc_base::models::FileIssue| json!([clean(&i.path), i.stage, clean(&i.message), i.level, i.code, i.whys.iter().map(|w| clean(w)).collect::<Vec<_>>(), clean(&i.exception), i.symptom]);
    let mut out = vec![json!([c.items.iter().map(|i| json!([clean(&py::disp(i.path())), clean(&py::disp(&i.root)), show(&i.relative_folder()), i.info.format, i.info.format_name(),
        i.info.rate, i.info.channels, bits(i.info.seconds)])).collect::<Vec<_>>(), c.issues.iter().map(issue).collect::<Vec<_>>(), c.folders, c.skipped, bits(c.seconds())])];
    let dest = (!j.s("dest").is_empty()).then(|| root.join(j.s("dest")));
    let reports = root.join("reports");
    let r = batch::process_many(&c.items, &j.effects(), dest.as_deref(), &cancel,
        Some(&|stage, now, total, text| progress.borrow_mut().push(format!("{stage}{}{total}{text}", bits(now)))), Some(&reports), "RUN")?;
    out.push(json!([outputs(&r.results, &root), r.issues.iter().map(issue).collect::<Vec<_>>(), r.total, r.jobs, r.cancelled, r.error_count(), r.done_jobs(),
        sha256_bytes(progress.borrow().join("\n").as_bytes())]));
    // 結果の CSV（番号・時刻を除く）
    for p in [&r.report_path, &r.why_sheet_path] {
        out.push(match p {
            None => Value::Null,
            Some(p) => {
                let mut t = clean(&String::from_utf8(std::fs::read(p).unwrap()).unwrap());
                for i in c.issues.iter().chain(&r.issues).filter(|i| !i.event_id.is_empty()) {
                    t = t.replace(&i.event_id, "<ID>").replace(&i.time, "<TIME>");
                }
                json!(t)
            }
        });
    }
    Ok(json!(out))
}

