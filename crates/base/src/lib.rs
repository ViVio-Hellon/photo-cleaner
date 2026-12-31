//! 土台：設定・エラー・ログ・出来事の記録・ファイル操作（Python の config / utils / core の共通部分）。
pub mod config;
pub mod diagnostics;
pub mod errors;
pub mod event_log;
pub mod event_rules;
pub mod file_utils;
pub mod log;
pub mod log_names;
pub mod log_writer;
pub mod models;
pub mod process;
pub mod py;

pub use errors::{Cancel, PcError, Result};
