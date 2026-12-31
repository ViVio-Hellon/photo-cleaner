//! XMP（XML 形式のメタデータ）から位置情報などを取り除く。
//!
//! 削除したい項目（要素・属性）を同じ長さの空白で塗りつぶす。
//! XML として正しい形のまま、ファイル長を変えずに情報だけを消せる。

use pc_base::errors::{PcError, Result};

use super::raw::{find, is_space, strip};

#[derive(Clone, Copy)]
enum Names {
    /// GPS 関連（exif:GPSLatitude、drone-dji:GpsLatitude など）と、地名
    Gps,
    /// 「EXIF 情報をすべて削除」で消す名前空間（撮影日時・機種・作成者・顔情報など）。
    /// HDR 表示用の情報（hdrgm: / HDRGainMap: など）は画像の見え方に関わるため残す。
    Personal,
}

const PLACES: [(&[u8], &[&[u8]]); 3] = [
    (b"photoshop", &[b"City", b"State", b"Country"]),
    (b"Iptc4xmpCore", &[b"Location", b"CountryCode"]),
    (b"Iptc4xmpExt", &[b"LocationCreated", b"LocationShown"]),
];
const PERSONAL_PREFIXES: [&[u8]; 20] = [
    b"exif", b"exifEX", b"tiff", b"aux", b"photoshop", b"xmp", b"xmpMM", b"xmpRights", b"dc", b"Iptc4xmpCore",
    b"Iptc4xmpExt", b"mwg-rs", b"MP", b"MPRI", b"MPReg", b"MicrosoftPhoto", b"lr", b"apple-fi", b"plus", b"photomechanic",
];

fn is_word(b: u8) -> bool { b.is_ascii_alphanumeric() || b == b'_' }
fn is_name(b: u8) -> bool { is_word(b) || b == b'.' || b == b'-' }
fn skip(buf: &[u8], mut p: usize, f: impl Fn(u8) -> bool) -> usize {
    while p < buf.len() && f(buf[p]) { p += 1; }
    p
}

impl Names {
    /// pos から始まる「名前空間:名前」が対象なら、その終わり
    fn matches(self, buf: &[u8], pos: usize) -> Option<usize> {
        let colon = skip(buf, pos, is_name);
        if colon == pos || buf.get(colon) != Some(&b':') { return None; }
        let end = skip(buf, colon + 1, is_name);
        let (prefix, local) = (&buf[pos..colon], &buf[colon + 1..end]);
        let hit = match self {
            Names::Gps => (prefix[0].is_ascii_alphabetic() || prefix[0] == b'_') && local.len() >= 3 && local[..3].eq_ignore_ascii_case(b"gps")
                || PLACES.iter().any(|(p, names)| *p == prefix && names.contains(&local)),
            Names::Personal => !local.is_empty() && PERSONAL_PREFIXES.contains(&prefix)
                && !(prefix == b"tiff" && local.starts_with(b"Orientation") && !local.get(11).is_some_and(|&b| is_word(b))),
        };
        hit.then_some(end)
    }

    /// 次の開始タグ：(始まり, 名前の終わり, 属性の終わり)。属性の終わりの次が「>」の次。
    fn open_tag(self, buf: &[u8], from: usize) -> Option<(usize, usize, usize)> {
        (from..buf.len()).filter(|&i| buf[i] == b'<')
            .find_map(|i| self.matches(buf, i + 1).and_then(|e| tag_end(buf, e)).map(|(e, j)| (i, e, j)))
    }

    /// 次の属性（名前="値"）の範囲
    fn attribute(self, buf: &[u8], from: usize) -> Option<(usize, usize)> {
        (from.max(1)..buf.len()).filter(|&i| is_space(buf[i - 1])).find_map(|i| {
            let p = skip(buf, self.matches(buf, i)?, is_space);
            if buf.get(p) != Some(&b'=') { return None; }
            let p = skip(buf, p + 1, is_space);
            let q = *buf.get(p).filter(|&&q| q == b'"' || q == b'\'')?;
            let close = skip(buf, p + 1, |b| b != q);
            (close < buf.len()).then_some((i, close + 1))
        })
    }
}

/// 名前のすぐ後ろが区切りで、「<」に出会わずに「>」で閉じていれば (名前の終わり, 「>」の位置)
fn tag_end(buf: &[u8], e: usize) -> Option<(usize, usize)> {
    if !buf.get(e).is_some_and(|&b| is_space(b) || b == b'/' || b == b'>') { return None; }
    let j = skip(buf, e, |b| b != b'<' && b != b'>');
    (buf.get(j) == Some(&b'>')).then_some((e, j))
}

fn self_closing(attrs: &[u8]) -> bool { strip(attrs, is_space).ends_with(b"/") }

fn find_close(buf: &[u8], name: &[u8], from: usize) -> Result<usize> {
    let mut depth = 1;
    let mut i = from;
    while i < buf.len() {
        if buf[i] == b'<' {
            let closing = buf.get(i + 1) == Some(&b'/');
            let at = i + 1 + closing as usize;
            if buf[at.min(buf.len())..].starts_with(name) {
                if let Some((e, j)) = tag_end(buf, at + name.len()) {
                    if closing {
                        depth -= 1;
                        if depth == 0 { return Ok(j + 1); }
                    } else if !self_closing(&buf[e..j]) {
                        depth += 1;
                    }
                    i = j;
                }
            }
        }
        i += 1;
    }
    Err(PcError::corrupt("XMP の構造が壊れています（閉じタグがありません）"))
}

fn blank(buf: &mut [u8], names: Names) -> Result<usize> {
    let (mut count, mut pos) = (0, 0);
    while let Some((start, e, j)) = names.open_tag(buf, pos) {
        let end = if self_closing(&buf[e..j]) { j + 1 } else { find_close(buf, &buf[start + 1..e], j + 1)? };
        buf[start..end].fill(b' ');
        count += 1;
        pos = end;
    }
    let mut found = vec![];
    pos = 0;
    while let Some(m) = names.attribute(buf, pos) {
        found.push(m);
        pos = m.1;
    }
    for &(a, b) in &found { buf[a..b].fill(b' '); }
    Ok(count + found.len())
}

fn contains(buf: &[u8], names: Names) -> bool { names.open_tag(buf, 0).is_some() || names.attribute(buf, 0).is_some() }

pub fn has_gps(buf: &[u8]) -> bool { contains(buf, Names::Gps) }
pub fn has_personal(buf: &[u8]) -> bool { contains(buf, Names::Personal) }

/// GPS・地名の項目を空白で塗りつぶす。塗りつぶした項目数を返す。
pub fn remove_gps(buf: &mut [u8]) -> Result<usize> { blank(buf, Names::Gps) }

/// GPS に加えて、撮影日時・機種などの項目も塗りつぶす。
pub fn remove_personal(buf: &mut [u8]) -> Result<usize> { Ok(blank(buf, Names::Gps)? + blank(buf, Names::Personal)?) }

pub fn looks_like_xmp(buf: &[u8]) -> bool { find(buf, b"<x:xmpmeta", 0).is_some() || find(buf, b"<rdf:RDF", 0).is_some() }
