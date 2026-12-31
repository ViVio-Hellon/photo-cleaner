//! PNG の読み込み・書き出し。
//!
//! Windows では Windows の機能で読み書きするため、ここは主に Windows 以外の環境
//! （開発・テスト）のために使う。圧縮は zlib（前の版とバイトまで同じ）。

use flate2::{Compress, Compression, Crc, Decompress, FlushCompress, FlushDecompress, Status};
use pc_base::errors::Kind;
use pc_base::{PcError, Result};

use crate::geometry::Size;
use crate::raster::{check_size, to_rgb, to_rgba, Raster};

pub const SIGNATURE: &[u8] = b"\x89PNG\r\n\x1a\n";

#[track_caller]
pub(crate) fn decode_error(m: &str) -> PcError { PcError::new(Kind::ImageDecode, m) }

/// `struct.unpack` に渡すバイトが足りないとき
#[track_caller]
pub(crate) fn short_buffer(need: usize) -> PcError {
    PcError::new(Kind::Other("error"), format!("unpack requires a buffer of {need} bytes"))
}

/// バイト列の終わりの先を見たとき
#[track_caller]
pub(crate) fn index_error() -> PcError { PcError::new(Kind::Other("IndexError"), "index out of range") }

fn be32(b: &[u8]) -> usize { u32::from_be_bytes([b[0], b[1], b[2], b[3]]) as usize }

fn chunk(out: &mut Vec<u8>, kind: &[u8; 4], data: &[u8]) {
    let mut crc = Crc::new();
    crc.update(kind);
    crc.update(data);
    out.extend((data.len() as u32).to_be_bytes());
    out.extend(kind);
    out.extend(data);
    out.extend(crc.sum().to_be_bytes());
}

/// `zlib.compress(data, level)`（1 回でまとめて渡す）
fn zlib_compress(data: &[u8], level: u32) -> Result<Vec<u8>> {
    let mut z = Compress::new(Compression::new(level), true);
    let mut out = Vec::with_capacity(data.len() + data.len() / 1000 + 1024);
    while z.compress_vec(&data[z.total_in() as usize..], &mut out, FlushCompress::Finish)
        .map_err(|e| PcError::new(Kind::Conversion, e.to_string()))? != Status::StreamEnd {
        out.reserve(data.len() / 8 + 1024);
    }
    Ok(out)
}

/// `zlib.decompress(data)`（終わりの後ろの余分は見ない）。失敗の文も Python と同じ（なぜなぜ分析の段に出る）
fn zlib_decompress(data: &[u8]) -> Result<Vec<u8>> {
    let failed = |m: &str| PcError::new(Kind::Other("error"), m);
    let mut z = Decompress::new(true);
    let mut out = Vec::with_capacity(data.len() * 4 + 1024);
    loop {
        let before = (z.total_in(), z.total_out());
        match z.decompress_vec(&data[z.total_in() as usize..], &mut out, FlushDecompress::None) {
            Ok(Status::StreamEnd) => return Ok(out),
            Ok(_) if before != (z.total_in(), z.total_out()) || out.len() == out.capacity() => out.reserve(out.len() + 1024),
            Ok(_) => return Err(failed("Error -5 while decompressing data: incomplete or truncated stream")),
            Err(e) if e.needs_dictionary().is_some() => return Err(failed("Error 2 while decompressing data")),
            Err(e) => return Err(failed(&format!("Error -3 while decompressing data: {}", e.message().unwrap_or("invalid input data")))),
        }
    }
}

/// 透明度が無ければ RGB、あれば RGBA で書き出す。行ごとに「上の行との差」で圧縮する。
pub fn encode_png(raster: &Raster) -> Result<Vec<u8>> { encode_png_level(raster, 6) }

pub fn encode_png_level(raster: &Raster, level: u32) -> Result<Vec<u8>> {
    let opaque = raster.is_opaque();
    let pixels = if opaque { to_rgb(raster) } else { to_rgba(raster) };
    let stride = raster.width * if opaque { 3 } else { 4 };
    let mut rows = Vec::with_capacity((stride + 1) * raster.height);
    let first = vec![0u8; stride];
    let mut previous = &first[..];
    for line in pixels.chunks_exact(stride) {
        rows.push(2); // 「上」フィルタ（1 行目は上が 0）
        rows.extend(line.iter().zip(previous).map(|(a, b)| a.wrapping_sub(*b)));
        previous = line;
    }
    let mut header = Vec::new();
    header.extend((raster.width as u32).to_be_bytes());
    header.extend((raster.height as u32).to_be_bytes());
    header.extend([8, if opaque { 2 } else { 6 }, 0, 0, 0]);
    let mut out = SIGNATURE.to_vec();
    chunk(&mut out, b"IHDR", &header);
    chunk(&mut out, b"sRGB", b"\x00");
    chunk(&mut out, b"IDAT", &zlib_compress(&rows, level)?);
    chunk(&mut out, b"IEND", b"");
    Ok(out)
}

pub fn read_size(data: &[u8]) -> Result<Option<Size>> {
    if !data.starts_with(SIGNATURE) || data.get(12..16) != Some(b"IHDR") {
        return Ok(None);
    }
    let b = data.get(16..24).ok_or_else(|| short_buffer(8))?;
    Ok(Some((be32(b), be32(&b[4..]))))
}

fn paeth(a: u8, b: u8, c: u8) -> u8 {
    let p = a as i32 + b as i32 - c as i32;
    let (pa, pb, pc) = ((p - a as i32).abs(), (p - b as i32).abs(), (p - c as i32).abs());
    if pa <= pb && pa <= pc { a } else if pb <= pc { b } else { c }
}

fn unfilter(raw: &[u8], height: usize, stride: usize, bpp: usize) -> Result<Vec<u8>> {
    let mut out = vec![0u8; stride * height];
    let first = vec![0u8; stride];
    for y in 0..height {
        let pos = y * (stride + 1);
        let kind = *raw.get(pos).ok_or_else(index_error)?;
        let src = raw.get(pos + 1..pos + 1 + stride).ok_or_else(|| decode_error("PNG の画像データが途中で終わっています"))?;
        let (done, rest) = out.split_at_mut(y * stride);
        let up = if y > 0 { &done[(y - 1) * stride..] } else { &first[..] };
        let line = &mut rest[..stride];
        line.copy_from_slice(src);
        match kind {
            0 => {}
            1 => for i in bpp..stride { line[i] = line[i].wrapping_add(line[i - bpp]); },
            2 => for (v, u) in line.iter_mut().zip(up) { *v = v.wrapping_add(*u); },
            3 => for i in 0..stride {
                let left = if i >= bpp { line[i - bpp] } else { 0 };
                line[i] = line[i].wrapping_add(((left as u16 + up[i] as u16) >> 1) as u8);
            },
            4 => for i in 0..stride {
                let (left, corner) = if i >= bpp { (line[i - bpp], up[i - bpp]) } else { (0, 0) };
                line[i] = line[i].wrapping_add(paeth(left, up[i], corner));
            },
            _ => return Err(decode_error("PNG のフィルタの種類が不正です")),
        }
    }
    Ok(out)
}

/// 1・2・4 ビットの値を、1 画素 1 つの値の並びにする。
fn unpack_bits(data: &[u8], width: usize, depth: usize, stride: usize) -> Vec<u8> {
    let per_byte = 8 / depth;
    let mask = ((1u16 << depth) - 1) as u8;
    data.chunks_exact(stride).flat_map(|row| (0..width).map(move |x| row[x / per_byte] >> (8 - depth * (x % per_byte + 1)) & mask)).collect()
}

/// Python の `out[start::step] = src`（src が空のときは、その場所を取り除く決まり）
fn assign(out: &mut Vec<u8>, start: usize, step: usize, src: Vec<u8>) -> Result<()> {
    let size = out.len().saturating_sub(start).div_ceil(step);
    if src.is_empty() {
        let mut i = 0;
        out.retain(|_| { i += 1; i <= start || (i - 1 - start) % step != 0 });
    } else if src.len() != size {
        return Err(PcError::value(format!("attempt to assign bytes of size {} to extended slice of size {size}", src.len())));
    } else {
        out.iter_mut().skip(start).step_by(step).zip(src).for_each(|(o, v)| *o = v);
    }
    Ok(())
}

/// ビット数の足りない（仕様に無い）色の形式：前の版は、画素の並べ替えの途中の ValueError で止まる。同じ文にする
fn wrong_length(pixels: &[u8], color: u8, n: usize) -> PcError {
    let every = |v: &[u8], start: usize, step: usize| v.iter().skip(start).step_by(step).copied().collect::<Vec<u8>>();
    let run = || -> Result<()> {
        let mut rgba = pixels.to_vec();
        if color == 2 {
            let mut out = vec![255; n * 4];
            return (0..3).try_for_each(|c| assign(&mut out, c, 4, every(pixels, 2 - c, 3)));
        }
        if color == 4 {
            rgba = vec![0; n * 4];
            for c in 0..4 {
                assign(&mut rgba, c, 4, every(pixels, c / 3, 2))?;
            }
        }
        let mut out = vec![0; rgba.len()];
        [2, 1, 0, 3].into_iter().enumerate().try_for_each(|(c, from)| assign(&mut out, c, 4, every(&rgba, from, 4)))
    };
    run().err().unwrap_or_else(|| PcError::value("画素データの長さが大きさと合いません"))
}

pub fn decode_png(data: &[u8]) -> Result<Raster> {
    if !data.starts_with(SIGNATURE) {
        return Err(decode_error("PNG ではありません"));
    }
    let mut pos = 8;
    let (mut idat, mut palette, mut trns, mut header) = (Vec::new(), &data[..0], &data[..0], None);
    while pos + 8 <= data.len() {
        let length = be32(&data[pos..]);
        let body = data.get(pos + 8..pos + 8 + length).ok_or_else(|| decode_error("PNG が途中で終わっています"))?;
        match &data[pos + 4..pos + 8] {
            b"IHDR" => header = Some(body.get(..13).ok_or_else(|| short_buffer(13))?),
            b"PLTE" => palette = body,
            b"tRNS" => trns = body,
            b"IDAT" => idat.extend_from_slice(body),
            b"IEND" => break,
            _ => {}
        }
        pos += 12 + length;
    }
    let h = header.ok_or_else(|| decode_error("PNG の IHDR がありません"))?;
    let (width, height, mut depth, color, interlace) = (be32(h), be32(&h[4..]), h[8] as usize, h[9], h[12]);
    check_size(width, height)?;
    if interlace != 0 {
        return Err(PcError::new(Kind::CodecUnavailable, "インターレース PNG は、この環境では読み込めません（Windows では読み込めます）"));
    }
    let channels = match color { 0 | 3 => 1, 2 => 3, 4 => 2, 6 => 4, _ => 0 };
    if channels == 0 || !matches!(depth, 1 | 2 | 4 | 8 | 16) {
        return Err(decode_error("PNG の色の形式が不正です"));
    }
    let raw = zlib_decompress(&idat).map_err(|e| decode_error("PNG の画像データを展開できません").from(e))?;
    let bits = channels * depth;
    let stride = (width * bits).div_ceil(8);
    let mut pixels = unfilter(&raw, height, stride, (bits / 8).max(1))?;
    drop(raw);
    if depth == 16 {
        pixels = pixels.iter().step_by(2).copied().collect(); // 上位 8 ビットだけを使う
        depth = 8;
    }
    let n = width * height;
    if matches!(color, 2 | 4 | 6) && pixels.len() != n * channels {
        return Err(wrong_length(&pixels, color, n));
    }
    let bgra: Vec<u8> = match color {
        6 => pixels.chunks_exact(4).flat_map(|p| [p[2], p[1], p[0], p[3]]).collect(),
        2 => {
            // 透明にする 1 色
            let key = (trns.len() >= 6 && depth == 8).then(|| [trns[1], trns[3], trns[5]]);
            pixels.chunks_exact(3).flat_map(|p| [p[2], p[1], p[0], if key.is_some_and(|k| p == k) { 0 } else { 255 }]).collect()
        }
        4 => pixels.chunks_exact(2).flat_map(|p| [p[0], p[0], p[0], p[1]]).collect(),
        _ => {
            let values = if depth == 8 { pixels } else { unpack_bits(&pixels, width, depth, stride) };
            let lut: Vec<[u8; 4]> = if color == 0 {
                let scale = 255 / ((1usize << depth) - 1);
                (0..256).map(|v| { let g = (v * scale) as u8; [g, g, g, 255] }).collect()
            } else { // 色番号（パレット）
                if palette.len() < 3 {
                    return Err(decode_error("PNG のパレットがありません"));
                }
                (0..256).map(|i| match palette.chunks_exact(3).nth(i) {
                    Some(c) => [c[2], c[1], c[0], trns.get(i).copied().unwrap_or(255)],
                    None => [0, 0, 0, 255],
                }).collect()
            };
            values.iter().flat_map(|v| lut[*v as usize]).collect()
        }
    };
    Raster::new(width, height, bgra)
}
