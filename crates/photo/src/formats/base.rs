//! 形式共通の小さな部品（ランダムアクセス読み込み・メタデータ領域）。

use std::borrow::Cow;
use std::cell::RefCell;
use std::fs::File;
use std::io::{Read, Seek, SeekFrom};
use std::path::{Path, PathBuf};

use pc_base::errors::{PcError, Result};

/// (ファイル先頭からの位置, 長さ)
pub type Extent = (usize, usize);

/// ファイルまたはメモリ上のバイト列を、位置指定で読み込むための共通窓口。
pub trait ByteSource {
    fn size(&self) -> usize;
    fn read(&self, offset: usize, length: usize) -> Result<Cow<'_, [u8]>>;
}

fn check(offset: usize, length: usize, size: usize) -> Result<()> {
    if offset.checked_add(length).is_none_or(|e| e > size) {
        return Err(PcError::corrupt("ファイルが途中で終わっています（構造が壊れている可能性があります）"));
    }
    Ok(())
}

pub struct BytesSource<'a>(pub &'a [u8]);

impl ByteSource for BytesSource<'_> {
    fn size(&self) -> usize { self.0.len() }
    fn read(&self, offset: usize, length: usize) -> Result<Cow<'_, [u8]>> {
        check(offset, length, self.0.len())?;
        Ok(Cow::Borrowed(&self.0[offset..offset + length]))
    }
}

/// 必要な部分だけをシークして読む（大量の写真を速く解析するため）。小さな読み取りは 8 KB ずつまとめる。
pub struct FileSource { path: PathBuf, size: usize, state: RefCell<(File, usize, Vec<u8>)> }

const WINDOW: usize = 8192;

impl FileSource {
    pub fn open(path: &Path) -> Result<Self> {
        let mut f = File::open(path).map_err(|e| PcError::open(&e, path))?;
        let size = f.seek(SeekFrom::End(0)).map_err(|e| PcError::open(&e, path))? as usize;
        Ok(FileSource { path: path.into(), size, state: RefCell::new((f, 0, Vec::new())) })
    }
}

impl ByteSource for FileSource {
    fn size(&self) -> usize { self.size }
    fn read(&self, offset: usize, length: usize) -> Result<Cow<'_, [u8]>> {
        check(offset, length, self.size)?;
        let (f, start, window) = &mut *self.state.borrow_mut();
        if offset < *start || offset + length > *start + window.len() {
            window.clear();
            *start = offset;
            f.seek(SeekFrom::Start(offset as u64))
                .and_then(|_| f.take(length.max(WINDOW) as u64).read_to_end(window))
                .map_err(|e| PcError::open(&e, &self.path))?;
            if window.len() < length {
                return Err(PcError::corrupt("ファイルを最後まで読み込めませんでした"));
            }
        }
        let at = offset - *start;
        Ok(Cow::Owned(window[at..at + length].to_vec()))
    }
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub enum RegionKind { Exif, Xmp, Comment }

/// ファイル内のメタデータ領域（EXIF または XMP）。
///
/// extents を連結したデータのうち、先頭 skip バイトを除いた部分が本体。
/// （HEIC の Exif アイテムは先頭に 4 バイトのヘッダーがあるため）
/// skip が None の場合は、本体の位置を特定できなかったことを表す。
#[derive(Debug, Clone)]
pub struct Region { pub kind: RegionKind, pub extents: Vec<Extent>, pub label: String, pub skip: Option<usize> }

impl Region {
    pub fn new(kind: RegionKind, extents: Vec<Extent>, label: String) -> Self { Region { kind, extents, label, skip: Some(0) } }
    pub fn total_length(&self) -> usize { self.extents.iter().map(|e| e.1).sum() }
    pub fn read_from(&self, src: &dyn ByteSource) -> Result<Vec<u8>> {
        let mut out = Vec::new();
        for &(off, len) in &self.extents { out.extend_from_slice(&src.read(off, len)?); }
        Ok(out)
    }
    pub fn read_bytes(&self, data: &[u8]) -> Vec<u8> {
        self.extents.iter().flat_map(|&(off, len)| &data[off..off + len]).copied().collect()
    }
    /// 同じ長さのデータを extents に書き戻す（長さが違えば内部エラー）。
    pub fn write_bytes(&self, buf: &mut [u8], new_data: &[u8]) {
        assert_eq!(new_data.len(), self.total_length(), "メタデータ領域の長さが変わっています（内部エラー）");
        let mut pos = 0;
        for &(off, len) in &self.extents {
            buf[off..off + len].copy_from_slice(&new_data[pos..pos + len]);
            pos += len;
        }
    }
}

/// 1 ファイル分の構造解析結果。
#[derive(Debug, Clone, Default)]
pub struct Layout {
    pub format: &'static str,
    pub width: Option<u32>,
    pub height: Option<u32>,
    /// HEIF の irot（反時計回りに 90 度 × この数。画像の向きの補正に使う）
    pub rotation: u8,
    pub regions: Vec<Region>,
    pub warnings: Vec<String>,
    /// 中身を確認できなかったメタデータ（あれば「GPS を消した」と言い切れないので処理しない）
    pub unchecked: Vec<String>,
}

impl Layout {
    pub(crate) fn unchecked(&mut self, message: String) {
        self.warnings.push(message.clone());
        self.unchecked.push(message);
    }
}
