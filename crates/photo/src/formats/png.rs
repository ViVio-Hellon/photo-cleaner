//! PNG のチャンク解析と、メタデータチャンクの書き換え。
//!
//! PNG はチャンク（区切られたデータの塊）の並びで、位置を指すオフセットを持たない。
//! そのため、メタデータのチャンクだけを作り直し、画像データのチャンク（IDAT など）は
//! 元のバイト列をそのまま使ってファイルを組み立て直す。

use std::borrow::Cow;

use flate2::{Compress, Compression, Crc, Decompress, FlushCompress, FlushDecompress, Status};
use pc_base::errors::{Kind, PcError, Result};

use super::base::{ByteSource, BytesSource};
use super::raw::{byte, corrupt_if_parse_error, error, is_space, slice, strip, u32_of};
use super::{exif, xmp};

pub const SIGNATURE: &[u8] = b"\x89PNG\r\n\x1a\n";
const XMP_KEYWORD: &[u8] = b"XML:com.adobe.xmp";
const MAX_META_CHUNK: usize = 32 * 1024 * 1024;

pub fn is_png(head: &[u8]) -> bool { head.starts_with(SIGNATURE) }

fn is_text(t: &[u8; 4]) -> bool { matches!(t, b"tEXt" | b"zTXt" | b"iTXt") }
fn is_meta(t: &[u8; 4]) -> bool { is_text(t) || matches!(t, b"eXIf" | b"tIME") }

#[derive(Debug, Clone)]
pub struct Chunk {
    pub typ: [u8; 4],
    /// 長さ欄の位置
    pub offset: usize,
    /// データ部の長さ
    pub length: usize,
}
impl Chunk {
    pub fn data_start(&self) -> usize { self.offset + 8 }
    pub fn end(&self) -> usize { self.offset + self.length + 12 }
}

pub fn parse_chunks(src: &dyn ByteSource) -> Result<Vec<Chunk>> {
    if *src.read(0, 8)? != *SIGNATURE { return Err(PcError::corrupt("PNG の先頭が不正です")); }
    let mut chunks: Vec<Chunk> = vec![];
    let mut pos = 8;
    loop {
        if pos + 12 > src.size() { return Err(PcError::corrupt("PNG が途中で終わっています（IEND がありません）")); }
        let h = src.read(pos, 8)?;
        let length = u32_of(&h, true) as usize;
        if pos + 12 + length > src.size() { return Err(PcError::corrupt("PNG のチャンク長が不正です")); }
        chunks.push(Chunk { typ: h[4..8].try_into().unwrap(), offset: pos, length });
        pos += 12 + length;
        if &h[4..8] == b"IEND" { break; }
    }
    if &chunks[0].typ != b"IHDR" || chunks[0].length < 8 { return Err(PcError::corrupt("PNG の IHDR がありません")); }
    Ok(chunks)
}

/// (幅, 高さ)
pub fn dimensions(src: &dyn ByteSource, chunks: &[Chunk]) -> Result<(u32, u32)> {
    let d = src.read(chunks[0].data_start(), 8)?;
    Ok((u32_of(&d, true), u32_of(&d[4..], true)))
}

fn chunk_data<'a>(src: &'a dyn ByteSource, c: &Chunk) -> Result<Cow<'a, [u8]>> {
    if c.length > MAX_META_CHUNK { return Err(PcError::corrupt("PNG のメタデータが大きすぎます")); }
    src.read(c.data_start(), c.length)
}

pub fn make_chunk(typ: &[u8; 4], data: &[u8]) -> Vec<u8> {
    let mut crc = Crc::new();
    crc.update(typ);
    crc.update(data);
    [&(data.len() as u32).to_be_bytes()[..], typ, data, &crc.sum().to_be_bytes()].concat()
}

// ---------------------------------------------------------------- zlib

/// `zlib.compress(data)`
pub fn compress(data: &[u8]) -> Vec<u8> {
    let mut z = Compress::new(Compression::new(6), true);
    let mut out = Vec::with_capacity(data.len() / 2 + 64);
    loop {
        // 一度に全部渡す（渡し方で圧縮後のバイトが変わらないように）
        let status = z.compress_vec(&data[z.total_in() as usize..], &mut out, FlushCompress::Finish).expect("zlib");
        if status == Status::StreamEnd { return out; }
        out.reserve(out.capacity().max(64));
    }
}

/// `zlib.decompress(data)`（終わりの後ろに付いたデータは無視する）
pub fn decompress(data: &[u8]) -> Result<Vec<u8>> {
    let mut z = Decompress::new(true);
    let mut out = Vec::with_capacity(data.len() * 2 + 64);
    loop {
        match z.decompress_vec(&data[z.total_in() as usize..], &mut out, FlushDecompress::Finish) {
            Ok(Status::StreamEnd) => return Ok(out),
            Ok(_) if out.len() == out.capacity() => out.reserve(out.capacity()),
            Ok(_) => return Err(error("Error -5 while decompressing data: incomplete or truncated stream")),
            Err(e) if e.needs_dictionary().is_some() => return Err(error("Error 2 while decompressing data")),
            Err(e) => return Err(error(format!("Error -3 while decompressing data: {}", e.message().unwrap_or("invalid input data")))),
        }
    }
}

// ---------------------------------------------------------------- eXIf

/// eXIf の中身を（前置き, TIFF 本体）に分ける。"Exif\0\0" 付きのファイルもあるため。
pub fn split_exif(data: &[u8]) -> (&[u8], &[u8]) {
    data.split_at(if data.starts_with(b"Exif\0\0") || data.starts_with(b"Exif\0\xff") { 6 } else { 0 })
}

// ---------------------------------------------------------------- テキストチャンク

pub struct TextChunk {
    pub keyword: Vec<u8>,
    pub text: Vec<u8>,
    pub compressed: bool,
    /// iTXt の場合、キーワード以降・本文より前の部分
    pub header: Vec<u8>,
}

/// `bytes.index(b"\0", from)`
fn index_zero(d: &[u8], from: usize) -> Result<usize> {
    slice(d, from, d.len()).iter().position(|&b| b == 0).map(|i| i + from).ok_or_else(|| PcError::value("subsection not found"))
}

pub fn parse_text(typ: &[u8; 4], data: &[u8]) -> Result<TextChunk> {
    let zero = index_zero(data, 0).map_err(|_| PcError::corrupt("PNG のテキストチャンクが不正です"))?;
    let (keyword, rest) = (data[..zero].to_vec(), &data[zero + 1..]);
    let body = || -> Result<(Vec<u8>, bool, Vec<u8>)> {
        match typ {
            b"tEXt" => return Ok((rest.to_vec(), false, vec![])),
            b"zTXt" => return Ok((decompress(slice(rest, 1, rest.len()))?, true, slice(rest, 0, 1).to_vec())),
            _ => {}
        }
        // iTXt: 圧縮フラグ(1) 圧縮方式(1) 言語タグ\0 翻訳キーワード\0 本文
        let compressed = byte(rest, 0)? != 0;
        let lang_end = index_zero(rest, 2)?;
        let (header, body) = rest.split_at(index_zero(rest, lang_end + 1)? + 1);
        Ok((if compressed { decompress(body)? } else { body.to_vec() }, compressed, header.to_vec()))
    };
    let (text, compressed, header) = body().map_err(|e| corrupt_if_parse_error(e, "PNG のテキストチャンクを読み取れません"))?;
    Ok(TextChunk { keyword, text, compressed, header })
}

fn build_text(typ: &[u8; 4], c: &TextChunk) -> Vec<u8> {
    let body = if c.compressed { Cow::Owned(compress(&c.text)) } else { Cow::Borrowed(&c.text[..]) };
    make_chunk(typ, &[&c.keyword[..], b"\0", &c.header, &body].concat())
}

#[derive(Clone, Copy, PartialEq)]
enum Profile { Exif, Xmp, Other }

/// ImageMagick 形式（"Raw profile type exif" など）のプロファイル種別を返す。
fn raw_profile_kind(keyword: &[u8]) -> Option<Profile> {
    Some(match keyword.to_ascii_lowercase().strip_prefix(b"raw profile type ")? {
        b"exif" | b"app1" => Profile::Exif,
        b"xmp" => Profile::Xmp,
        _ => Profile::Other,
    })
}

fn profile_lines(text: &[u8]) -> Vec<&[u8]> { strip(text, |b| b == b'\n').split(|&b| b == b'\n').collect() }

/// `bytes.fromhex(…decode("ascii"))`
fn from_hex(s: &[u8]) -> Result<Vec<u8>> {
    if let Some(i) = s.iter().position(|b| *b >= 0x80) {
        return Err(PcError::new(Kind::Other("UnicodeDecodeError"),
            format!("'ascii' codec can't decode byte 0x{:02x} in position {i}: ordinal not in range(128)", s[i])));
    }
    let digit = |i: usize| s.get(i).and_then(|&b| (b as char).to_digit(16)).map(|d| d as u8)
        .ok_or_else(|| PcError::value(format!("non-hexadecimal number found in fromhex() arg at position {i}")));
    let mut out = Vec::with_capacity(s.len() / 2);
    let mut i = 0;
    loop {
        while i < s.len() && is_space(s[i]) { i += 1; }
        if i >= s.len() { return Ok(out); }
        out.push(digit(i)? << 4 | digit(i + 1)?);
        i += 2;
    }
}

fn decode_raw_profile(text: &[u8]) -> Result<Vec<u8>> {
    const BAD: &str = "PNG の埋め込みプロファイルが不正です";
    let lines = profile_lines(text);
    if lines.len() < 2 { return Err(PcError::corrupt(BAD)); }
    let hex: Vec<u8> = lines[2..].iter().flat_map(|l| strip(l, is_space)).copied().collect();
    from_hex(&hex).map_err(|e| corrupt_if_parse_error(e, BAD))
}

fn encode_raw_profile(name: &[u8], payload: &[u8]) -> Vec<u8> {
    let mut out = [b"\n", name, format!("\n{:8}\n", payload.len()).as_bytes()].concat();
    for (i, b) in payload.iter().enumerate() {
        if i > 0 && i % 36 == 0 { out.push(b'\n'); }
        out.extend([b >> 4, b & 15].map(|n| b"0123456789abcdef"[n as usize]));
    }
    out.push(b'\n');
    out
}

// ---------------------------------------------------------------- 解析・書き換え（metadata_cleaner から呼ばれる）

pub enum Meta { Exif(Vec<u8>, &'static str), Xmp(Vec<u8>, &'static str), Text }

pub fn metadata(src: &dyn ByteSource, chunks: &[Chunk]) -> Result<Vec<Meta>> {
    let mut out = vec![];
    for c in chunks {
        if &c.typ == b"eXIf" {
            out.push(Meta::Exif(split_exif(&chunk_data(src, c)?).1.to_vec(), "EXIF（eXIf）"));
        } else if is_text(&c.typ) {
            let t = parse_text(&c.typ, &chunk_data(src, c)?)?;
            out.push(match raw_profile_kind(&t.keyword) {
                _ if t.keyword == XMP_KEYWORD => Meta::Xmp(t.text, "XMP"),
                Some(Profile::Exif) => Meta::Exif(split_exif(&decode_raw_profile(&t.text)?).1.to_vec(), "EXIF（埋め込みプロファイル）"),
                Some(Profile::Xmp) => Meta::Xmp(decode_raw_profile(&t.text)?, "XMP（埋め込みプロファイル）"),
                _ => Meta::Text,
            });
        } else if &c.typ == b"tIME" {
            out.push(Meta::Text);
        }
    }
    Ok(out)
}

/// 作り直したチャンク。変えるところが無ければ None、消すなら空
fn rebuild_chunk(typ: &[u8; 4], data: &[u8], remove_gps: bool, remove_exif: bool) -> Result<Option<Vec<u8>>> {
    let removed = Ok(Some(vec![]));
    if typ == b"tIME" { return if remove_exif { removed } else { Ok(None) }; }
    if typ == b"eXIf" {
        let (prefix, tiff) = split_exif(data);
        if remove_exif {
            // 向きの情報が不要ならチャンクごと削除
            return match exif::read_orientation(tiff) {
                None | Some(1) => removed,
                Some(o) => Ok(Some(make_chunk(b"eXIf", &exif::build_minimal(tiff.starts_with(b"MM"), o)?))),
            };
        }
        let mut tiff = tiff.to_vec();
        let changed = remove_gps && exif::remove_gps(&mut tiff)?;
        return Ok(changed.then(|| make_chunk(b"eXIf", &[prefix, &tiff].concat())));
    }
    let mut t = parse_text(typ, data)?;
    let kind = raw_profile_kind(&t.keyword);
    if t.keyword == XMP_KEYWORD || kind == Some(Profile::Xmp) {
        let mut body = if kind.is_some() { decode_raw_profile(&t.text)? } else { t.text.clone() };
        let n = if remove_exif { xmp::remove_personal(&mut body)? } else if remove_gps { xmp::remove_gps(&mut body)? } else { 0 };
        if n == 0 { return Ok(None); }
        t.text = if kind.is_some() { encode_raw_profile(profile_lines(&t.text)[0], &body) } else { body };
        return Ok(Some(build_text(typ, &t)));
    }
    if remove_exif { return removed; } // 作成者・コメント・作成日時などのテキストも削除
    if kind == Some(Profile::Exif) && remove_gps {
        let mut payload = decode_raw_profile(&t.text)?;
        let at = split_exif(&payload).0.len();
        if exif::remove_gps(&mut payload[at..])? {
            t.text = encode_raw_profile(profile_lines(&t.text)[0], &payload);
            return Ok(Some(build_text(typ, &t)));
        }
    }
    Ok(None)
}

/// メタデータチャンクだけを作り直した PNG を返す。
pub fn rebuild(data: &[u8], remove_gps: bool, remove_exif: bool) -> Result<Vec<u8>> {
    let src = BytesSource(data);
    let chunks = parse_chunks(&src)?;
    let mut out = Vec::with_capacity(data.len());
    out.extend_from_slice(SIGNATURE);
    for c in &chunks {
        let new = if is_meta(&c.typ) { rebuild_meta(&src, c, remove_gps, remove_exif)? } else { None };
        out.extend_from_slice(new.as_deref().unwrap_or(&data[c.offset..c.end()]));
    }
    out.extend_from_slice(&data[chunks[chunks.len() - 1].end()..]); // IEND の後ろに付いたデータも、そのまま残す
    Ok(out)
}

fn rebuild_meta(src: &dyn ByteSource, c: &Chunk, remove_gps: bool, remove_exif: bool) -> Result<Option<Vec<u8>>> {
    // 更新日時は中身を読まない
    let data = if &c.typ == b"tIME" { Cow::Borrowed(&[][..]) } else { chunk_data(src, c)? };
    rebuild_chunk(&c.typ, &data, remove_gps, remove_exif)
}

/// メタデータ以外のチャンク（画像の見た目に関わる部分）を元のバイト列のまま返す。
pub fn image_chunks(data: &[u8]) -> Result<Vec<&[u8]>> {
    let chunks = parse_chunks(&BytesSource(data))?;
    let tail = &data[chunks[chunks.len() - 1].end()..];
    Ok(chunks.iter().filter(|c| !is_meta(&c.typ)).map(|c| &data[c.offset..c.end()]).chain([tail]).collect())
}

