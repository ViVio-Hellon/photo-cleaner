//! 処理で受け渡すデータの型。

use std::path::{Path, PathBuf};

use crate::py;

/// 処理対象の写真 1 枚。
#[derive(Debug, Clone)]
pub struct PhotoFile {
    pub path: PathBuf,
    pub size: u64,
    pub mtime: f64,
    /// 出力先で元のフォルダ構成を再現するための基準フォルダ
    pub source_root: PathBuf,
    /// 見つけた順番（代表写真選びで「先に検出したもの」を優先するため）
    pub index: usize,
}

impl PhotoFile {
    pub fn name(&self) -> String { py::name(&self.path) }
    pub fn relative_path(&self) -> PathBuf {
        self.path.strip_prefix(&self.source_root).map(Path::to_path_buf).unwrap_or_else(|_| PathBuf::from(self.name()))
    }
}

pub const ERROR: &str = "エラー";
pub const WARNING: &str = "警告";
pub const SKIPPED: &str = "対象外";

/// エラー一覧に表示する 1 件。
#[derive(Debug, Clone, Default)]
pub struct FileIssue {
    pub path: String,
    pub stage: String,
    pub message: String,
    pub level: String,
    pub code: String,
    pub whys: Vec<String>,
    pub remedy: String,
    pub exception: String,
    pub run_id: String,
    pub time: String,
    pub symptom: String,
    pub event_id: String,
}

impl FileIssue {
    pub fn is_error(&self) -> bool { self.level == ERROR }
    /// 画面のエラーに添える番号
    pub fn number_text(&self) -> String {
        if self.event_id.is_empty() { String::new() } else {
            format!("番号：{}（メニューの「エラーの記録（なぜなぜ）」で探せます）", self.event_id)
        }
    }
    pub fn to_json(&self) -> serde_json::Value {
        serde_json::json!({"path": self.path, "stage": self.stage, "message": self.message, "level": self.level,
            "code": self.code, "whys": self.whys, "remedy": self.remedy, "exception": self.exception,
            "run_id": self.run_id, "time": self.time, "symptom": self.symptom, "event_id": self.event_id,
            "number_text": self.number_text()})
    }
}
