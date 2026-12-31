//! 波形の表示に使う数字（画面から独立した計算だけ）。
//!
//! 編集前は 1 回目に測った「かたまり（約 5 ミリ秒）ごとの、いちばん大きい値と 2 乗の平均」をそのまま使う。
//! 編集後は、加工の計画（残すか・倍率）をそれに当てはめて作る。音を書き出し直さないので、加工を変えても
//! すぐに描き直せる（保存するときと同じ計画なので、見たとおりに保存される）。

use std::sync::Arc;

use crate::boost::{block_frames, block_seconds};
use crate::effects::{Plan, Stats};
use crate::pcm;
use crate::pynum::{log10, max, min, pow10, sum};

/// dB の目盛りの下端
pub const DB_FLOOR: f64 = -60.0;
/// 倍率の線の目盛り（上 +40 dB・下 -40 dB）
pub const GAIN_RANGE_DB: f64 = 40.0;

#[derive(Debug, Clone)]
pub struct Waveform {
    pub rate: u32,
    pub block_seconds: f64,
    /// 編集前（かたまりごと）
    pub peaks: Arc<Vec<i32>>,
    pub squares: Arc<Vec<f64>>,
    /// keep_prefix[k] = かたまり k より前に残すかたまりの数（長さ n + 1）
    pub keep_prefix: Vec<i32>,
    /// 編集後の j 番目のかたまりが、編集前の何番目か
    pub after_index: Vec<i32>,
    pub after_peaks: Vec<i32>,
    pub after_squares: Vec<f64>,
    /// かたまりごとの実際の倍率（dB。残さない所は NaN。removed() で確かめる）
    pub gains_db: Vec<f64>,
    pub quiet_db: f64,
    pub noise_db: f64,
    /// 分割の長さ（かたまりの数。0 は分けない）
    pub segment_blocks: i64,
}

impl Waveform {
    fn gain(&self, k: i64) -> f64 { self.gains_db[k.min(self.gains_db.len() as i64 - 1).max(0) as usize] }

    /// かたまり k は削る所か。
    pub fn removed(&self, k: i64) -> bool { self.gain(k).is_nan() }
    pub fn gain_at(&self, k: i64) -> Option<f64> { Some(self.gain(k)).filter(|g| !g.is_nan()) }
    pub fn blocks(&self) -> i64 { self.peaks.len() as i64 }
    pub fn after_blocks(&self) -> i64 { self.after_peaks.len() as i64 }

    /// 編集前のかたまり k より前に、残すかたまりがいくつあるか（範囲の外は端に合わせる）
    pub fn after_at(&self, k: i64) -> i64 { self.keep_prefix[k.min(self.blocks()).max(0) as usize] as i64 }

    /// 編集前の範囲 [a, b) に当たる、編集後の範囲。
    pub fn after_range(&self, a: i64, b: i64) -> (i64, i64) { (self.after_at(a), self.after_at(b)) }

    /// 編集前の範囲 [a, b) のうち、残す割合。
    pub fn kept_part(&self, a: i64, b: i64) -> f64 {
        if b <= a { 1.0 } else { (self.after_at(b) - self.after_at(a)) as f64 / (b - a) as f64 }
    }
}

/// 測った結果と計画から、表示する数字を作る。
pub fn build(stats: &Stats, plan: &Plan) -> Waveform {
    let n = stats.peaks.len();
    let kept = plan.kept_blocks();
    let mut keep_prefix = Vec::with_capacity(n + 1);
    let (mut after_index, mut after_peaks, mut after_squares) = (Vec::with_capacity(kept), Vec::with_capacity(kept), Vec::with_capacity(kept));
    let mut gains_db = vec![f64::NAN; n];
    for k in 0..n {
        keep_prefix.push(after_index.len() as i32);
        if plan.keep[k] != 0 {
            let peak = stats.peaks[k];
            let gain = pcm::safe_gain(plan.gains[k], peak) as f64 / pcm::GAIN_ONE as f64;
            after_index.push(k as i32);
            after_peaks.push((peak as f64 * gain) as i32);
            after_squares.push(stats.squares[k] * gain * gain);
            gains_db[k] = if gain > 0.0 { 20.0 * log10(gain) } else { -GAIN_RANGE_DB * 2.0 };
        }
    }
    keep_prefix.push(after_index.len() as i32);
    Waveform { rate: stats.rate, block_seconds: block_seconds(stats.rate), peaks: stats.peaks.clone(), squares: stats.squares.clone(),
        keep_prefix, after_index, after_peaks, after_squares, gains_db, quiet_db: plan.quiet_db, noise_db: plan.noise_db,
        segment_blocks: plan.segment_frames / block_frames(stats.rate) as i64 }
}

/// [a, b) のかたまりを width 列に分け、列ごとの (いちばん大きい値, 2 乗の平均) を返す。
pub fn columns(peaks: &[i32], squares: &[f64], a: i64, b: i64, width: i64) -> (Vec<i32>, Vec<f64>) {
    let span = b - a;
    if span <= 0 || width <= 0 {
        return (vec![], vec![]);
    }
    let len = peaks.len() as i64;
    (0..width).map(|x| {
        let lo = a + span * x / width;
        let hi = (lo + 1).max(a + span * (x + 1) / width);
        let part = lo.clamp(0, len) as usize..hi.clamp(0, len) as usize;
        (peaks[part.clone()].iter().copied().max().unwrap_or(0), sum(squares[part].iter().copied()) / (hi - lo) as f64)
    }).unzip()
}

pub fn peak_db(value: f64) -> f64 { if value > 0.0 { 20.0 * log10(value / pcm::FULL_SCALE as f64) } else { DB_FLOOR - 40.0 } }

pub fn square_db(value: f64) -> f64 {
    if value > 0.0 { 10.0 * log10(value / (pcm::FULL_SCALE as i64 * pcm::FULL_SCALE as i64) as f64) } else { DB_FLOOR - 40.0 }
}

/// 大きさ（dBFS）を、真ん中から端までを 1 とした高さにする。scale は "db" か "amp"（振幅）。
pub fn height(db: f64, scale: &str) -> f64 {
    max(0.0, min(1.0, if scale == "db" { (db - DB_FLOOR) / -DB_FLOOR } else { pow10(db / 20.0) }))
}

pub fn db_from_height(h: f64, scale: &str) -> f64 {
    let h = max(1e-6, min(1.0, h));
    if scale == "db" { DB_FLOOR + h * -DB_FLOOR } else { 20.0 * log10(h) }
}

/// 目盛りの間隔（秒）。だいたい labels 個になる、きりのよい長さ。
pub fn tick_step(seconds: f64, labels: i64) -> f64 {
    [0.1, 0.2, 0.5, 1.0, 2.0, 5.0, 10.0, 15.0, 30.0, 60.0, 120.0, 300.0, 600.0, 900.0, 1800.0, 3600.0, 7200.0]
        .into_iter().find(|step| seconds / step <= labels as f64).unwrap_or(7200.0)
}
