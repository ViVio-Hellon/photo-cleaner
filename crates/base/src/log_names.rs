//! ログの置き場所と名前の決まり（日報複合ツール all-tools に合わせる）。
//!
//! 【置き場所】<ログの出力パス>\photocleaner\ の中（出力パスの直下には置かない）。
//!     決めていない・届かないときは、この PC の中の logs\photocleaner\ に同じ形で書く。
//! 【名前】必ず「photocleaner_」で始め、種類・日付（日時）・PC の名前を入れる。
//! 【前の場所・前の名前】移さない・消さない・もう書かない。画面で読む・古いものを片付けるときは自分のものを読む。
//!     出来事_*・なぜなぜ_* は日報の前の形と同じ名前なので、1 件ずつ見分けて読み、片付けでは消さない。
//! 【ほかのツール】nippou\ などのフォルダ・ファイルは読まない・消さない（下のフォルダへは入らない）。

use std::path::{Path, PathBuf};

use chrono::{DateTime, Local, NaiveDate};
use regex::Regex;

use crate::py;

pub const TOOL_ID: &str = "photocleaner";
pub const EXPORT_DIR: &str = "書き出し";
pub const REPORT_PROCESS: &str = "処理結果";
pub const REPORT_CONVERT: &str = "変換結果";
pub const REPORT_AUDIO: &str = "音声加工結果";
pub const REPORT_WHY: &str = "なぜなぜ分析";
pub const REPORT_EVENTS: &str = "エラーの記録";
const REPORTS: &str = "処理結果|変換結果|音声加工結果|なぜなぜ分析";
/// 前の名前で書いていた頃の、このツールの版（日報の前の形は 4.x）
pub const LEGACY_VERSIONS: [&str; 1] = ["0.1.0"];

pub const EVENT_PREFIX: &str = "photocleaner_出来事_";
pub const NOTE_PREFIX: &str = "photocleaner_なぜなぜ_";
pub const LEGACY_EVENT_PREFIX: &str = "出来事_";
pub const LEGACY_NOTE_PREFIX: &str = "なぜなぜ_";

/// 出力パスの中の、このツールのフォルダ。すでにこのツールのフォルダを指していれば、そのまま。
pub fn tool_dir(base: &Path) -> PathBuf {
    if py::name(base).to_lowercase() == TOOL_ID { base.to_path_buf() } else { base.join(TOOL_ID) }
}

pub fn log_file(day: NaiveDate, tag: &str) -> String { format!("photocleaner_{tag}_{}.log", day.format("%Y%m%d")) }
pub fn record_file(day: NaiveDate, tag: &str) -> String { format!("photocleaner_記録_{tag}_{}.jsonl", day.format("%Y%m%d")) }
pub fn event_file(day: NaiveDate, tag: &str) -> String { format!("{EVENT_PREFIX}{}_{tag}.jsonl", day.format("%Y-%m-%d")) }
pub fn note_file(tag: &str) -> String { format!("{NOTE_PREFIX}{tag}.jsonl") }
pub fn report_file(kind: &str, when: DateTime<Local>, tag: &str) -> String {
    format!("photocleaner_{kind}_{}_{tag}.csv", when.format("%Y%m%d_%H%M%S"))
}
pub fn crash_file(tag: &str) -> String { format!("photocleaner_異常終了_{tag}.log") }
pub fn running_file(tag: &str) -> String { format!("photocleaner_起動中_{tag}.json") }
pub fn startup_failed_file(tag: &str) -> String { format!("photocleaner_起動できなかった_{tag}.log") }

fn full(pattern: &str, name: &str) -> bool { Regex::new(&format!("^(?:{pattern})$")).unwrap().is_match(name) }

/// このツールが、この PC で、いまの名前で作ったログ・CSV か（出来事は event_log が日付で片付ける）。
pub fn is_own_file(name: &str, tag: &str) -> bool {
    let t = regex::escape(tag);
    full(&format!(r"photocleaner_{t}_\d{{8}}\.log|photocleaner_記録_{t}_\d{{8}}\.jsonl|photocleaner_(?:{REPORTS})_\d{{8}}_\d{{6}}_{t}(?:_\d+)?\.csv"), name)
}

/// 前の名前で作った、このツールの、この PC のログ・CSV か。
/// PC の名前が入る前の名前は、どの PC が書いたか分からないので、この PC の中のフォルダのときだけ自分のものとみなす。
pub fn is_own_legacy_file(name: &str, tag: &str, this_pc_only: bool) -> bool {
    let t = regex::escape(tag);
    full(&format!(r"photo_cleaner_\d{{8}}_{t}\.(?:log|jsonl)|(?:{REPORTS})_\d{{8}}_\d{{6}}_{t}(?:_\d+)?\.csv"), name)
        || (this_pc_only && full(&format!(r"photo_cleaner_\d{{8}}\.(?:log|jsonl)|(?:{REPORTS})_\d{{8}}_\d{{6}}(?:_\d+)?\.csv"), name))
}

/// 出来事のファイル名の日付（いまの名前・前の名前）。合わなければ None。
pub fn event_file_day(name: &str, legacy: bool) -> Option<NaiveDate> {
    let rest = name.strip_prefix(if legacy { LEGACY_EVENT_PREFIX } else { EVENT_PREFIX })?.strip_suffix(".jsonl")?;
    if rest.len() < 12 || !rest.is_char_boundary(10) || rest.as_bytes()[10] != b'_' {
        return None;
    }
    NaiveDate::parse_from_str(&rest[..10], "%Y-%m-%d").ok()
}
