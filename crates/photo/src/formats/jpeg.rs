//! JPEG のセグメント解析。
//!
//! 画像データ（SOS 以降）には触れず、APP1（EXIF / XMP）の位置だけを調べる。
//! iPhone の HDR 写真のように MPF（複数画像）で後ろに埋め込まれた画像
//! （ゲインマップなど）も、同じようにメタデータの位置を調べる。

use pc_base::errors::{PcError, Result};

use super::base::{ByteSource, Extent, Layout, Region, RegionKind};
use super::exif;
use super::iptc::PHOTOSHOP_ID;
use super::raw::{corrupt_if_parse_error, u16_of, u32_of, unpack};

const EXIF_ID: &[u8] = b"Exif\0"; // 6 バイト目は通常 0x00（まれに 0xFF）
const XMP_ID: &[u8] = b"http://ns.adobe.com/xap/1.0/\0";
const MPF_ID: &[u8] = b"MPF\0";
const TAG_MP_ENTRY: u16 = 0xB002;

pub fn is_jpeg(head: &[u8]) -> bool { head.starts_with(b"\xff\xd8\xff") }

fn no_eoi() -> PcError { PcError::corrupt("画像データの終わり（EOI）が見つかりません") }

pub fn parse(src: &dyn ByteSource) -> Result<Layout> {
    let (mut layout, mpf, stop) = parse_one(src, 0, src.size(), "")?;
    let Some(mpf) = mpf else { return Ok(layout) };
    let found = mpf_images(src, mpf).and_then(|v| {
        let end = if v.is_empty() { 0 } else { find_eoi(src, stop, src.size())? };
        Ok((v, end))
    });
    let (embedded, primary_end) = match found {
        Ok(x) => x,
        Err(e) => {
            layout.unchecked(format!("埋め込み画像の一覧（MPF）を読み取れませんでした: {e}"));
            return Ok(layout);
        }
    };
    for (number, (offset, size)) in (2..).zip(embedded) {
        let sub = if offset < primary_end {
            // 1 枚目の画像データの中を指している（壊れた MPF）。書き換えると画像を壊すので扱わない
            Err(PcError::corrupt("位置が 1 枚目の画像と重なっています"))
        } else {
            parse_one(src, offset, offset + size, &format!("埋め込み画像{number}の"))
        };
        match sub {
            Ok((sub, ..)) => layout.regions.extend(sub.regions),
            Err(e) => layout.unchecked(format!("埋め込み画像{number}を解析できませんでした: {e}")),
        }
    }
    Ok(layout)
}

/// 1 枚目の画像の終わり（EOI の直後）の位置。pos は最初の SOS マーカーの位置。
///
/// 画像データの中の 0xFF は 0x00 か RST マーカーが続く決まりなので、
/// それ以外のマーカーをたどって EOI を探す（プログレッシブ JPEG の複数スキャンにも対応）。
fn find_eoi(src: &dyn ByteSource, mut pos: usize, end: usize) -> Result<usize> {
    while pos + 2 <= end {
        let m = src.read(pos, 2)?;
        if m[0] != 0xff { return Err(PcError::corrupt("画像データの終わりを見つけられません")); }
        match m[1] {
            0xff => { pos += 1; continue }
            0xd9 => return Ok(pos + 2),
            0x01 | 0xd0..=0xd7 => pos += 2,
            _ => pos += 2 + u16_of(&src.read(pos + 2, 2)?, true) as usize,
        }
        pos = next_marker(src, pos, end)?;
    }
    Err(no_eoi())
}

/// 画像データを読み進め、次のマーカー（0xFF の後が 0x00・RST 以外）の位置を返す。
fn next_marker(src: &dyn ByteSource, mut pos: usize, end: usize) -> Result<usize> {
    const BLOCK: usize = 1 << 20;
    while pos < end {
        let chunk = src.read(pos, BLOCK.min(end - pos))?;
        let mut i = 0;
        while i < chunk.len() {
            if chunk[i] != 0xff { i += 1; continue; }
            match chunk.get(i + 1) {
                None => break, // 次の塊で確かめる
                Some(0x00 | 0xd0..=0xd7) => i += 2,
                Some(_) => return Ok(pos + i),
            }
        }
        // 最後の 1 バイトが 0xFF のファイルでは、前の版はここで止まらなくなった。「終わりが無い」とする
        if i == 0 { break; }
        pos += i.min(chunk.len());
    }
    Err(no_eoi())
}

/// (構造, MPF の位置, SOS か EOI の位置)
fn parse_one(src: &dyn ByteSource, start: usize, end: usize, label: &str) -> Result<(Layout, Option<Extent>, usize)> {
    let cut = || PcError::corrupt("JPEG が途中で終わっています");
    let bad_marker = || PcError::corrupt("JPEG のマーカーが不正です");
    if src.read(start, 2)?[..] != [0xff, 0xd8] { return Err(PcError::corrupt("JPEG の先頭が不正です")); }
    let mut layout = Layout { format: "jpeg", ..Default::default() };
    let mut mpf = None;
    let mut pos = start + 2;
    loop {
        if pos + 2 > end { return Err(cut()); }
        if src.read(pos, 1)?[0] != 0xff { return Err(bad_marker()); }
        let mut marker = src.read(pos + 1, 1)?[0];
        while marker == 0xff { // 埋め草の 0xFF を読み飛ばす
            pos += 1;
            if pos + 2 > end { return Err(cut()); }
            marker = src.read(pos + 1, 1)?[0];
        }
        match marker {
            0xda | 0xd9 => break, // SOS（画像データ開始）/ EOI
            0x01 | 0xd0..=0xd7 => { pos += 2; continue }
            0x00 | 0xd8 => return Err(bad_marker()),
            _ => {}
        }
        let seg_len = u16_of(&src.read(pos + 2, 2)?, true) as usize;
        if seg_len < 2 || pos + 2 + seg_len > end { return Err(PcError::corrupt("JPEG のセグメント長が不正です")); }
        let (p, p_len) = (pos + 4, seg_len - 2);
        match marker {
            0xe1 => {
                let head = src.read(p, XMP_ID.len().min(p_len))?;
                if head.starts_with(EXIF_ID) && p_len >= 6 + 8 {
                    layout.regions.push(Region::new(RegionKind::Exif, vec![(p + 6, p_len - 6)], format!("{label}EXIF")));
                } else if *head == *XMP_ID {
                    layout.regions.push(Region::new(RegionKind::Xmp, vec![(p + XMP_ID.len(), p_len - XMP_ID.len())], format!("{label}XMP")));
                }
            }
            // コメント（COM）と Photoshop / IPTC 情報（APP13）。EXIF 全削除のときに空白化する
            0xfe => layout.regions.push(comment(pos, seg_len, label)),
            0xed if *src.read(p, p_len.min(14))? == *PHOTOSHOP_ID => layout.regions.push(comment(pos, seg_len, label)),
            0xe2 if label.is_empty() && mpf.is_none() && p_len > 4 + 8 && *src.read(p, 4)? == *MPF_ID => mpf = Some((p + 4, p_len - 4)),
            0xc0..=0xcf if !matches!(marker, 0xc4 | 0xc8 | 0xcc) && layout.width.is_none() && p_len >= 5 => {
                let sof = src.read(p, 5)?;
                layout.height = Some(u16_of(&sof[1..], true) as u32);
                layout.width = Some(u16_of(&sof[3..], true) as u32);
            }
            _ => {}
        }
        pos = p + p_len;
    }
    Ok((layout, mpf, pos))
}

fn comment(pos: usize, seg_len: usize, label: &str) -> Region {
    Region::new(RegionKind::Comment, vec![(pos, 2 + seg_len)], format!("{label}コメント・IPTC"))
}

/// MPF の一覧から、2 枚目以降の画像の（ファイル内位置, 長さ）を返す。
fn mpf_images(src: &dyn ByteSource, (start, len): Extent) -> Result<Vec<Extent>> {
    let data = src.read(start, len)?;
    if !exif::is_tiff_header(&data) { return Ok(vec![]); }
    mpf_entries(&data, start, src.size()).map_err(|e| corrupt_if_parse_error(e, "MPF の構造が壊れています"))
}

fn mpf_entries(data: &[u8], start: usize, file_size: usize) -> Result<Vec<Extent>> {
    let be = data[0] == b'M';
    let ifd = u32_of(unpack(data, 4, 4)?, be) as usize;
    let count = u16_of(unpack(data, ifd, 2)?, be) as usize;
    let mut images = vec![];
    for i in 0..count {
        let pos = ifd + 2 + 12 * i;
        let e = unpack(data, pos, 8)?;
        let n = u32_of(&e[4..], be);
        if u16_of(e, be) != TAG_MP_ENTRY || n < 16 { continue; }
        let values = u32_of(unpack(data, pos + 8, 4)?, be) as usize;
        for k in 0..n as usize / 16 {
            let v = unpack(data, values + 16 * k, 12)?;
            let (size, offset) = (u32_of(&v[4..], be) as usize, u32_of(&v[8..], be) as usize);
            if offset == 0 || size == 0 { continue; } // offset 0 は 1 枚目（この JPEG 自身）
            let at = start + offset;
            if at + size > file_size {
                return Err(PcError::corrupt(format!("埋め込み画像{}がファイルの外を指しています（途中で切れている可能性）", k + 1)));
            }
            images.push((at, size));
        }
    }
    Ok(images)
}
