//! 文字や細部をくっきりさせる加工（印刷用）。
//!
//! ・なし     … 加工しない
//! ・シャープ … 細かい輪郭を中心に強める（アンシャープマスク、3 つの広さ）
//! ・鮮明     … 明るさの幅を広げ（薄い文字を濃く・紙を白く）、ざらつきを軽くならしてから輪郭を強める
//! ・強く     … ざらつきを軽くならしてから、広い範囲で輪郭を大きく強める（ぼやけた写真・遠くの文字）
//! ・滑らかに … ギザギザ（ピクセル化した文字）をならしてから、輪郭を軽く整える
//!
//! しくみ:
//! ・色ごとに整数で計算する。画像の端は端の画素を繰り返して扱う（周りに付け足してから計算する）。
//! ・メモリを使いすぎないよう、横長の帯（既定 256 行）ごとに処理する。
//! ・前の版は大きな整数に詰めてまとめて計算していたが、桁はあふれないので、ふつうのループで同じ値になる。
//!
//! 元の写真ファイルは変えない（印刷のために読み込んだ画素だけを加工する）。

use pc_base::{py, Result};

use crate::raster::Raster;

pub const NONE: &str = "none";
pub const SHARP: &str = "sharp";
pub const CLEAR: &str = "clear";
pub const STRONG: &str = "strong";
pub const SMOOTH: &str = "smooth";

pub const MODES: [(&str, &str); 5] = [(NONE, "なし"), (SHARP, "シャープ"), (CLEAR, "鮮明"), (STRONG, "強く"), (SMOOTH, "滑らかに")];
pub const DESCRIPTIONS: [(&str, &str); 5] = [
    (NONE, "加工しません。"),
    (SHARP, "細かい輪郭を強めます。少しぼやけた写真・文字に。"),
    (CLEAR, "薄い文字を濃く・紙を白くしてから輪郭を強めます。かすれた書類・ホワイトボードに。"),
    (STRONG, "輪郭を大きく強めます。ぼやけた写真・遠くの文字に（色や明るさは変えません）。"),
    (SMOOTH, "ギザギザ（ピクセル化した文字）をならしてから、輪郭を軽く整えます。"),
];

fn find(list: &[(&'static str, &'static str)], mode: &str) -> Option<&'static str> {
    list.iter().find(|m| m.0 == mode).map(|m| m.1)
}
pub fn mode_name(mode: &str) -> Option<&'static str> { find(&MODES, mode) }
pub fn description(mode: &str) -> Option<&'static str> { find(&DESCRIPTIONS, mode) }

/// 強さ（1〜5。3 がふつう）
pub const LEVELS: [i64; 5] = [1, 2, 3, 4, 5];
pub const DEFAULT_LEVEL: i64 = 3;
pub const LEVEL_NAMES: [(i64, &str); 5] = [(1, "とても弱く"), (2, "弱く"), (3, "ふつう"), (4, "強めに"), (5, "とても強く")];
pub fn level_name(level: i64) -> Option<&'static str> { LEVEL_NAMES.iter().find(|x| x.0 == level).map(|x| x.1) }

// 強さ（1/16 単位。16 = 1.0 倍）。強さ 1〜5 の順。1 と 5 で 4〜5 倍ちがう
type Amounts = [i32; 5];
// シャープ：細かいぼかし（3×3）・少し広いぼかし（5×5）・広いぼかし（5×5 を 2 回）との差で輪郭を強める
const SHARP_FINE: Amounts = [12, 18, 24, 30, 36];
const SHARP_WIDE: Amounts = [8, 14, 20, 28, 36];
const SHARP_WIDER: Amounts = [4, 10, 16, 24, 34];
// 強く：ざらつきを軽くならしてから、広いぼかし（5×5 を 2 回）・もっと広い平均（8×8・16×16）との差で、
// ぼやけた輪郭を大きく強める（広い平均との差は、ぼやけて薄くなった文字の濃さを戻す）
const STRONG_WIDE: Amounts = [18, 26, 34, 42, 48];
const STRONG_WIDER: Amounts = [12, 18, 24, 32, 38];
const STRONG_LOCAL: Amounts = [6, 10, 16, 22, 30];
// 鮮明：明るさの幅を広げ、中間の明るさを暗くして（文字を太く濃く）から、輪郭と、背景のむら（16×16 の平均との差）を整え、
// 最後に白に近い所を白にする（紙を白く）
const CLEAR_WIDE: Amounts = [10, 16, 22, 30, 40];
const CLEAR_LOCAL: Amounts = [8, 12, 18, 26, 36];
const MAX_GAIN: [f64; 5] = [2.0, 2.5, 3.0, 3.5, 4.0]; // 明るさの幅を広げる上限（倍）
const GAMMA: [f64; 5] = [1.0, 1.15, 1.3, 1.5, 1.75]; // 中間の明るさを暗くする度合い（1.0 は変えない）
const WHITE: [i32; 5] = [250, 238, 226, 212, 198]; // これ以上の明るさは白にする
// 滑らかに：拡大でできたぼやけた階段をならし（回数）、拡大の倍率に合った広さの平均（と、その半分の広さの平均）
// との差で、輪郭を滑らかなまま締める
const SMOOTH_PASSES: [usize; 5] = [1, 1, 2, 2, 3];
const SMOOTH_TIGHTEN: Amounts = [4, 16, 32, 48, 64];
const SMOOTH_TIGHTEN_HALF: Amounts = [2, 10, 22, 34, 46];
pub const BAND_ROWS: usize = 256;

/// ざらつきとみなす差の下限（実際は写真ごとにざらつきの大きさを測って決める。auto_threshold）
fn min_threshold(mode: &str) -> Option<i64> {
    match mode { SHARP => Some(2), STRONG => Some(3), CLEAR => Some(4), SMOOTH => Some(0), _ => None }
}

/// ざらつきの何倍までを強めないか。
/// 強く・鮮明は先にざらつきを軽くならしているので、ざらつきは半分ほどになっている
fn grain_factor(mode: &str) -> f64 {
    match mode { SHARP => 2.0, STRONG | CLEAR => 1.5, _ => 1.0 }
}

/// 「滑らかに」だけは、印刷の細かさまで先に拡大してからギザギザをならす。
///
/// 輪郭を強める加工（シャープ・鮮明・強く）は、元の細かさで行う。ぼやけ・ざらつきの
/// 大きさは元の画素が基準なので、拡大した後では小さなぼかしでは効かないため。
pub fn needs_upscale(mode: &str) -> bool { mode == SMOOTH }

pub fn clamp_level(level: i64) -> i64 { level.clamp(1, 5) }
fn index(level: i64) -> usize { clamp_level(level) as usize - 1 }
pub fn max_gain_for(level: i64) -> f64 { MAX_GAIN[index(level)] }
pub fn gamma_for(level: i64) -> f64 { GAMMA[index(level)] }

// ---------------------------------------------------------------- ぼかし・平均

/// 1 色分の画素（周りに端の画素を付け足した、帯 1 つ分）。
/// 計算のたびに端から数画素は正しくなくなるが、付け足した分の中に収まる。
#[derive(Clone)]
struct Plane { w: usize, data: Vec<u16> }

impl Plane {
    /// 横・縦に taps を掛けて足し、2^shift で割る（四捨五入）。
    fn blur<const N: usize>(&self, taps: [u16; N], shift: u32) -> Plane {
        let (w, half, round) = (self.w, N / 2, 1u16 << (shift - 1));
        let mut across = vec![0u16; self.data.len()];
        for (out, row) in across.chunks_exact_mut(w).zip(self.data.chunks_exact(w)) {
            for (o, s) in out[half..].iter_mut().zip(row.windows(N)) {
                *o = (0..N).map(|i| taps[i] * s[i]).sum::<u16>().wrapping_add(round) >> shift;
            }
        }
        let mut data = vec![0u16; self.data.len()];
        for (y, out) in data.chunks_exact_mut(w).enumerate().skip(half).take((self.data.len() / w).saturating_sub(2 * half)) {
            let rows: [&[u16]; N] = std::array::from_fn(|i| &across[(y + i - half) * w..][..w]);
            for (x, o) in out.iter_mut().enumerate() {
                *o = (0..N).map(|i| taps[i] * rows[i][x]).sum::<u16>().wrapping_add(round) >> shift;
            }
        }
        Plane { w, data }
    }

    fn blur3(&self) -> Plane { self.blur([1, 2, 1], 2) }
    /// 少し広い範囲
    fn blur5(&self) -> Plane { self.blur([1, 4, 6, 4, 1], 4) }

    /// n × n の平均（n は 2 の累乗）。i − n/2 + 1 〜 i + n/2 の n 個の平均。
    fn mean(&self, n: usize) -> Plane {
        let (w, h, half, bits) = (self.w, self.data.len() / self.w, n / 2, n.trailing_zeros());
        let round = half as u16;
        let mut across = vec![0u16; self.data.len()];
        let mut sums = vec![0u16; w];
        for (out, row) in across.chunks_exact_mut(w).zip(self.data.chunks_exact(w)) {
            // 足し算を倍々に重ねて、少ない計算で広い範囲を足す：sums[i] = x[i] + … + x[i+width−1]
            sums.copy_from_slice(row);
            let mut width = 1;
            while width < n {
                for i in 0..w - width {
                    sums[i] += sums[i + width];
                }
                width *= 2;
            }
            for (o, s) in out[half - 1..].iter_mut().zip(&sums[..w + 1 - n]) {
                *o = (s + round) >> bits;
            }
        }
        let mut data = vec![0u16; self.data.len()];
        sums.fill(0);
        let line = |y: usize| &across[y * w..(y + 1) * w];
        for y in 0..h {
            for (s, v) in sums.iter_mut().zip(line(y)) {
                *s += v;
            }
            if y + 1 >= n {
                let top = y + 1 - n;
                for (o, s) in data[(top + half - 1) * w..].iter_mut().zip(&sums) {
                    *o = (s + round) >> bits;
                }
                for (s, v) in sums.iter_mut().zip(line(top)) {
                    *s -= v;
                }
            }
        }
        Plane { w, data }
    }
}

/// c + Σ amount/16 × (c − ぼかし)。ただし差が threshold 以下（ざらつき）の分は強めない。
fn unsharp<const N: usize>(c: &[u16], blurred: [&[u16]; N], amounts: [i32; N], threshold: i32, out: &mut [u8], channel: usize) {
    let blurred = blurred.map(|b| &b[..c.len()]);
    for (i, (o, &c)) in out.chunks_exact_mut(4).zip(c).enumerate() {
        let c = c as i32;
        let mut t = 16 * c + 8;
        for k in 0..N {
            let d = c - blurred[k][i] as i32;
            t += amounts[k] * ((d - threshold).max(0) - (-d - threshold).max(0));
        }
        o[channel] = (t >> 4).clamp(0, 255) as u8;
    }
}

// ---------------------------------------------------------------- ざらつき

/// 写真のざらつきの大きさ（明るさの標準偏差のおおよそ）。
///
/// 緑の値と、左右の平均との差を間引いて集め、その中央値から見積もる。文字や輪郭の
/// ある所は全体の一部なので、中央値はざらつきだけの大きさに近くなる。
pub fn estimate_grain(r: &Raster) -> f64 {
    let (w, h) = (r.width, r.height);
    if w < 3 || h < 1 {
        return 0.0;
    }
    let step = (w * h / 40_000).max(1);
    let mut diffs: Vec<i32> = (0..w * h).step_by(step).filter(|i| (1..w - 1).contains(&(i % w))).map(|i| {
        let g = |i: usize| r.data[i * 4 + 1] as i32;
        (2 * g(i) - g(i - 1) - g(i + 1)).abs()
    }).collect();
    if diffs.is_empty() {
        return 0.0;
    }
    diffs.sort_unstable();
    // |c − (左+右)/2| の中央値は、ざらつきの標準偏差の約 0.83 倍（2 倍した値で集めている）
    diffs[diffs.len() / 2] as f64 / 2.0 / 0.83
}

/// この差より小さいものはざらつきとみなし、強めない（ざらつきの大きさに応じて。下限あり・上限 40）。
pub fn auto_threshold(r: &Raster, mode: &str) -> i64 {
    py::round(grain_factor(mode) * estimate_grain(r)).min(40).max(min_threshold(mode).unwrap_or(0))
}

/// 滑らかにで使う平均の広さ（拡大の倍率の 2 倍ほど。2 の累乗で 4〜32）。
pub fn smooth_box(scale: f64) -> usize {
    let target = (2.0 * scale.max(1.0)).clamp(4.0, 32.0);
    let off = |n: usize| (n as f64 - target).abs();
    [4, 8, 16, 32].into_iter().reduce(|a, b| if off(b) < off(a) { b } else { a }).unwrap()
}

// ---------------------------------------------------------------- 明るさの幅（鮮明）

/// 青・緑・赤ごとの (暗い側, 明るい側)
pub type Levels = [(i32, i32); 3];
/// 明るい側が色ごとにこれ以内なら、紙の白が色付いているとみなして白にそろえる
pub const NEUTRAL_SPREAD: i32 = 40;

fn percentiles(histogram: &[u64; 256], clip: f64) -> (i32, i32) {
    let total = histogram.iter().sum::<u64>() as f64;
    let (low_target, high_target) = (total * clip, total * (1.0 - clip));
    let (mut running, mut low, mut high) = (0u64, 0, 255);
    for (value, n) in (0i32..).zip(histogram) {
        running += n;
        if running as f64 <= low_target {
            low = value + 1;
        }
        if (running as f64) < high_target {
            high = value + 1;
        }
    }
    low = low.min(254);
    (low, high.min(255).max(low + 1))
}

/// 「鮮明」で広げる明るさの範囲（青・緑・赤ごと）。広げる必要がなければ None。
///
/// 明るい側・暗い側それぞれ、色ごとの差が小さければ（紙が少し黄ばんでいる・文字が少し
/// 色付いている）色ごとに合わせて白・黒にそろえる。差が大きければ（夕焼けなど白や黒の
/// 無い写真）3 色共通にして、色味を変えない。
pub fn measure_levels(r: &Raster, max_gain: f64) -> Option<Levels> { measure_levels_clip(r, 0.005, max_gain) }

pub fn measure_levels_clip(r: &Raster, clip: f64, max_gain: f64) -> Option<Levels> {
    let step = (r.pixel_count() / 200_000).max(1); // 大きな写真は間引いて調べる
    let mut each = [[0u64; 256]; 3];
    for p in r.data.chunks_exact(4).step_by(step) {
        for c in 0..3 {
            each[c][p[c] as usize] += 1;
        }
    }
    let (low, high) = percentiles(&std::array::from_fn(|v| each.iter().map(|h| h[v]).sum()), clip);
    let each = each.map(|h| percentiles(&h, clip));
    let (mut lows, mut highs) = (each.map(|e| e.0), each.map(|e| e.1));
    let spread = |v: &[i32; 3]| v.iter().max().unwrap() - v.iter().min().unwrap();
    if spread(&highs) > NEUTRAL_SPREAD {
        highs = [high; 3];
    }
    if spread(&lows) > NEUTRAL_SPREAD {
        lows = [low; 3];
    }
    let widths: [i32; 3] = std::array::from_fn(|c| highs[c] - lows[c]);
    if widths.iter().all(|w| *w >= 235) && spread(&highs) <= 3 {
        return None; // もう十分に幅がある
    }
    // 3 色とも同じ幅で広げる（色ごとに違う倍率にすると、灰色の文字に色が付く）
    let span = widths.into_iter().max().unwrap().max(py::round(255.0 / max_gain) as i32);
    Some(highs.map(|h| ((h - span).max(0), h.max(1))))
}

/// 明るさの幅を広げる。gamma が 1 より大きいと、中間の明るさを暗くする（白と黒はそのまま）。
pub fn apply_levels(r: &Raster, levels: &Levels, gamma: f64) -> Raster {
    let tables: [Vec<u8>; 3] = levels.map(|(low, high)| {
        let span = (high - low).max(1) as f64;
        (0..256).map(|v| py::round((((v - low) as f64 / span).clamp(0.0, 1.0)).powf(gamma) * 255.0) as u8).collect()
    });
    translate(r.clone(), &tables)
}

fn translate(mut r: Raster, tables: &[Vec<u8>; 3]) -> Raster {
    for p in r.data.chunks_exact_mut(4) {
        for c in 0..3 {
            p[c] = tables[c][p[c] as usize];
        }
    }
    r
}

// ---------------------------------------------------------------- 入口

/// 加工の細かい指定。`Options { strength: 5, ..Default::default() }` のように使う。
pub struct Options<'a> {
    /// 「鮮明」の明るさの範囲（省略時はこの画像から、強さに合った上限で測る）
    pub levels: Option<Levels>,
    pub band_rows: usize,
    /// 強さ 1〜5（3 がふつう）
    pub strength: i64,
    /// 「滑らかに」で、元の画像から何倍に拡大したか（ならす広さを合わせる）
    pub scale: f64,
    /// ざらつきとみなす差（省略時はこの画像のざらつきを測って決める）
    pub threshold: Option<i64>,
    /// （加工し終えた行数, 全部の行数）。Err を返すと、そこで止まる（印刷の中止）
    pub progress: Option<&'a mut dyn FnMut(usize, usize) -> Result<()>>,
}

impl Default for Options<'_> {
    fn default() -> Self {
        Options { levels: None, band_rows: BAND_ROWS, strength: DEFAULT_LEVEL, scale: 1.0, threshold: None, progress: None }
    }
}

/// 画像を加工する。
pub fn enhance(r: &Raster, mode: &str, mut options: Options) -> Result<Raster> {
    if min_threshold(mode).is_none() || r.width == 0 || r.height == 0 {
        return Ok(r.clone());
    }
    let i = index(options.strength);
    let mut source = None;
    if mode == CLEAR {
        let levels = options.levels.or_else(|| measure_levels(r, MAX_GAIN[i]));
        if levels.is_some() || GAMMA[i] != 1.0 {
            source = Some(apply_levels(r, &levels.unwrap_or([(0, 255); 3]), GAMMA[i]));
        }
    }
    let r = source.as_ref().unwrap_or(r);
    let threshold = options.threshold.unwrap_or_else(|| auto_threshold(r, mode)) as i32;
    let n = smooth_box(options.scale);
    // 端に付け足す画素数
    let pad = match mode { SHARP => 6, SMOOTH => n / 2 + 6, _ => 14 };
    let (w, h) = (r.width, r.height);
    let mut out = r.clone(); // 透明度はそのまま
    let band = options.band_rows.max(1);
    for y0 in (0..h).step_by(band) {
        let y1 = h.min(y0 + band);
        let target = &mut out.data[y0 * w * 4..y1 * w * 4];
        for c in 0..3 {
            let x = padded(r, c, y0, y1, pad);
            // 付け足した分を除いた、出来上がりの行だけを計算する
            let mut finish = |s: &Plane, terms: &[(Plane, i32)]| {
                for (y, out) in target.chunks_exact_mut(w * 4).enumerate() {
                    let at = |p: &'_ Plane| (y + pad) * p.w + pad;
                    let line = |k: usize| &terms[k].0.data[at(&terms[k].0)..][..w];
                    let row = &s.data[at(s)..][..w];
                    match terms.len() {
                        2 => unsharp(row, [line(0), line(1)], [terms[0].1, terms[1].1], threshold, out, c),
                        _ => unsharp(row, [line(0), line(1), line(2)], [terms[0].1, terms[1].1, terms[2].1], threshold, out, c),
                    }
                }
            };
            match mode {
                SHARP => {
                    let wide = x.blur5();
                    let wider = wide.blur5();
                    finish(&x, &[(x.blur3(), SHARP_FINE[i]), (wide, SHARP_WIDE[i]), (wider, SHARP_WIDER[i])]);
                }
                STRONG => {
                    let s = x.blur3(); // ざらつきを軽くならす（輪郭は後で強めるので、ぼけは残らない）
                    finish(&s, &[(s.blur5().blur5(), STRONG_WIDE[i]), (s.mean(8), STRONG_WIDER[i]), (s.mean(16), STRONG_LOCAL[i])]);
                }
                CLEAR => {
                    let s = x.blur3();
                    finish(&s, &[(s.blur5().blur5(), CLEAR_WIDE[i]), (s.mean(16), CLEAR_LOCAL[i])]);
                }
                _ => {
                    let s = (0..SMOOTH_PASSES[i]).fold(x, |s, _| s.blur3());
                    finish(&s, &[(s.mean(n), SMOOTH_TIGHTEN[i]), (s.mean(n / 2), SMOOTH_TIGHTEN_HALF[i])]);
                }
            }
        }
        if let Some(f) = options.progress.as_mut() {
            f(y1, h)?;
        }
    }
    if mode == CLEAR { // 白に近い所を白にする（紙を白く）
        let table: Vec<u8> = (0..256).map(|v| py::round((v * 255) as f64 / WHITE[i] as f64).min(255) as u8).collect();
        out = translate(out, &[table.clone(), table.clone(), table]);
    }
    Ok(out)
}

/// y0〜y1 行目の 1 色分に、周りの pad 画素（画像の外は端の画素の繰り返し）を付けて取り出す。
fn padded(r: &Raster, c: usize, y0: usize, y1: usize, pad: usize) -> Plane {
    let w = r.width;
    let pw = w + 2 * pad;
    let mut data = Vec::with_capacity(pw * (y1 - y0 + 2 * pad));
    for y in 0..y1 - y0 + 2 * pad {
        let y = (y0 + y).saturating_sub(pad).min(r.height - 1);
        let row = &r.data[y * w * 4..(y + 1) * w * 4];
        data.extend(std::iter::repeat_n(row[c] as u16, pad));
        data.extend(row.chunks_exact(4).map(|p| p[c] as u16));
        data.extend(std::iter::repeat_n(row[(w - 1) * 4 + c] as u16, pad));
    }
    Plane { w: pw, data }
}
