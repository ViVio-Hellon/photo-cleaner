//! 写真処理の全体の流れ（読み込み → 解析 → 重複の退避 → GPS/EXIF 削除 → 結果）。
//!
//! 安全のための約束:
//! - 元写真を削除しない。重複は同じフォルダ内の「重複」フォルダへ移動（名前変更）するだけ。
//! - 移動の直前に、代表写真と重複写真の中身（SHA-256）が今も一致することを確かめ直す。
//! - GPS / EXIF の削除は、元写真を読むだけで、書き換えたコピーを出力先へ保存する。
//! - 出力先では既存ファイルを上書きしない。
//! - 1 枚の失敗で全体を止めない。失敗は成功として数えない。

use std::collections::HashSet;
use std::path::{Path, PathBuf};
use std::time::Instant;

use chrono::{DateTime, Local, NaiveDateTime};
use pc_base::config::Settings;
use pc_base::diagnostics::{self, record_failure, record_failure_with, record_notice, write_why_sheet, W_EXTENSION_MISMATCH, W_METADATA_PARTIAL};
use pc_base::errors::{Cancel, Kind, PcError, Result};
use pc_base::event_rules::iso_s;
use pc_base::file_utils::{ensure_unchanged, epoch, read_bytes, safe_move, sha256_file, unique_path, write_new_file, CHUNK_SIZE};
use pc_base::log::{note_activity, Level, RunContext};
use pc_base::models::{FileIssue, PhotoFile, WARNING};
use pc_base::{log_names, plog, plog_event, py};
use serde_json::{json, Value};

use crate::duplicate_checker::{find_exact_duplicates, DuplicateGroup, Infos};
use crate::metadata_cleaner::{clean_bytes, extension_format, inspect_file, MetadataInfo};
use crate::photo_scanner::{check, pure, PhotoScanner, Progress};

const LOGGER: &str = "core.photo_processor";
const STAGE_READ: &str = "読み込み";
const STAGE_MOVE: &str = "重複の退避";

/// 読み込み・解析の結果（処理開始前に画面へ表示する内容）。
#[derive(Debug, Clone, Default)]
pub struct AnalysisResult {
    pub sources: Vec<PathBuf>,
    pub recursive: bool,
    pub files: Vec<PhotoFile>,
    pub infos: Infos,
    pub groups: Vec<DuplicateGroup>,
    pub issues: Vec<FileIssue>,
    pub cancelled: bool,
    pub run_id: String,
}

fn count_errors(issues: &[FileIssue]) -> usize { issues.iter().filter(|i| i.is_error()).count() }

impl AnalysisResult {
    pub fn loaded(&self) -> usize { self.files.len() }
    pub fn duplicate_count(&self) -> usize { self.groups.iter().map(|g| g.duplicates.len()).sum() }
    pub fn gps_count(&self) -> usize { self.infos.values().filter(|i| i.has_gps).count() }
    pub fn exif_count(&self) -> usize { self.infos.values().filter(|i| i.has_exif).count() }
    pub fn error_count(&self) -> usize { count_errors(&self.issues) }
    pub fn duplicate_paths(&self) -> HashSet<&Path> { self.groups.iter().flat_map(|g| &g.duplicates).map(|d| d.path.as_path()).collect() }
    pub fn kept_files(&self, organize_duplicates: bool) -> Vec<&PhotoFile> {
        let dups = if organize_duplicates { self.duplicate_paths() } else { HashSet::new() };
        self.files.iter().filter(|f| !dups.contains(f.path.as_path())).collect()
    }
}

#[derive(Debug, Clone)]
pub struct ProcessOptions { pub organize_duplicates: bool, pub remove_gps: bool, pub remove_exif: bool, pub output_dir: Option<PathBuf> }

impl Default for ProcessOptions {
    fn default() -> Self { ProcessOptions { organize_duplicates: true, remove_gps: true, remove_exif: false, output_dir: None } }
}
impl ProcessOptions {
    pub fn clean_metadata(&self) -> bool { self.remove_gps || self.remove_exif }
}

/// レポート（CSV）の 1 行。
#[derive(Debug, Clone, Default)]
pub struct ActionRecord {
    pub action: String,
    pub result: String,
    pub source: String,
    pub destination: String,
    pub sha256: String,
    pub detail: String,
    pub code: String,
}

impl ActionRecord {
    fn done(action: &str, result: &str, source: &Path, destination: &Path, sha256: &str, detail: String) -> Self {
        ActionRecord { action: action.into(), result: result.into(), source: py::disp(source), destination: py::disp(destination),
            sha256: sha256.into(), detail, code: String::new() }
    }
    fn failed(action: &str, result: &str, issue: &FileIssue) -> Self {
        ActionRecord { action: action.into(), result: result.into(), source: issue.path.clone(), detail: issue.message.clone(),
            code: issue.code.clone(), ..Default::default() }
    }
}

#[derive(Debug, Clone, Default)]
pub struct ProcessResult {
    pub loaded: usize,
    pub duplicates_found: usize,
    pub duplicates_moved: usize,
    pub kept: usize,
    pub gps_found: usize,
    pub gps_removed: usize,
    pub exif_removed: usize,
    pub saved: usize,
    pub issues: Vec<FileIssue>,
    pub records: Vec<ActionRecord>,
    pub cancelled: bool,
    pub output_dir: Option<PathBuf>,
    pub report_path: Option<PathBuf>,
    /// なぜなぜ分析シート（エラーがあったときだけ）
    pub why_sheet_path: Option<PathBuf>,
    pub run_id: String,
}

impl ProcessResult {
    pub fn error_count(&self) -> usize { count_errors(&self.issues) }
    fn failed(&mut self, action: &str, result: &str, issue: FileIssue) {
        self.records.push(ActionRecord::failed(action, result, &issue));
        self.issues.push(issue);
    }
}

/// 出力先の既定値: 最初に指定したフォルダの中の「PhotoCleaner_出力_日時」。
pub fn default_output_dir(sources: &[PathBuf], prefix: &str, now: Option<NaiveDateTime>) -> Option<PathBuf> {
    let first = pure(sources.first()?);
    let base = if first.is_dir() { first } else { pure(first.parent().unwrap_or(&first)) };
    let now = now.unwrap_or_else(|| Local::now().naive_local());
    Some(base.join(format!("{prefix}_{}", now.format("%Y%m%d_%H%M%S"))))
}

type WriteFile = fn(&Path, &[u8], Option<&str>, Option<(f64, f64)>) -> Result<()>;

pub struct PhotoProcessor {
    pub settings: Settings,
    scanner: PhotoScanner,
    /// 保存のしかた（試験で「空き容量が無い」を起こすために差し替える）
    write: WriteFile,
}

impl PhotoProcessor {
    pub fn new(settings: Settings) -> Self {
        let scanner = PhotoScanner::new(&settings.extensions(), &settings.duplicate_folder_name, &settings.output_folder_prefix);
        PhotoProcessor { settings, scanner, write: write_new_file }
    }

    // ---------------------------------------------------------------- 解析

    /// 中止は Ok（cancelled が真）で返る。
    pub fn analyze(&self, sources: &[PathBuf], recursive: bool, cancel: Option<&Cancel>, progress: Progress) -> Result<AnalysisResult> {
        let run = RunContext::new("analyze", None);
        note_activity(&format!("読み込み（実行 {}）", run.id));
        let started = Instant::now();
        let mut r = AnalysisResult { sources: sources.iter().map(|s| pure(s)).collect(), recursive, run_id: run.id.clone(), ..Default::default() };
        plog_event!(Level::Info, LOGGER, json!({"type": "analyze_start", "sources": r.sources.iter().map(|s| py::disp(s)).collect::<Vec<_>>(), "recursive": recursive}),
            "読み込み開始: {} 件（サブフォルダ{}）", sources.len(), if recursive { "も含める" } else { "は含めない" });
        match self.analyze_into(&mut r, cancel, progress) {
            Err(e) if e.is_cancelled() => r.cancelled = true,
            x => x?,
        }
        plog_event!(Level::Info, LOGGER, json!({"type": "analyze_end", "loaded": r.loaded(), "duplicates": r.duplicate_count(), "groups": r.groups.len(),
                "gps": r.gps_count(), "errors": r.error_count(), "cancelled": r.cancelled}),
            "読み込み終了: 写真 {} 枚 / 重複 {} 枚（{} 組） / GPSあり {} 枚 / エラー {} 件 / {:.1} 秒{}", r.loaded(), r.duplicate_count(), r.groups.len(),
            r.gps_count(), r.error_count(), started.elapsed().as_secs_f64(), if r.cancelled { "（中止）" } else { "" });
        Ok(r)
    }

    fn analyze_into(&self, r: &mut AnalysisResult, cancel: Option<&Cancel>, progress: Progress) -> Result<()> {
        let scan = self.scanner.scan(&r.sources, r.recursive, cancel, progress)?;
        r.files = scan.files;
        r.issues = scan.issues;
        let total = r.files.len() as u64;
        for (i, photo) in (0u64..).zip(&r.files) {
            check(cancel)?;
            progress("inspect", i, total, &counted(photo, i, total));
            if photo.size == 0 { continue; }
            let info = match inspect_file(&photo.path) {
                Ok(info) => info,
                Err(e) => { // 1 枚の失敗で全体を止めない
                    r.issues.push(record_failure_with(LOGGER, &photo.path, STAGE_READ, &e, "", Value::Object(file_context(photo))));
                    continue;
                }
            };
            let number = |v: Option<u32>| v.map_or("None".into(), |v| v.to_string());
            plog_event!(Level::Debug, LOGGER, json!({"type": "inspected", "path": py::disp(&photo.path), "size": photo.size, "info": info_event(&info)}),
                "解析: {} / {} {}x{} / GPS={} [{}]", photo.path.display(), info.format, number(info.width), number(info.height),
                if info.has_gps { "True" } else { "False" }, info.gps_places.iter().map(|p| py::str_repr(p)).collect::<Vec<_>>().join(", "));
            for w in &info.warnings {
                r.issues.push(record_notice(LOGGER, &photo.path, STAGE_READ, w, WARNING, W_METADATA_PARTIAL));
            }
            if extension_format(&py::suffix(&photo.path).to_lowercase()).is_some_and(|f| f != info.format) {
                let message = format!("拡張子と中身の形式が異なります（中身は {}）", info.format_name());
                r.issues.push(record_notice(LOGGER, &photo.path, STAGE_READ, &message, WARNING, W_EXTENSION_MISMATCH));
            }
            r.infos.insert(photo.path.clone(), info);
        }
        let chunk = usize::try_from(self.settings.hash_chunk_size_kb).ok().filter(|&n| n > 0).map_or(CHUNK_SIZE, |n| n.saturating_mul(1024));
        let dup = find_exact_duplicates(&r.files, &r.infos, &self.settings.duplicate_folder_name, cancel, progress, chunk)?;
        r.groups = dup.groups;
        r.issues.extend(dup.issues);
        Ok(())
    }

    // ---------------------------------------------------------------- 処理

    /// 中止は Ok（cancelled が真）で返る。Err は、出力先を指定していないときだけ。
    pub fn process(&self, analysis: &AnalysisResult, options: &ProcessOptions, cancel: Option<&Cancel>, progress: Progress,
        report_dir: Option<&Path>) -> Result<ProcessResult> {
        let run = RunContext::new("process", None);
        note_activity(&format!("処理（実行 {}）", run.id));
        let started = Instant::now();
        let flag = |b: bool| if b { "True" } else { "False" };
        let output = options.output_dir.as_deref().map_or("None".into(), py::disp);
        plog_event!(Level::Info, LOGGER, json!({"type": "process_start", "analysis_run_id": analysis.run_id, "options": {
                "organize_duplicates": options.organize_duplicates, "remove_gps": options.remove_gps, "remove_exif": options.remove_exif, "output_dir": output}}),
            "処理開始: 読み込みの実行 {} の {} 枚 / 重複の整理={} / GPS削除={} / EXIF全削除={} / 出力先={}",
            if analysis.run_id.is_empty() { "-" } else { &analysis.run_id }, analysis.loaded(), flag(options.organize_duplicates),
            flag(options.remove_gps), flag(options.remove_exif), output);
        let mut r = ProcessResult { loaded: analysis.loaded(), duplicates_found: analysis.duplicate_count(), run_id: run.id.clone(), ..Default::default() };
        match self.process_into(&mut r, analysis, options, cancel, progress) {
            Err(e) if e.is_cancelled() => {
                r.cancelled = true;
                plog!(Level::Info, LOGGER, "利用者の操作で中止しました");
            }
            x => x?,
        }
        r.kept = r.loaded - r.duplicates_moved;
        if let Some(dir) = report_dir {
            if let Err(e) = save_reports(&mut r, dir) { record_failure(LOGGER, dir, "レポートの保存", &e); }
        }
        let path = |p: &Option<PathBuf>| p.as_deref().map(py::disp).unwrap_or_default();
        plog_event!(Level::Info, LOGGER, json!({"type": "process_end", "loaded": r.loaded, "duplicates_moved": r.duplicates_moved, "gps_removed": r.gps_removed,
                "saved": r.saved, "errors": r.error_count(), "cancelled": r.cancelled, "report": path(&r.report_path), "why_sheet": path(&r.why_sheet_path)}),
            "処理終了: 読み込み={} 重複={} 退避={} GPS削除={} 保存={} エラー={} 中止={} / {:.1} 秒", r.loaded, r.duplicates_found, r.duplicates_moved,
            r.gps_removed, r.saved, r.error_count(), flag(r.cancelled), started.elapsed().as_secs_f64());
        Ok(r)
    }

    fn process_into(&self, r: &mut ProcessResult, analysis: &AnalysisResult, options: &ProcessOptions, cancel: Option<&Cancel>, progress: Progress) -> Result<()> {
        if options.organize_duplicates { self.move_duplicates(analysis, r, cancel, progress)?; }
        if options.clean_metadata() {
            let Some(dir) = &options.output_dir else { return Err(PcError::value("出力先が指定されていません")) };
            let dir = pure(dir);
            r.output_dir = Some(dir.clone());
            self.clean_metadata(analysis, options, &dir, r, cancel, progress)?;
        }
        Ok(())
    }

    fn move_duplicates(&self, analysis: &AnalysisResult, r: &mut ProcessResult, cancel: Option<&Cancel>, progress: Progress) -> Result<()> {
        let total = analysis.duplicate_count() as u64;
        let mut done = 0;
        for group in &analysis.groups {
            check(cancel)?;
            let rep = &group.representative;
            let context = json!({"representative": py::disp(&rep.path), "sha256": group.sha256});
            if let Err(e) = confirm(rep, &group.sha256, cancel, "代表写真の内容が変わっています") {
                if e.is_cancelled() { return Err(e); }
                let symptom = format!("代表写真 {} を確認できないため、このグループは退避しませんでした", rep.name());
                for dup in &group.duplicates {
                    let issue = record_failure_with(LOGGER, &dup.path, STAGE_MOVE, &e, &symptom, context.clone());
                    r.failed(STAGE_MOVE, "未実施", issue);
                }
                done += group.duplicates.len() as u64;
                continue;
            }
            for dup in &group.duplicates {
                check(cancel)?;
                progress("move", done, total, &counted(dup, done, total));
                done += 1;
                note_activity(&format!("重複の退避: {}", dup.path.display()));
                match self.move_one(dup, group, cancel) {
                    Ok(dest) => {
                        r.duplicates_moved += 1;
                        let result = if dest == dup.path { "移動不要" } else { "成功" };
                        r.records.push(ActionRecord::done(STAGE_MOVE, result, &dup.path, &dest, &group.sha256, format!("代表: {}", rep.path.display())));
                        if dest != dup.path { plog!(Level::Info, LOGGER, "重複を退避: {} -> {}", dup.path.display(), dest.display()); }
                    }
                    Err(e) if e.is_cancelled() => return Err(e),
                    Err(e) => {
                        let mut c = file_context(dup);
                        c.extend(context.as_object().cloned().unwrap_or_default());
                        let issue = record_failure_with(LOGGER, &dup.path, STAGE_MOVE, &e, "", Value::Object(c));
                        r.failed(STAGE_MOVE, "失敗", issue);
                    }
                }
            }
        }
        Ok(())
    }

    /// 「重複」フォルダへ移し、移した先を返す（すでにその中なら動かさず、元の場所を返す）
    fn move_one(&self, dup: &PhotoFile, group: &DuplicateGroup, cancel: Option<&Cancel>) -> Result<PathBuf> {
        confirm(dup, &group.sha256, cancel, "重複写真の内容が変わっています")?;
        let parent = dup.path.parent().unwrap_or(Path::new(""));
        if py::name(parent) == self.settings.duplicate_folder_name { return Ok(dup.path.clone()); }
        let dir = parent.join(&self.settings.duplicate_folder_name);
        make_dir(&dir, false)?;
        let dest = unique_path(&dir.join(dup.name()));
        safe_move(&dup.path, &dest)?;
        if !dest.exists() || std::fs::metadata(&dest).map_err(|e| PcError::os(&e, &dest))?.len() != dup.size {
            return Err(PcError::new(Kind::FileChanged, format!("移動後のファイルを確認できません: {}", dest.display())));
        }
        Ok(dest)
    }

    fn clean_metadata(&self, analysis: &AnalysisResult, options: &ProcessOptions, output_dir: &Path, r: &mut ProcessResult,
        cancel: Option<&Cancel>, progress: Progress) -> Result<()> {
        let targets = analysis.kept_files(options.organize_duplicates);
        let total = targets.len() as u64;
        let action = if options.remove_exif { "EXIF 削除" } else { "GPS 削除" };
        for (i, photo) in (0u64..).zip(targets) {
            check(cancel)?;
            progress("clean", i, total, &counted(photo, i, total));
            note_activity(&format!("{action}: {}", photo.path.display()));
            match self.clean_one(photo, options, output_dir, r) {
                Ok((dest, detail)) => {
                    plog!(Level::Debug, LOGGER, "{}: {} -> {}（{}）", action, photo.path.display(), dest.display(), detail);
                    r.records.push(ActionRecord::done(action, "成功", &photo.path, &dest, "", detail));
                }
                Err(e) => {
                    let mut c = file_context(photo);
                    c.insert("output_dir".into(), json!(py::disp(output_dir)));
                    c.insert("info".into(), analysis.infos.get(&photo.path).map_or(Value::Null, info_event));
                    let issue = record_failure_with(LOGGER, &photo.path, action, &e, "", Value::Object(c));
                    r.failed(action, "失敗", issue);
                }
            }
        }
        Ok(())
    }

    fn clean_one(&self, photo: &PhotoFile, options: &ProcessOptions, output_dir: &Path, r: &mut ProcessResult) -> Result<(PathBuf, String)> {
        ensure_unchanged(&photo.path, photo.size, photo.mtime)?;
        let data = read_bytes(&photo.path)?;
        if data.len() as u64 != photo.size {
            return Err(PcError::new(Kind::FileChanged, "読み込み中にファイルが変更されました。もう一度読み込んでください"));
        }
        ensure_unchanged(&photo.path, photo.size, photo.mtime)?; // 読んでいる間に書き換えられていないか
        let cleaned = clean_bytes(&data, options.remove_gps, options.remove_exif)?;
        r.gps_found += cleaned.before.has_gps as usize;
        let dest = unique_path(&output_dir.join(photo.relative_path()));
        make_dir(dest.parent().unwrap_or(output_dir), true)?;
        let times = std::fs::metadata(&photo.path).and_then(|m| Ok((epoch(m.accessed()?), epoch(m.modified()?)))).map_err(|e| PcError::os(&e, &photo.path))?;
        (self.write)(&dest, &cleaned.data, None, Some(times))?;
        r.saved += 1;
        r.gps_removed += cleaned.gps_removed as usize;
        r.exif_removed += cleaned.exif_removed as usize;
        let mut detail = vec![];
        if cleaned.gps_removed { detail.push(format!("GPS 削除（{}）", cleaned.before.gps_places.join("・"))); }
        if cleaned.exif_removed { detail.push("EXIF 削除".into()); }
        if !cleaned.changed { detail.push("削除する情報なし（そのままコピー）".into()); }
        Ok((dest, detail.join(" / ")))
    }
}

fn counted(photo: &PhotoFile, i: u64, total: u64) -> String { format!("{}（{}／{}枚）", photo.name(), py::comma(i + 1), py::comma(total)) }

/// 読み込みのときから変わっていないか、中身（SHA-256）まで確かめる
fn confirm(p: &PhotoFile, sha256: &str, cancel: Option<&Cancel>, message: &str) -> Result<()> {
    ensure_unchanged(&p.path, p.size, p.mtime)?;
    if sha256_file(&p.path, cancel, CHUNK_SIZE)? != sha256 { return Err(PcError::new(Kind::FileChanged, message)); }
    Ok(())
}

/// `Path.mkdir(parents=…, exist_ok=True)`。親を作るところで失敗したら「元の失敗」もつなぐ（なぜなぜの連鎖が前の版と同じになるように）
fn make_dir(dir: &Path, parents: bool) -> Result<()> {
    let Err(e) = std::fs::create_dir(dir) else { return Ok(()) };
    let err = PcError::os(&e, dir);
    if err.is_not_found() {
        let Some(parent) = dir.parent().filter(|p| parents && !p.as_os_str().is_empty()) else { return Err(err) };
        return make_dir(parent, true).and_then(|_| make_dir(dir, false)).map_err(|mut inner| {
            let mut last = &mut inner;
            while last.cause.is_some() { last = last.cause.as_deref_mut().unwrap(); }
            last.cause = Some(Box::new(err));
            inner
        });
    }
    if dir.is_dir() { Ok(()) } else { Err(err) }
}

fn file_context(photo: &PhotoFile) -> serde_json::Map<String, Value> {
    let at = DateTime::from_timestamp_micros((photo.mtime * 1e6).round_ties_even() as i64).map(|t| iso_s(t.with_timezone(&Local))).unwrap_or_default();
    json!({"size": photo.size, "mtime": at, "source_root": py::disp(&photo.source_root)}).as_object().cloned().unwrap_or_default()
}

fn info_event(i: &MetadataInfo) -> Value {
    json!({"format": i.format, "width": i.width, "height": i.height, "has_gps": i.has_gps, "gps_places": i.gps_places,
        "has_exif": i.has_exif, "orientation": i.orientation, "warnings": i.warnings})
}

fn save_reports(r: &mut ProcessResult, dir: &Path) -> Result<()> {
    r.report_path = Some(write_report(r, dir)?);
    if r.error_count() > 0 { r.why_sheet_path = Some(write_why_sheet(&r.issues, dir, &r.run_id)?); }
    Ok(())
}

/// 処理内容を CSV（Excel で開ける UTF-8 BOM 付き）で保存する。
pub fn write_report(r: &ProcessResult, report_dir: &Path) -> Result<PathBuf> {
    let mut text = py::csv_row(&["実行ID", "処理", "結果", "エラーコード", "元ファイル", "移動先・保存先", "SHA-256", "詳細"]);
    for a in &r.records {
        text += &py::csv_row(&[&r.run_id, &a.action, &a.result, &a.code, &a.source, &a.destination, &a.sha256, &a.detail]);
    }
    let recorded: HashSet<(&str, &str)> = r.records.iter().map(|a| (&*a.source, &*a.action)).collect();
    for i in r.issues.iter().filter(|i| !recorded.contains(&(&*i.path, &*i.stage))) {
        let number = if i.event_id.is_empty() { String::new() } else { format!("（番号 {}）", i.event_id) };
        let run = if i.run_id.is_empty() { &r.run_id } else { &i.run_id };
        text += &py::csv_row(&[run, &i.stage, &i.level, &i.code, &i.path, "", "", &format!("{}{number}", i.message)]);
    }
    diagnostics::write_report(report_dir, log_names::REPORT_PROCESS, &text)
}

pub fn required_space(analysis: &AnalysisResult, options: &ProcessOptions) -> u64 {
    if !options.clean_metadata() { return 0; }
    analysis.kept_files(options.organize_duplicates).iter().map(|f| f.size).sum()
}

/// 保存先のドライブの空き容量（まだ無いフォルダなら、ある所まで上へたどる）
pub fn free_space(path: &Path) -> Option<u64> {
    let mut probe = pure(path);
    while !probe.exists() {
        let parent = pure(probe.parent().unwrap_or(&probe));
        if parent == probe { break; }
        probe = parent;
    }
    disk_free(&probe)
}

#[cfg(windows)]
fn disk_free(path: &Path) -> Option<u64> {
    use std::os::windows::ffi::OsStrExt;
    #[link(name = "kernel32")]
    extern "system" { fn GetDiskFreeSpaceExW(dir: *const u16, available: *mut u64, total: *mut u64, free: *mut u64) -> i32; }
    let get = |p: &Path| {
        let name: Vec<u16> = p.as_os_str().encode_wide().chain([0]).collect();
        let (mut total, mut free) = (0, 0);
        (unsafe { GetDiskFreeSpaceExW(name.as_ptr(), std::ptr::null_mut(), &mut total, &mut free) } != 0).then_some(free)
    };
    // ファイルを渡されたら、その親のフォルダで（os._getdiskusage と同じ）
    get(path).or_else(|| if path.is_file() { get(path.parent()?) } else { None })
}

#[cfg(target_os = "linux")]
fn disk_free(path: &Path) -> Option<u64> {
    use std::os::unix::ffi::OsStrExt;
    extern "C" { fn statvfs(path: *const std::ffi::c_char, buf: *mut u64) -> i32; }
    let name = std::ffi::CString::new(path.as_os_str().as_bytes()).ok()?;
    let mut buf = [0u64; 32]; // struct statvfs（64 ビット）：f_bsize, f_frsize, f_blocks, f_bfree, f_bavail, …
    (unsafe { statvfs(name.as_ptr(), buf.as_mut_ptr()) } == 0).then(|| buf[4] * buf[1])
}

#[cfg(not(any(windows, target_os = "linux")))]
fn disk_free(_: &Path) -> Option<u64> { None }

#[cfg(test)]
mod tests {
    use super::*;
    use pc_base::errors::{errno, OsInfo};
    use std::sync::atomic::{AtomicBool, Ordering};

    /// 1 回目だけ「空き容量が無い」
    fn flaky(dest: &Path, data: &[u8], sha: Option<&str>, times: Option<(f64, f64)>) -> Result<()> {
        static DONE: AtomicBool = AtomicBool::new(false);
        if !DONE.swap(true, Ordering::SeqCst) {
            return Err(PcError::os_raw(OsInfo { errno: Some(errno::ENOSPC), strerror: "No space left on device".into(), ..Default::default() }));
        }
        write_new_file(dest, data, sha, times)
    }

    #[test]
    fn disk_full_continues() {
        let dir = std::env::temp_dir().join(format!("pc-photo-full-{}", std::process::id()));
        std::fs::create_dir_all(dir.join("in")).unwrap();
        for f in ["heic_full", "jpeg_gps", "png_plain"] {
            std::fs::copy(format!("{}/tests/golden/fixtures/{f}", env!("CARGO_MANIFEST_DIR")), dir.join("in").join(format!("{f}.jpg"))).unwrap();
        }
        let p = PhotoProcessor { write: flaky, ..PhotoProcessor::new(Settings::default()) };
        let a = p.analyze(&[dir.join("in")], false, None, &mut |_, _, _, _| {}).unwrap();
        let o = ProcessOptions { output_dir: Some(dir.join("out")), ..Default::default() };
        let r = p.process(&a, &o, None, &mut |_, _, _, _| {}, None).unwrap();
        assert_eq!(r.saved, 2);
        assert!(r.issues.iter().any(|i| i.message.contains("空き容量")));
        std::fs::remove_dir_all(&dir).unwrap();
    }
}
