//! エラーの後追い（なぜなぜ分析）のための診断。
//!
//! エラーを、コード（E101 など）・現象・なぜ1〜5・対処の目安・技術情報にまとめる。
//! なぜ 1〜5 のうち埋まらない分は、人が記入する欄として空けておく。

use std::path::{Path, PathBuf};

use chrono::Local;
use serde_json::{json, Value};

use crate::errors::{errno, Kind, PcError, Result};
use crate::event_rules::{iso_s, s, KIND_ERROR, KIND_WARN};
use crate::file_utils::{describe_error, unique_path, WIN_ACCESS_DENIED, WIN_DISK_FULL, WIN_NOT_SAME_DEVICE, WIN_PATH_TOO_LONG, WIN_SHARING};
use crate::log::{self, Extra, Level};
use crate::models::{FileIssue, ERROR, SKIPPED, WARNING};
use crate::{event_log, log_names, plog, py};

pub const MAX_WHYS: usize = 5;

pub const W_EXTENSION_MISMATCH: &str = "W301"; // 拡張子と中身の形式が違う
pub const W_METADATA_PARTIAL: &str = "W302"; // メタデータの一部を読めない
pub const W_EMPTY_FILE: &str = "W303"; // 0 バイトのファイル
pub const W_NOT_AN_IMAGE: &str = "W304"; // 拡張子は画像だが、中身が画像ではない
pub const W_NOT_AUDIO: &str = "W305"; // 拡張子は音声だが、中身が音声ではない
pub const S_UNSUPPORTED: &str = "S001"; // 対象外の形式
pub const S_APPLEDOUBLE: &str = "S002"; // macOS の付随ファイル
pub const S_PARTIAL: &str = "S003"; // このツールの書きかけの一時ファイル

type Entry = (&'static str, &'static str, &'static [&'static str], &'static str);
/// (コード, 見出し, よくある原因, 対処の目安)
pub const CATALOG: &[Entry] = &[
    ("E101", "ファイルが他のアプリで使用中", &["写真アプリ・画像ビューア・OneDrive などの同期ソフト・ウイルス対策ソフトがファイルを開いていた"], "開いているアプリや同期を止めてから、もう一度処理してください。"),
    ("E102", "アクセス権限がない", &["読み取り専用のファイル・フォルダ、または管理者権限が必要な場所だった", "ネットワークドライブや外付けドライブの書き込みが禁止されていた"], "ファイルのプロパティで読み取り専用を外すか、書き込める場所で処理してください。"),
    ("E103", "ファイル・フォルダが見つからない", &["読み込みの後に、ファイルが移動・削除・名前変更された", "外付けドライブやネットワークが切断された"], "ファイルの場所を確認して、もう一度読み込んでください。"),
    ("E104", "保存先の空き容量が不足", &["保存先ドライブの空き容量が、写真のコピーに必要な量より少なかった"], "不要なファイルを削除するか、空き容量の多いドライブを出力先にしてください。"),
    ("E105", "同名のファイルが既にある", &["移動先・保存先に同じ名前のファイルが、処理の直前に作られた"], "上書きを避けて中止しています。もう一度処理すると、別の名前で保存します。"),
    ("E106", "ファイルのパスが長すぎる", &["フォルダの階層が深い、またはファイル名が長く、Windows のパスの長さの上限を超えた"], "写真を浅い階層のフォルダへ移すか、ファイル名を短くしてください。"),
    ("E107", "別のドライブへは移動できない", &["「重複」フォルダが別のドライブを指していた（ジャンクションなど）"], "「重複」フォルダを通常のフォルダにしてください。"),
    ("E199", "ファイル操作に失敗", &["ディスクやネットワークの一時的な不調", "セキュリティソフトによる妨害"], "技術情報の OS のエラー番号を確認してください。"),
    ("E201", "読み込み後にファイルが変更された", &["読み込みから処理開始までの間に、他のアプリや同期ソフトが写真を書き換えた"], "「再読み込み」してから処理し直してください。"),
    ("E301", "対応していない形式", &["拡張子は写真だが、中身が JPEG / HEIC / PNG ではなかった", "HEIF の連続画像など、対象外の種類だった"], "このファイルは対象外です。必要なら別のソフトで変換してください。"),
    ("E302", "画像が壊れている可能性", &["コピーや転送の途中で切れた", "保存したソフトが規格外の書き方をしていた", "ディスクの不良"], "元の場所（iPhone など）からもう一度コピーしてください。"),
    ("E303", "メタデータを安全に書き換えられない", &["中身を確認できないメタデータ（壊れた埋め込み画像など）が含まれていた"], "写真は変更していません。このファイルの GPS は別の方法で確認してください。"),
    ("E304", "処理後の検証に失敗", &["書き換え後の確認で、GPS が残っている・GPS 以外の情報が変わる、などを見つけた"], "写真は保存していません。ファイルの構造が特殊な可能性があります。ログを添えて相談してください。"),
    ("E401", "この PC では変換できない", &["その形式を読み書きする Windows の機能（コーデック）が入っていない", "Windows 以外の環境で、Windows の機能が必要な形式を指定した"], "HEIC は「HEIF 画像拡張機能」、WebP は「WebP 画像拡張機能」を Microsoft Store から入れてください。"),
    ("E402", "画像を読み込めない（変換）", &["画像が壊れている", "対応していない種類（アニメーション・特殊な色形式など）"], "別の画像で試すか、元の画像を開けるか確認してください。"),
    ("E403", "画像を書き出せない（変換）", &["指定したサイズや形式で保存できなかった"], "サイズや形式を変えて試してください。"),
    ("E404", "画像が大きすぎる", &["変換に必要なメモリが多すぎる大きさだった"], "小さいサイズを指定してください。"),
    ("E501", "この PC では、この音声を扱えない", &["その形式を読み書きする Windows の機能（コーデック）が入っていない", "Windows の N エディションで、メディア機能パックが入っていない", "Windows 以外の環境で、WAV 以外の音声を指定した"], "WAV で保存するか、Windows の「メディア機能パック」を入れてください（N エディションの場合）。"),
    ("E502", "音声を読み込めない", &["音声が壊れている・途中で切れている", "対応していない種類（DRM で保護された音楽など）"], "その音声が音楽アプリなどで再生できるか確かめてください。"),
    ("E503", "音声を書き出せない", &["保存の形式が、その音声の周波数・チャンネル数に対応していない", "書き出したファイルを開き直したら、長さが合わなかった"], "保存の形式を WAV にして試してください。"),
    ("E901", "メモリ不足", &["大きな画像を扱ったため、メモリが足りなくなった", "他のアプリがメモリを多く使っていた"], "他のアプリを閉じてから、もう一度処理してください。"),
    ("E999", "予期しないエラー", &["プログラムの不具合の可能性が高い"], "ログフォルダ（photocleaner）の photocleaner_PC名_日付.log と photocleaner_記録_PC名_日付.jsonl を添えて報告してください。"),
];

fn entry(code: &str) -> Option<&'static Entry> { CATALOG.iter().find(|e| e.0 == code) }
fn title(code: &str) -> &'static str { entry(code).map(|e| e.1).unwrap_or("") }

/// エラーコードに分類する。
pub fn classify(e: &PcError) -> &'static str {
    match &e.kind {
        Kind::AudioCodecUnavailable => "E501",
        Kind::AudioDecode | Kind::Audio => "E502",
        Kind::AudioEncode => "E503",
        Kind::CodecUnavailable => "E401",
        Kind::ImageDecode => "E402",
        Kind::ImageTooLarge => "E404",
        Kind::Conversion | Kind::Wic => "E403",
        Kind::FileChanged => "E201",
        Kind::Unsupported => "E301",
        Kind::Corrupt | Kind::PhotoCleaner => "E302",
        Kind::MetadataWrite => "E303",
        Kind::Verification => "E304",
        Kind::Memory => "E901",
        Kind::Os(i) => {
            let w = i.winerror.unwrap_or(-1);
            if WIN_SHARING.contains(&w) { "E101" }
            else if w == WIN_DISK_FULL || i.errno == Some(errno::ENOSPC) { "E104" }
            else if w == WIN_NOT_SAME_DEVICE || i.errno == Some(errno::EXDEV) { "E107" }
            else if w == WIN_PATH_TOO_LONG || i.errno == Some(errno::ENAMETOOLONG) { "E106" }
            else if e.is_exists() { "E105" }
            else if e.is_not_found() { "E103" }
            else if e.is_permission() || w == WIN_ACCESS_DENIED { "E102" }
            else { "E199" }
        }
        _ => "E999",
    }
}

fn os_detail(e: &PcError) -> String {
    let Some(i) = e.os_info() else { return String::new() };
    let mut p = vec![];
    if let Some(w) = i.winerror { p.push(format!("WinError {w}")); }
    if let Some(n) = i.errno { p.push(format!("errno {n}")); }
    if !i.strerror.is_empty() { p.push(i.strerror.clone()); }
    if p.is_empty() { String::new() } else { format!("（{}）", p.join("・")) }
}

pub struct Diagnosis {
    pub code: &'static str, pub title: &'static str, pub message: String, pub whys: Vec<String>,
    pub remedy: &'static str, pub exception: String, pub technical: Value,
}

pub fn diagnose(e: &PcError) -> Diagnosis {
    let code = classify(e);
    let &(_, title, causes, remedy) = entry(code).unwrap_or_else(|| entry("E999").unwrap());
    let chain = e.chain();
    let mut whys: Vec<String> = vec![];
    for x in &chain {
        let t = describe_error(x) + &os_detail(x);
        if !whys.contains(&t) { whys.push(t); }
    }
    whys.extend(causes.iter().map(|c| format!("（考えられる原因）{c}")));
    whys.truncate(MAX_WHYS);
    let (module, name) = e.py_type();
    let mut technical = json!({"type": format!("{module}.{name}"), "text": e.message,
        "chain": chain.iter().map(|x| format!("{}: {x}", x.type_name())).collect::<Vec<_>>(), "traceback": e.trace()});
    if let Some(i) = e.os_info() {
        let t = technical.as_object_mut().unwrap();
        for (k, v) in [("errno", json!(i.errno)), ("winerror", json!(i.winerror)), ("strerror", json!(i.strerror)), ("filename", json!(i.filename)), ("filename2", Value::Null)] {
            t.insert(k.into(), v);
        }
    }
    Diagnosis { code, title, message: describe_error(e), whys, remedy, exception: format!("{name}: {e}"), technical }
}

/// 1 件の失敗を、ログ（なぜなぜ分析用の詳細つき）に残し、エラー一覧の 1 行を返す。
pub fn record_failure(logger: &str, path: &Path, stage: &str, e: &PcError) -> FileIssue {
    record_failure_with(logger, path, stage, e, "", json!({}))
}

#[track_caller]
pub fn record_failure_with(logger: &str, path: &Path, stage: &str, e: &PcError, symptom: &str, context: Value) -> FileIssue {
    let d = diagnose(e);
    let path = py::disp(path);
    let (message, whys) = if symptom.is_empty() { (d.message.clone(), d.whys.clone()) } else {
        let mut w = vec![d.message.clone()];
        w.extend(d.whys.iter().filter(|x| **x != d.message).cloned());
        w.truncate(MAX_WHYS);
        (format!("{symptom}（{}）", d.message), w)
    };
    let mut issue = FileIssue { path: path.clone(), stage: stage.into(), message, level: ERROR.into(), code: d.code.into(), whys,
        remedy: d.remedy.into(), exception: d.exception.clone(), run_id: log::current_run_id(), time: iso_s(Local::now()),
        symptom: format!("{stage}に失敗{}", if symptom.is_empty() { String::new() } else { format!("（{symptom}）") }), event_id: String::new() };
    // 出来事として残し（番号を付ける）、画面・ログ・CSV に同じ番号を出す
    issue.event_id = event(&issue, Some(e), logger, d.title);
    let ev = json!({"type": "file_failed", "stage": stage, "path": path, "symptom": issue.symptom, "code": d.code, "title": d.title,
        "message": d.message, "whys": issue.whys, "remedy": d.remedy, "exception": d.exception, "technical": d.technical, "context": context});
    log::write(Level::Error, logger, "失敗", &format!("[{}] {stage}に失敗: {path} — {} ／ なぜ: {} ／ 番号 {}", d.code, issue.message, issue.whys.join(" → "), issue.event_id),
        Extra { event: ev.as_object().cloned(), event_id: issue.event_id.clone(), traceback: (d.code == "E999").then(|| e.trace()) }, &e.place());
    issue
}

fn event(i: &FileIssue, e: Option<&PcError>, logger: &str, t: &str) -> String {
    let label = if i.symptom.is_empty() { &i.stage } else { &i.symptom };
    let r = event_log::failure(&i.message, e, if i.is_error() { KIND_ERROR } else { KIND_WARN }, event_log::fields(&[
        ("label", json!(label)), ("code", json!(i.code)), ("title", json!(if t.is_empty() { title(&i.code) } else { t })), ("stage", json!(i.stage)),
        ("path", json!(i.path)), ("whys", json!(i.whys)), ("remedy", json!(i.remedy)), ("logger", json!(logger))]));
    s(&r, "id")
}

/// 警告・対象外を記録する（対象外は「詳細」ログのときだけ書く。出来事にもしない）。
pub fn record_notice(logger: &str, path: &Path, stage: &str, message: &str, level: &str, code: &str) -> FileIssue {
    let mut issue = FileIssue { path: py::disp(path), stage: stage.into(), message: message.into(), level: level.into(), code: code.into(),
        run_id: log::current_run_id(), time: iso_s(Local::now()), ..Default::default() };
    if level != SKIPPED { issue.event_id = event(&issue, None, logger, ""); }
    let lv = if level == SKIPPED { Level::Debug } else if level == WARNING { Level::Warning } else { Level::Error };
    log::write(lv, logger, "知らせ", &format!("[{code}] {stage}: {} — {message}", issue.path), Extra {
        event: json!({"type": "file_notice", "stage": stage, "path": issue.path, "code": code, "level": level, "message": message}).as_object().cloned(),
        event_id: issue.event_id.clone(), traceback: None }, "");
    issue
}

const WHY_SHEET_COLUMNS: [&str; 18] = ["No", "番号", "発生日時", "実行ID", "段階", "ファイル", "エラーコード", "分類", "現象",
    "なぜ1", "なぜ2", "なぜ3", "なぜ4", "なぜ5", "対処の目安", "真の原因（記入）", "再発防止策（記入）", "技術情報"];

/// エラーを「なぜなぜ分析シート」（Excel で開ける CSV）に書き出す。
pub fn write_why_sheet(issues: &[FileIssue], folder: &Path, run_id: &str) -> Result<PathBuf> {
    let mut text = py::csv_row(&WHY_SHEET_COLUMNS);
    let errors: Vec<&FileIssue> = issues.iter().filter(|i| i.is_error()).collect();
    for (n, i) in errors.iter().enumerate() {
        let mut w = i.whys.clone();
        w.resize(MAX_WHYS, String::new());
        let run = if i.run_id.is_empty() { run_id } else { &i.run_id };
        let symptom = if i.symptom.is_empty() { format!("{}に失敗", i.stage) } else { i.symptom.clone() };
        let mut row: Vec<String> = [&(n + 1).to_string(), i.event_id.as_str(), &i.time, run, &i.stage, &i.path, &i.code, title(&i.code), &symptom].map(String::from).to_vec();
        row.extend(w);
        row.extend([i.remedy.clone(), String::new(), String::new(), i.exception.clone()]);
        text.push_str(&py::csv_row(&row));
    }
    let path = write_report(folder, log_names::REPORT_WHY, &text)?;
    plog!(Level::Info, "core.diagnostics", "なぜなぜ分析シートを保存しました: {}（{} 件）", path.display(), errors.len());
    Ok(path)
}

/// 結果の CSV（BOM 付き UTF-8）を「photocleaner_種類_日時_PC名.csv」で保存する。
pub fn write_report(folder: &Path, kind: &str, text: &str) -> Result<PathBuf> {
    std::fs::create_dir_all(folder).map_err(|e| PcError::os(&e, folder))?;
    let path = unique_path(&folder.join(log_names::report_file(kind, Local::now(), &log::terminal_tag())));
    std::fs::write(&path, format!("\u{feff}{text}")).map_err(|e| PcError::open(&e, &path))?;
    Ok(path)
}
