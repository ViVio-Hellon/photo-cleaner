//! 指定されたファイル・フォルダから、処理対象の写真を探す。
//!
//! - 拡張子の大文字・小文字は区別しない（IMG_0001.JPG も .jpg として扱う）
//! - 同じファイルを二重に数えない
//! - 本ツールが作った「重複」フォルダと出力フォルダの中は探さない
//! - macOS が作る「._IMG_0001.HEIC」のような付随ファイルは写真ではないので除外する

use std::collections::HashSet;
use std::path::{Component, Path, PathBuf};

use pc_base::diagnostics::{record_failure, record_failure_with, record_notice, S_APPLEDOUBLE, S_UNSUPPORTED, W_EMPTY_FILE};
use pc_base::errors::{errno, Cancel, PcError, Result};
use pc_base::file_utils::epoch;
use pc_base::models::{FileIssue, PhotoFile, SKIPPED, WARNING};
use pc_base::py;
use serde_json::json;

use crate::unicode::{casefold, decimal, is_digit};

const LOGGER: &str = "core.photo_scanner";
const STAGE: &str = "読み込み";

/// 進み具合の通知：(段階, いま, 全部, 文)
pub type Progress<'a> = &'a mut dyn FnMut(&str, u64, u64, &str);

#[derive(Default)]
pub struct ScanResult { pub files: Vec<PhotoFile>, pub issues: Vec<FileIssue> }

/// natural_key の答え。文字と数が交互に並ぶ（数は 0 を除いた桁の並びで、長さ → 中身の順に比べる）
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord)]
pub enum KeyPart { Text(String), Number(usize, String) }

/// 「IMG_2.JPG」が「IMG_10.JPG」より先に来る並び順。
///
/// 数字の間が「①」「²」だけのとき、前の版と同じく int() の失敗（Value）になる。
pub fn natural_key(text: &str) -> Result<Vec<KeyPart>> {
    let mut out = vec![];
    let mut rest = text;
    loop {
        let n = rest.find(|c| decimal(c).is_some()).unwrap_or(rest.len());
        let (word, tail) = rest.split_at(n);
        if !word.is_empty() && word.chars().all(is_digit) {
            return Err(PcError::value(format!("invalid literal for int() with base 10: {}", py::str_repr(word))));
        }
        out.push(KeyPart::Text(casefold(word)));
        if tail.is_empty() { return Ok(out); }
        let n = tail.find(|c| decimal(c).is_none()).unwrap_or(tail.len());
        let digits: String = tail[..n].chars().filter_map(decimal).map(|d| (b'0' + d) as char).collect();
        let digits = digits.trim_start_matches('0');
        out.push(KeyPart::Number(digits.len(), digits.into()));
        rest = &tail[n..];
    }
}

/// `sorted(items, key=lambda x: natural_key(name(x)))`
pub fn natural_sort<T>(items: Vec<T>, name: impl Fn(&T) -> String) -> Result<Vec<T>> {
    let mut keyed = items.into_iter().map(|x| Ok((natural_key(&name(&x))?, x))).collect::<Result<Vec<_>>>()?;
    keyed.sort_by(|a, b| a.0.cmp(&b.0));
    Ok(keyed.into_iter().map(|x| x.1).collect())
}

/// `Path(p)`：余分な「/」と「.」を取り除いた形
pub(crate) fn pure(p: &Path) -> PathBuf {
    let q: PathBuf = p.components().filter(|c| *c != Component::CurDir).collect();
    if q.as_os_str().is_empty() { ".".into() } else { q }
}

/// Windows のフォルダの別名（ジャンクション）。Python と同じく、ふつうのフォルダとして中を探す
#[cfg(windows)]
fn is_junction(path: &Path) -> bool {
    use std::os::windows::ffi::OsStrExt;
    #[link(name = "kernel32")]
    extern "system" {
        fn FindFirstFileW(name: *const u16, data: *mut u32) -> isize;
        fn FindClose(h: isize) -> i32;
    }
    let name: Vec<u16> = path.as_os_str().encode_wide().chain([0]).collect();
    let mut data = [0u32; 148]; // WIN32_FIND_DATAW（592 バイト）
    let h = unsafe { FindFirstFileW(name.as_ptr(), data.as_mut_ptr()) };
    if h == -1 { return false; }
    unsafe { FindClose(h) };
    data[0] & 0x10 != 0 && data[0] & 0x400 != 0 && data[9] != 0xA000_000C // フォルダ・別名・リンクではない
}
#[cfg(not(windows))]
fn is_junction(_: &Path) -> bool { false }

pub struct PhotoScanner { extensions: HashSet<String>, duplicate_folder_name: String, output_folder_prefix: String }

struct Walk<'a, 'b> {
    scanner: &'a PhotoScanner,
    recursive: bool,
    cancel: Option<&'a Cancel>,
    progress: Progress<'b>,
    result: ScanResult,
    seen: HashSet<String>,
    index: usize,
    total: usize,
    name: String,
}

pub(crate) fn check(cancel: Option<&Cancel>) -> Result<()> { cancel.map_or(Ok(()), Cancel::check) }

impl PhotoScanner {
    pub fn new(extensions: &[String], duplicate_folder_name: &str, output_folder_prefix: &str) -> Self {
        PhotoScanner {
            extensions: extensions.iter().map(|e| e.to_lowercase()).collect(),
            duplicate_folder_name: duplicate_folder_name.into(),
            output_folder_prefix: output_folder_prefix.into(),
        }
    }
    pub fn is_excluded_dir(&self, name: &str) -> bool { name == self.duplicate_folder_name || name.starts_with(&self.output_folder_prefix) }
    pub fn is_supported(&self, path: &Path) -> bool { self.extensions.contains(&py::suffix(path).to_lowercase()) }

    pub fn scan(&self, sources: &[PathBuf], recursive: bool, cancel: Option<&Cancel>, progress: Progress) -> Result<ScanResult> {
        let mut w = Walk { scanner: self, recursive, cancel, progress, result: ScanResult::default(), seen: HashSet::new(),
            index: 0, total: sources.len(), name: String::new() };
        for (index, source) in sources.iter().enumerate() {
            check(cancel)?;
            let source = pure(source);
            w.index = index;
            w.name = py::name(&source);
            if w.name.is_empty() { w.name = py::disp(&source); }
            w.report();
            if source.is_dir() {
                w.walk(&source, &source)?;
            } else if source.exists() {
                w.add(&source, source.parent().unwrap_or(&source));
            } else {
                let e = PcError::os_new(errno::ENOENT, "ファイル・フォルダが見つかりません", &source);
                w.result.issues.push(record_failure(LOGGER, &source, STAGE, &e));
            }
        }
        let total = sources.len() as u64;
        (w.progress)("scan", total, total, &format!("見つかった写真 {}枚", py::comma(w.result.files.len() as u64)));
        Ok(w.result)
    }
}

impl Walk<'_, '_> {
    fn report(&mut self) {
        (self.progress)("scan", self.index as u64, self.total as u64, &format!("{}（{}／{}件目） 見つかった写真 {}枚", self.name,
            py::comma(self.index as u64 + 1), py::comma(self.total as u64), py::comma(self.result.files.len() as u64)));
    }

    fn add(&mut self, path: &Path, root: &Path) {
        if !self.seen.insert(py::path_key(path)) { return; }
        let skip = if py::name(path).starts_with("._") {
            Some(("macOS の付随ファイルのため対象外です", S_APPLEDOUBLE))
        } else if !self.scanner.is_supported(path) {
            Some(("対応していない形式のため対象外です", S_UNSUPPORTED))
        } else { None };
        if let Some((message, code)) = skip {
            self.result.issues.push(record_notice(LOGGER, path, STAGE, message, SKIPPED, code));
            return;
        }
        let (size, mtime) = match std::fs::metadata(path).and_then(|m| Ok((m.len(), epoch(m.modified()?)))) {
            Ok(x) => x,
            Err(e) => { self.result.issues.push(record_failure(LOGGER, path, STAGE, &PcError::os(&e, path))); return }
        };
        if size == 0 {
            self.result.issues.push(record_notice(LOGGER, path, STAGE, "ファイルが空（0 バイト）です", WARNING, W_EMPTY_FILE));
        }
        let index = self.result.files.len();
        self.result.files.push(PhotoFile { path: path.into(), size, mtime, source_root: root.into(), index });
        if (index + 1) % 100 == 0 { self.report(); }
    }

    fn walk(&mut self, folder: &Path, root: &Path) -> Result<()> {
        check(self.cancel)?;
        let entries = match std::fs::read_dir(folder).and_then(|it| it.collect::<std::io::Result<Vec<_>>>()) {
            Ok(v) => natural_sort(v, |e| e.file_name().to_string_lossy().into_owned())?,
            Err(e) => {
                self.result.issues.push(record_failure_with(LOGGER, folder, STAGE, &PcError::os(&e, folder), "フォルダを開けません", json!({})));
                return Ok(());
            }
        };
        let mut subfolders = vec![];
        for entry in entries {
            let path = folder.join(entry.file_name());
            let is_file = entry.file_type().and_then(|t| {
                if t.is_dir() || t.is_symlink() && is_junction(&path) {
                    if self.recursive && !self.scanner.is_excluded_dir(&py::name(&path)) { subfolders.push(path.clone()); }
                    Ok(false)
                } else if t.is_symlink() {
                    // リンク切れはファイルではない、とする
                    std::fs::metadata(&path).map(|m| m.is_file()).or_else(|e| if e.kind() == std::io::ErrorKind::NotFound { Ok(false) } else { Err(e) })
                } else {
                    Ok(t.is_file())
                }
            });
            match is_file {
                Ok(true) => self.add(&path, root),
                Ok(false) => {}
                Err(e) => self.result.issues.push(record_failure(LOGGER, &path, STAGE, &PcError::os(&e, &path))),
            }
        }
        subfolders.iter().try_for_each(|sub| self.walk(sub, root))
    }
}
