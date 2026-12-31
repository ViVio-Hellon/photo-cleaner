//! WebP（可逆圧縮 = VP8L）の書き出し。
//!
//! Windows には WebP を書き出す機能が無いため、自前で作っている。
//! 非可逆（画質を下げて小さくする）WebP は作れない。画質は元のまま（劣化なし）だが、
//! 写真ではファイルが大きくなりやすい。
//!
//! 使っている手順（WebP の仕様で決められた変換）:
//!   1. 緑を引く変換（赤・青から緑を引く）
//!   2. 予測変換（上か左の画素との差にする。画像ごとに小さくなる方を選ぶ）
//!   3. ハフマン符号で詰める

use std::cmp::Reverse;
use std::collections::BinaryHeap;

use pc_base::errors::Kind;
use pc_base::{py, PcError, Result};

use crate::geometry::Size;
use crate::raster::{py_sum, Raster};

pub const MAX_SIDE: usize = 16_384;
const CODE_LENGTH_ORDER: [usize; 19] = [17, 18, 0, 1, 2, 3, 4, 5, 16, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15];
/// リテラル 256 ＋ 長さの接頭辞 24（色キャッシュなし）
const GREEN_ALPHABET: usize = 256 + 24;
const CHUNK_PIXELS: usize = 1 << 16;

/// 下位ビットから順に詰める
#[derive(Default)]
struct BitSink { out: Vec<u8>, acc: u64, len: u32 }

impl BitSink {
    fn bits(&mut self, value: usize, count: u32) {
        self.acc |= (value as u64) << self.len;
        self.len += count;
        while self.len >= 8 {
            self.out.push(self.acc as u8);
            self.acc >>= 8;
            self.len -= 8;
        }
    }

    fn code(&mut self, code: Code) { self.bits(code.0 as usize, code.1) }

    fn finish(mut self) -> Vec<u8> {
        if self.len > 0 {
            self.out.push(self.acc as u8);
        }
        self.out
    }
}

// ---------------------------------------------------------------- ハフマン符号

/// （出す順に下位から並べたビット, ビット数）
type Code = (u32, u32);

/// 出現回数から符号の長さを求める（limit ビット以下）。
pub fn code_lengths(counts: &[u64], limit: u32) -> Vec<u32> {
    let mut lengths = vec![0; counts.len()];
    let mut scaled: Vec<(usize, u64)> = counts.iter().copied().enumerate().filter(|x| x.1 > 0).collect();
    if scaled.len() < 2 {
        for (s, _) in scaled {
            lengths[s] = 1;
        }
        return lengths;
    }
    loop {
        // 回数が同じなら、記号の小さい順・先に作った順
        let mut heap: BinaryHeap<_> = scaled.iter().enumerate().map(|(i, &(s, c))| Reverse((c, i, vec![s]))).collect();
        let mut depth = vec![0u32; counts.len()];
        let mut order = heap.len();
        while let (Some(Reverse((c1, _, mut group))), Some(Reverse((c2, _, second)))) = (heap.pop(), heap.pop()) {
            group.extend(second);
            for &s in &group {
                depth[s] += 1;
            }
            if heap.is_empty() {
                break;
            }
            heap.push(Reverse((c1 + c2, order, group)));
            order += 1;
        }
        if depth.iter().all(|d| *d <= limit) {
            return depth;
        }
        for x in &mut scaled {
            x.1 = (x.1 >> 1).max(1); // 偏りを弱めて作り直す
        }
    }
}

/// 符号の長さから、各記号の符号を作る。使う記号が 1 つだけのときは、0 ビット（何も出さない）になる決まり。
fn canonical_codes(lengths: &[u32]) -> Vec<Code> {
    let mut codes = vec![(0, 0); lengths.len()];
    if lengths.iter().filter(|n| **n > 0).count() <= 1 {
        return codes;
    }
    let mut code = 0u32;
    for bits in 1..=*lengths.iter().max().unwrap() {
        code <<= 1;
        for (s, _) in lengths.iter().enumerate().filter(|x| *x.1 == bits) {
            codes[s] = (code.reverse_bits() >> (32 - bits), bits); // 上位ビットから出す
            code += 1;
        }
    }
    codes
}

/// 1 つの符号を書き、各記号の符号を返す。
fn write_prefix_code(sink: &mut BitSink, counts: &[u64]) -> Vec<Code> {
    let mut used: Vec<usize> = (0..counts.len()).filter(|s| counts[*s] > 0).collect();
    if used.is_empty() {
        used.push(0);
    }
    if used.len() <= 2 && used[used.len() - 1] < 256 {
        // 簡易形式：記号が 1 つか 2 つ
        sink.bits(1, 1);
        sink.bits(used.len() - 1, 1);
        if used[0] <= 1 {
            sink.bits(0, 1);
            sink.bits(used[0], 1);
        } else {
            sink.bits(1, 1);
            sink.bits(used[0], 8);
        }
        if used.len() == 2 {
            sink.bits(used[1], 8);
        }
        let mut lengths = vec![0; counts.len()];
        for s in used {
            lengths[s] = 1;
        }
        return canonical_codes(&lengths);
    }
    let lengths = code_lengths(counts, 15);
    sink.bits(0, 1); // 通常形式
    let tokens = run_length(&lengths);
    let mut token_counts = [0u64; 19];
    for t in &tokens {
        token_counts[t.0] += 1;
    }
    let cl_lengths = code_lengths(&token_counts, 7);
    let cl_codes = canonical_codes(&cl_lengths);
    let mut count = 19;
    while count > 4 && cl_lengths[CODE_LENGTH_ORDER[count - 1]] == 0 {
        count -= 1;
    }
    sink.bits(count - 4, 4);
    for s in &CODE_LENGTH_ORDER[..count] {
        sink.bits(cl_lengths[*s] as usize, 3);
    }
    sink.bits(0, 1); // すべての記号の長さを書く
    for (token, extra, extra_bits) in tokens {
        sink.code(cl_codes[token]);
        sink.bits(extra, extra_bits);
    }
    canonical_codes(&lengths)
}

/// 符号の長さの並びを、繰り返しの記号（16・17・18）を使って短くする。（記号, 追加の値, そのビット数）
fn run_length(lengths: &[u32]) -> Vec<(usize, usize, u32)> {
    let mut tokens = Vec::new();
    let mut previous = 0; // まだ 0 以外の長さを出していない
    for run in lengths.chunk_by(|a, b| a == b) {
        let value = run[0];
        let mut left = run.len();
        if value == 0 {
            while left >= 11 {
                let take = left.min(138);
                tokens.push((18, take - 11, 7));
                left -= take;
            }
            if left >= 3 {
                tokens.push((17, left - 3, 3));
                left = 0;
            }
        } else {
            if previous != value {
                tokens.push((value as usize, 0, 0));
                left -= 1;
                previous = value;
            }
            while left >= 3 {
                let take = left.min(6);
                tokens.push((16, take - 3, 2));
                left -= take;
            }
        }
        tokens.extend(std::iter::repeat_n((value as usize, 0, 0), left));
    }
    tokens
}

// ---------------------------------------------------------------- 変換（緑を引く・予測）

fn subtract_green(data: &[u8]) -> Vec<u8> {
    data.chunks_exact(4).flat_map(|p| [p[0].wrapping_sub(p[1]), p[1], p[2].wrapping_sub(p[1]), p[3]]).collect()
}

/// 予測変換の差（残差）を求める。mode 1 = 左、mode 2 = 上。
///
/// 仕様の決まり：左上は不透明な黒、1 行目は左、1 列目は上から予測する。
fn predict(data: &[u8], width: usize, mode: usize) -> Vec<u8> {
    let stride = width * 4;
    let mut out = Vec::with_capacity(data.len());
    let sub = |(a, b): (&u8, &u8)| a.wrapping_sub(*b);
    let mut above: &[u8] = &[];
    for row in data.chunks_exact(stride.max(1)) {
        if above.is_empty() {
            out.extend(row[..4].iter().zip(&[0, 0, 0, 255]).map(sub));
            out.extend(row[4..].iter().zip(row).map(sub));
        } else if mode == 2 {
            out.extend(row.iter().zip(above).map(sub));
        } else {
            out.extend(row[..4].iter().zip(above).map(sub));
            out.extend(row[4..].iter().zip(row).map(sub));
        }
        above = row;
    }
    out
}

/// 足す順は、値が初めて現れた順（前の版と、最後の桁まで同じ見積もりにするため）
fn entropy(sample: impl Iterator<Item = u8>) -> f64 {
    let mut counts = [0u64; 256];
    let mut order = Vec::new();
    let mut total = 0u64;
    for v in sample {
        if counts[v as usize] == 0 {
            order.push(v as usize);
        }
        counts[v as usize] += 1;
        total += 1;
    }
    -py_sum(order.iter().map(|&v| counts[v] as f64 * (counts[v] as f64 / total as f64).log2()))
}

// ---------------------------------------------------------------- 書き出し

pub type Progress<'a> = &'a mut dyn FnMut(usize, usize);

pub fn encode_webp(raster: &Raster, mut progress: Option<Progress>) -> Result<Vec<u8>> {
    let (w, h) = (raster.width, raster.height);
    if w > MAX_SIDE || h > MAX_SIDE {
        let [m, w, h] = [MAX_SIDE, w, h].map(|v| py::comma(v as i128));
        return Err(PcError::new(Kind::ImageTooLarge, format!("WebP にできるのは縦横 {m} ピクセルまでです（{w} × {h}）")));
    }
    let data = subtract_green(&raster.data);
    let step = (data.len() / 400_000).max(1) * 4 + 1; // 見積もりは一部の画素だけで行う
    let (left, up) = (predict(&data, w, 1), predict(&data, w, 2));
    drop(data);
    let score = |r: &[u8]| entropy(r.iter().step_by(step).copied());
    let (mode, residual) = if score(&up) < score(&left) { (2, up) } else { (1, left) };

    let mut sink = BitSink::default();
    sink.bits(0x2F, 8);
    sink.bits(w - 1, 14);
    sink.bits(h - 1, 14);
    sink.bits(!raster.is_opaque() as usize, 1);
    sink.bits(0, 3);
    // 変換 1：緑を引く
    sink.bits(1, 1);
    sink.bits(2, 2);
    // 変換 2：予測（512 画素四方のブロックすべてで同じ予測方法を使う）
    sink.bits(1, 1);
    sink.bits(0, 2);
    let size_bits = 9;
    sink.bits(size_bits - 2, 3);
    write_constant_image(&mut sink, mode);
    sink.bits(0, 1); // 変換はここまで

    // 本体の画像
    sink.bits(0, 1); // 色キャッシュなし
    sink.bits(0, 1); // 符号は画像全体で 1 組
    let mut counts = [vec![0u64; 256], vec![0; GREEN_ALPHABET], vec![0; 256], vec![0; 256]];
    for p in residual.chunks_exact(4) {
        for (c, v) in counts.iter_mut().zip(p) {
            c[*v as usize] += 1;
        }
    }
    let [blue, green, red, alpha] = &counts;
    let codes = [green, red, blue, alpha].map(|c| write_prefix_code(&mut sink, c));
    let mut distance = [0u64; 40]; // 距離（使わない）
    distance[0] = 1;
    write_prefix_code(&mut sink, &distance);
    let total = w * h;
    let mut done = 0;
    for part in residual.chunks(CHUNK_PIXELS * 4) {
        // 1 画素 = 緑・赤・青・透明度
        for p in part.chunks_exact(4) {
            for (table, v) in codes.iter().zip([p[1], p[2], p[0], p[3]]) {
                sink.code(table[v as usize]);
            }
        }
        done += part.len() / 4;
        if let Some(f) = progress.as_mut() {
            f(done, total);
        }
    }
    let payload = sink.finish();
    let padding = payload.len() % 2;
    let mut out = b"RIFF".to_vec();
    out.extend((4 + 8 + payload.len() as u32 + padding as u32).to_le_bytes());
    out.extend(b"WEBPVP8L");
    out.extend((payload.len() as u32).to_le_bytes());
    out.extend(payload);
    out.resize(out.len() + padding, 0);
    Ok(out)
}

/// すべての画素が同じ値の小さな画像（予測方法の一覧）を書く。符号は 0 ビットになる。
fn write_constant_image(sink: &mut BitSink, green: usize) {
    sink.bits(0, 1); // 色キャッシュなし
    for (value, alphabet) in [(green, GREEN_ALPHABET), (0, 256), (0, 256), (0, 256), (0, 40)] {
        let mut counts = vec![0u64; alphabet];
        counts[value] = 1;
        write_prefix_code(sink, &counts);
    }
}

/// WebP の大きさ（幅, 高さ）を読む（VP8L / VP8 / VP8X）。
pub fn read_size(data: &[u8]) -> Option<Size> {
    if data.len() < 30 || &data[..4] != b"RIFF" || &data[8..12] != b"WEBP" {
        return None;
    }
    let le = |i: usize, n: usize| (0..n).fold(0usize, |v, k| v | (data[i + k] as usize) << (8 * k));
    match &data[12..16] {
        b"VP8L" if data[20] == 0x2F => {
            let bits = le(21, 4);
            Some(((bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1))
        }
        b"VP8X" => Some((le(24, 3) + 1, le(27, 3) + 1)),
        b"VP8 " if data[23..26] == *b"\x9d\x01\x2a" => Some((le(26, 2) & 0x3FFF, le(28, 2) & 0x3FFF)),
        _ => None,
    }
}
