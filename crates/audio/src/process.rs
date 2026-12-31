//! 測る（1 回目）・書き出す（2 回目）。1 つの仕事 = 1 ファイル、または結合する全部。

use std::borrow::Cow;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use pc_base::errors::{Cancel, Kind, PcError, Result};
use pc_base::file_utils::{rename_new, unique_path};
use pc_base::log::Level;
use pc_base::{plog_event, py};
use serde_json::json;

use crate::boost::{self, block_frames, AudioInfo, Blocks, M4A, SILENCE_DB, WAV};
use crate::effects::*;
use crate::errors::{decode, is_audio_error};
use crate::pynum::{self, fixed, log10, min, Sum};
use crate::{mf, pcm, wav, Step};

const LOGGER: &str = "core.audio.effects";

/// 1 回目に測った結果（かたまりごとの数は、波形の表示と分け合う）
#[derive(Debug, Clone)]
pub struct Stats {
    pub rate: u32,
    /// 左右の変換をしたあとのチャンネル数
    pub channels: u32,
    pub peaks: Arc<Vec<i32>>,
    pub squares: Arc<Vec<f64>>,
    pub frames: Arc<Vec<u32>>,
    /// ファイルごとの、最初のかたまりの番号（結合のとき）
    pub starts: Vec<usize>,
}

impl Stats {
    pub fn total_frames(&self) -> i64 { self.frames.iter().map(|&f| f as i64).sum() }
    pub fn block_seconds(&self) -> f64 { boost::block_seconds(self.rate) }
}

/// 全部のファイルを順に読み、左右を変換したかたまりを渡す。
struct Feed<'a> { items: &'a [AudioInfo], rates: &'a [Option<u32>], mode: &'a str, target: u32, index: usize, open: Option<(Blocks, u32, u32)> }

impl<'a> Feed<'a> {
    fn new(items: &'a [AudioInfo], rates: &'a [Option<u32>], mode: &'a str, target: u32) -> Self {
        Feed { items, rates, mode, target, index: 0, open: None }
    }

    /// (ファイルの番号, かたまり, 元の周波数)
    fn next(&mut self) -> Result<Option<(usize, Cow<'_, [u8]>, u32)>> {
        loop {
            if self.open.is_none() {
                let Some(info) = self.items.get(self.index) else { return Ok(None) };
                let o = boost::open(info, self.rates[self.index], None)?;
                let size = (block_frames(o.rate) * o.channels * 2) as usize;
                self.open = Some((Blocks::new(o.chunks, size), o.rate, o.channels));
            }
            if self.open.as_mut().unwrap().0.advance()? {
                break;
            }
            self.open = None;
            self.index += 1;
        }
        let (blocks, rate, channels) = self.open.as_ref().unwrap();
        Ok(Some((self.index, convert(blocks.current(), *channels, self.mode, self.target)?, *rate)))
    }
}

/// 保存の形式・周波数・チャンネル数と、ファイルごとに頼む周波数
#[derive(Debug, Clone, PartialEq)]
pub struct Settled { pub kind: String, pub rate: u32, pub channels: u32, pub rates: Vec<Option<u32>>, pub notes: Vec<String> }

/// 保存の形式・周波数・チャンネル数と、ファイルごとに頼む周波数を決める（Python の _decide）。
pub fn decide(items: &[AudioInfo], effects: &Effects) -> Result<Settled> {
    let mut notes = vec![];
    let first = items.first().ok_or_else(|| PcError::new(Kind::Other("IndexError"), "list index out of range"))?;
    let mut kind = boost::output_kind(&first.format, &effects.output);
    let mut channels = out_channels(first.channels, &effects.channels);
    if effects.join && effects.channels == CH_KEEP {
        channels = items.iter().map(|i| i.channels).max().unwrap_or(0);
        channels = if channels > 1 { 2 } else { 1 };
    }
    let mut rate = first.rate;
    let upper = kind.to_uppercase();
    if kind != WAV && !mf::is_available() {
        notes.push(format!("{upper} にはこの環境では書き出せないため、WAV で保存しました"));
        kind = WAV.into();
    }
    if kind != WAV && channels > 2 {
        notes.push(format!("{upper} は 2 チャンネルまでのため、WAV で保存しました"));
        kind = WAV.into();
    }
    if kind != WAV {
        let known = mf::encoder_rates(&kind).ok_or_else(|| PcError::new(Kind::Other("KeyError"), format!("'{kind}'")))?;
        if !known.contains(&rate) {
            if items.iter().all(|i| i.format != "wav") {
                rate = if kind == M4A { 48000 } else { 44100 }; // Windows の音声機能で周波数を変えて読む
            } else {
                notes.push(format!("{upper} にできない周波数（{} Hz）のため、WAV で保存しました", py::comma(rate)));
                kind = WAV.into();
            }
        }
    }
    let mut rates = vec![];
    for info in items {
        rates.push(if info.rate == rate {
            None
        } else if info.format != "wav" {
            Some(rate) // Windows の音声機能で周波数をそろえて読む
        } else {
            return Err(decode(format!("{} は周波数（{} Hz）がほかと違う（{} Hz）ため、つなげません。同じ周波数の録音どうしをつないでください",
                py::name(&info.path), py::comma(info.rate), py::comma(rate))));
        });
    }
    Ok(Settled { kind, rate, channels, rates, notes })
}

/// 進み具合の割合に使う、全部の長さ
fn total_seconds(items: &[AudioInfo]) -> f64 { pynum::sum(items.iter().map(|i| pynum::max(0.1, i.seconds))) }

/// 進み具合・中止を見る間隔（約 2 秒ぶんのかたまり）
fn check_every(block_seconds: f64) -> usize { ((2.0 / block_seconds) as usize).max(1) }

/// 1 回目：全部のファイルを読んで、かたまりごとの大きさを測る。
fn scan(items: &[AudioInfo], s: &Settled, mode: &str, cancel: &Cancel, step: Step, share: f64) -> Result<Stats> {
    let (rate, channels) = (s.rate, s.channels);
    let (mut peaks, mut squares, mut frames, mut starts) = (vec![], vec![], vec![], vec![]);
    let total = total_seconds(items);
    let every = check_every(boost::block_seconds(rate));
    let (mut done, mut last_index) = (0i64, None);
    let mut feed = Feed::new(items, &s.rates, mode, channels);
    while let Some((index, block, got_rate)) = feed.next()? {
        if got_rate != rate {
            return Err(decode(format!("{} の周波数（{} Hz）がほかと違うため、つなげません", py::name(&items[index].path), py::comma(got_rate))));
        }
        if last_index != Some(index) {
            starts.push(peaks.len());
            last_index = Some(index);
        }
        let count = peaks.len();
        let (peak, square) = pcm::block_stats(&block);
        let n = block.len() as u32 / (2 * channels);
        peaks.push(peak);
        squares.push(square);
        frames.push(n);
        done += n as i64;
        if count % every == 0 {
            cancel.check()?;
            if let Some(step) = step {
                let seconds = done as f64 / rate as f64;
                step(share * min(1.0, seconds / total), &format!("音の大きさを調べています（{}）", format_time(seconds)));
            }
        }
    }
    if peaks.is_empty() {
        return Err(decode("音のデータがありません（0 秒）"));
    }
    Ok(Stats { rate, channels, peaks: Arc::new(peaks), squares: Arc::new(squares), frames: Arc::new(frames), starts })
}

/// 測った結果・保存の形式・ファイルごとに頼む周波数・お知らせ
#[derive(Debug, Clone)]
pub struct Measured { pub stats: Stats, pub kind: String, pub rates: Vec<Option<u32>>, pub notes: Vec<String> }

/// 保存の形式などを決めて、1 回目（大きさを測る）をする。
/// 波形の表示も、保存と同じこの結果を使う（見たものと保存するものが同じになる）。share は進み具合のうちの割合（保存は 0.35）。
pub fn measure(items: &[AudioInfo], effects: &Effects, cancel: &Cancel, step: Step, share: f64) -> Result<Measured> {
    let mut s = decide(items, effects)?;
    let stats = match scan(items, &s, &effects.channels, cancel, step, share) {
        Err(e) if is_audio_error(&e) && s.rates.iter().any(Option::is_some) && !effects.join => {
            // 周波数を変えて読めなかった：元の周波数のまま WAV に
            s.notes.push(format!("{} にできない周波数（{} Hz）のため、WAV で保存しました", s.kind.to_uppercase(), py::comma(items[0].rate)));
            (s.kind, s.rate, s.rates) = (WAV.into(), items[0].rate, vec![None; items.len()]);
            scan(items, &s, &effects.channels, cancel, step, share)?
        }
        r => r?,
    };
    Ok(Measured { stats, kind: s.kind, rates: s.rates, notes: s.notes })
}

#[derive(Debug, Clone)]
pub struct Output {
    pub sources: Vec<PathBuf>,
    pub output: PathBuf,
    pub kind: String,
    pub seconds: f64,
    pub before_db: f64,
    pub after_db: f64,
    pub peak_db: f64,
    pub gain_db: f64,
    pub effects: String,
    /// 分割したときの番号（1〜）
    pub part: usize,
    pub notes: Vec<String>,
}

impl Output {
    pub fn source(&self) -> &Path { &self.sources[0] }
}

/// 加工して folder に保存する（元のファイルは変えない）。結合のときは items を順につなぐ。
pub fn process(items: &[AudioInfo], folder: &Path, effects: &Effects, cancel: &Cancel, step: Step) -> Result<Vec<Output>> {
    effects.validate()?;
    let mut m = measure(items, effects, cancel, step, 0.35)?;
    let plan = make_plan(&m.stats.peaks, &m.stats.squares, &m.stats.frames, m.stats.rate, effects)?;
    m.notes.extend(plan.notes.iter().cloned());
    cancel.check()?;
    write(items, m, &plan, folder, effects, cancel, step)
}

/// (正式な名前, 書いている間の名前)。書き終えて確かめてから正式な名前にする
fn names(folder: &Path, base: &str, kind: &str, part: usize) -> Result<(PathBuf, PathBuf)> {
    let ext = boost::output_extension(kind)?;
    let name = if part > 0 { format!("{base}_{part:02}{ext}") } else { format!("{base}{ext}") };
    let last = unique_path(&folder.join(name));
    let temp = unique_path(&folder.join(format!(".~{}.partial{ext}", py::stem(&last))));
    Ok((last, temp))
}

enum Writer { Wav(wav::WavWriter), Mf(mf::Writer) }

impl Writer {
    fn write(&mut self, data: &[u8]) -> Result<()> { match self { Writer::Wav(w) => w.write(data), Writer::Mf(w) => w.write(data) } }
    fn close(&mut self) -> Result<()> { match self { Writer::Wav(w) => w.close(), Writer::Mf(w) => w.close() } }
    fn abort(&mut self) { match self { Writer::Wav(w) => w.abort(), Writer::Mf(w) => w.abort() } }
}

/// この処理で作った書きかけだけを片付ける
fn remove_temp(temp: &Path) {
    if temp.exists() {
        let _ = std::fs::remove_file(temp);
    }
}

/// 書いている途中の 1 ファイル。最後まで行かずに drop すると、書きかけを片付ける。
struct Segment { part: usize, rate: u32, kind: String, last: PathBuf, temp: PathBuf, writer: Writer, frames: i64, squares: Sum, peak: i32, pending: Vec<u8> }

impl Segment {
    fn new(folder: &Path, base: &str, kind: &str, part: usize, rate: u32, channels: u32, notes: &mut Vec<String>) -> Result<Self> {
        let (mut last, mut temp) = names(folder, base, kind, part)?;
        let mut kind = kind.to_string();
        let mut open = || -> Result<Writer> {
            if kind != WAV {
                match mf::Writer::new(&temp, &kind, rate, channels) {
                    Ok(w) => return Ok(Writer::Mf(w)),
                    Err(e) if is_audio_error(&e) => { // この PC に書き出しの機能が無い・この組み合わせに対応していない
                        remove_temp(&temp);
                        notes.push(format!("{} に書き出せないため、WAV で保存しました（{e}）", kind.to_uppercase()));
                        kind = WAV.into();
                        (last, temp) = names(folder, base, WAV, part)?;
                    }
                    Err(e) => return Err(e),
                }
            }
            Ok(Writer::Wav(wav::WavWriter::new(&temp, rate, channels)?))
        };
        match open() {
            Ok(writer) => Ok(Segment { part, rate, kind, last, temp, writer, frames: 0, squares: Sum::default(), peak: 0, pending: vec![] }),
            Err(e) => { // 書き始められなかったときも、書きかけを残さない
                remove_temp(&temp);
                Err(e)
            }
        }
    }

    fn write(&mut self, data: &[u8], flush_bytes: usize) -> Result<()> {
        self.pending.extend_from_slice(data);
        if self.pending.len() >= flush_bytes { self.flush() } else { Ok(()) }
    }
    fn flush(&mut self) -> Result<()> {
        self.writer.write(&self.pending)?;
        self.pending.clear();
        Ok(())
    }

    fn finish(&mut self) -> Result<()> {
        if !self.pending.is_empty() {
            self.flush()?;
        }
        self.writer.close()?;
        boost::verify(&self.temp, &self.kind, self.frames as f64 / self.rate as f64)?;
        if self.last.exists() {
            self.last = unique_path(&self.last);
        }
        rename_new(&self.temp, &self.last).map_err(|e| PcError::os(&e, &self.temp))
    }
}

impl Drop for Segment {
    fn drop(&mut self) {
        self.writer.abort();
        remove_temp(&self.temp); // 正式な名前になったあとは、もう無い
    }
}

/// 2 回目：残すかたまりに倍率を掛けて書き出す。
fn write(items: &[AudioInfo], m: Measured, plan: &Plan, folder: &Path, effects: &Effects, cancel: &Cancel, step: Step) -> Result<Vec<Output>> {
    let Measured { stats, mut kind, rates, mut notes } = m;
    std::fs::create_dir_all(folder).map_err(|e| PcError::os(&e, folder))?;
    let base = format!("{}{}{}", py::stem(&items[0].path), if effects.join && items.len() > 1 { "_結合" } else { "" }, effects.suffix());
    let (rate, channels) = (stats.rate, stats.channels);
    let flush_bytes = (boost::WRITE_SECONDS * rate as f64) as usize * channels as usize * 2;
    let split = plan.segment_frames;
    let every = check_every(stats.block_seconds());
    let total = total_seconds(items);
    let sources: Vec<PathBuf> = items.iter().map(|i| i.path.clone()).collect();
    let typical = plan.typical_gain_db();
    let mut outputs: Vec<Output> = vec![];

    let close = |mut seg: Segment, notes: &[String]| -> Result<Output> {
        seg.finish()?;
        Ok(Output {
            sources: sources.clone(), output: seg.last.clone(), kind: seg.kind.clone(), seconds: seg.frames as f64 / rate as f64,
            before_db: plan.speech_db,
            after_db: if seg.squares.count > 0 { boost::db(seg.squares.mean()) } else { SILENCE_DB },
            peak_db: if seg.peak != 0 { 20.0 * log10(seg.peak as f64 / pcm::FULL_SCALE as f64) } else { SILENCE_DB },
            gain_db: typical, effects: effects.describe()?, part: seg.part, notes: notes.to_vec(),
        })
    };

    let mut segment: Option<Segment> = None;
    let mut done = 0i64;
    let mut feed = Feed::new(items, &rates, &effects.channels, channels);
    let mut k = 0;
    while let Some((_, block, _)) = feed.next()? {
        let frames = block.len() as i64 / (2 * channels as i64);
        done += frames;
        if k % every == 0 {
            cancel.check()?;
            if let Some(step) = step {
                let seconds = done as f64 / rate as f64;
                step(0.35 + 0.6 * min(1.0, seconds / total), &format!("加工して保存しています（{}）", format_time(seconds)));
            }
        }
        if plan.keep.get(k).is_some_and(|&x| x != 0) {
            if split != 0 && segment.as_ref().is_some_and(|s| s.frames >= split) {
                outputs.push(close(segment.take().unwrap(), &notes)?);
            }
            if segment.is_none() {
                let part = if split != 0 { outputs.len() + 1 } else { 0 };
                let s = Segment::new(folder, &base, &kind, part, rate, channels, &mut notes)?;
                kind = s.kind.clone();
                segment = Some(s);
            }
            let seg = segment.as_mut().unwrap();
            let peak = stats.peaks[k];
            let gain = pcm::safe_gain(plan.gains[k], peak);
            seg.write(&pcm::apply_gain(&block, gain, peak)?, flush_bytes)?;
            seg.frames += frames;
            seg.peak = seg.peak.max((peak as i64 * gain as i64 / pcm::GAIN_ONE as i64) as i32);
            if plan.active[k] != 0 {
                seg.squares.add(stats.squares[k] * pynum::pow(gain as f64 / pcm::GAIN_ONE as f64, 2.0));
            }
        }
        k += 1;
    }
    let Some(seg) = segment else { return Err(decode("保存する音がありません（すべて切り取られました）")) };
    if let Some(step) = step {
        step(0.97, "保存したファイルを確かめています");
    }
    outputs.push(close(seg, &notes)?);

    let (from, to): (Vec<String>, Vec<String>) = (sources.iter().map(|p| py::disp(p)).collect(), outputs.iter().map(|o| py::disp(&o.output)).collect());
    let round1 = |v: f64| fixed(v, 1).parse::<f64>().unwrap_or(v);
    plog_event!(Level::Info, LOGGER, json!({"type": "audio_effects", "sources": from, "outputs": to, "kind": kind, "effects": effects.to_json(),
        "noise_db": round1(plan.noise_db), "speech_db": round1(plan.speech_db), "notes": notes}),
        "音声を加工しました: {} → {}（{}・話し声 {} dB → {} dB）", from.join(", "), to.join(", "), outputs[0].effects,
        fixed(plan.speech_db, 1), fixed(outputs[0].after_db, 1));
    Ok(outputs)
}
