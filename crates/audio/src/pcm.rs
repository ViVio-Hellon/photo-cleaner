//! 16 ビットの音（PCM）の計算。値はリトルエンディアンの 2 バイトで、チャンネルは交互に並ぶ。

use pc_base::errors::{Kind, PcError, Result};

pub const GAIN_SHIFT: u32 = 12;
/// 倍率 1.0（倍率は 1/4096 単位の整数）
pub const GAIN_ONE: i32 = 1 << GAIN_SHIFT;
pub const FULL_SCALE: i32 = 32768;

fn at(b: &[u8]) -> i16 { i16::from_le_bytes([b[0], b[1]]) }

pub fn to_array(data: &[u8]) -> Vec<i16> { data.chunks_exact(2).map(at).collect() }
pub fn to_bytes(values: &[i16]) -> Vec<u8> { values.iter().flat_map(|v| v.to_le_bytes()).collect() }

/// いちばん大きい値の絶対値
fn peak_of(data: &[u8]) -> i32 {
    let (lo, hi) = data.chunks_exact(2).map(at).fold((i16::MAX, i16::MIN), |(lo, hi), v| (lo.min(v), hi.max(v)));
    if lo > hi { 0 } else { (hi as i32).max(-(lo as i32)) }
}

/// (いちばん大きい値の絶対値, 2 乗の平均)
pub fn block_stats(data: &[u8]) -> (i32, f64) {
    let n = data.len() / 2;
    if n == 0 {
        return (0, 0.0);
    }
    let total: i64 = data.chunks_exact(2).map(|b| { let v = at(b) as i32; (v * v) as i64 }).sum();
    (peak_of(data), total as f64 / n as f64)
}

/// 割れない（16 ビットの範囲を超えない）倍率に抑える。
pub fn safe_gain(gain_q: i32, peak: i32) -> i32 {
    if peak <= 0 {
        return gain_q.max(0);
    }
    gain_q.min((FULL_SCALE * GAIN_ONE - GAIN_ONE / 2 - 1) / peak).max(0)
}

/// 倍率 gain_q / 4096 を掛ける（四捨五入）。peak はこのかたまりのいちばん大きい値。結果が割れないよう、倍率はここでも抑える。
pub fn apply_gain(data: &[u8], gain_q: i32, peak: i32) -> Result<Vec<u8>> {
    let n = data.len() / 2;
    let gain = safe_gain(gain_q, peak);
    if gain == GAIN_ONE || n == 0 {
        return Ok(data[..2 * n].to_vec());
    }
    let mut out = vec![0u8; 2 * n];
    if peak_of(data) as i64 * gain as i64 + 2048 < 1 << 27 {
        for (o, b) in out.chunks_exact_mut(2).zip(data.chunks_exact(2)) {
            o.copy_from_slice(&(((at(b) as i32 * gain + 2048) >> GAIN_SHIFT) as i16).to_le_bytes());
        }
        return Ok(out);
    }
    // peak が本当の値より小さいとき（測ったあとに中身が変わった・途中から読んで区切りがずれた）だけ、ここに来る。
    // 前の版は値を 48 ビットずつ 1 つの大きな整数に詰めて計算していたので、はみ出すと上の位が落ち、
    // 負になると隣の値から 1 借りる。その答えに合わせる。
    let mut borrow = 0i64;
    for (o, b) in out.chunks_exact_mut(2).zip(data.chunks_exact(2)) {
        let t = at(b) as i64 * gain as i64 + 2048 + (1 << 27) + borrow;
        o.copy_from_slice(&(((t >> GAIN_SHIFT) as u16) ^ 0x8000).to_le_bytes());
        borrow = t >> 48;
    }
    if borrow < 0 {
        return Err(PcError::new(Kind::Other("OverflowError"), "can't convert negative int to unsigned"));
    }
    Ok(out)
}

// ---------------------------------------------------------------- いろいろな形の音を 16 ビットに

pub fn from_u8(data: &[u8]) -> Vec<u8> { data.iter().flat_map(|b| [0, b ^ 0x80]).collect() }
pub fn from_s24(data: &[u8]) -> Vec<u8> { data.chunks_exact(3).flat_map(|b| [b[1], b[2]]).collect() }
pub fn from_s32(data: &[u8]) -> Vec<u8> { data.chunks_exact(4).flat_map(|b| [b[2], b[3]]).collect() }

/// 浮動小数点（width は 4 か 8 バイト）
pub fn from_float(data: &[u8], width: usize) -> Vec<u8> {
    let to16 = |v: f64| -> [u8; 2] {
        // NaN（壊れた値）は無音として読む
        let x = if v >= 1.0 { 32767 } else if v <= -1.0 { -32768 } else if v.is_nan() { 0 } else { (v * 32767.0).round_ties_even() as i16 };
        x.to_le_bytes()
    };
    if width == 4 {
        data.chunks_exact(4).flat_map(|b| to16(f32::from_le_bytes(b.try_into().unwrap()) as f64)).collect()
    } else {
        data.chunks_exact(8).flat_map(|b| to16(f64::from_le_bytes(b.try_into().unwrap()))).collect()
    }
}

// ---------------------------------------------------------------- 左右（チャンネル）の変換

/// index 番目のチャンネルだけを取り出す（モノラルになる）。
pub fn channel(data: &[u8], channels: usize, index: usize) -> Vec<u8> {
    if channels == 1 {
        return data.to_vec();
    }
    data.chunks_exact(2 * channels).flat_map(|f| [f[2 * index], f[2 * index + 1]]).collect()
}

/// 左右（はじめの 2 チャンネル）を混ぜてモノラルにする（平均。切り下げ）。
pub fn mix_mono(data: &[u8], channels: usize) -> Vec<u8> {
    if channels == 1 {
        return data.to_vec();
    }
    data.chunks_exact(2 * channels).flat_map(|f| (((at(f) as i32 + at(&f[2..]) as i32) >> 1) as i16).to_le_bytes()).collect()
}

/// モノラルを、左右に同じ音のステレオにする。
pub fn to_stereo(mono: &[u8]) -> Vec<u8> { mono.chunks_exact(2).flat_map(|b| [b[0], b[1], b[0], b[1]]).collect() }

/// はじめの 2 チャンネルをステレオにする（swap なら左右を入れ替える）。
pub fn first_two(data: &[u8], channels: usize, swap: bool) -> Vec<u8> {
    data.chunks_exact(2 * channels).flat_map(|f| if swap { [f[2], f[3], f[0], f[1]] } else { [f[0], f[1], f[2], f[3]] }).collect()
}
