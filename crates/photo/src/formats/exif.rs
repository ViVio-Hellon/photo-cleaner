//! TIFF/EXIF 構造の解析と書き換え。
//!
//! JPEG・HEIC・PNG の EXIF はどれも TIFF 形式で格納されている。
//! ここでは TIFF 部分だけを受け取り、長さを変えずに書き換える。
//!
//! GPS の削除: IFD0 から GPS IFD へのポインタ（タグ 0x8825）を取り除き、GPS IFD 本体とその値データをゼロで塗りつぶす。
//! EXIF の全削除: 向き（Orientation）だけを持つ最小の TIFF に置き換え、残りをゼロで埋める。
//! 向きを残すのは、写真が横倒しで表示されるのを防ぐため。

use std::collections::HashSet;

use pc_base::errors::{Kind, PcError, Result};

use super::raw::{self, ascii_replace_strip, slice, u16_of, u32_of};

pub const TAG_ORIENTATION: u16 = 0x0112;
pub const TAG_EXIF_IFD: u16 = 0x8769;
pub const TAG_GPS_IFD: u16 = 0x8825;
pub const TAG_INTEROP_IFD: u16 = 0xA005;
const TAG_THUMB_OFFSET: u16 = 0x0201;
const TAG_THUMB_LENGTH: u16 = 0x0202;
const TAG_STRIP_OFFSETS: u16 = 0x0111;
const TAG_STRIP_COUNTS: u16 = 0x0117;
const TAG_DATETIME: u16 = 0x0132;
const TAG_DATETIME_ORIGINAL: u16 = 0x9003;

const MAX_ENTRIES: usize = 2000;
const MAX_IFDS: usize = 16;
const HEADER_BE: &[u8] = b"MM\x00\x2a";
const HEADER_LE: &[u8] = b"II\x2a\x00";

/// TIFF の型番号 → 1 要素あたりのバイト数
fn type_size(t: u16) -> Option<usize> {
    Some(match t { 1 | 2 | 6 | 7 => 1, 3 | 8 => 2, 4 | 9 | 11 | 13 => 4, 5 | 10 | 12 => 8, _ => return None })
}

pub fn is_tiff_header(data: &[u8]) -> bool { data.starts_with(HEADER_BE) || data.starts_with(HEADER_LE) }

#[derive(Debug, Clone, Copy)]
pub struct Entry {
    pub tag: u16,
    pub typ: u16,
    pub count: u32,
    /// このエントリ（12 バイト）の開始位置
    pub pos: usize,
}
impl Entry {
    pub fn value_field(&self) -> usize { self.pos + 8 }
}

#[derive(Debug, Clone, Default)]
pub struct ExifSummary {
    pub big_endian: bool,
    pub orientation: Option<u32>,
    pub gps_pointer: bool,
    pub gps_tags: Vec<i32>,
    /// 向き・ポインタ以外のタグ数（EXIF 全削除の判定に使う）
    pub other_tag_count: usize,
    pub ifd_count: usize,
    pub warnings: Vec<String>,
}
impl ExifSummary {
    pub fn has_gps(&self) -> bool { !self.gps_tags.is_empty() }
}

/// (開始, 終了) ※終了は含まない
type Range = (usize, usize);

/// 読むだけなら B は &[u8]、書き換えるなら &mut [u8]
pub struct Tiff<B> { be: bool, buf: B }

impl<B: AsRef<[u8]>> Tiff<B> {
    pub fn new(buf: B) -> Result<Self> {
        let b = buf.as_ref();
        if b.len() < 8 { return Err(PcError::corrupt("EXIF 情報が短すぎます")); }
        if !is_tiff_header(b) { return Err(PcError::corrupt("EXIF 情報の形式が不正です")); }
        Ok(Tiff { be: b[0] == b'M', buf })
    }
    fn len(&self) -> usize { self.buf.as_ref().len() }
    fn check(&self, off: usize, n: usize) -> Result<()> {
        if off + n > self.len() { return Err(PcError::corrupt("EXIF 情報が範囲外を参照しています")); }
        Ok(())
    }
    pub fn u16(&self, off: usize) -> Result<usize> {
        self.check(off, 2)?;
        Ok(u16_of(&self.buf.as_ref()[off..], self.be) as usize)
    }
    pub fn u32(&self, off: usize) -> Result<usize> {
        self.check(off, 4)?;
        Ok(u32_of(&self.buf.as_ref()[off..], self.be) as usize)
    }
    pub fn entries(&self, ifd: usize) -> Result<Vec<Entry>> {
        if ifd < 8 { return Err(PcError::corrupt("EXIF の IFD 位置が不正です")); }
        let n = self.u16(ifd)?;
        if n > MAX_ENTRIES { return Err(PcError::corrupt("EXIF の項目数が異常です")); }
        self.check(ifd + 2, 12 * n)?;
        Ok(self.buf.as_ref()[ifd + 2..ifd + 2 + 12 * n].chunks_exact(12).enumerate().map(|(i, e)| Entry {
            tag: u16_of(e, self.be), typ: u16_of(&e[2..], self.be), count: u32_of(&e[4..], self.be), pos: ifd + 2 + 12 * i,
        }).collect())
    }
    pub fn next_ifd(&self, ifd: usize) -> Result<usize> {
        let pos = ifd + 2 + 12 * self.u16(ifd)?;
        // 次 IFD 欄が省略されているファイルもある
        if pos + 4 > self.len() { Ok(0) } else { self.u32(pos) }
    }
    pub fn ifd_chain(&self) -> Result<Vec<usize>> {
        let mut chain = vec![];
        let mut off = self.u32(4)?;
        while off != 0 && chain.len() < MAX_IFDS && !chain.contains(&off) {
            self.entries(off)?; // 構造チェック
            chain.push(off);
            off = self.next_ifd(off)?;
        }
        if chain.is_empty() { return Err(PcError::corrupt("EXIF に IFD がありません")); }
        Ok(chain)
    }
    fn ifd_end(&self, ifd: usize) -> Result<usize> { Ok((ifd + 2 + 12 * self.u16(ifd)? + 4).min(self.len())) }

    /// IFD の外に置かれた値の範囲（4 バイト以下で IFD 内に収まる値なら None）。
    fn data_range(&self, e: &Entry) -> Result<Option<Range>> {
        match type_size(e.typ).map(|s| s * e.count as usize) {
            Some(size) if size > 4 => self.u32(e.value_field()).map(|s| Some((s, s + size))),
            _ => Ok(None),
        }
    }

    /// SHORT / LONG の値の並び（サムネイルの位置を調べるため）。
    fn values(&self, e: &Entry) -> Result<Vec<usize>> {
        let size = match e.typ { 3 => 2, 4 => 4, _ => return Ok(vec![]) };
        let n = e.count as usize;
        if n == 0 || n > 4096 { return Ok(vec![]); }
        let pos = if size * n <= 4 { e.value_field() } else { self.u32(e.value_field())? };
        self.check(pos, size * n)?;
        (0..n).map(|i| if size == 2 { self.u16(pos + 2 * i) } else { self.u32(pos + 4 * i) }).collect()
    }

    /// GPS 以外の EXIF が使っている範囲（IFD 本体・値・サムネイル）。
    ///
    /// GPS の値がこれらと重なっている（同じ場所を共有している）壊れ方のファイルでは、
    /// 重なる部分を塗りつぶさない。そうしないと GPS 以外の情報まで壊してしまう。
    fn protected_ranges(&self) -> Result<Vec<Range>> {
        let mut ranges = vec![(0, 8)];
        let mut pending = self.ifd_chain()?;
        let mut visited = HashSet::new();
        while let Some(ifd) = pending.pop() {
            if !visited.insert(ifd) { continue; }
            let Ok(entries) = self.entries(ifd) else { continue };
            ranges.push((ifd, self.ifd_end(ifd)?));
            let mut thumb: [Vec<usize>; 4] = Default::default();
            for e in entries.iter().filter(|e| e.tag != TAG_GPS_IFD) {
                ranges.extend(self.data_range(e)?);
                let slot = match e.tag {
                    TAG_EXIF_IFD | TAG_INTEROP_IFD => { pending.push(self.u32(e.value_field())?); continue }
                    TAG_THUMB_OFFSET => 0, TAG_THUMB_LENGTH => 1, TAG_STRIP_OFFSETS => 2, TAG_STRIP_COUNTS => 3,
                    _ => continue,
                };
                if let Ok(v) = self.values(e) { thumb[slot] = v; }
            }
            for (o, l) in [(0, 1), (2, 3)] {
                ranges.extend(thumb[o].iter().zip(&thumb[l]).map(|(&s, &n)| (s, s + n)));
            }
        }
        Ok(ranges)
    }

    fn ascii_value(&self, e: &Entry) -> Result<Option<String>> {
        let n = e.count as usize;
        if e.typ != 2 || !(1..=64).contains(&n) { return Ok(None); }
        let pos = if n <= 4 { e.value_field() } else { self.u32(e.value_field())? };
        self.check(pos, n)?;
        let raw = self.buf.as_ref()[pos..pos + n].split(|&b| b == 0).next().unwrap_or_default();
        Ok(Some(ascii_replace_strip(raw)).filter(|s| !s.is_empty()))
    }
}

impl<B: AsRef<[u8]> + AsMut<[u8]>> Tiff<B> {
    fn zero(&mut self, start: usize, end: usize) { self.buf.as_mut()[start..end].fill(0); }

    /// GPS IFD 本体と、IFD 外に置かれた GPS の値をゼロで塗りつぶす。
    ///
    /// GPS 以外の情報と場所を共有している部分は塗りつぶさない（ポインタ削除だけで GPS は読めなくなる）。
    fn wipe_ifd(&mut self, ifd: usize, protected: &[Range]) -> Result<()> {
        let overlaps = |(start, end): Range| protected.iter().any(|&(a, b)| start < b && a < end);
        // 位置が壊れている GPS IFD は、ポインタ削除だけ行う
        let Ok(entries) = self.entries(ifd) else { return Ok(()) };
        for e in &entries {
            if let Some(r) = self.data_range(e)? {
                if r.0 >= 8 && r.1 <= self.len() && !overlaps(r) { self.zero(r.0, r.1); }
            }
        }
        let end = self.ifd_end(ifd)?;
        if !overlaps((ifd, end)) { self.zero(ifd, end); }
        Ok(())
    }

    /// IFD からエントリを 1 つ取り除き、後ろを詰める（IFD の長さは変えない）。
    fn delete_entry(&mut self, ifd: usize, index: usize) -> Result<()> {
        let n = self.u16(ifd)?;
        let start = ifd + 2;
        let tail = (start + 12 * n + 4).min(self.len()); // 次 IFD 欄まで含めて詰める
        let at = start + 12 * index;
        let count = (n as u16).wrapping_sub(1);
        let head = if self.be { count.to_be_bytes() } else { count.to_le_bytes() };
        let buf = self.buf.as_mut();
        buf.copy_within(at + 12..tail, at);
        buf[tail - 12..tail].fill(0);
        buf[ifd..ifd + 2].copy_from_slice(&head);
        Ok(())
    }
}

/// TIFF 部分を解析して、GPS の有無・向き・タグ数を返す。
pub fn summarize(buf: &[u8]) -> Result<ExifSummary> {
    let t = Tiff::new(buf)?;
    let chain = t.ifd_chain()?;
    let mut s = ExifSummary { big_endian: t.be, ifd_count: chain.len(), ..Default::default() };
    for (index, &ifd) in chain.iter().enumerate() {
        for e in t.entries(ifd)? {
            match e.tag {
                TAG_GPS_IFD => {
                    s.gps_pointer = true;
                    match t.entries(t.u32(e.value_field())?) {
                        Ok(g) => s.gps_tags.extend(g.iter().map(|e| e.tag as i32)),
                        Err(_) => {
                            s.warnings.push("GPS 情報の構造が壊れています".into());
                            s.gps_tags.push(-1); // 壊れていても「GPS あり」として扱う
                        }
                    }
                }
                TAG_EXIF_IFD => match t.entries(t.u32(e.value_field())?) {
                    Ok(sub) => s.other_tag_count += sub.iter().filter(|e| e.tag != TAG_INTEROP_IFD).count(),
                    Err(_) => {
                        s.warnings.push("EXIF 詳細情報の構造が壊れています".into());
                        s.other_tag_count += 1;
                    }
                },
                TAG_ORIENTATION if index == 0 => match (e.typ, e.count) {
                    (3, 1) => s.orientation = Some(t.u16(e.value_field())? as u32),
                    (4, 1) => s.orientation = Some(t.u32(e.value_field())? as u32),
                    _ => {}
                },
                _ => s.other_tag_count += 1,
            }
        }
    }
    Ok(s)
}

/// GPS 情報を削除する（同じ長さのまま）。削除した場合 true。
pub fn remove_gps(buf: &mut [u8]) -> Result<bool> {
    let mut t = Tiff::new(buf)?;
    let mut changed = false;
    let protected = t.protected_ranges()?;
    for ifd in t.ifd_chain()? {
        loop {
            let entries = t.entries(ifd)?;
            let Some(hit) = entries.iter().position(|e| e.tag == TAG_GPS_IFD) else { break };
            let gps = t.u32(entries[hit].value_field())?;
            if gps >= 8 { t.wipe_ifd(gps, &protected)?; }
            t.delete_entry(ifd, hit)?;
            changed = true;
        }
    }
    Ok(changed)
}

/// 指紋の 1 件
#[derive(Debug, Clone, PartialEq)]
pub enum Mark {
    BrokenIfd(String),
    Entry(String, u16, u16, u32, Vec<u8>),
    BrokenEntry(String, u16),
    Thumbnail(String, Vec<u8>),
}

/// GPS 以外の EXIF の中身を、値のバイト列まで含めて並べたもの（書き換え前後の比較用）。
///
/// GPS 削除のあとでこれが変わっていれば、GPS 以外の情報を傷つけたことになる。
pub fn fingerprint(buf: &[u8]) -> Result<Vec<Mark>> {
    let t = Tiff::new(buf)?;
    let mut items = vec![];
    let mut pending: std::collections::VecDeque<(String, usize)> =
        t.ifd_chain()?.into_iter().enumerate().map(|(i, ifd)| (format!("IFD{i}"), ifd)).collect();
    let mut visited = HashSet::new();
    while let Some((name, ifd)) = pending.pop_front() {
        if !visited.insert(ifd) { continue; }
        let Ok(entries) = t.entries(ifd) else { items.push(Mark::BrokenIfd(name)); continue };
        let mut thumb: [Vec<usize>; 2] = Default::default();
        for e in entries.iter().filter(|e| e.tag != TAG_GPS_IFD) {
            let v = e.value_field();
            let (a, b) = t.data_range(e)?.unwrap_or((v, v + 4));
            items.push(Mark::Entry(name.clone(), e.tag, e.typ, e.count, slice(buf, a, b).to_vec()));
            let slot = match e.tag {
                TAG_EXIF_IFD => { pending.push_back(("Exif".into(), t.u32(v)?)); continue }
                TAG_INTEROP_IFD => { pending.push_back(("Interop".into(), t.u32(v)?)); continue }
                TAG_THUMB_OFFSET => 0,
                TAG_THUMB_LENGTH => 1,
                _ => continue,
            };
            match t.values(e) {
                Ok(x) => thumb[slot] = x,
                Err(_) => items.push(Mark::BrokenEntry(name.clone(), e.tag)),
            }
        }
        for (&s, &n) in thumb[0].iter().zip(&thumb[1]) {
            items.push(Mark::Thumbnail(name.clone(), slice(buf, s, s + n).to_vec()));
        }
    }
    Ok(items)
}

/// 向き（Orientation）だけを持つ最小の TIFF を作る。
pub fn build_minimal(big_endian: bool, orientation: u32) -> Result<Vec<u8>> {
    let Ok(o) = u16::try_from(orientation) else { return Err(raw::error("'H' format requires 0 <= number <= 65535")) };
    let s = |v: u16| if big_endian { v.to_be_bytes() } else { v.to_le_bytes() };
    let l = |v: u32| if big_endian { v.to_be_bytes() } else { v.to_le_bytes() };
    Ok([if big_endian { HEADER_BE } else { HEADER_LE }, &l(8), &s(1), &s(TAG_ORIENTATION), &s(3), &l(1), &s(o), &[0, 0], &l(0)].concat())
}

/// 撮影日時（DateTimeOriginal、無ければ DateTime）。「2024:07:01 09:30:00」の形。読めなければ None。
pub fn read_datetime(buf: &[u8]) -> Option<String> { find_datetime(buf).ok().flatten() }

fn find_datetime(buf: &[u8]) -> Result<Option<String>> {
    let good = |s: &String| s.chars().take(4).all(|c| c.is_ascii_digit()) && !s.starts_with("0000");
    let t = Tiff::new(buf)?;
    let mut fallback = None;
    for e in t.entries(t.u32(4)?)? {
        if e.tag == TAG_EXIF_IFD {
            for sub in t.entries(t.u32(e.value_field())?)? {
                if sub.tag == TAG_DATETIME_ORIGINAL {
                    if let Some(v) = t.ascii_value(&sub)?.filter(good) { return Ok(Some(v)); }
                }
            }
        } else if e.tag == TAG_DATETIME {
            fallback = t.ascii_value(&e)?;
        }
    }
    Ok(fallback.filter(good))
}

pub fn keepable_orientation(value: Option<u32>) -> u32 { value.filter(|v| (1..=8).contains(v)).unwrap_or(1) }

pub fn read_orientation(buf: &[u8]) -> Option<u32> { summarize(buf).ok()?.orientation }

/// EXIF を向きだけの最小構成に置き換え、残りをゼロで埋める（同じ長さのまま）。
pub fn minimize(buf: &mut [u8]) -> Result<()> {
    let be = Tiff::new(&*buf).map(|t| t.be).unwrap_or(true);
    let new = build_minimal(be, keepable_orientation(read_orientation(buf)))?;
    if new.len() > buf.len() {
        return Err(PcError::new(Kind::MetadataWrite, "EXIF の領域が小さすぎて書き換えられません"));
    }
    let (head, rest) = buf.split_at_mut(new.len());
    head.copy_from_slice(&new);
    rest.fill(0);
    Ok(())
}
