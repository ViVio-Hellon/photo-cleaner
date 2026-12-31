//! GIF の読み込み（1 枚目）・書き出し。
//!
//! GIF は 256 色までの形式のため、写真では色の段差（バンディング）が出る。
//! Windows では Windows の機能で色を選び、ディザ（点の混ぜ合わせ）をかけて書き出す。
//! ここは Windows 以外の環境のための実装で、256 色以下の画像はそのままの色、
//! それ以上は決まった 252 色に置き換える。

use std::collections::BTreeSet;

use pc_base::{py, PcError, Result};

use crate::geometry::Size;
use crate::png_codec::{decode_error, index_error, short_buffer};
use crate::raster::{check_size, flatten, Raster};

// ---------------------------------------------------------------- 書き出し

/// 赤・緑・青の段階の数（6 × 7 × 6 = 252 色）
const LEVELS: [usize; 3] = [6, 7, 6];

/// 決まった 252 色のパレットと、赤・緑・青の値 → 番号の部分の変換表。
fn fixed_palette() -> (Vec<u8>, [Vec<u8>; 3]) {
    let shade = |i: usize, levels: usize| py::round((i * 255) as f64 / (levels - 1) as f64) as u8;
    let mut palette = Vec::new();
    for r in 0..LEVELS[0] {
        for g in 0..LEVELS[1] {
            for b in 0..LEVELS[2] {
                palette.extend([shade(r, LEVELS[0]), shade(g, LEVELS[1]), shade(b, LEVELS[2])]);
            }
        }
    }
    let table = |levels: usize, step: usize| (0..256usize)
        .map(|v| (py::round((v * (levels - 1)) as f64 / 255.0) as usize * step) as u8).collect();
    (palette, [table(LEVELS[0], LEVELS[1] * LEVELS[2]), table(LEVELS[1], LEVELS[2]), table(LEVELS[2], 1)])
}

/// （パレット RGB, 画素ごとの色番号）を返す。
pub fn quantize(raster: &Raster) -> (Vec<u8>, Vec<u8>) {
    let raster = flatten(raster.clone());
    let pixels = || raster.data.chunks_exact(4).map(|p| u32::from_le_bytes([p[0], p[1], p[2], p[3]]));
    let mut colors = BTreeSet::new();
    let mut last = None;
    for v in pixels() {
        if last != Some(v) {
            last = Some(v);
            colors.insert(v);
            if colors.len() > 256 {
                break;
            }
        }
    }
    if colors.len() <= 256 {
        let ordered: Vec<u32> = colors.into_iter().collect();
        let palette = ordered.iter().flat_map(|v| [(v >> 16) as u8, (v >> 8) as u8, *v as u8]).collect();
        return (palette, pixels().map(|v| ordered.binary_search(&v).unwrap() as u8).collect());
    }
    // 各色の番号の部分を表で引き、足し合わせる（合計は 251 以下なので桁あふれしない）
    let (palette, [r, g, b]) = fixed_palette();
    (palette, raster.data.chunks_exact(4).map(|p| r[p[2] as usize] + g[p[1] as usize] + b[p[0] as usize]).collect())
}

fn lzw_encode(indices: &[u8], min_code_size: u32) -> Vec<u8> {
    let clear = 1u32 << min_code_size;
    let end = clear + 1;
    let mut out = Vec::new();
    let (mut acc, mut acc_bits) = (0u32, 0u32);
    let mut emit = |code: u32, size: u32, last: bool| {
        acc |= code << acc_bits;
        acc_bits += size;
        while acc_bits >= 8 || (last && acc_bits > 0) {
            out.push(acc as u8);
            acc >>= 8;
            acc_bits = acc_bits.saturating_sub(8);
        }
    };
    let mut code_size = min_code_size + 1;
    emit(clear, code_size, false);
    if let Some((&first, rest)) = indices.split_first() {
        // (前の番号, 次の値) → 番号。0 は未登録（番号は 6 以上）
        let mut table = vec![0u16; 4096 << 8];
        let mut used = Vec::new();
        let mut next_code = end + 1;
        let mut prefix = first as u32;
        for &value in rest {
            let key = (prefix as usize) << 8 | value as usize;
            if table[key] != 0 {
                prefix = table[key] as u32;
                continue;
            }
            emit(prefix, code_size, false);
            if next_code < 4096 {
                table[key] = next_code as u16;
                used.push(key);
                next_code += 1;
                if next_code > (1 << code_size) && code_size < 12 {
                    code_size += 1;
                }
            } else {
                emit(clear, code_size, false);
                for k in used.drain(..) {
                    table[k] = 0;
                }
                next_code = end + 1;
                code_size = min_code_size + 1;
            }
            prefix = value as u32;
        }
        emit(prefix, code_size, false);
    }
    emit(end, code_size, true);
    out
}

pub fn encode_indexed(width: usize, height: usize, palette: &[u8], indices: &[u8]) -> Vec<u8> {
    let count = (palette.len() / 3).max(2);
    let bits = usize::BITS - (count - 1).leading_zeros(); // 1〜8
    let mut out = b"GIF89a".to_vec();
    out.extend((width as u16).to_le_bytes());
    out.extend((height as u16).to_le_bytes());
    out.extend([0x80 | 0x70 | (bits - 1) as u8, 0, 0]);
    out.extend(palette);
    out.resize(13 + (3 << bits), 0);
    out.extend(b",\0\0\0\0");
    out.extend((width as u16).to_le_bytes());
    out.extend((height as u16).to_le_bytes());
    let min_code_size = bits.max(2);
    out.extend([0, min_code_size as u8]);
    for block in lzw_encode(indices, min_code_size).chunks(255) {
        out.push(block.len() as u8);
        out.extend(block);
    }
    out.extend(b"\0;");
    out
}

pub fn encode_gif(raster: &Raster) -> Vec<u8> {
    let (palette, indices) = quantize(raster);
    encode_indexed(raster.width, raster.height, &palette, &indices)
}

fn is_gif(data: &[u8]) -> bool { data.starts_with(b"GIF87a") || data.starts_with(b"GIF89a") }

fn le16(b: &[u8]) -> usize { u16::from_le_bytes([b[0], b[1]]) as usize }

pub fn read_size(data: &[u8]) -> Result<Option<Size>> {
    if !is_gif(data) {
        return Ok(None);
    }
    let b = data.get(6..10).ok_or_else(|| short_buffer(4))?;
    Ok(Some((le16(b), le16(&b[2..]))))
}

// ---------------------------------------------------------------- 読み込み（1 枚目だけ）

/// count 個までの色番号。途中で終わっていたら短いまま返す（足りない分は 0 とみなす）
fn lzw_decode(data: &[u8], min_code_size: u32, count: usize) -> Result<Vec<u8>> {
    if min_code_size > 8 {
        return Err(PcError::value("bytes must be in range(0, 256)"));
    }
    let clear = 1usize << min_code_size;
    let end = clear + 1;
    let mut code_size = min_code_size + 1;
    // 登録した並びは、必ず出力の中に続きで現れる：(出力の中の位置, 長さ)。番号は clear + 2 から
    let mut table: Vec<(usize, usize)> = Vec::new();
    let mut out: Vec<u8> = Vec::new();
    let mut previous: Option<(usize, usize)> = None;
    let (mut acc, mut acc_bits, mut pos) = (0u32, 0u32, 0);
    while out.len() < count {
        while acc_bits < code_size {
            let Some(&b) = data.get(pos) else { return Ok(out) };
            acc |= (b as u32) << acc_bits;
            acc_bits += 8;
            pos += 1;
        }
        let code = (acc & ((1 << code_size) - 1)) as usize;
        acc >>= code_size;
        acc_bits -= code_size;
        if code == clear {
            table.clear();
            code_size = min_code_size + 1;
            previous = None;
            continue;
        }
        if code == end {
            break;
        }
        let size = clear + 2 + table.len();
        let start = out.len();
        if code < clear {
            out.push(code as u8);
        } else if code < size {
            let (p, n) = table[code - clear - 2];
            out.extend_from_within(p..p + n);
        } else if let (true, Some((p, n))) = (code == size, previous) {
            out.extend_from_within(p..p + n);
            out.push(out[p]);
        } else {
            return Err(decode_error("GIF の画像データが壊れています"));
        }
        if let Some((p, n)) = previous {
            table.push((p, n + 1)); // 前の並び + いまの並びの先頭
        }
        previous = Some((start, out.len() - start));
        if clear + 2 + table.len() == (1 << code_size) && code_size < 12 {
            code_size += 1;
        }
    }
    out.truncate(count);
    Ok(out)
}

pub fn decode_gif(data: &[u8]) -> Result<Raster> {
    if !is_gif(data) {
        return Err(decode_error("GIF ではありません"));
    }
    let short = |e: PcError| decode_error("GIF が途中で終わっています").from(e);
    let at = |i: usize| data.get(i).map(|b| *b as usize).ok_or_else(|| short(index_error()));
    // 足りなければ、あるだけ（色が足りない番号は黒になる）
    let slice = |start: usize, n: usize| &data[start.min(data.len())..(start + n).min(data.len())];
    let table_size = |flags: usize| if flags & 0x80 != 0 { 3 << ((flags & 7) + 1) } else { 0 };

    let head = data.get(6..13).ok_or_else(|| short(short_buffer(7)))?;
    let (width, height) = (le16(head), le16(&head[2..]));
    check_size(width, height)?;
    let mut pos = 13;
    let size = table_size(head[4] as usize);
    let global_palette = slice(pos, size);
    pos += size;
    let mut transparent = None;
    while pos < data.len() {
        match data[pos] {
            0x21 => { // 拡張
                let label = at(pos + 1)?;
                pos += 2;
                if label == 0xF9 && at(pos)? >= 4 && at(pos + 1)? & 1 != 0 {
                    transparent = Some(at(pos + 4)?);
                }
                while at(pos)? != 0 {
                    pos += at(pos)? + 1;
                }
                pos += 1;
            }
            0x2C => { // 画像
                let d = data.get(pos + 1..pos + 10).ok_or_else(|| short(short_buffer(9)))?;
                let (left, top, w, h, flags) = (le16(d), le16(&d[2..]), le16(&d[4..]), le16(&d[6..]), d[8] as usize);
                pos += 10;
                let size = table_size(flags);
                let palette = if size > 0 { slice(pos, size) } else { global_palette };
                pos += size;
                let min_code_size = at(pos)?;
                pos += 1;
                let mut chunks = Vec::new();
                while at(pos)? != 0 {
                    chunks.extend_from_slice(slice(pos + 1, at(pos)?));
                    pos += at(pos)? + 1;
                }
                let indices = lzw_decode(&chunks, min_code_size as u32, w * h)?;
                let lut: Vec<[u8; 4]> = (0..256).map(|i| {
                    let c = palette.get(i * 3..i * 3 + 3).unwrap_or(&[0, 0, 0]);
                    [c[2], c[1], c[0], if transparent == Some(i) { 0 } else { 255 }]
                }).collect();
                let mut canvas = vec![0u8; width * height * 4]; // 画像の外は透明
                let order: Vec<usize> = if flags & 0x40 != 0 { // インターレース：出てくる順の行の番号
                    [(0, 8), (4, 8), (2, 4), (1, 2)].iter().flat_map(|&(s, step)| (s..h).step_by(step)).collect()
                } else { (0..h).collect() };
                let visible = w.min(width.saturating_sub(left));
                for (src, y) in order.into_iter().enumerate().filter(|(_, y)| top + y < height) {
                    for x in 0..visible {
                        let v = indices.get(src * w + x).copied().unwrap_or(0);
                        let p = ((top + y) * width + left + x) * 4;
                        canvas[p..p + 4].copy_from_slice(&lut[v as usize]);
                    }
                }
                return Raster::new(width, height, canvas);
            }
            0x3B => break,
            _ => return Err(decode_error("GIF の構造が不正です")),
        }
    }
    Err(decode_error("GIF に画像がありません"))
}
