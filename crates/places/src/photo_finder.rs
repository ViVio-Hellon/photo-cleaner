//! ドライブ（SD カード・USB・C: など）の中から「写真が入っているフォルダ」を探す。
//!
//! デジカメのカードは DCIM\100CANON のように深い場所に写真があり、どこにあるか分かりにくい。
//! ここではドライブの中を順に調べ、写真のあるフォルダだけを枚数・撮影期間（ファイルの日時）付きで返す。
//! ファイルは読むだけで、何も書き換えない。
//!
//! - Windows・Program Files・AppData など、写真を置かないシステムのフォルダは調べない
//! - ジャンクション・シンボリックリンクはたどらない（同じ場所を何度も数えないため）
//! - 20KB 未満の小さな画像（アプリのアイコンなど）は写真として数えない

use std::fs::{DirEntry, Metadata};
use std::path::{Path, PathBuf};
use std::sync::LazyLock;
use std::time::{Duration, Instant, UNIX_EPOCH};

use chrono::{Local, TimeZone};
use pc_base::log::Level;
use pc_base::{plog, plog_event, py, Cancel, PcError, Result};
use pc_imaging::converter::INPUT_EXTENSIONS;
use pc_photo::photo_scanner::{natural_key, natural_sort};
use regex::Regex;
use serde_json::{json, Value};

const LOGGER: &str = "core.photo_finder";

pub const MIN_PHOTO_BYTES: u64 = 20 * 1024;
pub const MAX_DEPTH: usize = 32;
pub const RAW_EXTENSIONS: [&str; 17] = [".cr2", ".cr3", ".crw", ".nef", ".nrw", ".arw", ".srf", ".sr2", ".orf", ".rw2", ".raf",
    ".dng", ".pef", ".srw", ".x3f", ".3fr", ".iiq"];
pub const VIDEO_EXTENSIONS: [&str; 10] = [".mp4", ".mov", ".avi", ".mts", ".m2ts", ".mpg", ".mpeg", ".wmv", ".3gp", ".m4v"];

/// 写真を置かないシステムのフォルダ（大文字・小文字は区別しない）
pub const SKIP_NAMES: [&str; 33] = [
    "$recycle.bin", "system volume information", "windows", "program files", "program files (x86)",
    "programdata", "appdata", "$windows.~bt", "$windows.~ws", "$winreagent", "$sysreset", "recovery",
    "msocache", "perflogs", "config.msi", "windows.old", "intel", "amd", "nvidia", "drivers",
    "node_modules", "__pycache__", ".git", ".svn", ".trash", ".trashes", ".spotlight-v100", ".fseventsd",
    "lost+found", "proc", "sys", "dev", "snap",
];
/// デジカメの写真フォルダの名前（DCF 規格：「100CANON」「101MSDCF」のように数字 3 けた＋英数字 5 文字）
static DCF_FOLDER: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^[1-9]\d\d[0-9A-Za-z_]{5}\n?$").unwrap());

#[derive(Debug, Clone, Default, PartialEq)]
pub struct PhotoFolder {
    pub path: PathBuf,
    /// 写真（変換・印刷できる画像）の枚数
    pub count: u64,
    pub total_bytes: u64,
    /// ファイルの更新日時（デジカメでは撮影日時とほぼ同じ）
    pub oldest: f64,
    pub newest: f64,
    /// RAW（この画面では選べない）
    pub raw_count: u64,
    pub video_count: u64,
    /// 先頭の写真（見本に使う）
    pub first: Option<PathBuf>,
}

impl PhotoFolder {
    pub fn new(path: impl Into<PathBuf>) -> Self { PhotoFolder { path: path.into(), ..Default::default() } }

    /// デジカメ・スマホの写真フォルダらしいか（DCIM の中・「100CANON」など）。
    pub fn is_camera(&self) -> bool {
        self.path.components().any(|c| matches!(c.as_os_str().to_string_lossy().to_lowercase().as_str(), "dcim" | "camera"))
            || DCF_FOLDER.is_match(&py::name(&self.path))
    }

    pub fn period(&self) -> String {
        if self.oldest == 0.0 {
            return String::new();
        }
        let day = |t: f64| Local.timestamp_opt(t.floor() as i64, 0).single().map(|d| d.format("%Y/%m/%d").to_string()).unwrap_or_default();
        let (first, last) = (day(self.oldest), day(self.newest));
        if first == last { first } else { format!("{first}〜{last}") }
    }

    pub fn to_json(&self) -> Value {
        json!({"path": py::disp(&self.path), "count": self.count, "total_bytes": self.total_bytes, "oldest": self.oldest,
            "newest": self.newest, "raw_count": self.raw_count, "video_count": self.video_count,
            "first": self.first.as_deref().map(py::disp), "is_camera": self.is_camera(), "period": self.period()})
    }
}

#[derive(Debug, Clone, Default)]
pub struct FinderResult {
    pub root: PathBuf,
    pub folders: Vec<PhotoFolder>,
    pub scanned_dirs: u64,
    pub unreadable_dirs: u64,
    pub cancelled: bool,
    pub seconds: f64,
}

impl FinderResult {
    pub fn photo_count(&self) -> u64 { self.folders.iter().map(|f| f.count).sum() }
    pub fn to_json(&self) -> Value {
        json!({"root": py::disp(&self.root), "folders": self.folders.iter().map(PhotoFolder::to_json).collect::<Vec<_>>(),
            "scanned_dirs": self.scanned_dirs, "unreadable_dirs": self.unreadable_dirs, "cancelled": self.cancelled,
            "seconds": self.seconds, "photo_count": self.photo_count()})
    }
}

/// カメラの写真フォルダを先に、その中は新しい順。
pub fn sort_folders(folders: Vec<PhotoFolder>) -> Result<Vec<PhotoFolder>> {
    let mut keyed = folders.into_iter().map(|f| Ok((!f.is_camera(), natural_key(&py::disp(&f.path))?, f))).collect::<Result<Vec<_>>>()?;
    keyed.sort_by(|a, b| a.0.cmp(&b.0).then_with(|| b.2.newest.total_cmp(&a.2.newest)).then_with(|| a.1.cmp(&b.1)));
    Ok(keyed.into_iter().map(|k| k.2).collect())
}

fn skip_dir(entry: &DirEntry) -> bool {
    let name = entry.file_name().to_string_lossy().to_lowercase();
    if SKIP_NAMES.contains(&name.as_str()) || name.starts_with('$') || name.starts_with('.') {
        return true; // . で始まるのは隠しフォルダ（macOS・Linux の設定など）
    }
    let Ok(meta) = entry.metadata() else { return true };
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        const REPARSE_POINT: u32 = 0x400; // ジャンクション・シンボリックリンク
        const HIDDEN_SYSTEM: u32 = 0x2 | 0x4; // 隠し属性とシステム属性の両方が付いたフォルダは調べない
        let a = meta.file_attributes();
        if a & REPARSE_POINT != 0 || a & HIDDEN_SYSTEM == HIDDEN_SYSTEM {
            return true;
        }
    }
    meta.is_symlink()
}

/// `os.path.splitext(name)[1].lower()`（先頭に続く . は拡張子とみなさない）
fn extension(name: &str) -> String {
    let body = name.trim_start_matches('.');
    body.rfind('.').map(|i| body[i..].to_lowercase()).unwrap_or_default()
}

/// st_mtime（Python と同じ計算）
fn mtime(meta: &Metadata) -> std::io::Result<f64> {
    let (sec, nanos) = match meta.modified()?.duration_since(UNIX_EPOCH) {
        Ok(d) => (d.as_secs() as i64, d.subsec_nanos()),
        Err(e) if e.duration().subsec_nanos() == 0 => (-(e.duration().as_secs() as i64), 0),
        Err(e) => (-(e.duration().as_secs() as i64) - 1, 1_000_000_000 - e.duration().subsec_nanos()),
    };
    Ok(sec as f64 + 1e-9 * nanos as f64)
}

/// 進み具合：(調べたフォルダ数, 見つかった写真の枚数, いま調べているフォルダ, 進み具合の目安 0〜1)
pub type Progress<'a> = &'a mut dyn FnMut(u64, u64, &str, f64);

/// root の中で写真のあるフォルダを探す。見つかるたびに on_found を呼ぶ（画面に順に出すため）。
///
/// 進み具合の目安は、1 段目・2 段目のフォルダのうち何番目まで来たかから見積もる
/// （フォルダの数は調べ終わるまで分からないため。中の量の違いで速さは変わる）。
/// 中止されたときも、それまでに見つかった分を返す（cancelled = true）。
/// 名前が「①」「²」だけのフォルダがあると、前の版と同じくエラー（Value）になる（natural_key の決まり）。
pub fn find_photo_folders(root: &Path, cancel: Option<&Cancel>, progress: Option<Progress>, on_found: Option<&mut dyn FnMut(&PhotoFolder)>) -> Result<FinderResult> {
    find_reporting_every(Duration::from_millis(200), root, cancel, progress, on_found)
}

/// 知らせの間隔を変えて探す（試験用。0 なら全部のフォルダで知らせる）
#[doc(hidden)]
pub fn find_reporting_every(interval: Duration, root: &Path, cancel: Option<&Cancel>, mut progress: Option<Progress>,
                            mut on_found: Option<&mut dyn FnMut(&PhotoFolder)>) -> Result<FinderResult> {
    let started = Instant::now();
    let mut result = FinderResult { root: root.into(), ..Default::default() };
    let mut photos = 0;
    let mut last_report: Option<Instant> = None;
    // 進み具合の目安：(1 段目の何番目, 1 段目の数, 2 段目の何番目, 2 段目の数)
    let mut stack = vec![(root.to_path_buf(), 0, (0, 1, 0, 1))];
    loop {
        if stack.is_empty() {
            break;
        }
        if cancel.is_some_and(Cancel::is_set) {
            result.cancelled = true;
            break;
        }
        let (folder, depth, pos) = stack.pop().unwrap();
        result.scanned_dirs += 1;
        if let Some(progress) = progress.as_mut() {
            if interval.is_zero() || last_report.is_none_or(|t| t.elapsed() > interval) {
                last_report = Some(Instant::now());
                let (k, top, j, second) = pos;
                progress(result.scanned_dirs, photos, &py::disp(&folder), ((k as f64 + j as f64 / second as f64) / top as f64).min(0.99));
            }
        }
        let Ok(entries) = std::fs::read_dir(&folder).and_then(|it| it.collect::<std::io::Result<Vec<_>>>()) else {
            result.unreadable_dirs += 1;
            continue;
        };
        let mut found = PhotoFolder::new(&folder);
        let mut subfolders = vec![];
        for entry in &entries {
            let Ok(kind) = entry.file_type() else { continue };
            if kind.is_dir() {
                if depth < MAX_DEPTH && !skip_dir(entry) {
                    subfolders.push(entry.path());
                }
                continue;
            }
            if !kind.is_file() {
                continue;
            }
            let name = entry.file_name().to_string_lossy().into_owned();
            let suffix = extension(&name);
            if RAW_EXTENSIONS.contains(&suffix.as_str()) {
                found.raw_count += 1;
                continue;
            }
            if VIDEO_EXTENSIONS.contains(&suffix.as_str()) {
                found.video_count += 1;
                continue;
            }
            if !INPUT_EXTENSIONS.contains(&suffix.as_str()) || name.starts_with("._") {
                continue;
            }
            let Ok((size, time)) = entry.metadata().and_then(|m| Ok((m.len(), mtime(&m)?))) else { continue };
            if size < MIN_PHOTO_BYTES {
                continue;
            }
            found.count += 1;
            found.total_bytes += size;
            found.oldest = if found.oldest == 0.0 { time } else { found.oldest.min(time) };
            found.newest = found.newest.max(time);
            let earlier = match &found.first {
                None => true,
                Some(first) => natural_key(&name)? < natural_key(&py::name(first))?,
            };
            if earlier {
                found.first = Some(entry.path());
            }
        }
        if found.count > 0 || found.raw_count > 0 {
            photos += found.count;
            if let Some(on_found) = on_found.as_mut() {
                on_found(&found);
            }
            result.folders.push(found);
        }
        // 名前順に調べる（stack は後ろから取り出すので逆順に積む）
        let subfolders = natural_sort(subfolders, |p| py::name(p))?;
        let n = subfolders.len();
        for (i, sub) in subfolders.into_iter().enumerate().rev() {
            let p = match depth {
                0 => (i, n, 0, 1),
                1 => (pos.0, pos.1, i, n),
                _ => pos,
            };
            stack.push((sub, depth + 1, p));
        }
    }
    result.folders = sort_folders(result.folders)?;
    result.seconds = started.elapsed().as_secs_f64();
    let event = json!({"type": "photo_finder", "root": py::disp(root), "folders": result.folders.len(), "photos": result.photo_count(),
        "scanned": result.scanned_dirs, "unreadable": result.unreadable_dirs, "cancelled": result.cancelled});
    plog_event!(Level::Info, LOGGER, event, "写真のあるフォルダを探しました: {} → {} フォルダ・{} 枚（{} フォルダを調べ、{:.1} 秒{}）",
        py::disp(root), result.folders.len(), result.photo_count(), result.scanned_dirs, result.seconds,
        if result.cancelled { "・中止" } else { "" });
    Ok(result)
}

/// フォルダの中の写真（変換・印刷できる画像）を名前順で返す。サブフォルダは見ない。
pub fn list_photos(folder: &Path) -> Result<Vec<PathBuf>> {
    let read = || -> std::io::Result<Vec<PathBuf>> {
        let mut photos = vec![];
        for entry in std::fs::read_dir(folder)? {
            let entry = entry?;
            let name = entry.file_name().to_string_lossy().into_owned();
            if entry.file_type().is_ok_and(|t| t.is_file()) && !name.starts_with("._") && INPUT_EXTENSIONS.contains(&extension(&name).as_str()) {
                photos.push(entry.path());
            }
        }
        Ok(photos)
    };
    let photos = read().map_err(|e| {
        let e = PcError::os(&e, folder);
        plog!(Level::Warning, LOGGER, "フォルダを開けません: {} ({})", py::disp(folder), e);
        e
    })?;
    natural_sort(photos, |p| py::name(p))
}
