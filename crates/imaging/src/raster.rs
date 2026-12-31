//! 画素データ（ラスター）と、その基本操作（向き・切り抜き・余白・サイズ変更）。
//!
//! 画素は Windows と同じ「青・緑・赤・透明度」の順の 8 ビット × 4（BGRA）で持つ。

use pc_base::errors::Kind;
use pc_base::{py, PcError, Result};

/// これを超える画像は扱わない（メモリ保護）
pub const MAX_PIXELS: usize = 120_000_000;
pub const MAX_SIDE: usize = 65_535;

pub fn check_size(width: usize, height: usize) -> Result<()> {
    if width == 0 || height == 0 {
        return Err(PcError::new(Kind::ImageTooLarge, "画像の大きさが不正です"));
    }
    if width > MAX_SIDE || height > MAX_SIDE || width * height > MAX_PIXELS {
        let (w, h) = (py::comma(width as i128), py::comma(height as i128));
        return Err(PcError::new(Kind::ImageTooLarge, format!("画像が大きすぎます（{w} × {h}）")));
    }
    Ok(())
}

#[derive(Debug, Clone, PartialEq)]
pub struct Raster {
    pub width: usize,
    pub height: usize,
    /// BGRA、上の行から順、1 行 = width * 4 バイト
    pub data: Vec<u8>,
}

impl Raster {
    pub fn new(width: usize, height: usize, data: Vec<u8>) -> Result<Raster> {
        if data.len() != width * height * 4 {
            return Err(PcError::value("画素データの長さが大きさと合いません"));
        }
        Ok(Raster { width, height, data })
    }

    pub fn pixel_count(&self) -> usize { self.width * self.height }

    pub fn is_opaque(&self) -> bool { self.data.chunks_exact(4).all(|p| p[3] == 255) }

    fn rows(&self) -> impl DoubleEndedIterator<Item = &[u8]> { self.data.chunks_exact((self.width * 4).max(1)) }

    /// 画素 (x, y) を順に聞いて、新しい画像を作る
    fn gather(&self, width: usize, height: usize, at: impl Fn(usize, usize) -> usize) -> Raster {
        let mut data = Vec::with_capacity(width * height * 4);
        for y in 0..height {
            for x in 0..width {
                let p = at(x, y) * 4;
                data.extend_from_slice(&self.data[p..p + 4]);
            }
        }
        Raster { width, height, data }
    }
}

// ---------------------------------------------------------------- 色の並びの変換

fn swap_red_blue(data: &[u8]) -> Vec<u8> { data.chunks_exact(4).flat_map(|p| [p[2], p[1], p[0], p[3]]).collect() }

pub fn from_rgba(width: usize, height: usize, rgba: &[u8]) -> Result<Raster> {
    Raster::new(width, height, swap_red_blue(rgba))
}

pub fn to_rgba(r: &Raster) -> Vec<u8> { swap_red_blue(&r.data) }

pub fn to_rgb(r: &Raster) -> Vec<u8> { r.data.chunks_exact(4).flat_map(|p| [p[2], p[1], p[0]]).collect() }

pub fn to_bgr(r: &Raster) -> Vec<u8> { r.data.chunks_exact(4).flat_map(|p| [p[0], p[1], p[2]]).collect() }

/// 透明な部分を白に重ね、不透明な画像にする（JPEG・GIF 用）。
pub fn flatten(mut r: Raster) -> Raster {
    for p in r.data.chunks_exact_mut(4) {
        let a = p[3] as u32;
        if a != 255 {
            for v in &mut p[..3] {
                *v = ((*v as u32 * a + 255 * (255 - a) + 127) / 255) as u8;
            }
            p[3] = 255;
        }
    }
    r
}

// ---------------------------------------------------------------- 向き

pub fn flip_horizontal(r: &Raster) -> Raster { r.gather(r.width, r.height, |x, y| y * r.width + r.width - 1 - x) }

pub fn flip_vertical(r: &Raster) -> Raster { Raster { data: r.rows().rev().collect::<Vec<_>>().concat(), ..*r } }

pub fn rotate_180(r: &Raster) -> Raster {
    let n = r.pixel_count();
    r.gather(r.width, r.height, |x, y| n - 1 - (y * r.width + x))
}

/// 時計回りに 90 度。
pub fn rotate_90(r: &Raster) -> Raster { r.gather(r.height, r.width, |x, y| (r.height - 1 - x) * r.width + y) }

/// 時計回りに 270 度（反時計回りに 90 度）。
pub fn rotate_270(r: &Raster) -> Raster { r.gather(r.height, r.width, |x, y| x * r.width + r.width - 1 - y) }

#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Step { FlipH, FlipV, Rot90, Rot180, Rot270 }

/// EXIF の向き（1〜8）を、正しく表示するための操作の並びにする
pub fn orientation_steps(orientation: u32) -> &'static [Step] {
    match orientation {
        2 => &[Step::FlipH],
        3 => &[Step::Rot180],
        4 => &[Step::FlipV],
        5 => &[Step::FlipH, Step::Rot270],
        6 => &[Step::Rot90],
        7 => &[Step::FlipH, Step::Rot90],
        8 => &[Step::Rot270],
        _ => &[],
    }
}

pub fn apply_step(r: &Raster, step: Step) -> Raster {
    match step {
        Step::FlipH => flip_horizontal(r),
        Step::FlipV => flip_vertical(r),
        Step::Rot90 => rotate_90(r),
        Step::Rot180 => rotate_180(r),
        Step::Rot270 => rotate_270(r),
    }
}

pub fn apply_orientation(r: Raster, orientation: u32) -> Raster {
    orientation_steps(orientation).iter().fold(r, |r, s| apply_step(&r, *s))
}

pub fn oriented_size(width: usize, height: usize, orientation: u32) -> (usize, usize) {
    if (5..=8).contains(&orientation) { (height, width) } else { (width, height) }
}

// ---------------------------------------------------------------- 切り抜き・余白

pub fn crop(r: &Raster, x: usize, y: usize, w: usize, h: usize) -> Result<Raster> {
    if w == 0 || h == 0 || x + w > r.width || y + h > r.height {
        return Err(PcError::value("切り抜く範囲が画像の外にはみ出しています"));
    }
    let data = r.rows().skip(y).take(h).map(|row| &row[x * 4..(x + w) * 4]).collect::<Vec<_>>().concat();
    Ok(Raster { width: w, height: h, data })
}

/// width × height の白い背景の (x, y) に画像を置く。
pub fn pad(r: &Raster, width: usize, height: usize, x: usize, y: usize) -> Result<Raster> {
    pad_color(r, width, height, x, y, (255, 255, 255, 255))
}

/// 背景の色は（赤, 緑, 青, 透明度）
pub fn pad_color(r: &Raster, width: usize, height: usize, x: usize, y: usize, color: (u8, u8, u8, u8)) -> Result<Raster> {
    if x + r.width > width || y + r.height > height {
        return Err(PcError::value("余白を付けた画像の中に収まりません"));
    }
    let mut data = [color.2, color.1, color.0, color.3].repeat(width * height);
    for (i, row) in r.rows().enumerate() {
        let start = ((y + i) * width + x) * 4;
        data[start..start + row.len()].copy_from_slice(row);
    }
    Ok(Raster { width, height, data })
}

// ---------------------------------------------------------------- サイズ変更（Windows 以外での代わり・印刷の見本）

/// 出力の各位置について、元の画素と重みの組。縮小は面積平均、拡大は線形補間。
fn weights(src: usize, dst: usize) -> Vec<Vec<(usize, f64)>> {
    let scale = src as f64 / dst as f64;
    (0..dst).map(|i| {
        if scale >= 1.0 {
            let (start, end) = (i as f64 * scale, (i + 1) as f64 * scale);
            let mut taps = Vec::new();
            let mut j = start as usize;
            while (j as f64) < end && j < src {
                let cover = end.min((j + 1) as f64) - start.max(j as f64);
                if cover > 0.0 {
                    taps.push((j, cover / scale));
                }
                j += 1;
            }
            taps
        } else {
            let center = (i as f64 + 0.5) * scale - 0.5;
            let j = center.floor();
            let frac = center - j;
            let clamp = |v: i64| v.clamp(0, src as i64 - 1) as usize;
            let (j0, j1) = (clamp(j as i64), clamp(j as i64 + 1));
            if j0 != j1 { vec![(j0, 1.0 - frac), (j1, frac)] } else { vec![(j0, 1.0)] }
        }
    }).collect()
}

/// Python 3.12 の `sum()`（小数は、丸めで落ちた分を足し戻す）。前の版と 1 バイトも違わないようにするため。
pub(crate) fn py_sum(values: impl Iterator<Item = f64>) -> f64 {
    let (mut total, mut lost) = (0.0f64, 0.0f64);
    for x in values {
        let t = total + x;
        lost += if total.abs() >= x.abs() { (total - t) + x } else { (x - t) + total };
        total = t;
    }
    if lost != 0.0 && lost.is_finite() { total + lost } else { total }
}

/// サイズ変更（Windows での変換は、Windows の高画質な拡大縮小を使う）。
/// 透明度のある画像は、色が黒ずまないよう透明度を掛けてから計算する。
pub fn resize(r: &Raster, width: usize, height: usize) -> Result<Raster> {
    check_size(width, height)?;
    if (width, height) == (r.width, r.height) {
        return Ok(r.clone());
    }
    let opaque = r.is_opaque();
    let (wx, wy) = (weights(r.width, width), weights(r.height, height));
    let mut data = Vec::with_capacity(width * height * 4);
    // 横に縮めた行。縦の計算で要る行だけを持つ（行の番号は増えるだけ）
    let mut kept: std::collections::VecDeque<(usize, Vec<[f64; 4]>)> = Default::default();
    for taps in &wy {
        let first = taps.first().map_or(0, |t| t.0);
        while kept.front().is_some_and(|k| k.0 < first) {
            kept.pop_front();
        }
        for &(j, _) in taps {
            if kept.back().is_none_or(|k| k.0 < j) {
                kept.push_back((j, shrink_row(&r.data[j * r.width * 4..(j + 1) * r.width * 4], &wx, opaque)));
            }
        }
        for x in 0..width {
            let sum = |c: usize| py_sum(taps.iter().map(|&(j, k)| kept[j - kept[0].0].1[x][c] * k));
            let alpha = sum(3);
            for c in 0..4 {
                let v = if c == 3 { alpha } else if opaque { sum(c) } else if alpha > 0.0 { sum(c) / alpha } else { 0.0 };
                data.push((v + 0.5) as u8); // 0〜255 に収める
            }
        }
    }
    Raster::new(width, height, data)
}

fn shrink_row(row: &[u8], wx: &[Vec<(usize, f64)>], opaque: bool) -> Vec<[f64; 4]> {
    wx.iter().map(|taps| std::array::from_fn(|c| py_sum(taps.iter().map(|&(j, k)| {
        let v = row[j * 4 + c] as u32;
        (if opaque || c == 3 { v } else { v * row[j * 4 + 3] as u32 }) as f64 * k
    })))).collect()
}
