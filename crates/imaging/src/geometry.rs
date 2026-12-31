//! 縦横比からの大きさの計算と、切り抜き・余白の位置決め（画面から独立した計算だけ）。

use pc_base::errors::Kind;
use pc_base::{py, PcError, Result};

pub type Size = (usize, usize);
pub type Ratio = (i64, i64);

/// 画面に出す縦横比（横:縦）。None は「元の比率」
pub const ASPECT_RATIOS: [(&str, Option<Ratio>); 8] = [
    ("元の比率", None),
    ("1:1（正方形）", Some((1, 1))),
    ("4:3（横長）", Some((4, 3))),
    ("3:2（横長）", Some((3, 2))),
    ("16:9（横長・ワイド）", Some((16, 9))),
    ("3:4（縦長）", Some((3, 4))),
    ("2:3（縦長）", Some((2, 3))),
    ("9:16（縦長・ワイド）", Some((9, 16))),
];

/// 比率が違う分は、中央を残して切り抜く
pub const FIT_CROP: &str = "crop";
/// 比率が違う分は、白い余白を付ける
pub const FIT_PAD: &str = "pad";
/// WebP の上限（JPEG・PNG・GIF もこれ以下で十分）
pub const MAX_OUTPUT_SIDE: i64 = 16_383;

/// Python の `float(文字列)`（前後の空白・全角の数字・数字の間の _ を受け付ける）
fn py_float(text: &str) -> Result<f64> {
    let bad = || PcError::value(format!("could not convert string to float: {}", py::str_repr(text)));
    let t: String = text.trim().chars().map(|c| match c {
        '０'..='９' => char::from(b'0' + (c as u32 - '０' as u32) as u8),
        c => c,
    }).collect();
    let b = t.as_bytes();
    let digit = |i: Option<usize>| i.and_then(|i| b.get(i)).is_some_and(u8::is_ascii_digit);
    if (0..b.len()).any(|i| b[i] == b'_' && !(digit(i.checked_sub(1)) && digit(Some(i + 1)))) {
        return Err(bad());
    }
    t.replace('_', "").parse().map_err(|_| bad())
}

/// 「4:3」「16：9」「1.91:1」のような文字列を、整数の比にする。
pub fn parse_ratio(text: &str) -> Result<Ratio> {
    let cleaned = text.replace(['：', 'x', '×'], ":");
    let parts: Vec<&str> = cleaned.trim().split(':').collect();
    let [a, b] = parts[..] else {
        return Err(PcError::value("縦横比は「横:縦」の形で入力してください（例 4:3）"));
    };
    let (a, b) = (py_float(a)?, py_float(b)?);
    if a <= 0.0 || b <= 0.0 {
        return Err(PcError::value("縦横比は 0 より大きい数で入力してください"));
    }
    for v in [a, b] {
        if v.is_nan() {
            return Err(PcError::value("cannot convert float NaN to integer"));
        }
        if v.is_infinite() {
            return Err(PcError::new(Kind::Other("OverflowError"), "cannot convert float infinity to integer"));
        }
    }
    let off = |v: f64| (v - v.round_ties_even()).abs() > 1e-6;
    let mut scale = 1.0;
    while (off(a * scale) || off(b * scale)) && scale < 1000.0 {
        scale *= 10.0;
    }
    Ok((py::round(a * scale), py::round(b * scale)))
}

/// `max(1, round(value * a / b))`
fn scaled(value: i64, a: i64, b: i64) -> Result<i64> {
    if b == 0 {
        return Err(PcError::new(Kind::Other("ZeroDivisionError"), "division by zero"));
    }
    Ok(py::round((value as i128 * a as i128) as f64 / b as f64).max(1))
}

/// 幅か高さの片方と縦横比から、もう片方を求める。ratio が None なら元の比率。
pub fn size_from_ratio(ratio: Option<Ratio>, source: Size, width: Option<i64>, height: Option<i64>) -> Result<Ratio> {
    let (rw, rh) = ratio.unwrap_or((source.0 as i64, source.1 as i64));
    match (width, height) {
        (Some(w), _) => Ok((w, scaled(w, rh, rw)?)),
        (None, Some(h)) => Ok((scaled(h, rw, rh)?, h)),
        _ => Err(PcError::value("幅か高さを指定してください")),
    }
}

pub fn validate_size(width: i64, height: i64) -> Result<()> {
    if width < 1 || height < 1 {
        return Err(PcError::value("幅と高さは 1 以上にしてください"));
    }
    if width > MAX_OUTPUT_SIDE || height > MAX_OUTPUT_SIDE {
        return Err(PcError::value(format!("幅と高さは {} 以下にしてください", py::comma(MAX_OUTPUT_SIDE))));
    }
    Ok(())
}

/// 元の画像（向きを直した後）から、指定の大きさの画像を作る手順。
#[derive(Debug, Clone, PartialEq)]
pub struct Plan {
    /// 元の画像から使う範囲 (x, y, 幅, 高さ)
    pub crop: (usize, usize, usize, usize),
    /// 使う範囲を、この大きさに拡大縮小する
    pub scaled: Size,
    /// 出来上がりの大きさ
    pub canvas: Size,
    /// 拡大縮小した画像を置く位置（余白を付ける場合）
    pub offset: Size,
    /// 元の画像の大きさ
    pub source: Size,
}

impl Plan {
    pub fn needs_crop(&self) -> bool { (self.crop.2, self.crop.3) != self.source }
    pub fn needs_scale(&self) -> bool { (self.crop.2, self.crop.3) != self.scaled }
    pub fn needs_pad(&self) -> bool { self.scaled != self.canvas }
}

pub fn plan(source: Size, target: Option<(i64, i64)>, fit: &str) -> Result<Plan> {
    let (sw, sh) = source;
    let Some((tw, th)) = target.filter(|t| *t != (sw as i64, sh as i64)) else {
        return Ok(Plan { crop: (0, 0, sw, sh), scaled: source, canvas: source, offset: (0, 0), source });
    };
    validate_size(tw, th)?;
    let (tw, th) = (tw as usize, th as usize);
    let part = |v: f64, max: usize| (py::round(v) as usize).min(max).max(1);
    let ratio = |v: usize, a: usize, b: usize| (v * a) as f64 / b as f64;
    if fit == FIT_PAD {
        let scale = (tw as f64 / sw as f64).min(th as f64 / sh as f64);
        let (w, h) = (part(sw as f64 * scale, tw), part(sh as f64 * scale, th));
        return Ok(Plan { crop: (0, 0, sw, sh), scaled: (w, h), canvas: (tw, th), offset: ((tw - w) / 2, (th - h) / 2), source });
    }
    // 切り抜き：指定の比率になる、いちばん大きい範囲を中央から取る
    let (cw, ch) = if sw * th > tw * sh { // 元のほうが横長 → 左右を切る
        (part(ratio(sh, tw, th), sw), sh)
    } else { // 元のほうが縦長（または同じ） → 上下を切る
        (sw, part(ratio(sw, th, tw), sh))
    };
    Ok(Plan { crop: ((sw - cw) / 2, (sh - ch) / 2, cw, ch), scaled: (tw, th), canvas: (tw, th), offset: (0, 0), source })
}
