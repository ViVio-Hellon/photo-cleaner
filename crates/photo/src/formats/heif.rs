//! HEIC / HEIF（ISOBMFF ボックス構造）の解析。
//!
//! meta ボックスの中の
//!   iinf（アイテム一覧）… Exif アイテム・XMP アイテムを探す
//!   iloc（アイテムの位置）… それらがファイルのどこにあるかを調べる
//!   iprp（プロパティ）… 主画像の解像度（ispe）を調べる
//! を読み取る。書き換えは Exif / XMP アイテムの中身だけを同じ長さで行うため、
//! ボックス構造やオフセットは一切変わらない。

use std::collections::{BTreeMap, HashMap};

use pc_base::errors::{PcError, Result};

use super::base::{ByteSource, Extent, Layout, Region, RegionKind};
use super::exif;
use super::raw::{ascii_replace_strip, be16, be32, be_uint, byte, corrupt_if_parse_error, slice, u32_of, unpack};

const HEIF_BRANDS: [&[u8]; 12] = [
    b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"mif1", b"msf1", b"mif2", b"miaf", b"avif", b"avis",
];
const MAX_META_SIZE: usize = 64 * 1024 * 1024;
const MAX_ITEM_SIZE: usize = 16 * 1024 * 1024;

pub fn is_heif(head: &[u8]) -> bool {
    if head.len() < 12 || &head[4..8] != b"ftyp" { return false; }
    let end = (u32_of(head, true) as usize).min(head.len());
    HEIF_BRANDS.contains(&&head[8..12])
        || (16..end.saturating_sub(3)).step_by(4).any(|i| HEIF_BRANDS.contains(&&head[i..i + 4]))
}

/// (種類, 中身の開始位置, 終了位置)
type BoxAt = ([u8; 4], usize, usize);

#[derive(Default)]
struct Item { item_type: Vec<u8>, content_type: String }

struct Location { method: u16, base: u64, extents: Vec<(u64, u64)> }

/// 見つけた順を保つ（重なりの相手として文に出る番号が前の版と同じになるように）
#[derive(Default)]
struct Locations { order: Vec<(u32, Location)>, index: HashMap<u32, usize> }

impl Locations {
    fn insert(&mut self, id: u32, loc: Location) {
        match self.index.get(&id) {
            Some(&i) => self.order[i].1 = loc,
            None => { self.index.insert(id, self.order.len()); self.order.push((id, loc)); }
        }
    }
    fn get(&self, id: u32) -> Option<&Location> { self.index.get(&id).map(|&i| &self.order[i].1) }
}

/// ボックスの見出し 1 つ：(中身までの長さ, 全体の長さ)
fn box_size(size: u32, large: impl FnOnce() -> Result<u64>, rest: usize) -> Result<(usize, usize)> {
    let (header, size) = match size { 1 => (16, large()?), 0 => (8, rest as u64), n => (8, n as u64) };
    if size < header || size > rest as u64 { return Err(PcError::corrupt("HEIF のボックス長が不正です")); }
    Ok((header as usize, size as usize))
}

/// メモリ上のボックス列。1 つずつ読む（後ろが壊れていても、手前の中身の問題が先に見つかる順番を保つ）
struct Boxes<'a> { data: &'a [u8], pos: usize, end: usize }

impl Iterator for Boxes<'_> {
    type Item = Result<BoxAt>;
    fn next(&mut self) -> Option<Self::Item> {
        let (data, pos, end) = (self.data, self.pos, self.end);
        if pos + 8 > end { return None; }
        let one = || -> Result<(BoxAt, usize)> {
            let h = unpack(data, pos, 8)?;
            let large = || {
                if pos + 16 > end { return Err(PcError::corrupt("HEIF のボックス構造が壊れています")); }
                Ok(be_uint(unpack(data, pos + 8, 8)?))
            };
            let (header, size) = box_size(u32_of(h, true), large, end - pos)?;
            Ok((([h[4], h[5], h[6], h[7]], pos + header, pos + size), pos + size))
        };
        Some(one().map(|(b, next)| { self.pos = next; b }).inspect_err(|_| self.pos = end))
    }
}

fn top_level_boxes(src: &dyn ByteSource) -> Result<Vec<BoxAt>> {
    let (mut out, mut pos) = (vec![], 0);
    while pos + 8 <= src.size() {
        let h = src.read(pos, 8)?;
        let (header, size) = box_size(u32_of(&h, true), || Ok(be_uint(&*src.read(pos + 8, 8)?)), src.size() - pos)?;
        out.push(([h[4], h[5], h[6], h[7]], pos + header, pos + size));
        pos += size;
    }
    Ok(out)
}

fn read_uint(d: &[u8], p: &mut usize, size: u8) -> Result<u64> {
    if size == 0 { return Ok(0); }
    let n = size as usize;
    if !matches!(size, 1 | 2 | 4 | 8) || *p + n > d.len() { return Err(PcError::corrupt("HEIF の iloc が不正です")); }
    *p += n;
    Ok(be_uint(&d[*p - n..*p]))
}

/// 16 ビットか 32 ビットの番号を読んで進める
fn read_id(d: &[u8], p: &mut usize, short: bool) -> Result<u32> {
    let v = if short { be16(d, *p)? as u32 } else { be32(d, *p)? };
    *p += if short { 2 } else { 4 };
    Ok(v)
}

fn parse_iloc(b: &[u8]) -> Result<Locations> {
    let version = byte(b, 0)?;
    let sizes = byte(b, 4)?;
    let (offset_size, length_size) = (sizes >> 4, sizes & 15);
    let more = byte(b, 5)?;
    let versioned = version == 1 || version == 2;
    let index_size = if versioned { more & 15 } else { 0 };
    let mut p = 6;
    let count = read_id(b, &mut p, version < 2)?;
    let mut result = Locations::default();
    for _ in 0..count {
        let id = read_id(b, &mut p, version < 2)?;
        let method = if versioned { read_id(b, &mut p, true)? as u16 & 0x0f } else { 0 };
        p += 2; // data_reference_index
        let base = read_uint(b, &mut p, more >> 4)?;
        let n = read_id(b, &mut p, true)?;
        let mut extents = vec![];
        for _ in 0..n {
            read_uint(b, &mut p, index_size)?;
            extents.push((read_uint(b, &mut p, offset_size)?, read_uint(b, &mut p, length_size)?));
        }
        result.insert(id, Location { method, base, extents });
    }
    Ok(result)
}

/// (文字列, 次の位置)
fn cstring(data: &[u8], pos: usize, end: usize) -> (&[u8], usize) {
    let s = slice(data, pos, end);
    match s.iter().position(|&b| b == 0) { Some(i) => (&s[..i], pos + i + 1), None => (s, end) }
}

fn parse_iinf(data: &[u8], start: usize, end: usize) -> Result<BTreeMap<u32, Item>> {
    let mut items = BTreeMap::new();
    let pos = start + 4 + if byte(data, start)? == 0 { 2 } else { 4 };
    for b in (Boxes { data, pos, end }) {
        let (typ, c, c_end) = b?;
        if &typ != b"infe" { continue; }
        let v = byte(data, c)?;
        if v < 2 { continue; } // 古い形式（Exif では使われない）
        let mut q = c + 4;
        let id = read_id(data, &mut q, v == 2)?;
        q += 2; // item_protection_index
        let mut item = Item { item_type: slice(data, q, q + 4).to_vec(), ..Default::default() };
        let (_name, q) = cstring(data, q + 4, c_end);
        if item.item_type == b"mime" { item.content_type = ascii_replace_strip(cstring(data, q, c_end).0).to_lowercase(); }
        items.insert(id, item);
    }
    Ok(items)
}

type Dimensions = (Option<u32>, Option<u32>, u8);

fn parse_dimensions(data: &[u8], start: usize, end: usize, primary: Option<u32>) -> Result<Dimensions> {
    let mut properties: Vec<BoxAt> = vec![];
    let mut associations: HashMap<u32, Vec<usize>> = HashMap::new();
    for b in (Boxes { data, pos: start, end }) {
        let (typ, c, c_end) = b?;
        if &typ == b"ipco" {
            properties = Boxes { data, pos: c, end: c_end }.collect::<Result<_>>()?;
        } else if &typ == b"ipma" {
            let version = byte(data, c)?;
            let wide = slice(data, c + 1, c + 4).last().is_some_and(|f| f & 1 != 0);
            let mut p = c + 4;
            for _ in 0..read_id(data, &mut p, false)? {
                let id = read_id(data, &mut p, version < 1)?;
                let n = byte(data, p)?;
                p += 1;
                let mut indexes = vec![];
                for _ in 0..n {
                    indexes.push(if wide { be16(data, p)? as usize & 0x7fff } else { byte(data, p)? as usize & 0x7f });
                    p += 1 + wide as usize;
                }
                associations.insert(id, indexes);
            }
        }
    }
    let (mut size, mut rotation) = (None, 0);
    for &i in primary.and_then(|p| associations.get(&p)).into_iter().flatten() {
        let Some((typ, c, c_end)) = i.checked_sub(1).and_then(|i| properties.get(i)) else { continue };
        if typ == b"ispe" && c_end - c >= 12 && size.is_none() {
            size = Some((be32(data, c + 4)?, be32(data, c + 8)?));
        } else if typ == b"irot" && c_end > c {
            rotation = byte(data, *c)? & 3; // 反時計回りに 90 度 × この数
        }
    }
    Ok((size.map(|s| s.0), size.map(|s| s.1), rotation))
}

/// Exif アイテムの中で TIFF ヘッダーが始まる位置を返す。
fn exif_skip(data: &[u8]) -> Option<usize> {
    let tiff_at = |p: usize| exif::is_tiff_header(slice(data, p, p + 4));
    if data.len() >= 4 {
        let candidate = 4 + u32_of(data, true) as usize;
        if tiff_at(candidate) { return Some(candidate); }
    }
    // 規格外の書き方をするソフトへの配慮（ヘッダー無しなど）
    (0..data.len().saturating_sub(3).min(64)).find(|&p| tiff_at(p))
}

pub fn parse(src: &dyn ByteSource) -> Result<Layout> {
    let boxes = top_level_boxes(src)?;
    if boxes.first().is_none_or(|b| &b.0 != b"ftyp") { return Err(PcError::corrupt("HEIF の先頭（ftyp）がありません")); }
    let Some(&(_, m_start, m_end)) = boxes.iter().find(|b| &b.0 == b"meta") else {
        return Err(if boxes.iter().any(|b| &b.0 == b"moov") {
            PcError::unsupported("HEIF の連続画像（動画に近い形式）には対応していません")
        } else {
            PcError::corrupt("HEIF の meta ボックスがありません")
        });
    };
    if m_end - m_start > MAX_META_SIZE { return Err(PcError::unsupported("HEIF の meta ボックスが大きすぎます")); }
    let data = &*src.read(m_start, m_end - m_start)?;
    // meta は FullBox（version / flags の 4 バイト）。QuickTime 形式の meta は FullBox でない
    let first = if slice(data, 4, 8) == b"hdlr" { 0 } else { 4 };

    let mut items = BTreeMap::new();
    let mut locations = Locations::default();
    let mut primary = None;
    let mut idat = None;
    let mut iprp = None;
    for b in (Boxes { data, pos: first, end: data.len() }) {
        let (typ, c, c_end) = b?;
        match &typ {
            b"iinf" => items = parse_iinf(data, c, c_end).map_err(|e| corrupt_if_parse_error(e, "HEIF の iinf が壊れています"))?,
            b"iloc" => locations = parse_iloc(&data[c..c_end]).map_err(|e| corrupt_if_parse_error(e, "HEIF の iloc が壊れています"))?,
            b"pitm" => primary = Some(read_id(data, &mut (c + 4), byte(data, c)? == 0)?),
            b"idat" => idat = Some((m_start + c, c_end - c)),
            b"iprp" => iprp = Some((c, c_end)),
            _ => {}
        }
    }

    let mut layout = Layout { format: "heif", ..Default::default() };
    if let Some((a, b)) = iprp {
        match parse_dimensions(data, a, b, primary) {
            Ok((w, h, r)) => (layout.width, layout.height, layout.rotation) = (w, h, r),
            Err(_) => layout.warnings.push("解像度を読み取れませんでした".into()),
        }
    }
    for (&id, item) in &items {
        let (kind, label) = match &item.item_type[..] {
            b"Exif" => (RegionKind::Exif, "EXIF"),
            b"mime" if item.content_type.starts_with("application/rdf+xml") => (RegionKind::Xmp, "XMP"),
            _ => continue,
        };
        let Some(loc) = locations.get(id) else {
            layout.unchecked(format!("メタデータ（アイテム {id}）の位置が見つかりません"));
            continue;
        };
        let extents = check_extents(&absolute_extents(loc, idat, src.size())?, src.size())?;
        check_placement(id, &extents, &boxes, idat, &locations, src.size())?;
        let mut region = Region::new(kind, extents, label.into());
        if region.total_length() > MAX_ITEM_SIZE { return Err(PcError::unsupported("HEIF のメタデータが大きすぎます")); }
        if kind == RegionKind::Exif { region.skip = exif_skip(&region.read_from(src)?); }
        layout.regions.push(region);
    }
    Ok(layout)
}

/// 壊れたファイルでは負の数や、ファイルより大きな数にもなる
type WideExtent = (i128, i128);

fn check_extents(extents: &[WideExtent], size: usize) -> Result<Vec<Extent>> {
    extents.iter().map(|&(off, len)| {
        if off < 0 || len < 0 || off + len > size as i128 {
            return Err(PcError::corrupt("メタデータの位置情報がファイルの範囲外を指しています"));
        }
        Ok((off as usize, len as usize))
    }).collect()
}

/// メタデータの位置が、画像データやファイルの構造と重なっていないことを確かめる。
///
/// 壊れたファイルで位置情報がおかしいと、メタデータのつもりで画像データを
/// 書き換えてしまう。重なっていれば、そのファイルは処理しない。
fn check_placement(id: u32, extents: &[Extent], boxes: &[BoxAt], idat: Option<Extent>, locations: &Locations, file_size: usize) -> Result<()> {
    let containers: Vec<Extent> = boxes.iter().filter(|b| &b.0 == b"mdat").map(|b| (b.1, b.2))
        .chain(idat.map(|(s, n)| (s, s + n))).collect();
    if extents.iter().any(|&(off, len)| !containers.iter().any(|&(a, b)| a <= off && off + len <= b)) {
        return Err(PcError::corrupt("メタデータの位置が、データ格納領域の外（ファイルの構造部分）を指しています"));
    }
    for (other, loc) in locations.order.iter().filter(|l| l.0 != id) {
        let Ok(others) = absolute_extents(loc, idat, file_size) else { continue };
        let hit = |&(off, len): &Extent| {
            let (off, len) = (off as i128, len as i128);
            others.iter().any(|&(o, n)| off < o + n && o < off + len)
        };
        if extents.iter().any(hit) {
            return Err(PcError::corrupt(format!("メタデータの位置が、別のデータ（アイテム {other}）と重なっています")));
        }
    }
    Ok(())
}

fn absolute_extents(loc: &Location, idat: Option<Extent>, file_size: usize) -> Result<Vec<WideExtent>> {
    let (start, size) = match (loc.method, idat) {
        (0, _) => (0, file_size),
        (1, Some(x)) => x,
        (1, None) => return Err(PcError::corrupt("HEIF の idat ボックスがありません")),
        _ => return Err(PcError::unsupported("この HEIF のメタデータ格納方式には対応していません")),
    };
    Ok(loc.extents.iter().map(|&(off, len)| {
        let at = loc.base as i128 + off as i128;
        // 長さ 0 は「最後まで」
        (start as i128 + at, if len != 0 { len as i128 } else { size as i128 - at })
    }).collect())
}
