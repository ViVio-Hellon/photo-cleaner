//! 音声の共通部分（形式の見分け・読み込み・大きさの測り方）と、「小さい声を聞きやすく」の倍率の決め方。
//!
//! 加工の全体（切り取り・無音を詰める・ノイズゲート・音量・フェード・分割・結合・左右）は effects。
//!
//! 「小さい声を聞きやすく」（強さ 1〜5）:
//!   ・全体を、話し声が目標の大きさになるまで持ち上げる（上げすぎない上限つき）
//!   ・小さい声はもっと、大きい声は控えめに上げて、声の大小をそろえる（強さで度合いが変わる）
//!   ・雑音だけの所は、話し声より上げない（「サー」という音を大きくしない）
//!   割れないよう抑える（リミッター）・倍率を少しずつ変えるのは effects で、どの加工にも共通にしている。

use std::path::{Path, PathBuf};

use pc_base::errors::{Cancel, Kind, PcError, Result};
use pc_base::file_utils::read_head;

use crate::errors::{codec_unavailable, decode, encode};
use crate::pynum::{self, fixed, log10, max, min};
use crate::wav::{self, Chunks};
use crate::{effects, mf, pcm, Step};

pub const LEVELS: [i64; 5] = [1, 2, 3, 4, 5];
pub const DEFAULT_LEVEL: i64 = 3;
pub const LEVEL_NAMES: [(i64, &str); 5] = [(1, "とても弱く"), (2, "弱く"), (3, "ふつう"), (4, "強めに"), (5, "とても強く")];

/// 話し声の目標の大きさ（dBFS・2 乗平均）
const TARGET_DB: [f64; 5] = [-24.0, -21.0, -18.0, -16.0, -14.0];
/// 全体を上げる上限
const MAX_GAIN_DB: [f64; 5] = [12.0, 18.0, 24.0, 30.0, 36.0];
/// 声の大小をそろえる度合い（1 なら全部を目標の大きさに）
const LEVELING: [f64; 5] = [0.3, 0.45, 0.6, 0.75, 0.9];
/// 小さい声を、全体よりさらに上げる上限
const LEVEL_EXTRA_DB: [f64; 5] = [4.0, 6.0, 9.0, 12.0, 15.0];
/// 大きすぎる所を下げる下限
pub const MIN_GAIN_DB: f64 = -12.0;
/// いちばん大きい値の上限（割れないように少し余裕）
pub const CEILING_DB: f64 = -1.0;
/// 音の大きさを測る幅（声の大きさの移り変わりに合わせる）
pub const ENV_SECONDS: f64 = 0.4;
/// 倍率を下げる速さ（先読みして、この速さで下げておく）
pub const ATTACK_DB_PER_SECOND: f64 = 600.0;
/// 倍率を上げる速さ（ゆっくり戻す）
pub const RELEASE_DB_PER_SECOND: f64 = 40.0;
/// 雑音の大きさ + これ以下は「雑音だけの所」とみなす
pub const GATE_DB: f64 = 6.0;
/// 雑音より これ以上大きい所を「声がある所」とみなす
pub const SPEECH_ABOVE_NOISE_DB: f64 = 10.0;
/// 書き出しを、この長さずつまとめる
pub const WRITE_SECONDS: f64 = 0.5;
pub const SILENCE_DB: f64 = -80.0;

pub const INPUT_EXTENSIONS: [&str; 9] = [".wav", ".wave", ".mp3", ".m4a", ".aac", ".wma", ".flac", ".3gp", ".3gpp"];
pub const SAME: &str = "same";
pub const M4A: &str = "m4a";
pub const MP3: &str = "mp3";
pub const WAV: &str = "wav";
pub const OUTPUT_CHOICES: [(&str, &str); 4] = [(SAME, "元と同じ形式"), (M4A, "M4A"), (MP3, "MP3"), (WAV, "WAV")];
pub const SUFFIX: &str = "_音量アップ";

pub fn clamp_level(level: i64) -> i64 { level.clamp(1, 5) }

// ---------------------------------------------------------------- 形式

/// ファイルの先頭から音声の形式を見分ける（拡張子は信用しない）。
pub fn detect(head: &[u8]) -> Option<&'static str> {
    let sync = head.len() > 1 && head[0] == 0xFF;
    if wav::is_wav(head) {
        return Some("wav");
    }
    if head.starts_with(b"ID3") || (sync && matches!(head[1] & 0xE6, 0xE2 | 0xE4 | 0xE6)) {
        return Some("mp3");
    }
    if sync && head[1] & 0xF6 == 0xF0 {
        return Some("aac");
    }
    if head.get(4..8) == Some(b"ftyp") {
        return Some(if head[8..].starts_with(b"3g") { "3gp" } else { "m4a" });
    }
    if head.starts_with(&[0x30, 0x26, 0xb2, 0x75]) {
        return Some("wma");
    }
    head.starts_with(b"fLaC").then_some("flac")
}

pub fn output_kind(source_format: &str, choice: &str) -> String {
    let kind = match (choice, source_format) {
        (c, _) if c != SAME => c,
        (_, "wav" | "flac") => WAV, // 音を劣化させない形式のまま
        (_, "mp3") => MP3,
        _ => M4A,
    };
    kind.into()
}

pub(crate) fn output_extension(kind: &str) -> Result<&'static str> {
    match kind {
        WAV => Ok(".wav"),
        M4A => Ok(".m4a"),
        MP3 => Ok(".mp3"),
        _ => Err(PcError::new(Kind::Other("KeyError"), format!("'{kind}'"))),
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct AudioInfo { pub path: PathBuf, pub format: String, pub rate: u32, pub channels: u32, pub seconds: f64 }

/// 画面に出す形式の名前（WAV・MP3 など）
pub fn format_name(format: &str) -> String { format.to_uppercase() }

impl AudioInfo {
    pub fn format_name(&self) -> String { format_name(&self.format) }
}

/// 長さなどを調べる。fmt が None なら、中身から形式を見分ける。
pub fn probe(path: &Path, fmt: Option<&str>) -> Result<AudioInfo> {
    let fmt = match fmt {
        Some(f) => f,
        None => detect(&read_head(path, 64)?).ok_or_else(|| decode("音声ファイルではありません（中身を判別できません）"))?,
    };
    let info = |rate, channels, seconds| AudioInfo { path: path.into(), format: fmt.into(), rate, channels, seconds };
    if fmt == "wav" {
        let i = wav::probe(path)?;
        return Ok(info(i.rate, i.channels, i.seconds()));
    }
    if !mf::is_available() {
        return Err(codec_unavailable(format!("{} は Windows の音声機能で読みます（この環境では読めません）", format_name(fmt))));
    }
    let r = mf::Reader::new(path, None)?;
    Ok(info(r.rate, r.channels, r.seconds))
}

/// 開いた音声：周波数・チャンネル数・16 ビットの音のかたまり
pub(crate) struct Opened { pub rate: u32, pub channels: u32, pub chunks: Chunks }

/// 音声を開く。rate を頼むと、Windows の音声機能で周波数を変えて読む（WAV は元のまま）。
/// start_frame（読み込む周波数での位置）を渡すと、そこから読む。WAV は位置へ直接、ほかは Windows の音声機能で頭出しする
/// （頭出しできなければ、最初から読んで捨てる）。
pub(crate) fn open(info: &AudioInfo, rate: Option<u32>, start_frame: Option<i64>) -> Result<Opened> {
    if info.format == "wav" {
        let meta = wav::probe(&info.path)?;
        let chunks = wav::read_chunks(&info.path, &meta, wav::CHUNK_BYTES, start_frame.unwrap_or(0))?;
        return Ok(Opened { rate: meta.rate, channels: meta.channels, chunks });
    }
    let reader = mf::Reader::new(&info.path, rate)?;
    let (rate, channels) = (reader.rate, reader.channels);
    let chunks = match start_frame {
        None => reader.chunks(None),
        Some(start) => {
            let seconds = start as f64 / rate as f64;
            match reader.seek(seconds) {
                Ok(()) => reader.chunks(Some(seconds)),
                Err(_) => skip(reader.chunks(None), start * 2 * channels as i64),
            }
        }
    };
    Ok(Opened { rate, channels, chunks })
}

/// はじめの left バイトを捨てる
fn skip(chunks: Chunks, mut left: i64) -> Chunks {
    Box::new(chunks.filter_map(move |c| match c {
        Ok(c) if left >= c.len() as i64 => {
            left -= c.len() as i64;
            None
        }
        Ok(mut c) => {
            c.drain(..left as usize);
            left = 0;
            Some(Ok(c))
        }
        e => Some(e),
    }))
}

/// 好きな大きさで届く音を、決まった大きさ（最後だけ短い）のかたまりにする。
pub(crate) struct Blocks { chunks: Chunks, size: usize, buf: Vec<u8>, from: usize, to: usize }

impl Blocks {
    pub fn new(chunks: Chunks, size: usize) -> Self { Blocks { chunks, size, buf: Vec::new(), from: 0, to: 0 } }

    /// 次のかたまりへ進む。もう無ければ false
    pub fn advance(&mut self) -> Result<bool> {
        self.from = self.to;
        while self.buf.len() - self.from < self.size {
            let Some(chunk) = self.chunks.next() else {
                self.to = self.buf.len();
                return Ok(self.from < self.to);
            };
            let chunk = chunk?;
            if self.from == self.buf.len() {
                self.buf = chunk;
            } else {
                self.buf.drain(..self.from);
                self.buf.extend_from_slice(&chunk);
            }
            self.from = 0;
        }
        self.to = self.from + self.size;
        Ok(true)
    }
    pub fn current(&self) -> &[u8] { &self.buf[self.from..self.to] }
}

/// かたまり 1 つの長さ（約 5 ミリ秒）。
pub fn block_frames(rate: u32) -> u32 { (rate / 200).max(32) }

/// かたまり 1 つの長さ（秒）
pub fn block_seconds(rate: u32) -> f64 { block_frames(rate) as f64 / rate as f64 }

// ---------------------------------------------------------------- 倍率の計算

const FULL_SQUARE: f64 = (pcm::FULL_SCALE as i64 * pcm::FULL_SCALE as i64) as f64;

pub(crate) fn db(mean_square: f64) -> f64 {
    if mean_square > 0.0 { 10.0 * log10(mean_square / FULL_SQUARE) } else { SILENCE_DB - 40.0 }
}

/// 小さい順に並べたときの、part の割合の所の値
pub(crate) fn percentile(mut values: Vec<f64>, part: f64) -> f64 {
    if values.is_empty() {
        return SILENCE_DB;
    }
    values.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
    let last = values.len() as i64 - 1;
    let i = (part * last as f64).round_ties_even() as i64;
    values[i.clamp(0, last) as usize]
}

/// 音の大きさの移り変わり（seconds の幅でならした大きさ・dBFS）。
pub fn envelope(mean_squares: &[f64], block_seconds: f64, seconds: f64) -> Vec<f64> {
    let n = mean_squares.len();
    let half = ((seconds / block_seconds / 2.0) as usize).max(1);
    let mut prefix = Vec::with_capacity(n + 1);
    let mut total = 0.0;
    prefix.push(total);
    for v in mean_squares {
        total += v;
        prefix.push(total);
    }
    (0..n).map(|i| {
        let (lo, hi) = (i.saturating_sub(half), n.min(i + half + 1));
        db((prefix[hi] - prefix[lo]) / (hi - lo) as f64)
    }).collect()
}

/// 「小さい声を聞きやすく」の、かたまりごとの倍率（dB。割れないよう抑える前）。
pub fn boost_curve(env: &[f64], noise: f64, speech: f64, level: i64) -> Vec<f64> {
    let i = clamp_level(level) as usize - 1;
    if speech <= SILENCE_DB {
        return vec![0.0; env.len()]; // 無音
    }
    let base = max(0.0, min(MAX_GAIN_DB[i], TARGET_DB[i] - speech));
    let (leveling, max_gain) = (LEVELING[i], base + LEVEL_EXTRA_DB[i]);
    let gate = noise + GATE_DB;
    env.iter().map(|&e| {
        let mut desired = base + leveling * (speech - max(e, gate));
        if e < gate { // 雑音だけの所：話し声より上げない（雑音の大きさに近いほど base に近づける）
            let fade = max(0.0, (e - noise) / GATE_DB);
            desired = base + (desired - base) * fade;
        }
        max(MIN_GAIN_DB, min(max_gain, desired))
    }).collect()
}

// ---------------------------------------------------------------- 1 ファイル（「小さい声を聞きやすく」だけ）

fn only_boost(level: i64, output: &str) -> effects::Effects {
    effects::Effects { volume: effects::VOL_BOOST.into(), level, output: output.into(), ..Default::default() }
}

/// 1 ファイルの音量を上げ、folder に「名前_音量アップ.形式」で保存する（元のファイルは変えない）。
pub fn boost_file(info: &AudioInfo, folder: &Path, choice: &str, level: i64, cancel: &Cancel, step: Step) -> Result<effects::Output> {
    Ok(effects::process(std::slice::from_ref(info), folder, &only_boost(level, choice), cancel, step)?.swap_remove(0))
}

/// 書き出したファイルを開き直して、長さが合っているか確かめる（失敗を成功扱いにしない）。
pub(crate) fn verify(path: &Path, kind: &str, seconds: f64) -> Result<()> {
    #[cfg(test)]
    if VERIFY_FAILS.with(|v| v.get()) {
        return Err(encode("長さが合いません"));
    }
    if kind == WAV {
        if (wav::probe(path)?.seconds() - seconds).abs() > 0.01 {
            return Err(encode("保存した WAV の長さが合いません"));
        }
        return Ok(());
    }
    let written = mf::probe_seconds(path)?.ok_or_else(|| encode("保存したファイルを開けません（書き出しに失敗した可能性があります）"))?;
    if seconds > 0.0 && (written - seconds).abs() > pynum::max(0.5, seconds * 0.01) {
        return Err(encode(format!("保存したファイルの長さが合いません（{} 秒・元は {} 秒）", fixed(written, 1), fixed(seconds, 1))));
    }
    Ok(())
}

#[cfg(test)]
thread_local! { pub(crate) static VERIFY_FAILS: std::cell::Cell<bool> = const { std::cell::Cell::new(false) }; }

/// 「小さい声を聞きやすく」の試聴（effects::make_preview）。
pub fn make_preview(info: &AudioInfo, level: i64, folder: Option<&Path>, cancel: &Cancel, step: Step) -> Result<effects::Preview> {
    effects::make_preview(info, &only_boost(level, SAME), folder, cancel, step)
}
