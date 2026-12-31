//! 試しに聴く音と、波形の位置から再生する音を作る。

use std::path::{Path, PathBuf};

use pc_base::errors::{Cancel, PcError, Result};

use crate::boost::{self, block_frames, AudioInfo, Blocks};
use crate::effects::*;
use crate::errors::decode;
use crate::pynum::{self, min, Sum};
use crate::wav::WavWriter;
use crate::{pcm, Step};

/// 最初のこの長さから選ぶ
pub const PREVIEW_SCAN_SECONDS: u32 = 180;
pub const PREVIEW_SECONDS: f64 = 15.0;
/// 編集後の再生で、削る所を飛ばしながら読む長さの上限（再生の長さの何倍まで）
pub const CLIP_READ_LIMIT: i64 = 20;

/// `tempfile.gettempdir()`
pub fn gettempdir() -> PathBuf {
    ["TMPDIR", "TEMP", "TMP"].iter().filter_map(std::env::var_os).filter(|v| !v.is_empty()).map(PathBuf::from).find(|p| p.is_dir())
        .unwrap_or_else(std::env::temp_dir)
}

/// ファイルがあれば消す（自分で作った試聴・再生のファイルだけに使う）
fn remove(path: &Path) -> Result<()> {
    if path.exists() { std::fs::remove_file(path).map_err(|e| PcError::os(&e, path)) } else { Ok(()) }
}

#[derive(Debug, Clone, PartialEq)]
pub struct Preview { pub original: PathBuf, pub processed: PathBuf, pub start: f64, pub seconds: f64, pub before_db: f64, pub after_db: f64 }

/// 最初の 3 分から声のある 15 秒を選び、元の音と加工した音を WAV にする（音量・ノイズゲート・左右だけ）。
pub fn make_preview(info: &AudioInfo, effects: &Effects, folder: Option<&Path>, cancel: &Cancel, step: Step) -> Result<Preview> {
    let effects = effects.for_preview();
    let o = boost::open(info, None, None)?;
    let (rate, channels) = (o.rate, o.channels);
    let target = out_channels(channels, &effects.channels);
    let limit = (PREVIEW_SCAN_SECONDS * rate / block_frames(rate)) as usize;
    let mut raw: Vec<Vec<u8>> = vec![];
    let (mut peaks, mut squares, mut frames) = (vec![], vec![], vec![]);
    let mut source = Blocks::new(o.chunks, (block_frames(rate) * channels * 2) as usize);
    while source.advance()? && raw.len() < limit {
        let (k, block) = (raw.len(), source.current());
        let converted = convert(block, channels, &effects.channels, target)?;
        let (peak, square) = pcm::block_stats(&converted);
        peaks.push(peak);
        squares.push(square);
        frames.push(converted.len() as u32 / (2 * target));
        raw.push(block.to_vec());
        if k % 400 == 0 {
            cancel.check()?;
            if let Some(step) = step {
                step(min(0.9, k as f64 / limit.max(1) as f64), "試しに聴く所を選んでいます");
            }
        }
    }
    drop(source);
    if raw.is_empty() {
        return Err(decode("音のデータがありません（0 秒）"));
    }
    let block_seconds = boost::block_seconds(rate);
    let plan = make_plan(&peaks, &squares, &frames, rate, &effects)?;
    let width = raw.len().min((PREVIEW_SECONDS / block_seconds) as usize);
    let mut count: i64 = plan.active[..width].iter().map(|&a| a as i64).sum();
    let (mut best, mut best_count) = (0, count);
    for start in 1..raw.len() - width + 1 { // 声がいちばん多い 15 秒
        count += plan.active[start + width - 1] as i64 - plan.active[start - 1] as i64;
        if count > best_count {
            (best, best_count) = (start, count);
        }
    }
    let folder = folder.map(Path::to_path_buf).unwrap_or_else(gettempdir);
    let original = folder.join(format!("PhotoCleaner_試聴_元_{}.wav", std::process::id()));
    let processed = folder.join(format!("PhotoCleaner_試聴_後_{}.wav", std::process::id()));
    remove(&original)?;
    remove(&processed)?;
    let (mut before, mut after) = (Sum::default(), Sum::default());
    let mut a = WavWriter::new(&original, rate, channels)?;
    let mut b = WavWriter::new(&processed, rate, target)?;
    let mut write = || -> Result<()> {
        for k in best..best + width {
            a.write(&raw[k])?;
            let gain = pcm::safe_gain(plan.gains[k], peaks[k]);
            b.write(&pcm::apply_gain(&convert(&raw[k], channels, &effects.channels, target)?, gain, peaks[k])?)?;
            if plan.active[k] != 0 {
                before.add(squares[k]);
                after.add(squares[k] * pynum::pow(gain as f64 / pcm::GAIN_ONE as f64, 2.0));
            }
        }
        Ok(())
    };
    let r = write();
    a.close()?;
    b.close()?;
    r?;
    let before_db = if before.count > 0 { boost::db(before.mean()) } else { plan.speech_db };
    let after_db = if after.count > 0 { boost::db(after.mean()) } else { before_db };
    Ok(Preview { original, processed, start: best as f64 * block_seconds, seconds: width as f64 * block_seconds, before_db, after_db })
}

/// 編集前のかたまり start_block から seconds 秒ぶんの音（16 ビット・stats.channels チャンネル）を作る。
///
/// processed=false … 編集前（左右の変換だけをした音。波形の「編集前」と同じ）
/// processed=true  … 編集後（削る所は飛ばし、倍率を掛ける。保存のときと同じ計算）
/// ファイルの途中から読むので、長い録音の後ろの方でもすぐに作れる。
#[allow(clippy::too_many_arguments)]
pub fn render_clip(items: &[AudioInfo], rates: &[Option<u32>], stats: &Stats, plan: &Plan, mode: &str, start_block: i64, seconds: f64,
                   processed: bool, cancel: &Cancel) -> Result<Vec<u8>> {
    let (rate, target, n) = (stats.rate, stats.channels, stats.peaks.len());
    let start_block = start_block.min(n as i64 - 1).max(0) as usize;
    let want = pynum::int(seconds * rate as f64)? * target as i64 * 2;
    let limit = want * CLIP_READ_LIMIT;
    let index = stats.starts.iter().rposition(|&s| s <= start_block).unwrap_or(0);
    let local = match stats.starts.get(index) {
        Some(&s) => stats.frames[s..start_block].iter().map(|&f| f as i64).sum(),
        None => start_block as i64,
    };
    let mut out: Vec<u8> = vec![];
    let mut read = 0i64;
    let mut k = start_block;
    let cut = |mut out: Vec<u8>| {
        out.truncate(want.max(0) as usize);
        out
    };
    for i in index..items.len() {
        let o = boost::open(&items[i], rates[i], Some(if i == index { local } else { 0 }))?;
        let mut blocks = Blocks::new(o.chunks, (block_frames(o.rate) * o.channels * 2) as usize);
        while blocks.advance()? {
            if k >= n || out.len() as i64 >= want || read >= limit {
                return Ok(cut(out));
            }
            let block = convert(blocks.current(), o.channels, mode, target)?;
            read += block.len() as i64;
            if !processed {
                out.extend_from_slice(&block);
            } else if plan.keep[k] != 0 {
                let peak = stats.peaks[k];
                out.extend_from_slice(&pcm::apply_gain(&block, pcm::safe_gain(plan.gains[k], peak), peak)?);
            }
            k += 1;
            if k % 200 == 0 {
                cancel.check()?;
            }
        }
    }
    Ok(cut(out))
}

/// 再生用の WAV を書く（前のものがあれば置き換える）。
pub fn write_clip(data: &[u8], rate: u32, channels: u32, path: &Path) -> Result<PathBuf> {
    remove(path)?;
    let mut w = WavWriter::new(path, rate, channels)?;
    let r = w.write(data);
    w.close()?;
    r?;
    Ok(path.into())
}
