//! GPS 位置情報・EXIF 情報の確認と削除（形式ごとの処理の窓口）。
//!
//! 安全のための方針:
//! - 元ファイルは読むだけで、書き込まない（書き換えはメモリ上のコピーに対して行う）。
//! - JPEG / HEIC はファイル長を変えず、メタデータ領域の中だけを書き換える。
//! - 書き換え後に必ず検証する。
//!     1. メタデータ領域以外のバイトが 1 バイトも変わっていないこと（画像データは不変）
//!     2. もう一度解析して、GPS が残っていないこと
//!   検証に失敗した場合はエラーにし、「成功」として数えない。

use std::path::Path;

use pc_base::errors::{Kind, PcError, Result};

use crate::formats::base::{ByteSource, BytesSource, Extent, FileSource, Layout, RegionKind};
use crate::formats::exif::Mark;
use crate::formats::{exif, heif, iptc, is_parse_error, jpeg, png, xmp};

/// 拡張子（小文字）→ 形式
pub fn extension_format(suffix: &str) -> Option<&'static str> {
    Some(match suffix { ".jpg" | ".jpeg" => "jpeg", ".heic" | ".heif" => "heif", ".png" => "png", _ => return None })
}

/// 1 枚の写真のメタデータの状態。
#[derive(Debug, Clone, Default)]
pub struct MetadataInfo {
    /// "jpeg" | "heif" | "png"
    pub format: &'static str,
    pub width: Option<u32>,
    pub height: Option<u32>,
    pub has_gps: bool,
    /// GPS が見つかった場所（EXIF / XMP など）
    pub gps_places: Vec<String>,
    /// 空でも GPS 領域への参照が残っているか（検証用）
    pub gps_pointer: bool,
    /// 向き以外の EXIF / XMP / テキスト情報があるか
    pub has_exif: bool,
    pub orientation: Option<u32>,
    /// HEIF の irot（反時計回りに 90 度 × この数）
    pub rotation: u8,
    /// 撮影日時（EXIF の「2024:07:01 09:30:00」の形）
    pub taken: Option<String>,
    pub other_tag_count: usize,
    /// GPS 以外の EXIF の中身（検証用）
    pub exif_fingerprints: Vec<Vec<Mark>>,
    pub warnings: Vec<String>,
}

impl MetadataInfo {
    pub fn pixels(&self) -> u64 { self.width.unwrap_or(0) as u64 * self.height.unwrap_or(0) as u64 }
    pub fn format_name(&self) -> &'static str {
        match self.format { "jpeg" => "JPEG", "heif" => "HEIC/HEIF", "png" => "PNG", f => f }
    }
}

#[derive(Debug, Clone)]
pub struct CleanResult {
    pub data: Vec<u8>,
    pub changed: bool,
    pub gps_removed: bool,
    pub exif_removed: bool,
    pub before: MetadataInfo,
    pub after: MetadataInfo,
}

pub fn detect_format(head: &[u8]) -> Option<&'static str> {
    if jpeg::is_jpeg(head) { Some("jpeg") } else if png::is_png(head) { Some("png") } else if heif::is_heif(head) { Some("heif") } else { None }
}

// ---------------------------------------------------------------- 解析

#[derive(Default)]
struct Collector { info: MetadataInfo, seen_exif: bool }

impl Collector {
    fn exif(&mut self, tiff: &[u8], label: &str) {
        let first = !std::mem::replace(&mut self.seen_exif, true);
        if let Err(e) = self.apply_exif(tiff, label, first) {
            self.info.warnings.push(format!("{label} を読み取れませんでした: {e}"));
        }
    }

    fn apply_exif(&mut self, tiff: &[u8], label: &str, first: bool) -> Result<()> {
        let s = exif::summarize(tiff)?;
        let info = &mut self.info;
        info.exif_fingerprints.push(exif::fingerprint(tiff)?);
        info.gps_pointer |= s.gps_pointer;
        if s.has_gps() { self.gps(label); }
        let info = &mut self.info;
        info.has_exif |= s.other_tag_count > 0 || s.has_gps();
        info.warnings.extend(s.warnings);
        info.other_tag_count += s.other_tag_count;
        if first && s.orientation.is_some() { info.orientation = s.orientation; }
        if info.taken.is_none() { info.taken = exif::read_datetime(tiff); }
        Ok(())
    }

    fn gps(&mut self, place: &str) {
        self.info.has_gps = true;
        self.info.gps_places.push(place.into());
    }

    fn xmp(&mut self, body: &[u8], label: &str) {
        if xmp::has_gps(body) { self.gps(label); }
        self.info.has_exif |= xmp::has_personal(body);
    }

    fn comment(&mut self, seg: &[u8]) {
        self.info.has_exif |= seg[4..].iter().any(|b| !b" \0\r\n\t".contains(b));
        if seg[1] == 0xed && iptc::has_location(seg) { self.gps("IPTC（地名）"); }
    }
}

fn parse_layout(format: &str, src: &dyn ByteSource) -> Result<Layout> {
    if format == "jpeg" { jpeg::parse(src) } else { heif::parse(src) }
}

/// 想定外の壊れ方も「壊れた画像」として扱う
fn as_corrupt(e: PcError) -> PcError {
    if is_parse_error(&e) { PcError::corrupt(format!("構造を読み取れません（{}）", e.type_name())).from(e) } else { e }
}

pub fn inspect_source(src: &dyn ByteSource) -> Result<MetadataInfo> { inspect(src).map_err(as_corrupt) }

fn inspect(src: &dyn ByteSource) -> Result<MetadataInfo> {
    let format = detect_format(&src.read(0, src.size().min(64))?)
        .ok_or_else(|| PcError::unsupported("対応していない形式です（中身が JPEG / HEIC / PNG ではありません）"))?;
    let mut c = Collector::default();
    c.info.format = format;
    if format == "png" {
        let chunks = png::parse_chunks(src)?;
        let (w, h) = png::dimensions(src, &chunks)?;
        (c.info.width, c.info.height) = (Some(w), Some(h));
        for m in png::metadata(src, &chunks)? {
            match m {
                png::Meta::Exif(d, label) => c.exif(&d, label),
                png::Meta::Xmp(d, label) => c.xmp(&d, label),
                png::Meta::Text => c.info.has_exif = true,
            }
        }
        return Ok(c.info);
    }
    let layout = parse_layout(format, src)?;
    c.info = MetadataInfo { format, width: layout.width, height: layout.height, rotation: layout.rotation, warnings: layout.warnings, ..Default::default() };
    for r in layout.regions.iter().filter(|r| r.skip.is_none()) {
        c.info.warnings.push(format!("{} の位置を特定できませんでした", r.label));
    }
    for r in &layout.regions {
        let Some(skip) = r.skip else { continue };
        let raw = r.read_from(src)?;
        match r.kind {
            RegionKind::Exif => c.exif(&raw[skip..], &r.label),
            RegionKind::Xmp => c.xmp(&raw[skip..], &r.label),
            RegionKind::Comment => c.comment(&raw),
        }
    }
    Ok(c.info)
}

pub fn inspect_bytes(data: &[u8]) -> Result<MetadataInfo> { inspect_source(&BytesSource(data)) }

/// 写真ファイルの必要な部分だけを読んで、GPS の有無などを調べる。
pub fn inspect_file(path: &Path) -> Result<MetadataInfo> { inspect_source(&FileSource::open(path)?) }

// ---------------------------------------------------------------- 削除

fn clean_in_place(format: &str, data: &[u8], remove_gps: bool, remove_exif: bool) -> Result<(Vec<u8>, Vec<Extent>)> {
    let layout = parse_layout(format, &BytesSource(data))?;
    if let Some(u) = layout.unchecked.first() {
        return Err(PcError::new(Kind::MetadataWrite, format!("確認できないメタデータがあるため、安全に処理できません（{u}）")));
    }
    let mut buf = data.to_vec();
    let mut extents = vec![];
    for r in &layout.regions {
        extents.extend_from_slice(&r.extents);
        let Some(skip) = r.skip else {
            return Err(PcError::new(Kind::MetadataWrite, format!("{} の位置を特定できないため、安全に書き換えられません", r.label)));
        };
        let mut raw = r.read_bytes(&buf);
        let body = &mut raw[skip..];
        match r.kind {
            RegionKind::Exif if remove_exif => exif::minimize(body)?,
            RegionKind::Exif if remove_gps => { exif::remove_gps(body)?; }
            RegionKind::Xmp if remove_exif => { xmp::remove_personal(body)?; }
            RegionKind::Xmp if remove_gps => { xmp::remove_gps(body)?; }
            RegionKind::Comment if remove_exif => {
                // マーカーを COM に変え、長さはそのままで中身を空白にする
                body[..2].copy_from_slice(&[0xff, 0xfe]);
                body[4..].fill(b' ');
            }
            RegionKind::Comment if remove_gps && body[1] == 0xed => { iptc::remove_location(body); }
            _ => {}
        }
        r.write_bytes(&mut buf, &raw);
    }
    Ok((buf, extents))
}

/// メタデータ領域以外のバイトが完全に一致することを確かめる。
fn verify_outside_unchanged(before: &[u8], after: &[u8], mut extents: Vec<Extent>) -> Result<()> {
    if before.len() != after.len() {
        return Err(PcError::new(Kind::Verification, "ファイル長が変わりました（画像データ保護のため中止）"));
    }
    extents.sort_unstable();
    extents.push((before.len(), 0));
    let mut pos = 0;
    for (off, len) in extents {
        if off > pos && before[pos..off] != after[pos..off] {
            return Err(PcError::new(Kind::Verification, "画像データ部分が変化しました（中止）"));
        }
        pos = pos.max(off + len);
    }
    Ok(())
}

/// GPS（と必要なら EXIF）を削除した新しいバイト列を作り、検証して返す。
///
/// 元の data は変更しない。検証に失敗した場合は Verification のエラーにする。
pub fn clean_bytes(data: &[u8], remove_gps: bool, remove_exif: bool) -> Result<CleanResult> {
    let before = inspect_bytes(data)?;
    if !remove_gps && !remove_exif {
        return Ok(CleanResult { data: data.to_vec(), changed: false, gps_removed: false, exif_removed: false, after: before.clone(), before });
    }
    let (new, extents) = if before.format == "png" {
        (png::rebuild(data, remove_gps, remove_exif).map_err(as_corrupt)?, None)
    } else {
        let (new, extents) = clean_in_place(before.format, data, remove_gps, remove_exif).map_err(as_corrupt)?;
        (new, Some(extents))
    };
    verified(data, before, new, extents, remove_exif)
}

/// 書き換えた結果を検証する。extents は書き換えてよい範囲（PNG は None）
fn verified(data: &[u8], before: MetadataInfo, new: Vec<u8>, extents: Option<Vec<Extent>>, remove_exif: bool) -> Result<CleanResult> {
    let fail = |m: &str| Err(PcError::new(Kind::Verification, m));
    match extents {
        Some(x) => verify_outside_unchanged(data, &new, x)?,
        None => if png::image_chunks(data)? != png::image_chunks(&new).map_err(as_corrupt)? {
            return fail("PNG の画像データ部分が変化しました（中止）");
        },
    }
    // 書き換え後に読めなくなった場合も失敗扱い
    let after = inspect_bytes(&new).map_err(|e| PcError::new(Kind::Verification, format!("書き換え後のファイルを読み取れません: {e}")).from(e))?;
    if after.has_gps || after.gps_pointer { return fail("GPS 情報を削除できませんでした（検証で GPS が残っていることを確認）"); }
    if remove_exif && after.has_exif { return fail("EXIF 情報を削除できませんでした（検証で情報が残っていることを確認）"); }
    let orientation = |i: &MetadataInfo| i.orientation.filter(|&o| o != 0).unwrap_or(1);
    if orientation(&before) != orientation(&after) { return fail("写真の向きの情報が変わってしまいました（中止）"); }
    if !remove_exif && (after.other_tag_count != before.other_tag_count || after.exif_fingerprints != before.exif_fingerprints) {
        return fail("GPS 以外の EXIF 情報が変化しました（中止）");
    }
    let changed = new != data;
    Ok(CleanResult { changed, gps_removed: before.has_gps && changed, exif_removed: remove_exif && before.has_exif && changed, data: new, before, after })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn photo() -> Vec<u8> { std::fs::read(concat!(env!("CARGO_MANIFEST_DIR"), "/tests/golden/fixtures/jpeg_gps")).unwrap() }
    /// 書き換えの結果を「失敗したもの」に差し替えて、検証が見つけるか
    fn check(data: &[u8], new: Vec<u8>) -> Kind {
        let (_, extents) = clean_in_place("jpeg", data, true, false).unwrap();
        verified(data, inspect_bytes(data).unwrap(), new, Some(extents), false).unwrap_err().kind
    }

    #[test]
    fn verification_finds_failures() {
        let data = photo();
        let (good, _) = clean_in_place("jpeg", &data, true, false).unwrap();
        assert_eq!(check(&data, data.clone()), Kind::Verification); // GPS が消えていない
        let mut bad = good.clone();
        let n = bad.len();
        bad[n - 3] = 0;
        assert_eq!(check(&data, bad), Kind::Verification); // 画像データが変わった
        let mut bad = good.clone();
        let at = bad.windows(5).position(|w| w == b"Apple").unwrap();
        bad[at] = b'X';
        assert_eq!(check(&data, bad), Kind::Verification); // GPS 以外の EXIF を傷つけた
        assert_eq!(check(&data, good[..n - 1].to_vec()), Kind::Verification); // 長さが変わった
    }
}
