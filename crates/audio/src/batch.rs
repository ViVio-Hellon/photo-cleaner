//! ファイル・フォルダから音声を集め、まとめて加工する（effects）。
//!
//! フォルダは中身を 1 つずつ調べる（拡張子だけで決めず、ファイルの先頭を読んで本当に音声かを確かめる）。
//! 1 ファイルの失敗で全体を止めず、エラーはログ・CSV・なぜなぜ分析シート・エラーの記録（番号つき）に残す。

use std::cell::Cell;
use std::collections::HashSet;
use std::path::{Component, Path, PathBuf};
use std::time::{Duration, Instant};

use chrono::{DateTime, Local};
use pc_base::diagnostics::{self, record_failure, record_failure_with, record_notice, write_why_sheet, S_APPLEDOUBLE, S_PARTIAL, S_UNSUPPORTED, W_NOT_AUDIO};
use pc_base::errors::{errno, Cancel, PcError, Result};
use pc_base::file_utils::read_head;
use pc_base::log::{note_activity, Level};
use pc_base::models::{FileIssue, SKIPPED, WARNING};
use pc_base::{log_names, plog_event, py};
use serde_json::json;

use crate::boost::{self, AudioInfo};
use crate::effects::{self as fx, Effects, Output};
use crate::pynum::{self, fixed, max, min, signed};

const LOGGER: &str = "core.audio.batch";
pub const OUTPUT_PREFIX: &str = "PhotoCleaner_音声加工";
pub const EXCLUDED_PREFIXES: [&str; 2] = [OUTPUT_PREFIX, "PhotoCleaner_音量アップ"];
pub const STAGE_COLLECT: &str = "音声の加工（音声を探す）";
pub const STAGE: &str = "音声の加工";

/// (段階, いまの数, 全部の数, 文)
pub type Progress<'a> = Option<&'a dyn Fn(&str, f64, usize, &str)>;

#[derive(Debug, Clone)]
pub struct AudioItem {
    pub info: AudioInfo,
    /// 出力先で元のフォルダ構成を再現するための基準
    pub root: PathBuf,
}

impl AudioItem {
    pub fn path(&self) -> &Path { &self.info.path }
    pub fn relative_folder(&self) -> PathBuf {
        self.path().parent().and_then(|p| p.strip_prefix(&self.root).ok()).map(Path::to_path_buf).unwrap_or_default()
    }
}

#[derive(Debug, Clone, Default)]
pub struct Collection { pub items: Vec<AudioItem>, pub issues: Vec<FileIssue>, pub folders: usize, pub skipped: usize }

impl Collection {
    pub fn seconds(&self) -> f64 { pynum::sum(self.items.iter().map(|i| i.info.seconds)) }
}

// ---------------------------------------------------------------- 並び順（core/photo_scanner.py の natural_key）

/// `str.casefold()`
fn casefold(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for c in s.chars() {
        match c {
            'ı' | '\u{13a0}'..='\u{13f5}' => out.push(c),
            'ẞ' => out.push_str("ss"),
            '\u{13f8}'..='\u{13fd}' => out.extend(char::from_u32(c as u32 - 8)),
            '\u{ab70}'..='\u{abbf}' => out.extend(char::from_u32(c as u32 - 0x97d0)),
            c if c.is_ascii() => out.push(c.to_ascii_lowercase()),
            c => out.extend(c.to_uppercase().flat_map(char::to_lowercase)),
        }
    }
    out
}

/// `str.isdigit()` だが `int()` にできない文字（①・² など）
fn is_circled_digit(c: char) -> bool {
    matches!(c as u32, 0xb2..=0xb3 | 0xb9 | 0x1369..=0x1371 | 0x19da | 0x2070 | 0x2074..=0x2079 | 0x2080..=0x2089 | 0x2460..=0x2468
        | 0x2474..=0x247c | 0x2488..=0x2490 | 0x24ea | 0x24f5..=0x24fd | 0x24ff | 0x2776..=0x277e | 0x2780..=0x2788 | 0x278a..=0x2792
        | 0x10a40..=0x10a43 | 0x10e60..=0x10e68 | 0x11052..=0x1105a | 0x1f100..=0x1f10a)
}

/// 並べるときの部分：数（桁の数, 数字）か、文字
#[derive(PartialEq, Eq, PartialOrd, Ord, Debug)]
pub(crate) enum Part { Number(usize, String), Text(String) }

/// 「録音_2」が「録音_10」より先に来る並び順。
/// 前の版は、①・² だけの部分がある名前で ValueError になり、集めるのが止まる。その動きも同じにする。
pub(crate) fn natural_key(text: &str) -> Result<Vec<Part>> {
    let mut out = vec![];
    let mut push = |part: &str, number: bool| -> Result<()> {
        out.push(if number {
            let digits = pynum::ascii_digits(part).trim_start_matches('0').to_string();
            Part::Number(digits.len(), digits)
        } else if !part.is_empty() && part.chars().all(is_circled_digit) {
            return Err(PcError::value(format!("invalid literal for int() with base 10: {}", py::str_repr(part))));
        } else {
            Part::Text(casefold(part))
        });
        Ok(())
    };
    let mut start = 0;
    let mut in_number = false;
    for (i, c) in text.char_indices() {
        let d = pynum::digit(c).is_some();
        if d != in_number {
            push(&text[start..i], in_number)?;
            (start, in_number) = (i, d);
        }
    }
    push(&text[start..], in_number)?;
    if in_number {
        push("", false)?; // re.split は、数字で終わると最後に空の文字が付く
    }
    Ok(out)
}

// ---------------------------------------------------------------- 集める

/// `Path(p)`（「.」を取り除いた形）
fn clean(p: &Path) -> PathBuf {
    let q: PathBuf = p.components().filter(|c| *c != Component::CurDir).collect();
    if q.as_os_str().is_empty() { ".".into() } else { q }
}

/// リンクではない本物のフォルダか（`entry.is_dir(follow_symlinks=False)`。ジャンクションは Python ではフォルダ）
fn is_real_dir(entry: &std::fs::DirEntry) -> bool {
    let Ok(t) = entry.file_type() else { return false };
    #[cfg(windows)]
    {
        use std::os::windows::fs::FileTypeExt;
        use windows::Win32::Storage::FileSystem::{FindClose, FindFirstFileW, WIN32_FIND_DATAW};
        const IO_REPARSE_TAG_MOUNT_POINT: u32 = 0xA0000003;
        if t.is_symlink_dir() {
            let mut data = WIN32_FIND_DATAW::default();
            let name = windows::core::HSTRING::from(entry.path().as_os_str());
            return unsafe { FindFirstFileW(&name, &mut data) }.is_ok_and(|h| {
                let _ = unsafe { FindClose(h) };
                data.dwReserved0 == IO_REPARSE_TAG_MOUNT_POINT
            });
        }
    }
    t.is_dir()
}

struct Collector<'a> { result: Collection, seen: HashSet<String>, last: Cell<Option<Instant>>, recursive: bool, cancel: &'a Cancel, progress: Progress<'a> }

impl Collector<'_> {
    fn report(&self, folder: &Path) {
        let Some(progress) = self.progress else { return };
        if self.last.get().is_none_or(|t| t.elapsed() > Duration::from_millis(200)) {
            self.last.set(Some(Instant::now()));
            let n = self.result.items.len();
            progress("collect", n as f64, 0, &format!("音声を探しています… {}件\n{}", py::comma(n as u64), folder.display()));
        }
    }

    fn skip(&mut self, path: &Path, message: &str, code: &str) {
        self.result.issues.push(record_notice(LOGGER, path, STAGE_COLLECT, message, SKIPPED, code));
        self.result.skipped += 1;
    }

    fn add(&mut self, path: &Path, root: &Path, explicit: bool) -> Result<()> {
        if !self.seen.insert(py::path_key(path)) {
            return Ok(());
        }
        let name = py::name(path);
        if name.starts_with(".~") && name.contains(".partial") {
            // 書いている途中で止まった（強制終了・電源断など）ときに残る一時ファイル。中身は途中までなので使わない
            self.skip(path, "書きかけの一時ファイル（前に途中で止まったもの）のため対象外です。消してかまいません", S_PARTIAL);
            return Ok(());
        }
        if name.starts_with("._") {
            self.skip(path, "macOS の付随ファイルのため対象外です", S_APPLEDOUBLE);
            return Ok(());
        }
        if !boost::INPUT_EXTENSIONS.contains(&py::suffix(path).to_lowercase().as_str()) || fx::is_output_name(&py::stem(path)) {
            if explicit {
                self.skip(path, "音声ではないため対象外です", S_UNSUPPORTED);
            } else {
                self.result.skipped += 1;
            }
            return Ok(());
        }
        self.cancel.check()?;
        let info = match read_head(path, 64).map(|head| boost::detect(&head)) {
            Ok(None) => {
                self.result.issues.push(record_notice(LOGGER, path, STAGE_COLLECT, "拡張子は音声ですが、中身が音声ではないため対象外です", WARNING, W_NOT_AUDIO));
                return Ok(());
            }
            Ok(fmt) => boost::probe(path, fmt),
            Err(e) => Err(e),
        };
        match info {
            Ok(info) => {
                self.result.items.push(AudioItem { info, root: root.into() });
                self.report(path.parent().unwrap_or(path));
            }
            Err(e) => self.result.issues.push(record_failure(LOGGER, path, STAGE_COLLECT, &e)),
        }
        Ok(())
    }

    fn walk(&mut self, folder: &Path, root: &Path) -> Result<()> {
        self.cancel.check()?;
        self.report(folder);
        let entries = match std::fs::read_dir(folder).and_then(Iterator::collect::<std::io::Result<Vec<_>>>) {
            Ok(v) => v,
            Err(e) => {
                self.result.issues.push(record_failure_with(LOGGER, folder, STAGE_COLLECT, &PcError::os(&e, folder), "フォルダを開けません", json!({})));
                return Ok(());
            }
        };
        let mut keyed = entries.into_iter().map(|e| {
            let name = e.file_name().to_string_lossy().into_owned();
            Ok((natural_key(&name)?, name, e))
        }).collect::<Result<Vec<_>>>()?;
        keyed.sort_by(|a, b| a.0.cmp(&b.0));
        let mut subfolders = vec![];
        for (_, name, entry) in keyed {
            let path = entry.path();
            if is_real_dir(&entry) {
                if self.recursive && !EXCLUDED_PREFIXES.iter().any(|p| name.starts_with(p)) {
                    subfolders.push(path);
                }
            } else if path.is_file() {
                self.add(&path, root, false)?;
            }
        }
        subfolders.iter().try_for_each(|sub| self.walk(sub, root))
    }
}

/// ファイル・フォルダから、加工できる音声を集める（同じファイルは 1 回だけ）。長さも調べる。
pub fn collect_audio(sources: &[PathBuf], recursive: bool, cancel: &Cancel, progress: Progress) -> Result<Collection> {
    let mut c = Collector { result: Collection::default(), seen: HashSet::new(), last: Cell::new(None), recursive, cancel, progress };
    for source in sources {
        let source = clean(source);
        cancel.check()?;
        if source.is_dir() {
            c.result.folders += 1;
            c.walk(&source, &source)?;
        } else if source.exists() {
            let root = source.parent().map(Path::to_path_buf).unwrap_or_default();
            c.add(&source, &root, true)?;
        } else {
            let e = PcError::os_new(errno::ENOENT, "ファイル・フォルダが見つかりません", &source);
            c.result.issues.push(record_failure(LOGGER, &source, STAGE_COLLECT, &e));
        }
    }
    let r = c.result;
    plog_event!(Level::Info, LOGGER, json!({"type": "audio_collect", "sources": sources.iter().map(|s| py::disp(s)).collect::<Vec<_>>(),
        "items": r.items.len(), "skipped": r.skipped}),
        "加工する音声を探しました: {} 件（合計 {} 秒）/ フォルダ {} / 対象外 {} 件", r.items.len(), fixed(r.seconds(), 0), r.folders, r.skipped);
    Ok(r)
}

/// フォルダを含むときは、最初のフォルダの中に「PhotoCleaner_音声加工_日時」を作る。
/// ファイルだけのときは None（元の音声と同じフォルダに「名前_加工」などで保存）。
pub fn default_output_dir(sources: &[PathBuf], now: Option<DateTime<Local>>) -> Option<PathBuf> {
    let folder = sources.iter().find(|s| s.is_dir())?;
    Some(clean(folder).join(format!("{OUTPUT_PREFIX}_{}", now.unwrap_or_else(Local::now).format("%Y%m%d_%H%M%S"))))
}

// ---------------------------------------------------------------- まとめて加工

#[derive(Debug, Clone, Default)]
pub struct BatchResult {
    pub results: Vec<Output>,
    pub issues: Vec<FileIssue>,
    pub total: usize,
    pub jobs: usize,
    pub cancelled: bool,
    pub seconds: f64,
    pub output_dir: Option<PathBuf>,
    pub report_path: Option<PathBuf>,
    pub why_sheet_path: Option<PathBuf>,
}

impl BatchResult {
    pub fn error_count(&self) -> usize { self.issues.iter().filter(|i| i.is_error()).count() }
    pub fn done_jobs(&self) -> usize { self.results.iter().map(|r| &r.sources).collect::<HashSet<_>>().len() }
}

/// 音声をまとめて加工する。結合のときは全部を一覧の順に 1 つにつなぐ。
///
/// output_dir を指定したときは、元のフォルダ構成をその中に再現する（結合のときは output_dir の直下）。
/// Err になるのは、切り取りの時間が無限大で「何をしたか」を書けないときだけ（ファイルごとの失敗は issues に入る）。
pub fn process_many(items: &[AudioItem], effects: &Effects, output_dir: Option<&Path>, cancel: &Cancel, progress: Progress,
                    report_dir: Option<&Path>, run_id: &str) -> Result<BatchResult> {
    let started = Instant::now();
    let mut result = BatchResult { total: items.len(), output_dir: output_dir.map(Path::to_path_buf), ..Default::default() };
    let done = run_jobs(items, effects, output_dir, cancel, progress, &mut result);
    note_activity("待機中");
    match done {
        Err(e) if e.is_cancelled() => {
            result.cancelled = true;
            pc_base::plog!(Level::Info, LOGGER, "音声の加工を中止しました（{} / {} 件まで）", result.done_jobs() + result.error_count(), result.jobs);
        }
        r => r?,
    }
    result.seconds = started.elapsed().as_secs_f64();
    if let Some(folder) = report_dir.filter(|_| result.jobs > 1 || result.results.len() > 1) {
        let mut save = || -> Result<()> {
            result.report_path = Some(write_report(&result, folder, effects, run_id)?);
            if result.error_count() > 0 {
                result.why_sheet_path = Some(write_why_sheet(&result.issues, folder, run_id)?);
            }
            Ok(())
        };
        if let Err(e) = save() {
            if e.os_info().is_none() {
                return Err(e);
            }
            record_failure(LOGGER, folder, "音声の加工の結果の保存", &e);
        }
    }
    let (did, report) = (effects.describe()?, result.report_path.as_deref().map(py::disp).unwrap_or_default());
    plog_event!(Level::Info, LOGGER, json!({"type": "audio_batch_end", "total": result.jobs, "ok": result.done_jobs(), "errors": result.error_count(),
        "cancelled": result.cancelled, "effects": did, "report": report}),
        "まとめて音声の加工: {} 件中 成功 {} / エラー {} / {} 秒{}（{}）", result.jobs, result.done_jobs(), result.error_count(),
        fixed(result.seconds, 1), if result.cancelled { "（中止）" } else { "" }, did);
    Ok(result)
}

fn run_jobs(items: &[AudioItem], effects: &Effects, output_dir: Option<&Path>, cancel: &Cancel, progress: Progress, result: &mut BatchResult) -> Result<()> {
    let jobs: Vec<&[AudioItem]> = if effects.join && !items.is_empty() { vec![items] } else { items.chunks(1).collect() };
    let count = jobs.len();
    result.jobs = count;
    let length_of = |job: &[AudioItem]| pynum::sum(job.iter().map(|i| max(1.0, i.info.seconds)));
    let total_seconds = Some(length_of(items)).filter(|&s| s != 0.0).unwrap_or(1.0);
    let mut done_seconds = 0.0;
    for (i, job) in jobs.into_iter().enumerate() {
        let first = &job[0];
        let head = if job.len() > 1 { format!("{}件をつないでいます", py::comma(job.len() as u64)) } else {
            format!("{}（{}／{}件）", py::name(first.path()), py::comma(i as u64 + 1), py::comma(count as u64))
        };
        let length = length_of(job);
        cancel.check()?;
        let step = |part: f64, text: &str| {
            if let Some(p) = progress {
                p("audio", (done_seconds + length * min(part, 0.999)) / total_seconds * count as f64, count, &format!("{head}：{text}"));
            }
        };
        step(0.0, "読み込んでいます");
        note_activity(&format!("音声の加工: {}", first.path().display()));
        let folder = match output_dir {
            Some(d) if job.len() > 1 => d.to_path_buf(),
            Some(d) => clean(&d.join(first.relative_folder())),
            None => first.path().parent().unwrap_or(Path::new("")).to_path_buf(),
        };
        let infos: Vec<AudioInfo> = job.iter().map(|i| i.info.clone()).collect();
        match fx::process(&infos, &folder, effects, cancel, Some(&step)) {
            Ok(outputs) => result.results.extend(outputs),
            Err(e) if e.is_cancelled() => return Err(e),
            Err(e) => { // 1 ファイルの失敗で全体を止めない
                let f = &first.info;
                result.issues.push(record_failure_with(LOGGER, first.path(), STAGE, &e, "", json!({
                    "effects": effects.describe()?, "files": job.iter().map(|i| py::disp(i.path())).collect::<Vec<_>>(), "format": f.format,
                    "rate": f.rate, "channels": f.channels, "seconds": f.seconds, "output_dir": output_dir.map(py::disp).unwrap_or_default()})));
            }
        }
        done_seconds += length;
    }
    Ok(())
}

/// 結果を CSV（Excel で開ける UTF-8 BOM 付き）で保存する。
pub fn write_report(result: &BatchResult, folder: &Path, effects: &Effects, run_id: &str) -> Result<PathBuf> {
    let mut text = py::csv_row(&["実行ID", "結果", "エラーコード", "元ファイル", "保存したファイル", "加工", "長さ（秒）",
        "話し声の大きさ・前（dB）", "話し声の大きさ・後（dB）", "上げた量（dB）", "いちばん大きい所（dB）", "詳細"]);
    for r in &result.results {
        let mut source = py::disp(r.source());
        if r.sources.len() > 1 {
            source += &format!(" ほか {} 件（結合）", r.sources.len() - 1);
        }
        text += &py::csv_row(&[run_id, "成功", "", &source, &py::disp(&r.output), &r.effects, &fixed(r.seconds, 1), &fixed(r.before_db, 1),
            &fixed(r.after_db, 1), &signed(r.gain_db, 1), &fixed(r.peak_db, 1), &r.notes.join(" / ")]);
    }
    for i in &result.issues {
        let run = if i.run_id.is_empty() { run_id } else { &i.run_id };
        let number = if i.event_id.is_empty() { String::new() } else { format!("（番号 {}）", i.event_id) };
        text += &py::csv_row(&[run, &i.level, &i.code, &i.path, "", &effects.describe()?, "", "", "", "", "", &(i.message.clone() + &number)]);
    }
    diagnostics::write_report(folder, log_names::REPORT_AUDIO, &text)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn natural_order_is_the_same_as_the_previous_version() {
        let mut names = vec!["録音10.wav", "録音２.wav", "録音1.wav", "ａ.wav", "B.wav", "straße", "STRASSE1", "007", "7a", "", "12"];
        names.sort_by_key(|n| natural_key(n).unwrap());
        assert_eq!(names, ["", "007", "7a", "12", "B.wav", "straße", "STRASSE1", "ａ.wav", "録音1.wav", "録音２.wav", "録音10.wav"]);
        assert_eq!(natural_key("①").unwrap_err().message, "invalid literal for int() with base 10: '①'");
        assert!(natural_key("①会議").is_ok());
    }
}
