//! 画像形式ごとのメタデータ構造解析。
//!
//! JPEG / HEIC は「ファイル長を変えずに、メタデータ部分だけを上書きする」方式を採るため、
//! 画像データ本体やファイル内のオフセットは一切変わらない。
//! （形式共通の小さな部品は base にある）
pub mod base;
pub mod exif;
pub mod heif;
pub mod iptc;
pub mod jpeg;
pub mod png;
mod raw;
pub mod xmp;

pub(crate) use raw::is_parse_error;
