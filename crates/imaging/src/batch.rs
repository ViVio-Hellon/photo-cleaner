//! ファイル・フォルダから変換する画像を集め、まとめて変換する。
//!
//! フォルダは中身を 1 つずつ調べる（拡張子だけで決めず、ファイルの先頭を読んで
//! 本当に画像かを確かめる）。1 枚の失敗で全体を止めず、エラーはログ・CSV・
//! なぜなぜ分析シートに残す。

use std::collections::HashSet;
use std::path::{Component, Path, PathBuf};
use std::time::{Duration, Instant};

use chrono::{DateTime, Local};
use pc_base::diagnostics::{record_failure, record_failure_with, record_notice, write_report, write_why_sheet, S_APPLEDOUBLE, S_UNSUPPORTED, W_NOT_AN_IMAGE};
use pc_base::errors::errno;
use pc_base::file_utils::read_head;
use pc_base::log::{note_activity, Level};
use pc_base::models::{FileIssue, SKIPPED, WARNING};
use pc_base::{log_names, plog, plog_event, py, Cancel, PcError, Result};
use pc_photo::photo_scanner::natural_sort;
use serde_json::json;

use crate::converter::{self, ConvertRequest, ConvertResult, ResizeSpec};
use crate::geometry::{self, Ratio, Size};

const LOGGER: &str = "core.imaging.batch";
const FIND_STAGE: &str = "変換（画像を探す）";
pub const OUTPUT_PREFIX: &str = "PhotoCleaner_変換";
/// 探さないフォルダ（このツールが作ったもの）
pub const EXCLUDED_PREFIXES: [&str; 3] = [OUTPUT_PREFIX, "PhotoCleaner_出力", "重複"];

/// （段階 "collect"・"convert", 済んだ数, 全体, 説明）。変換中は 1 枚の途中も小数で知らせる
pub type Progress<'a> = &'a mut dyn FnMut(&str, f64, usize, &str);

#[derive(Debug, Clone)]
pub struct ImageItem {
    pub path: PathBuf,
    /// 出力先で元のフォルダ構成を再現するための基準
    pub root: PathBuf,
    pub format: &'static str,
}

impl ImageItem {
    pub fn relative_folder(&self) -> PathBuf {
        self.path.parent().and_then(|p| p.strip_prefix(&self.root).ok()).map(Path::to_path_buf).unwrap_or_default()
    }
}

#[derive(Debug, Default)]
pub struct Collection {
    pub items: Vec<ImageItem>,
    pub issues: Vec<FileIssue>,
    pub folders: usize,
    /// 画像でないファイル（.txt・.mov など）
    pub skipped: usize,
}

impl Collection {
    pub fn has_folders(&self) -> bool { self.folders > 0 }
}

/// Python の `Path(文字列)` と同じ形（余分な区切りと「.」を除く）
fn tidy(p: &Path) -> PathBuf {
    let q: PathBuf = p.components().filter(|c| *c != Component::CurDir).collect();
    if q.as_os_str().is_empty() { ".".into() } else { q }
}

/// Windows のフォルダの別名（ジャンクション）。前の版と同じく、ふつうのフォルダとして中を探す
#[cfg(windows)]
fn is_junction(path: &Path) -> bool {
    use windows::Win32::Storage::FileSystem::{FindClose, FindFirstFileW, FILE_ATTRIBUTE_DIRECTORY, WIN32_FIND_DATAW};
    use windows::Win32::System::SystemServices::IO_REPARSE_TAG_SYMLINK;
    let mut data = WIN32_FIND_DATAW::default();
    unsafe {
        let Ok(handle) = FindFirstFileW(&windows::core::HSTRING::from(path), &mut data) else { return false };
        let _ = FindClose(handle);
    }
    data.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY.0 != 0 && data.dwReserved0 != IO_REPARSE_TAG_SYMLINK
}
#[cfg(not(windows))]
fn is_junction(_: &Path) -> bool { false }

struct Collector<'a, 'b> {
    result: Collection,
    seen: HashSet<String>,
    scanned: usize,
    last: Option<Instant>,
    recursive: bool,
    cancel: Option<&'a Cancel>,
    progress: Option<Progress<'b>>,
}

impl Collector<'_, '_> {
    fn check(&self) -> Result<()> { self.cancel.map_or(Ok(()), Cancel::check) }

    fn report(&mut self, place: &Path) {
        let Some(f) = self.progress.as_mut() else { return };
        if self.last.is_none_or(|t| t.elapsed() > Duration::from_millis(200)) {
            self.last = Some(Instant::now());
            let n = self.result.items.len();
            f("collect", n as f64, 0, &format!("画像を探しています… {}枚（{}フォルダを調べました）\n{}",
                py::comma(n as i128), py::comma(self.scanned as i128), place.display()));
        }
    }

    fn notice(&mut self, path: &Path, message: &str, level: &str, code: &str) {
        self.result.issues.push(record_notice(LOGGER, path, FIND_STAGE, message, level, code));
    }

    fn failure(&mut self, path: &Path, e: &PcError) {
        self.result.issues.push(record_failure(LOGGER, path, FIND_STAGE, e));
    }

    fn add(&mut self, path: &Path, root: &Path, explicit: bool) {
        if !self.seen.insert(py::path_key(path)) {
            return;
        }
        if py::name(path).starts_with("._") {
            self.notice(path, "macOS の付随ファイルのため対象外です", SKIPPED, S_APPLEDOUBLE);
            self.result.skipped += 1;
            return;
        }
        if !converter::INPUT_EXTENSIONS.contains(&py::suffix(path).to_lowercase().as_str()) {
            self.result.skipped += 1;
            if explicit { // 直接指定されたファイルだけ、対象外として一覧に出す
                self.notice(path, "画像ではないため対象外です", SKIPPED, S_UNSUPPORTED);
            }
            return;
        }
        let head = match read_head(path, 64) {
            Ok(h) => h,
            Err(e) => return self.failure(path, &e),
        };
        let Some(format) = converter::detect(&head) else {
            return self.notice(path, "拡張子は画像ですが、中身が画像ではないため対象外です", WARNING, W_NOT_AN_IMAGE);
        };
        self.result.items.push(ImageItem { path: path.into(), root: root.into(), format });
        self.report(path.parent().unwrap_or(path));
    }

    fn walk(&mut self, folder: &Path, root: &Path) -> Result<()> {
        self.check()?;
        self.scanned += 1;
        self.report(folder);
        let entries = match std::fs::read_dir(folder).and_then(|it| it.collect::<std::io::Result<Vec<_>>>()) {
            Ok(v) => v,
            Err(e) => {
                let e = PcError::os(&e, folder);
                self.result.issues.push(record_failure_with(LOGGER, folder, FIND_STAGE, &e, "フォルダを開けません", json!({})));
                return Ok(());
            }
        };
        let mut subfolders = Vec::new();
        for entry in natural_sort(entries, |e| e.file_name().to_string_lossy().into_owned())? {
            let path = entry.path();
            match entry.file_type() {
                Ok(t) if t.is_dir() || t.is_symlink() && is_junction(&path) => {
                    if self.recursive && !EXCLUDED_PREFIXES.iter().any(|p| py::name(&path).starts_with(p)) {
                        subfolders.push(path);
                    }
                }
                Ok(t) if t.is_file() => self.add(&path, root, false),
                // リンクはたどって、ファイルなら調べる（切れたリンクは無いものとする）
                Ok(_) => match std::fs::metadata(&path) {
                    Ok(m) if m.is_file() => self.add(&path, root, false),
                    Err(e) if e.kind() != std::io::ErrorKind::NotFound => self.failure(&path, &PcError::os(&e, &path)),
                    _ => {}
                },
                Err(e) => self.failure(&path, &PcError::os(&e, &path)),
            }
        }
        subfolders.iter().try_for_each(|sub| self.walk(sub, root))
    }
}

/// ファイル・フォルダから、変換できる画像を集める（同じファイルは 1 回だけ）。
pub fn collect_images(sources: &[PathBuf], recursive: bool, cancel: Option<&Cancel>, progress: Option<Progress>) -> Result<Collection> {
    let mut c = Collector { result: Collection::default(), seen: HashSet::new(), scanned: 0, last: None, recursive, cancel, progress };
    for source in sources {
        let source = tidy(source);
        c.check()?;
        if source.is_dir() {
            c.result.folders += 1;
            c.walk(&source, &source)?;
        } else if source.exists() {
            c.add(&source, source.parent().unwrap_or(&source), true);
        } else {
            c.failure(&source, &PcError::os_new(errno::ENOENT, "ファイル・フォルダが見つかりません", &source));
        }
    }
    let r = c.result;
    plog_event!(Level::Info, LOGGER, json!({"type": "convert_collect", "sources": sources.iter().map(|s| py::disp(s)).collect::<Vec<_>>(),
        "recursive": recursive, "images": r.items.len(), "skipped": r.skipped}),
        "変換する画像を探しました: 画像 {} 枚 / フォルダ {} / 画像以外 {} 件", r.items.len(), r.folders, r.skipped);
    Ok(r)
}

/// フォルダを含むときは、最初のフォルダの中に「PhotoCleaner_変換_日時」を作る。
/// ファイルだけのときは None（元の画像と同じフォルダに保存）。
pub fn default_output_dir(sources: &[PathBuf], now: DateTime<Local>) -> Option<PathBuf> {
    let folder = tidy(sources.iter().find(|s| s.is_dir())?);
    Some(tidy(&folder.join(format!("{OUTPUT_PREFIX}_{}", now.format("%Y%m%d_%H%M%S")))))
}

/// サイズの決め方。縦横比と、幅か高さの片方（もう片方は画像ごとに比率から決める）。
#[derive(Debug, Clone)]
pub struct SizeRule {
    /// None = それぞれの画像の元の比率
    pub ratio: Option<Ratio>,
    pub width: Option<i64>,
    pub height: Option<i64>,
    pub fit: String,
}

impl SizeRule {
    pub fn target(&self, source: Size) -> Result<(i64, i64)> {
        let size = geometry::size_from_ratio(self.ratio, source, self.width, self.height)?;
        geometry::validate_size(size.0, size.1)?;
        Ok(size)
    }
}

#[derive(Debug, Default)]
pub struct BatchResult {
    pub results: Vec<ConvertResult>,
    pub issues: Vec<FileIssue>,
    pub total: usize,
    pub cancelled: bool,
    pub seconds: f64,
    pub output_dir: Option<PathBuf>,
    pub report_path: Option<PathBuf>,
    pub why_sheet_path: Option<PathBuf>,
}

impl BatchResult {
    pub fn error_count(&self) -> usize { self.issues.iter().filter(|i| i.is_error()).count() }
}

/// まとめて変換するときの指定
#[derive(Debug, Clone)]
pub struct BatchOptions {
    /// converter::OUTPUT_FORMATS の名前
    pub target: String,
    pub quality: i64,
    pub size_rule: Option<SizeRule>,
    /// 指定したときは、元のフォルダ構成をその中に再現する
    pub output_dir: Option<PathBuf>,
    pub report_dir: Option<PathBuf>,
    pub run_id: String,
}

impl BatchOptions {
    pub fn new(target: &str) -> Self {
        BatchOptions { target: target.into(), quality: 90, size_rule: None, output_dir: None, report_dir: None, run_id: String::new() }
    }
}

/// 画像をまとめて変換する。
pub fn convert_many(items: &[ImageItem], options: &BatchOptions, cancel: Option<&Cancel>, mut progress: Option<Progress>) -> BatchResult {
    let started = Instant::now();
    let total = items.len();
    let mut result = BatchResult { total, output_dir: options.output_dir.clone(), ..Default::default() };
    for (i, item) in items.iter().enumerate() {
        let head = format!("{}（{}／{}枚）", py::name(&item.path), py::comma(i as i128 + 1), py::comma(total as i128));
        if let Some(f) = progress.as_mut() {
            f("convert", i as f64, total, &head);
        }
        if cancel.is_some_and(Cancel::is_set) {
            result.cancelled = true;
            plog!(Level::Info, LOGGER, "変換を中止しました（{} / {} 枚まで）", result.results.len() + result.error_count(), total);
            break;
        }
        note_activity(&format!("変換: {}", item.path.display()));
        let mut step = |stage: &str, done: usize, all: usize, text: &str| {
            // 1 枚の中の進み具合：読み込みまでを 3 割、書き出しを 7 割とみなす
            let part = if stage == "decode" { 0.05 } else { 0.3 + 0.7 * if all > 0 { done as f64 / all as f64 } else { 0.0 } };
            if let Some(f) = progress.as_mut() {
                f("convert", i as f64 + part.min(0.99), total, &format!("{head}：{text}"));
            }
        };
        match convert_one(item, options, &mut step) {
            Ok(r) => result.results.push(r),
            // 1 枚の失敗で全体を止めない
            Err(e) => result.issues.push(record_failure_with(LOGGER, &item.path, "変換", &e, "", json!({
                "target": options.target, "quality": options.quality,
                "size_rule": options.size_rule.as_ref().map(|s| json!({"ratio": s.ratio, "width": s.width, "height": s.height, "fit": s.fit})),
                "output_dir": options.output_dir.as_deref().map(py::disp).unwrap_or_default()}))),
        }
    }
    note_activity("待機中");
    result.seconds = started.elapsed().as_secs_f64();
    if let Some(dir) = options.report_dir.as_deref().filter(|_| total > 1) {
        if let Err(e) = write_reports(&mut result, dir, &options.run_id) {
            record_failure(LOGGER, dir, "変換レポートの保存", &e);
        }
    }
    plog_event!(Level::Info, LOGGER, json!({"type": "convert_batch_end", "total": total, "ok": result.results.len(), "errors": result.error_count(),
        "cancelled": result.cancelled, "report": result.report_path.as_deref().map(py::disp).unwrap_or_default()}),
        "まとめて変換: {} 枚中 成功 {} / エラー {} / {:.1} 秒{}", total, result.results.len(), result.error_count(), result.seconds,
        if result.cancelled { "（中止）" } else { "" });
    result
}

fn convert_one(item: &ImageItem, o: &BatchOptions, step: converter::Progress) -> Result<ConvertResult> {
    let resize = match &o.size_rule {
        Some(rule) => {
            let info = converter::probe(&item.path)?;
            let (width, height) = rule.target((info.width, info.height))?;
            Some(ResizeSpec { width, height, fit: rule.fit.clone() })
        }
        None => None,
    };
    let output_dir = o.output_dir.as_ref().map(|d| tidy(&d.join(item.relative_folder())));
    converter::convert(&ConvertRequest { source: item.path.clone(), target: o.target.clone(), output_dir, quality: o.quality, resize }, Some(step))
}

fn write_reports(result: &mut BatchResult, dir: &Path, run_id: &str) -> Result<()> {
    result.report_path = Some(write_convert_report(result, dir, run_id)?);
    if result.error_count() > 0 {
        result.why_sheet_path = Some(write_why_sheet(&result.issues, dir, run_id)?);
    }
    Ok(())
}

/// 変換の結果を CSV（Excel で開ける UTF-8 BOM 付き）で保存する。
pub fn write_convert_report(result: &BatchResult, folder: &Path, run_id: &str) -> Result<PathBuf> {
    let mut text = py::csv_row(&["実行ID", "結果", "エラーコード", "元ファイル", "変換後", "幅", "高さ", "バイト数", "詳細"]);
    for r in &result.results {
        text += &py::csv_row(&[run_id, "成功", "", &py::disp(&r.source), &py::disp(&r.output), &r.width.to_string(), &r.height.to_string(),
            &r.size_bytes.to_string(), &r.notes.join(" / ")]);
    }
    for i in &result.issues {
        let number = if i.event_id.is_empty() { String::new() } else { format!("（番号 {}）", i.event_id) };
        text += &py::csv_row(&[if i.run_id.is_empty() { run_id } else { &i.run_id }, &i.level, &i.code, &i.path, "", "", "", "", &(i.message.clone() + &number)]);
    }
    write_report(folder, log_names::REPORT_CONVERT, &text)
}
