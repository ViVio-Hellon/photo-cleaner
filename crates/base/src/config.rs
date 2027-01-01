//! アプリ全体の設定。既定値はここに持ち、config/settings.json があれば上書きする（壊れていても既定値で起動する）。

use std::path::PathBuf;
use std::sync::Mutex;

use serde_json::{json, Map, Value};

use crate::errors::{PcError, Result};
use crate::py;

pub const APP_NAME: &str = "Photo Cleaner";
/// 連携契約 v1 のアプリ ID（変えない）
pub const APP_ID: &str = "photo-cleaner";
/// 変えたら上げる（ログ・メニューで、どの版が動いているか分かるように）
pub const APP_VERSION: &str = env!("CARGO_PKG_VERSION");
pub const LOG_LEVELS: [&str; 2] = ["標準", "詳細"];
/// ログの出力パスの前の名前（読むだけ。保存するときは log_dir にして消す）
pub const LEGACY_LOG_KEY: &str = "log_folder";

/// 設定の読み込みで見つかった問題（ログの準備ができてから記録する）
pub static LOAD_WARNINGS: Mutex<Vec<String>> = Mutex::new(Vec::new());

/// アプリのフォルダ（EXE のあるフォルダ）。試験では PHOTO_CLEANER_HOME で差し替える。
pub fn app_dir() -> PathBuf {
    if let Ok(d) = std::env::var("PHOTO_CLEANER_HOME") {
        if !d.trim().is_empty() {
            return PathBuf::from(d);
        }
    }
    std::env::current_exe().ok().and_then(|p| p.parent().map(|d| d.to_path_buf())).unwrap_or_default()
}

pub fn settings_path() -> PathBuf {
    app_dir().join("config").join("settings.json")
}

#[derive(Debug, Clone, PartialEq)]
pub struct Settings {
    pub supported_extensions: Vec<String>,
    pub duplicate_folder_name: String,
    pub output_folder_prefix: String,
    pub organize_duplicates: bool,
    pub remove_gps: bool,
    pub remove_exif: bool,
    pub include_subfolders: bool,
    pub hash_chunk_size_kb: i64,
    /// ログの出力パス。この中の photocleaner フォルダに書く。空ならこの端末の logs
    pub log_dir: String,
    pub log_level: String,
    pub log_keep_days: i64,
}

impl Default for Settings {
    fn default() -> Self {
        Settings {
            supported_extensions: [".jpg", ".jpeg", ".heic", ".heif", ".png"].map(String::from).to_vec(),
            duplicate_folder_name: "重複".into(),
            output_folder_prefix: "PhotoCleaner_出力".into(),
            organize_duplicates: true,
            remove_gps: true,
            remove_exif: false,
            include_subfolders: false,
            hash_chunk_size_kb: 1024,
            log_dir: String::new(),
            log_level: "標準".into(),
            log_keep_days: 90,
        }
    }
}

impl Settings {
    /// 小文字・「.」付きの拡張子
    pub fn extensions(&self) -> Vec<String> {
        self.supported_extensions.iter().map(|e| {
            let l = e.to_lowercase();
            if e.starts_with('.') { l } else { format!(".{l}") }
        }).collect()
    }
    pub fn to_json(&self) -> Value {
        json!({"supported_extensions": self.supported_extensions, "duplicate_folder_name": self.duplicate_folder_name,
            "output_folder_prefix": self.output_folder_prefix, "organize_duplicates": self.organize_duplicates,
            "remove_gps": self.remove_gps, "remove_exif": self.remove_exif, "include_subfolders": self.include_subfolders,
            "hash_chunk_size_kb": self.hash_chunk_size_kb, "log_dir": self.log_dir, "log_level": self.log_level,
            "log_keep_days": self.log_keep_days})
    }
}

fn strip_quotes(s: &str) -> &str { s.trim().trim_matches('"') }

pub fn load_settings() -> Settings {
    let mut warnings = Vec::new();
    let s = load_from(&settings_path(), &mut warnings);
    *LOAD_WARNINGS.lock().unwrap() = warnings;
    s
}

pub fn load_from(path: &std::path::Path, warnings: &mut Vec<String>) -> Settings {
    let mut s = Settings::default();
    if !path.exists() {
        return s;
    }
    let raw: Value = match std::fs::read_to_string(path).map_err(|e| e.to_string())
        .and_then(|t| serde_json::from_str(&t).map_err(|e| e.to_string())) {
        Ok(v) => v,
        Err(e) => {
            warnings.push(format!("settings.json を読み込めないため既定値で起動します: {e}"));
            return s;
        }
    };
    let mut values: Map<String, Value> = raw.as_object().cloned().unwrap_or_default();
    if let Some(Value::Object(o)) = values.get("default_options").cloned() {
        for (k, v) in o {
            values.insert(k, v);
        }
    }
    if !values.contains_key("log_dir") {
        if let Some(Value::String(l)) = values.get(LEGACY_LOG_KEY) {
            // 前の既定の "logs" は、この端末の logs と同じ意味
            let legacy = l.trim();
            let bare = legacy.trim_matches(['\\', '/', ' ']).to_lowercase();
            let v = if bare.is_empty() || bare == "logs" { "" } else { legacy };
            values.insert("log_dir".into(), json!(v));
        }
    }
    let mut bad = |name: &str| warnings.push(format!("settings.json の {name} の値が不正なため既定値を使います"));
    macro_rules! text { ($f:ident) => { if let Some(v) = values.get(stringify!($f)) {
        match v.as_str() { Some(x) if !x.trim().is_empty() => s.$f = x.trim().into(), _ => bad(stringify!($f)) } } } }
    macro_rules! flag { ($f:ident) => { if let Some(v) = values.get(stringify!($f)) {
        match v.as_bool() { Some(x) => s.$f = x, _ => bad(stringify!($f)) } } } }
    // Python の bool は int でもある（true は 1）
    macro_rules! int { ($f:ident) => { if let Some(v) = values.get(stringify!($f)) {
        match v.as_i64().or(v.as_bool().map(|b| b as i64)) { Some(x) => s.$f = x, _ => bad(stringify!($f)) } } } }
    if let Some(v) = values.get("supported_extensions") {
        match v.as_array() {
            Some(a) if !a.is_empty() => s.supported_extensions = a.iter().map(|x| py::text(Some(x))).collect(),
            _ => bad("supported_extensions"),
        }
    }
    text!(duplicate_folder_name);
    text!(output_folder_prefix);
    flag!(organize_duplicates);
    flag!(remove_gps);
    flag!(remove_exif);
    flag!(include_subfolders);
    int!(hash_chunk_size_kb);
    if let Some(v) = values.get("log_dir") {
        match v.as_str() { Some(x) => s.log_dir = strip_quotes(x).into(), _ => bad("log_dir") }
    }
    text!(log_level);
    int!(log_keep_days);
    if !LOG_LEVELS.contains(&s.log_level.as_str()) {
        warnings.push(format!("settings.json の log_level は {} のどれかにしてください", LOG_LEVELS.join(" / ")));
        s.log_level = "標準".into();
    }
    s
}

/// settings.json の一部の項目だけを書き換える（ほかの項目や並びはそのまま残す）。remove の項目は消す。
pub fn save_settings(updates: &Map<String, Value>, remove: &[&str]) -> Result<()> {
    save_to(&settings_path(), updates, remove)
}

pub fn save_to(path: &std::path::Path, updates: &Map<String, Value>, remove: &[&str]) -> Result<()> {
    let mut raw: Map<String, Value> = std::fs::read_to_string(path).ok()
        .and_then(|t| serde_json::from_str::<Value>(&t).ok())
        .and_then(|v| v.as_object().cloned()).unwrap_or_default();
    for (k, v) in updates {
        raw.insert(k.clone(), v.clone());
    }
    for k in remove {
        raw.shift_remove(*k);
    }
    if let Some(d) = path.parent() {
        std::fs::create_dir_all(d).map_err(|e| PcError::os(&e, d))?;
    }
    let tmp = py::with_name(path, &format!("{}.tmp", py::name(path)));
    std::fs::write(&tmp, py::text_mode(&(py::json_dumps_indent(&Value::Object(raw), 2) + "\n"))).map_err(|e| PcError::open(&e, &tmp))?;
    std::fs::rename(&tmp, path).map_err(|e| PcError::os(&e, path))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 配る ZIP に設定ファイルは入れない。無いときの動きが、リポジトリの初期設定と同じことを確かめる
    #[test]
    fn no_file_is_same_as_initial_file() {
        let mut w = vec![];
        let initial = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../config/settings.json");
        assert!(initial.exists());
        assert_eq!(load_from(&initial, &mut w), load_from(std::path::Path::new("no-such-dir/settings.json"), &mut w));
        assert!(w.is_empty());
    }

    #[test]
    fn log_dir_and_legacy_key() {
        let dir = std::env::temp_dir().join(format!("pc-config-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let p = dir.join("settings.json");
        let load = |v: Value| {
            std::fs::write(&p, v.to_string()).unwrap();
            let mut w = vec![];
            (load_from(&p, &mut w), w)
        };
        assert_eq!(load(json!({"log_dir": ""})).1.len(), 0);
        assert_eq!(load(json!({"log_dir": r" \\server\共有\logs "})).0.log_dir, r"\\server\共有\logs");
        assert_eq!(load(json!({"log_folder": "logs"})).0.log_dir, "");
        assert_eq!(load(json!({"log_folder": r"D:\ログ"})).0.log_dir, r"D:\ログ");
        assert_eq!(load(json!({"log_folder": "a", "log_dir": "b"})).0.log_dir, "b");
        let (s, w) = load(json!({"duplicate_folder_name": "dup", "default_options": {"remove_exif": true}, "hash_chunk_size_kb": "bad"}));
        assert!(s.duplicate_folder_name == "dup" && s.remove_exif && s.hash_chunk_size_kb == 1024 && w.len() == 1);
        std::fs::write(&p, r#"{"log_folder": "logs", "duplicate_folder_name": "dup"}"#).unwrap();
        save_to(&p, json!({"log_dir": "x"}).as_object().unwrap(), &[LEGACY_LOG_KEY]).unwrap();
        assert_eq!(py::universal_newlines(&std::fs::read_to_string(&p).unwrap()), "{\n  \"duplicate_folder_name\": \"dup\",\n  \"log_dir\": \"x\"\n}\n");
        std::fs::remove_dir_all(&dir).unwrap();
    }
}
