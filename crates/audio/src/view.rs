//! 波形の窓（gui/waveform_window.py）の、画面でない計算：表示の範囲・目盛り・線の位置・説明の文・再生の位置。
//!
//! 表示の範囲（view）は、編集前のかたまりの番号 [a, b)。w・h は絵の幅と高さ（目盛りを除いた、画素の数）。

use std::path::{Path, PathBuf};

use pc_base::errors::{Cancel, PcError, Result};

use crate::boost::AudioInfo;
use crate::effects::*;
use crate::pynum::{fixed, max, min, signed, sum};
use crate::waveform::{self as wf, Waveform};

pub type View = (i64, i64);
pub const PLAY_LENGTHS: [(&str, f64); 3] = [("10 秒", 10.0), ("30 秒", 30.0), ("60 秒", 60.0)];
pub const MIN_VIEW_SECONDS: f64 = 2.0;

fn span(v: View) -> f64 { (v.1 - v.0) as f64 }
/// 真ん中の線の位置と、真ん中から端までの長さ
pub fn middle(h: i64) -> (f64, f64) { (h as f64 / 2.0, h as f64 / 2.0 - 2.0) }

// ---------------------------------------------------------------- 表示の範囲

/// いちばん拡大したときの、かたまりの数
pub fn min_blocks(wave: Option<&Waveform>) -> i64 { wave.map_or(1, |w| ((MIN_VIEW_SECONDS / w.block_seconds) as i64).max(8)) }

/// 拡大・縮小する。n は全部のかたまりの数、x はマウスの位置（None は真ん中）、width は窓の幅。
pub fn zoom(n: i64, view: View, factor: f64, x: Option<i64>, width: i64, min_blocks: i64) -> View {
    let part = x.map_or(0.5, |x| x as f64 / width.max(1) as f64);
    let center = view.0 as f64 + span(view) * part;
    let s = min_blocks.max(n.min((span(view) * factor) as i64));
    let a = max(0.0, min((n - s) as f64, center - s as f64 * part)) as i64;
    (a, a + s)
}

/// 横の帯を、全体の fraction の所へ動かす
pub fn scroll_to(n: i64, view: View, fraction: f64) -> View { place(n, view, (fraction * n as f64) as i64) }

/// 横の帯を少しずつ動かす（pages なら 1 画面ぶんずつ）
pub fn scroll_by(n: i64, view: View, amount: i64, pages: bool) -> View {
    let s = view.1 - view.0;
    place(n, view, view.0 + amount * if pages { s } else { s.div_euclid(10).max(1) })
}
fn place(n: i64, view: View, a: i64) -> View {
    let s = view.1 - view.0;
    let a = a.min(n - s).max(0);
    (a, a + s)
}

/// 横の位置 x に当たる、かたまりの番号
pub fn block_at(view: View, w: i64, x: f64) -> i64 { (view.0 as f64 + span(view) * max(0.0, min(1.0, x / w as f64))) as i64 }

/// かたまり k の横の位置
pub fn x_of(view: View, w: i64, k: f64) -> f64 { (k - view.0 as f64) / (view.1 - view.0).max(1) as f64 * w as f64 }

// ---------------------------------------------------------------- 描くもの

/// 列ごとの (薄い色の半分の高さ, 濃い色の半分の高さ)。0.5 より小さいものは描かない。
pub fn bars(peaks: &[i32], squares: &[f64], a: i64, b: i64, w: i64, h: i64, scale: &str) -> Vec<(f64, f64)> {
    let half = middle(h).1;
    let (p, s) = wf::columns(peaks, squares, a, b, w);
    p.into_iter().zip(s).map(|(p, s)| (wf::height(wf::peak_db(p as f64), scale) * half, wf::height(wf::square_db(s), scale) * half)).collect()
}

/// 時間の目盛り：(横の位置, 文字)
pub fn ruler(start_seconds: f64, seconds: f64, w: i64) -> Vec<(f64, String)> {
    let mut out = vec![];
    if seconds <= 0.0 {
        return out;
    }
    let step = wf::tick_step(seconds, (w / 120).max(2));
    let mut t = if start_seconds % step != 0.0 { ((start_seconds / step) as i64 + 1) as f64 * step } else { start_seconds };
    while t <= start_seconds + seconds {
        out.push(((t - start_seconds) / seconds * w as f64, format_time(t)));
        t += step;
    }
    out
}

/// 大きさ db の横線（上, 下）の位置
pub fn hline(db: f64, h: i64, scale: &str) -> (f64, f64) {
    let (mid, half) = middle(h);
    let offset = wf::height(db, scale) * half;
    (mid - offset, mid + offset)
}

/// 赤く塗る「削る所」（横の位置の始めと終わり）
pub fn removed_runs(wave: &Waveform, (a, b): View, w: i64) -> Vec<(i64, i64)> {
    let mut out = vec![];
    let mut run = None;
    for x in 0..=w {
        let lo = a + (b - a) * x / w;
        let hi = (lo + 1).max(a + (b - a) * (x + 1) / w);
        let removed = x < w && wave.kept_part(lo, hi.min(wave.blocks())) < 0.5;
        match run {
            None if removed => run = Some(x),
            Some(from) if !removed => {
                out.push((from, x));
                run = None;
            }
            _ => {}
        }
    }
    out
}

/// 倍率の線（途切れる所で分ける。1 本は x, y, x, y, …）
pub fn gain_curve(wave: &Waveform, (a, b): View, w: i64, h: i64) -> Vec<Vec<f64>> {
    let (mid, half) = middle(h);
    let mut lines = vec![vec![]];
    for x in 0..w {
        let k = (wave.blocks() - 1).min(a + (b - a) * x / w + ((b - a) / w / 2).max(0));
        match wave.gain_at(k) {
            None => lines.push(vec![]),
            Some(g) => {
                let g = max(-wf::GAIN_RANGE_DB, min(wf::GAIN_RANGE_DB, g));
                lines.last_mut().unwrap().extend([x as f64, mid - g / wf::GAIN_RANGE_DB * half]);
            }
        }
    }
    lines.retain(|l| l.len() >= 4);
    lines
}

/// 切り取りの線：(横の位置, 文字)
pub fn cut_marks(wave: &Waveform, effects: &Effects, view: View, w: i64) -> Vec<(f64, &'static str)> {
    [(effects.cut_start, "切り取り始め"), (effects.cut_end, "切り取り終わり")].into_iter().filter_map(|(t, label)| {
        let k = t? / wave.block_seconds;
        (view.0 as f64 <= k && k <= view.1 as f64).then(|| (x_of(view, w, k), label))
    }).collect()
}

/// 編集後の、分割の線：(横の位置, 文字)
pub fn split_marks(wave: &Waveform, view: View, w: i64) -> Vec<(f64, String)> {
    let (j0, j1) = wave.after_range(view.0, view.1);
    let s = wave.segment_blocks;
    if s == 0 || j1 <= j0 {
        return vec![];
    }
    ((j0 / s + 1) * s..j1).step_by(s as usize).map(|j| ((j - j0) as f64 / (j1 - j0) as f64 * w as f64, format!("_{:02} から", j / s + 1))).collect()
}

// ---------------------------------------------------------------- マウス

/// オレンジの点線（無音とみなす大きさ）をつかんだか
pub fn grabs_quiet_line(wave: &Waveform, y: f64, h: i64, scale: &str) -> bool {
    let (top, bottom) = hline(wave.quiet_db, h, scale);
    (y - top).abs().min((y - bottom).abs()) <= 6.0
}

/// 点線を y まで動かしたときの、無音とみなす大きさ（1 dB きざみ）
pub fn drag_quiet(y: f64, h: i64, scale: &str) -> f64 {
    let (mid, half) = middle(h);
    wf::db_from_height((y - mid).abs() / half, scale).round_ties_even().clamp(QUIET_RANGE.0, QUIET_RANGE.1)
}

/// マウスを動かした所の説明
pub fn hover_text(stats: &Stats, wave: Option<&Waveform>, view: View, w: i64, x: f64) -> String {
    let k = block_at(view, w, x);
    let bs = wave.map_or_else(|| stats.block_seconds(), |w| w.block_seconds);
    let hi = (k + 1).max((k as f64 + span(view) / w.max(1) as f64) as i64);
    let mean = |v: &[f64], a: i64, b: i64| {
        let at = |i: i64| i.clamp(0, v.len() as i64) as usize;
        sum(v[at(a)..at(b)].iter().copied()) / (b - a) as f64
    };
    let mut text = format!("{}　編集前 {} dB", format_time(k as f64 * bs), fixed(wf::square_db(mean(&stats.squares, k, hi)), 0));
    let Some(wave) = wave else { return text };
    let Some(gain) = wave.gain_at(k) else { return text + "　→ 削る所" };
    let j = wave.after_at(k);
    let jj = wave.after_blocks().min(j + (hi - k).max(1));
    if jj > j {
        text += &format!("　→ 編集後 {} の所 {} dB（倍率 {} dB）", format_time(j as f64 * bs), fixed(wf::square_db(mean(&wave.after_squares, j, jj)), 0), signed(gain, 1));
    }
    text
}

/// 編集後をクリック：(その所に当たる編集前のかたまり, 説明)
pub fn after_click(wave: &Waveform, view: View, w: i64, x: f64) -> Option<(i64, String)> {
    let (j0, j1) = wave.after_range(view.0, view.1);
    if wave.after_blocks() == 0 || j1 <= j0 {
        return None;
    }
    let j = (wave.after_blocks() - 1).min(block_at((j0, j1), w, x));
    let k = wave.after_index[j as usize] as i64;
    let at = |k: i64| format_time(k as f64 * wave.block_seconds);
    Some((k, format!("再生位置：編集後 {}（編集前 {}）", at(j), at(k))))
}

// ---------------------------------------------------------------- 説明の文

/// 上の説明（加工・長さ・大きさ）。message は「いまの入力では描けない」理由（無ければ空）。
pub fn info_text(wave: &Waveform, plan: &Plan, effects: &Effects, message: &str) -> Result<String> {
    let at = |k: i64| format_time(k as f64 * wave.block_seconds);
    let mut text = format!("元 {} → 加工後 {}", at(wave.blocks()), at(wave.after_blocks()));
    if wave.segment_blocks != 0 {
        text += &format!("（{} 個に分割）", (wave.after_blocks() + wave.segment_blocks - 1) / wave.segment_blocks);
    }
    let peak = wave.after_peaks.iter().copied().max().unwrap_or(0);
    text += &format!("・いちばん大きい所 {} dB・雑音 {} dB", fixed(wf::peak_db(peak as f64), 1), fixed(plan.noise_db, 0));
    text += &format!("・無音とみなす大きさ {} dB（{}）", fixed(plan.quiet_db, 0), if effects.quiet_db.is_some() { "手で決めた値" } else { "自動" });
    if !plan.notes.is_empty() {
        text += &format!("／{}", plan.notes.join("・"));
    }
    if !message.is_empty() {
        text = format!("{message}（いまの入力では描けないため、前の加工のまま表示しています）\n{text}");
    }
    Ok(format!("加工：{}\n{text}", effects.describe()?))
}

// ---------------------------------------------------------------- 再生

/// 再生を始めるかたまり。編集後のときは、再生位置より後で最初に残るかたまり。
pub fn start_block(wave: &Waveform, cursor: Option<i64>, view: View, processed: bool) -> Result<i64> {
    let start = cursor.unwrap_or(view.0);
    if !processed {
        return Ok(start);
    }
    wave.after_index.get(wave.after_at(start) as usize).map(|&k| k as i64).ok_or_else(|| PcError::value("再生位置より後ろは、加工すると残りません"))
}

/// 再生する WAV を作る。(ファイル, 始めのかたまり, 長さ・秒)
#[allow(clippy::too_many_arguments)]
pub fn prepare_clip(items: &[AudioInfo], rates: &[Option<u32>], stats: &Stats, plan: &Plan, wave: &Waveform, mode: &str, cursor: Option<i64>,
                    view: View, seconds: f64, processed: bool, path: &Path, cancel: &Cancel) -> Result<(PathBuf, i64, f64)> {
    let start = start_block(wave, cursor, view, processed)?;
    let data = render_clip(items, rates, stats, plan, mode, start, seconds, processed, cancel)?;
    if data.is_empty() {
        return Err(PcError::value("再生する音がありません"));
    }
    let path = write_clip(&data, stats.rate, stats.channels, path)?;
    Ok((path, start, data.len() as f64 / (2 * stats.channels as u64 * stats.rate as u64) as f64))
}

/// 再生用のファイルの置き場所
pub fn clip_path() -> PathBuf { gettempdir().join(format!("PhotoCleaner_再生_{}.wav", std::process::id())) }

/// 鳴らし始めてから elapsed 秒の、いま鳴っている所 (編集前のかたまり, 編集後のかたまり)。終わっていれば None。
pub fn play_position(wave: &Waveform, processed: bool, start: i64, length: f64, elapsed: f64) -> Option<(i64, Option<i64>)> {
    if elapsed > length {
        return None;
    }
    let steps = (elapsed / wave.block_seconds) as i64;
    if !processed {
        let k = (wave.blocks() - 1).min(start + steps);
        return Some((k, (!wave.removed(k)).then(|| wave.after_at(k))));
    }
    let j = (wave.after_blocks() - 1).min(wave.after_at(start) + steps);
    Some((wave.after_index[j as usize] as i64, Some(j)))
}

/// 青い線（再生位置）の横の位置：(編集前, 編集後)。position が None のときは、置いた再生位置 cursor に出す。
pub fn playhead(wave: &Waveform, position: Option<(i64, Option<i64>)>, cursor: Option<i64>, view: View, w: i64) -> (Option<f64>, Option<f64>) {
    let Some((k, j)) = position.or(cursor.map(|k| (k, None))) else { return (None, None) };
    let j = j.or_else(|| (!wave.removed(k)).then(|| wave.after_at(k)));
    let (j0, j1) = wave.after_range(view.0, view.1);
    let before = (view.0 <= k && k <= view.1).then(|| x_of(view, w, k as f64));
    let after = j.filter(|&j| j0 <= j && j <= j1 && j1 > j0).map(|j| (j - j0) as f64 / (j1 - j0) as f64 * w as f64);
    (before, after)
}

/// 秒数の選択肢（「10 秒」など）→ 秒
pub fn play_length(label: &str) -> f64 { PLAY_LENGTHS.iter().find(|p| p.0 == label).map_or(10.0, |p| p.1) }

/// 進み具合の文（波形を作っている間）
pub fn loading_text(part: f64, text: &str) -> String { format!("波形を作っています… {}%　{text}", fixed(part * 100.0, 0)) }

/// 選んだ範囲の説明
pub fn selection_text((a, b): View, block_seconds: f64) -> String {
    let at = |k: i64| format_time(k as f64 * block_seconds);
    format!("選んだ範囲：{} 〜 {}（{}）", at(a), at(b), at(b - a))
}
