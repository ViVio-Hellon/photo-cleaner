//! 写真の読み込み・重複の検出・GPS / EXIF の削除（Python の core/formats・metadata_cleaner・photo_scanner・
//! duplicate_checker・photo_processor）。元の写真は読むだけで、書き換えない。
pub mod duplicate_checker;
pub mod formats;
pub mod metadata_cleaner;
pub mod photo_processor;
pub mod photo_scanner;
mod unicode;
