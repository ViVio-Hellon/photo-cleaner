//! バイト列からの数の読み取り。範囲の外を読んだときのエラーは、種類も文も Python の struct・添字と同じにする
//! （なぜなぜの「原因の連鎖」にそのまま出るため）。

use pc_base::errors::{Kind, PcError, Result};

/// struct.error・zlib.error（どちらも型の名前は "error"）
#[track_caller]
pub fn error(m: impl Into<String>) -> PcError { PcError::new(Kind::Other("error"), m) }

/// (struct.error, IndexError, ValueError, OverflowError, zlib.error, UnicodeError) のどれか
pub fn is_parse_error(e: &PcError) -> bool {
    matches!(e.kind, Kind::Value | Kind::Other("error" | "IndexError" | "UnicodeDecodeError"))
}

/// 範囲外の読み取りなら「壊れている」に言い換える（ほかのエラーはそのまま）
#[track_caller]
pub fn corrupt_if_parse_error(e: PcError, message: &str) -> PcError {
    if is_parse_error(&e) { PcError::corrupt(message).from(e) } else { e }
}

/// `data[pos]`
#[track_caller]
pub fn byte(data: &[u8], pos: usize) -> Result<u8> {
    data.get(pos).copied().ok_or_else(|| PcError::new(Kind::Other("IndexError"), "index out of range"))
}

/// `struct.unpack_from` で n バイト読む
#[track_caller]
pub fn unpack(data: &[u8], pos: usize, n: usize) -> Result<&[u8]> {
    data.get(pos..pos + n).ok_or_else(|| error(format!(
        "unpack_from requires a buffer of at least {} bytes for unpacking {n} bytes at offset {pos} (actual buffer size is {})", pos + n, data.len())))
}

pub fn u16_of(b: &[u8], be: bool) -> u16 {
    let a = [b[0], b[1]];
    if be { u16::from_be_bytes(a) } else { u16::from_le_bytes(a) }
}
pub fn u32_of(b: &[u8], be: bool) -> u32 {
    let a = [b[0], b[1], b[2], b[3]];
    if be { u32::from_be_bytes(a) } else { u32::from_le_bytes(a) }
}

#[track_caller]
pub fn be16(data: &[u8], pos: usize) -> Result<u16> { Ok(u16_of(unpack(data, pos, 2)?, true)) }
#[track_caller]
pub fn be32(data: &[u8], pos: usize) -> Result<u32> { Ok(u32_of(unpack(data, pos, 4)?, true)) }
/// 大きい順の整数（8 バイトまで）
pub fn be_uint(b: &[u8]) -> u64 { b.iter().fold(0, |v, &x| v << 8 | x as u64) }

/// Python の `data[a:b]`（はみ出した分は切る）
pub fn slice(data: &[u8], a: usize, b: usize) -> &[u8] {
    let b = b.min(data.len());
    &data[a.min(b)..b]
}

/// `bytes.isspace` の空白
pub fn is_space(b: u8) -> bool { matches!(b, b' ' | 9..=13) }

pub fn strip(mut s: &[u8], drop: impl Fn(u8) -> bool) -> &[u8] {
    while let [h, t @ ..] = s { if drop(*h) { s = t } else { break } }
    while let [h @ .., t] = s { if drop(*t) { s = h } else { break } }
    s
}

pub fn find(data: &[u8], needle: &[u8], from: usize) -> Option<usize> {
    data.get(from..)?.windows(needle.len()).position(|w| w == needle).map(|i| i + from)
}

/// `bytes.decode("ascii", "replace").strip()`
pub fn ascii_replace_strip(b: &[u8]) -> String {
    let s: String = b.iter().map(|&c| if c < 0x80 { c as char } else { '\u{fffd}' }).collect();
    s.trim_matches(|c: char| matches!(c, ' ' | '\t'..='\r' | '\u{1c}'..='\u{1f}')).to_string()
}
