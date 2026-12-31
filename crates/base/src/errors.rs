//! エラー。種類は Python の例外クラスと 1 対 1（ログ・CSV・エラーコードの分類が前の版と同じになるように）。
//! メッセージはそのまま画面・レポートに出すため日本語で書く。

use std::io;
use std::panic::Location;
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;

use crate::py;

pub type Result<T> = std::result::Result<T, PcError>;

#[derive(Debug, Clone, PartialEq)]
pub enum Kind {
    /// core.errors
    PhotoCleaner,
    Unsupported,
    Corrupt,
    MetadataWrite,
    Verification,
    FileChanged,
    /// core.imaging.errors
    Conversion,
    CodecUnavailable,
    ImageDecode,
    ImageTooLarge,
    /// core.imaging.wic の WicError（ConversionError の仲間）
    Wic,
    /// core.audio.errors
    Audio,
    AudioCodecUnavailable,
    AudioDecode,
    AudioEncode,
    /// core.printing（プリンターの失敗。印刷全体を止める）
    Print,
    Os(OsInfo),
    Memory,
    Value,
    Cancelled,
    /// そのほか（Python の型の名前）
    Other(&'static str),
}

/// Python の OSError の中身。winerror は os.* の失敗だけ（open・read・write は C ランタイムを通るので errno だけ）。
#[derive(Debug, Clone, PartialEq, Default)]
pub struct OsInfo {
    pub errno: Option<i32>,
    pub winerror: Option<i32>,
    pub strerror: String,
    pub filename: Option<String>,
}

#[derive(Debug, Clone)]
pub struct PcError {
    pub kind: Kind,
    pub message: String,
    pub cause: Option<Box<PcError>>,
    pub at: &'static Location<'static>,
}

pub mod errno {
    pub const EPERM: i32 = 1;
    pub const ENOENT: i32 = 2;
    pub const EACCES: i32 = 13;
    pub const EEXIST: i32 = 17;
    pub const EXDEV: i32 = 18;
    pub const ENOTDIR: i32 = 20;
    pub const EISDIR: i32 = 21;
    pub const EINVAL: i32 = 22;
    pub const ENOSPC: i32 = 28;
    pub const ENAMETOOLONG: i32 = if cfg!(windows) { 38 } else { 36 };
}

/// CPython の winerror_to_errno のうち、出会うもの
fn win_to_errno(code: i32) -> i32 {
    match code {
        2 | 3 | 15 | 18 | 53 | 67 | 161 | 206 => errno::ENOENT,
        5 | 16 | 19..=21 | 32 | 33 | 65 | 82 | 83 | 108 | 158 | 167 => errno::EACCES,
        80 | 183 => errno::EEXIST,
        17 => errno::EXDEV,
        112 => errno::ENOSPC,
        145 => 41,
        267 => errno::ENOTDIR,
        _ => errno::EINVAL,
    }
}

fn c_strerror(e: i32) -> String {
    match e {
        errno::EPERM => "Operation not permitted",
        errno::ENOENT => "No such file or directory",
        errno::EACCES => "Permission denied",
        errno::EEXIST => "File exists",
        errno::ENOSPC => "No space left on device",
        errno::EINVAL => "Invalid argument",
        errno::ENOTDIR => "Not a directory",
        errno::EISDIR => "Is a directory",
        _ => "I/O error",
    }
    .into()
}

fn os_message(e: &io::Error) -> String {
    let s = e.to_string();
    match s.rfind(" (os error ") {
        Some(i) => s[..i].trim_end().to_string(),
        None => s,
    }
}

impl PcError {
    #[track_caller]
    pub fn new(kind: Kind, message: impl Into<String>) -> Self {
        PcError { kind, message: message.into(), cause: None, at: Location::caller() }
    }
    #[track_caller]
    pub fn corrupt(m: impl Into<String>) -> Self { Self::new(Kind::Corrupt, m) }
    #[track_caller]
    pub fn unsupported(m: impl Into<String>) -> Self { Self::new(Kind::Unsupported, m) }
    #[track_caller]
    pub fn value(m: impl Into<String>) -> Self { Self::new(Kind::Value, m) }
    #[track_caller]
    pub fn cancelled() -> Self { Self::new(Kind::Cancelled, "") }

    /// `raise 新しい例外 from 元の例外`
    pub fn from(mut self, cause: PcError) -> Self {
        self.cause = Some(Box::new(cause));
        self
    }

    /// open・read・write の失敗（Python の open() と同じく errno だけ。使用中のファイルは「権限がない」になる）
    #[track_caller]
    pub fn open(e: &io::Error, path: &Path) -> Self {
        let raw = e.raw_os_error();
        let code = if cfg!(windows) { raw.map(win_to_errno) } else { raw };
        let strerror = match code {
            Some(c) if cfg!(windows) => c_strerror(c),
            _ => os_message(e),
        };
        Self::os_raw(OsInfo { errno: code, winerror: None, strerror, filename: Some(py::disp(path)) })
    }

    /// os.rename・os.scandir・stat・mkdir などの失敗（Windows では winerror が付く）
    #[track_caller]
    pub fn os(e: &io::Error, path: &Path) -> Self {
        let raw = e.raw_os_error();
        let (errno, winerror) = if cfg!(windows) { (raw.map(win_to_errno), raw) } else { (raw, None) };
        Self::os_raw(OsInfo { errno, winerror, strerror: os_message(e), filename: Some(py::disp(path)) })
    }

    /// `FileExistsError(errno.EEXIST, "文", パス)` のように自分で作るもの
    #[track_caller]
    pub fn os_new(errno: i32, strerror: &str, path: &Path) -> Self {
        Self::os_raw(OsInfo { errno: Some(errno), winerror: None, strerror: strerror.into(), filename: Some(py::disp(path)) })
    }

    #[track_caller]
    pub fn os_raw(info: OsInfo) -> Self {
        let head = match (info.winerror, info.errno) {
            (Some(w), _) => format!("[WinError {w}] {}", info.strerror),
            (None, Some(e)) => format!("[Errno {e}] {}", info.strerror),
            _ => info.strerror.clone(),
        };
        let message = match &info.filename {
            Some(f) if info.errno.is_some() => format!("{head}: {}", py::str_repr(f)),
            _ => head,
        };
        PcError { kind: Kind::Os(info), message, cause: None, at: Location::caller() }
    }

    pub fn is_cancelled(&self) -> bool { self.kind == Kind::Cancelled }

    pub fn os_info(&self) -> Option<&OsInfo> {
        if let Kind::Os(i) = &self.kind { Some(i) } else { None }
    }
    pub fn is_not_found(&self) -> bool { self.os_info().is_some_and(|i| i.errno == Some(errno::ENOENT)) }
    pub fn is_exists(&self) -> bool { self.os_info().is_some_and(|i| i.errno == Some(errno::EEXIST)) }
    pub fn is_permission(&self) -> bool {
        self.os_info().is_some_and(|i| matches!(i.errno, Some(errno::EACCES | errno::EPERM)))
    }

    /// Python の (モジュール, クラス名)
    pub fn py_type(&self) -> (&'static str, &'static str) {
        const E: &str = "core.errors";
        const I: &str = "core.imaging.errors";
        const A: &str = "core.audio.errors";
        match &self.kind {
            Kind::PhotoCleaner => (E, "PhotoCleanerError"),
            Kind::Unsupported => (E, "UnsupportedFormatError"),
            Kind::Corrupt => (E, "CorruptImageError"),
            Kind::MetadataWrite => (E, "MetadataWriteError"),
            Kind::Verification => (E, "VerificationError"),
            Kind::FileChanged => (E, "FileChangedError"),
            Kind::Conversion => (I, "ConversionError"),
            Kind::CodecUnavailable => (I, "CodecUnavailableError"),
            Kind::ImageDecode => (I, "DecodeError"),
            Kind::ImageTooLarge => (I, "ImageTooLargeError"),
            Kind::Wic => ("core.imaging.wic", "WicError"),
            Kind::Audio => (A, "AudioError"),
            Kind::AudioCodecUnavailable => (A, "AudioCodecUnavailableError"),
            Kind::AudioDecode => (A, "AudioDecodeError"),
            Kind::AudioEncode => (A, "AudioEncodeError"),
            Kind::Print => ("core.printing.win_printer", "PrintError"),
            Kind::Memory => ("builtins", "MemoryError"),
            Kind::Value => ("builtins", "ValueError"),
            Kind::Cancelled => ("utils.file_utils", "Cancelled"),
            Kind::Other("error") => ("struct", "error"), // struct.error
            Kind::Other(n) => ("builtins", n),
            Kind::Os(i) => ("builtins", match i.errno {
                Some(errno::ENOENT) => "FileNotFoundError",
                Some(errno::EACCES | errno::EPERM) => "PermissionError",
                Some(errno::EEXIST) => "FileExistsError",
                Some(errno::ENOTDIR) => "NotADirectoryError",
                Some(errno::EISDIR) => "IsADirectoryError",
                _ => "OSError",
            }),
        }
    }
    pub fn type_name(&self) -> &'static str { self.py_type().1 }

    /// 例外の連鎖（外側から。最大 8）
    pub fn chain(&self) -> Vec<&PcError> {
        let mut out = vec![self];
        while let Some(c) = out.last().unwrap().cause.as_deref() {
            if out.len() >= 8 {
                break;
            }
            out.push(c);
        }
        out
    }

    /// コードの場所（なぜなぜの 2 段目）
    pub fn place(&self) -> String {
        format!("{}:{}", self.at.file().replace('\\', "/"), self.at.line())
    }

    /// 通り道（技術情報）
    pub fn trace(&self) -> String {
        self.chain().iter().rev().map(|e| format!("  File \"{}\", line {}\n{}: {}\n", e.at.file(), e.at.line(), e.type_name(), e.message)).collect()
    }
}

impl std::fmt::Display for PcError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.message)
    }
}
impl std::error::Error for PcError {}

/// 中止の合図（threading.Event）
#[derive(Debug, Clone, Default)]
pub struct Cancel(Arc<AtomicBool>);

impl Cancel {
    pub fn new() -> Self { Self::default() }
    pub fn set(&self) { self.0.store(true, Ordering::SeqCst) }
    pub fn is_set(&self) -> bool { self.0.load(Ordering::SeqCst) }
    #[track_caller]
    pub fn check(&self) -> Result<()> {
        if self.is_set() { Err(PcError::cancelled()) } else { Ok(()) }
    }
}
