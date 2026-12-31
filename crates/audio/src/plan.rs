//! かたまりごとに、残すかと倍率を決める（effects の説明の「計算」）。
//!
//!   残すか … 切り取りの範囲・無音を詰める
//!   倍率   … ノイズゲート ＋ 音量（小さい声を聞きやすく／ノーマライズ／dB 指定）
//!            → 割れないよう抑える（-1 dB を超えない。先読みして少しずつ）
//!            → フェード、無音を詰めたつなぎ目は短く絞ってブツッとさせない
//!
//! 計算の順は前の版（Python）のまま。順を変えると、浮動小数点の最後の桁が変わる。

use pc_base::errors::{PcError, Result};

use crate::boost::{self, percentile, SILENCE_DB};
use crate::effects::*;
use crate::pynum::{self, log10, max, min, pow10};
use crate::pcm;

#[derive(Debug, Clone)]
pub struct Plan {
    /// かたまりごとに 1（残す）か 0（削る）
    pub keep: Vec<u8>,
    /// かたまりごとの倍率（1/4096 単位。残さないかたまりは 0）
    pub gains: Vec<i32>,
    pub gains_db: Vec<f64>,
    pub noise_db: f64,
    pub speech_db: f64,
    /// 声がある所か（1 か 0）
    pub active: Vec<u8>,
    /// 分割の長さ（0 は分けない）
    pub segment_frames: i64,
    pub notes: Vec<String>,
    /// 無音とみなした大きさ（これ以下を無音・雑音だけの所とした）
    pub quiet_db: f64,
}

impl Plan {
    pub fn typical_gain_db(&self) -> f64 {
        let pick = |voice: bool| sample((0..self.keep.len()).filter(|&k| self.keep[k] != 0 && (!voice || self.active[k] != 0)).map(|k| self.gains_db[k]));
        let mut picked = pick(true);
        if picked.is_empty() {
            picked = pick(false);
        }
        if picked.is_empty() { 0.0 } else { percentile(picked, 0.5) }
    }
    pub fn kept_blocks(&self) -> usize { self.keep.iter().map(|&k| k as usize).sum() }
}

/// 割合（何パーセントの所）を求めるための値。多すぎるときは間引く。
fn sample(values: impl Iterator<Item = f64>) -> Vec<f64> {
    const LIMIT: usize = 200_000;
    let picked: Vec<f64> = values.collect();
    if picked.len() <= LIMIT {
        return picked;
    }
    let step = picked.len() as f64 / LIMIT as f64;
    (0..LIMIT).map(|i| picked[(i as f64 * step) as usize]).collect()
}

/// 右どなり（次のかたまり）より step を超えて大きい所を、右から順に抑える
fn limit_from_right(v: &mut [f64], step: f64) {
    for k in (0..v.len().saturating_sub(1)).rev() {
        if v[k] > v[k + 1] + step {
            v[k] = v[k + 1] + step;
        }
    }
}
/// 左どなり（前のかたまり）より step を超えて大きい所を、左から順に抑える
fn limit_from_left(v: &mut [f64], step: f64) {
    for k in 1..v.len() {
        if v[k] > v[k - 1] + step {
            v[k] = v[k - 1] + step;
        }
    }
}

pub fn make_plan(peaks: &[i32], squares: &[f64], frames: &[u32], rate: u32, effects: &Effects) -> Result<Plan> {
    let n = peaks.len();
    let block = boost::block_seconds(rate);
    let rate_f = rate as f64;
    let mut notes: Vec<String> = vec![];
    let mut keep = vec![1u8; n];
    if effects.cutting() {
        let (start, end) = (effects.cut_start.unwrap_or(0.0), effects.cut_end.unwrap_or(f64::INFINITY));
        let mut t = 0i64;
        for k in 0..n {
            let at = t as f64 / rate_f;
            keep[k] = (start <= at && at < end) as u8;
            t += frames[k] as i64;
        }
        if !keep.contains(&1) {
            return Err(PcError::value(format!("切り取りの範囲（{}）に音がありません（長さ {}）", effects.describe()?, try_format_time(t as f64 / rate_f)?)));
        }
    }

    let env = boost::envelope(squares, block, boost::ENV_SECONDS);
    let fast = boost::envelope(squares, block, FAST_ENV_SECONDS);
    let kept = |v: &[f64], ok: &dyn Fn(usize) -> bool| sample((0..n).filter(|&k| keep[k] != 0 && ok(k)).map(|k| v[k]));
    let noise = percentile(kept(&fast, &|k| fast[k] > SILENCE_DB), 0.1);
    let quiet_line = effects.quiet_db.unwrap_or_else(|| max(noise + boost::GATE_DB, SILENCE_DB));
    let silent: Vec<bool> = fast.iter().map(|&e| e <= quiet_line).collect();
    drop(fast);
    let active: Vec<u8> = env.iter().map(|&e| (e > noise + boost::SPEECH_ABOVE_NOISE_DB && e > SILENCE_DB) as u8).collect();
    let mut speech_values = kept(&env, &|k| active[k] != 0);
    if speech_values.is_empty() {
        speech_values = kept(&env, &|k| env[k] > SILENCE_DB);
    }
    let speech = percentile(speech_values, 0.6);

    if !effects.trim.is_empty() {
        trim(&mut keep, &silent, block, effects.trim == TRIM_PAUSES, &mut notes)?;
    }

    // 音量（ノイズゲートを掛けたあとの音に対して決める）。gains_db に足し込んでいく
    let attack = boost::ATTACK_DB_PER_SECOND * block;
    let release = boost::RELEASE_DB_PER_SECOND * block;
    let gate_db = effects.gate.then(|| gate_curve(&silent, block, effects.gate_db));
    let mut gains_db = if effects.volume == VOL_BOOST {
        let mut g = boost::boost_curve(&env, noise, speech, effects.level);
        limit_from_right(&mut g, attack);
        limit_from_left(&mut g, release);
        g
    } else {
        let mut value = 0.0;
        if effects.volume == VOL_NORMALIZE {
            let loudest = (0..n).filter(|&k| keep[k] != 0)
                .map(|k| peaks[k] as f64 * gate_db.as_ref().map_or(1.0, |g| pow10(g[k] / 20.0)))
                .reduce(max).unwrap_or(0.0);
            if loudest <= 0.0 {
                notes.push("無音のため、ノーマライズしませんでした".into());
            } else {
                value = boost::CEILING_DB - 20.0 * log10(loudest / pcm::FULL_SCALE as f64);
                if value > NORMALIZE_LIMIT_DB {
                    notes.push(format!("とても小さい録音のため、上げる量を {NORMALIZE_LIMIT_DB:.0} dB までにしました"));
                    value = NORMALIZE_LIMIT_DB;
                }
            }
        } else if effects.volume == VOL_GAIN {
            value = effects.gain_db;
        }
        vec![value; n]
    };
    drop(env);
    if let Some(gate) = gate_db {
        gains_db.iter_mut().zip(gate).for_each(|(g, d)| *g += d);
    }

    // 割れないよう抑える量（先読みして少しずつ下げ、ゆっくり戻す）
    let ceiling = pcm::FULL_SCALE as f64 * pow10(boost::CEILING_DB / 20.0);
    // 上げない所（倍率 0 dB 以下）は割れないので抑えない。元から -1 dB を超えている所も、元の大きさまでは残す
    let mut reduce: Vec<f64> = (0..n).map(|k| {
        if peaks[k] <= 0 {
            return 0.0;
        }
        min(0.0, max(20.0 * log10(ceiling / peaks[k] as f64), min(gains_db[k], 0.0)) - gains_db[k])
    }).collect();
    limit_from_right(&mut reduce, attack);
    limit_from_left(&mut reduce, release);
    gains_db.iter_mut().zip(reduce).for_each(|(g, r)| *g += r);

    let mut gains = Vec::with_capacity(n);
    for k in 0..n {
        gains.push(if keep[k] != 0 { pynum::int(pcm::GAIN_ONE as f64 * pow10(gains_db[k] / 20.0))? as i32 } else { 0 });
    }
    // フェード・つなぎ目（音を小さくするだけなので、割れることはない）
    shape(&mut gains, &keep, pynum::int(effects.fade_in / block)?, pynum::int(effects.fade_out / block)?);
    let segment_frames = pynum::int(effects.split_minutes * 60.0 * rate_f)?;
    if segment_frames != 0 {
        let left: i64 = (0..n).filter(|&k| keep[k] != 0).map(|k| frames[k] as i64).sum();
        if left as f64 / segment_frames as f64 > MAX_SEGMENTS as f64 {
            return Err(PcError::value(format!("分割すると {MAX_SEGMENTS} 個を超えます。分割の長さを長くしてください")));
        }
    }
    Ok(Plan { keep, gains, gains_db, noise_db: noise, speech_db: speech, active, segment_frames, notes, quiet_db: quiet_line })
}

/// 無音を詰める（keep を 0 にする）
fn trim(keep: &mut [u8], silent: &[bool], block: f64, pauses: bool, notes: &mut Vec<String>) -> Result<()> {
    let order: Vec<usize> = (0..keep.len()).filter(|&k| keep[k] != 0).collect();
    let loud = |i: &usize| !silent[order[*i]];
    let Some(first_loud) = (0..order.len()).find(loud) else {
        notes.push("無音だけのため、無音を詰めませんでした".into());
        return Ok(());
    };
    let last_loud = (0..order.len()).rev().find(loud).unwrap();
    let margin = (TRIM_MARGIN / block) as usize;
    let (first, last) = (first_loud.saturating_sub(margin), (order.len() - 1).min(last_loud + margin));
    let mut removed = 0i64;
    for i in (0..first).chain(last + 1..order.len()) {
        keep[order[i]] = 0;
        removed += 1;
    }
    if pauses {
        let (min_run, keep_run) = ((PAUSE_MIN / block) as usize, (PAUSE_KEEP / block) as usize);
        let mut i = first;
        while i <= last {
            let mut j = i;
            if silent[order[i]] {
                while j < last && silent[order[j + 1]] {
                    j += 1;
                }
                if j - i + 1 > min_run {
                    for m in i + keep_run..(j + 1).saturating_sub(keep_run) {
                        keep[order[m]] = 0;
                        removed += 1;
                    }
                }
            }
            i = j + 1;
        }
    }
    let cut_seconds = removed as f64 * block;
    if cut_seconds >= 0.05 {
        notes.push(format!("無音を {} 詰めました", try_format_time(cut_seconds)?));
    }
    Ok(())
}

/// フェードと、無音を詰めたつなぎ目を絞る（倍率に掛ける）。
fn shape(gains: &mut [i32], keep: &[u8], fade_in: i64, fade_out: i64) {
    let kept: Vec<usize> = (0..keep.len()).filter(|&k| keep[k] != 0).collect();
    let mut scale = |k: usize, part: f64| gains[k] = (gains[k] as f64 * part) as i32;
    for (count, &k) in kept.iter().take(fade_in.max(0) as usize).enumerate() {
        scale(k, (count as f64 + 0.5) / fade_in as f64);
    }
    for (count, &k) in kept.iter().rev().take(fade_out.max(0) as usize).enumerate() {
        scale(k, (count as f64 + 0.5) / fade_out as f64);
    }
    for i in 1..kept.len() { // つなぎ目：前に残したかたまりから飛んでいる所
        if kept[i] - kept[i - 1] > 1 {
            let part = |j: usize| (j + 1) as f64 / (JOIN_RAMP_BLOCKS + 1) as f64;
            kept[..i].iter().rev().take(JOIN_RAMP_BLOCKS).enumerate().for_each(|(j, &k)| scale(k, part(j)));
            kept[i..].iter().take(JOIN_RAMP_BLOCKS).enumerate().for_each(|(j, &k)| scale(k, part(j)));
        }
    }
}

/// ノイズゲートの倍率（dB）。声の少し前から開き、声が終わってもしばらく開いておく。
pub(crate) fn gate_curve(silent: &[bool], block: f64, depth: f64) -> Vec<f64> {
    let n = silent.len();
    let (early, hold) = ((GATE_OPEN_EARLY / block) as i64, (GATE_HOLD / block) as i64);
    let mut curve = vec![depth; n];
    let mut last = -1_000_000_000i64;
    for k in 0..n { // 声のあと hold までは開いておく
        if !silent[k] {
            last = k as i64;
        }
        if k as i64 - last <= hold {
            curve[k] = 0.0;
        }
    }
    let mut following = 1_000_000_000i64;
    for k in (0..n).rev() { // 声の early 前から開く
        if !silent[k] {
            following = k as i64;
        }
        if following - k as i64 <= early {
            curve[k] = 0.0;
        }
    }
    let up = -depth / max(1.0, GATE_OPEN_SECONDS / block);
    let down = -depth / max(1.0, GATE_CLOSE_SECONDS / block);
    for k in (0..n.saturating_sub(1)).rev() { // 開くのは先回りして（声の頭を切らない）
        if curve[k] < curve[k + 1] - up {
            curve[k] = curve[k + 1] - up;
        }
    }
    for k in 1..n { // 閉じるのはゆっくり
        if curve[k] < curve[k - 1] - down {
            curve[k] = curve[k - 1] - down;
        }
    }
    curve
}
