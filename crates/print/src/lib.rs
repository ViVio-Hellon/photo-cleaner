//! 写真を A4 に並べて印刷する（Python の core/printing）。写真ファイルは読むだけで、書き換えない。
//!
//! layout … 並べ方の計算／job … 下調べとページの割り付け／render … 1 ページを描く手順／
//! win_printer … プリンター（winspool・GDI）／gdi … Win32 の関数の入り口
pub mod gdi;
pub mod job;
pub mod layout;
pub mod render;
pub mod win_printer;
