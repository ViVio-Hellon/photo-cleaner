//! Windows のプリンターで印刷する（winspool と GDI）。
//!
//! 流れ:
//!   1. list_printers()：プリンターの一覧（いつも使うプリンターが先頭）。プリンター・部数・ページは、印刷の画面の中で選ぶ。
//!      Windows 11 の印刷の画面（PrintDlg）は、右側に「このアプリは印刷プレビューをサポートしていません」と出てしまうため使わない
//!   2. edit_printer_settings()：「プリンターの設定…」で、プリンターのメーカーの設定画面（用紙トレイ・画質など）を出す。
//!      prepare()：印刷に使う設定（DEVMODE）をそろえる
//!   3. print_photos()：選ばれたプリンターに 1 ページずつ描く（別スレッドで動かしてよい）。
//!      写真はプリンターの細かさ（最大 300dpi 相当）に合わせて読み込み、StretchDIBits で描く。
//!      「Microsoft Print to PDF」のときは、保存先をアプリで聞いてから渡す
//!
//! 写真ファイルは読むだけで、書き換えない。`…_with` は、プリンターの入り口（gdi::Api）を差し替えられる形。

use std::cell::Cell;
use std::time::Instant;

use pc_base::errors::Kind;
use pc_base::log::{note_activity, Level};
use pc_base::models::FileIssue;
use pc_base::{plog_event, py, Cancel, PcError, Result};
use pc_imaging::Raster;
use serde_json::{json, Value};

use crate::gdi::{self, Api, Box4, DibHeader, Font, Handle};
use crate::job::{fit_problems, plan_pages, Placed, PrintPhoto};
use crate::layout::{self as lay, PrintSettings, Rect};
use crate::render::{draw_page, Align, Painter};

const LOGGER: &str = "core.printing.win_printer";

/// プリンターの失敗（写真 1 枚の問題ではないので、印刷全体を止める）。
#[track_caller]
fn print_error(message: impl Into<String>) -> PcError { PcError::new(Kind::Print, message) }

#[derive(Debug, Clone, PartialEq)]
pub struct PrinterInfo { pub name: String, pub is_default: bool }

impl PrinterInfo {
    pub fn is_pdf(&self) -> bool { self.name.to_lowercase().contains("pdf") }
    pub fn label(&self) -> String { format!("{}{}", self.name, if self.is_default { "（いつも使うプリンター）" } else { "" }) }
    pub fn to_json(&self) -> Value { json!({"name": self.name, "is_default": self.is_default, "is_pdf": self.is_pdf(), "label": self.label()}) }
}

#[derive(Debug, Clone, PartialEq)]
pub struct PrinterChoice {
    /// プリンター名
    pub device: String,
    /// プリンターの設定（用紙・向き・部数など）
    pub devmode: Vec<u8>,
    pub from_page: i64,
    pub to_page: i64,
    pub copies: i64,
    /// プリンターが部数に対応していないとき、アプリが同じページを繰り返して送る回数
    pub repeat: i64,
    /// PDF などファイルに出すときの保存先
    pub output: Option<String>,
}

#[derive(Debug, Clone, Default)]
pub struct PrintOutcome {
    pub device: String,
    pub pages: usize,
    pub photos: usize,
    pub issues: Vec<FileIssue>,
    pub notes: Vec<String>,
    pub cancelled: bool,
    pub seconds: f64,
}

impl PrintOutcome {
    pub fn to_json(&self) -> Value {
        json!({"device": self.device, "pages": self.pages, "photos": self.photos, "issues": self.issues.iter().map(FileIssue::to_json).collect::<Vec<_>>(),
            "notes": self.notes, "cancelled": self.cancelled, "seconds": self.seconds})
    }
}

pub fn is_available() -> bool { cfg!(windows) }

// ---------------------------------------------------------------- 定数

pub const PRINTER_ENUM_LOCAL: u32 = 0x2;
pub const PRINTER_ENUM_CONNECTIONS: u32 = 0x4;
const DM_OUT_BUFFER: u32 = 0x2;
const DM_IN_PROMPT: u32 = 0x4;
const DM_IN_BUFFER: u32 = 0x8;
const IDOK: i32 = 1;
const DC_COPIES: u16 = 18;

pub const DM_ORIENTATION: u32 = 0x1;
pub const DM_PAPERSIZE: u32 = 0x2;
pub const DM_PAPERLENGTH: u32 = 0x4;
pub const DM_PAPERWIDTH: u32 = 0x8;
pub const DMORIENT_PORTRAIT: i16 = 1;
pub const DMORIENT_LANDSCAPE: i16 = 2;
pub const DMPAPER_A4: i16 = 9;
pub const DM_COPIES: u32 = 0x100;
pub const DM_COLLATE: u32 = 0x8000;
const DMCOLLATE_TRUE: i16 = 1;
// DEVMODEW の中の位置（バイト）
const AT_FIELDS: usize = 72;
const AT_ORIENT: usize = 76;
const AT_PAPER: usize = 78;
const AT_COPIES: usize = 86;
const AT_COLLATE: usize = 100;
const DM_MIN_SIZE: usize = 104;

pub const HORZRES: i32 = 8;
pub const VERTRES: i32 = 10;
pub const LOGPIXELSX: i32 = 88;
pub const LOGPIXELSY: i32 = 90;
pub const PHYSICALWIDTH: i32 = 110;
pub const PHYSICALHEIGHT: i32 = 111;
pub const PHYSICALOFFSETX: i32 = 112;
pub const PHYSICALOFFSETY: i32 = 113;
const HALFTONE: i32 = 4;
const SRCCOPY: u32 = 0x00CC0020;
const DT_LEFT: u32 = 0x0;
const DT_CENTER: u32 = 0x1;
const DT_VCENTER: u32 = 0x4;
const DT_SINGLELINE: u32 = 0x20;
const DT_NOPREFIX: u32 = 0x800;
const DT_END_ELLIPSIS: u32 = 0x8000;
const TRANSPARENT: i32 = 1;
const SHIFTJIS_CHARSET: u32 = 128;
const ERROR_CANCELLED: u32 = 1223;
/// 大きな写真は、この大きさごとに分けてプリンターへ送る
pub const STRIP_BYTES: usize = 16 * 1024 * 1024;
pub const FONT_FACE: &str = "Meiryo UI";

/// プリンターの用紙と、印刷できる範囲（GetDeviceCaps の値。点）。
#[derive(Debug, Clone, PartialEq)]
pub struct PageMetrics {
    pub dpi: (i64, i64),
    /// 用紙の左上から、印刷できる範囲の左上まで
    pub offset: (i64, i64),
    /// 用紙全体
    pub paper_px: (i64, i64),
    /// 印刷できる範囲
    pub printable_px: (i64, i64),
}

impl PageMetrics {
    pub fn paper_mm(&self) -> (f64, f64) {
        let mm = |px: i64, dpi: i64| px as f64 / dpi as f64 * 25.4;
        (mm(self.paper_px.0, self.dpi.0), mm(self.paper_px.1, self.dpi.1))
    }

    /// 印刷できない縁（ミリ。左・上・右・下）。
    pub fn edges_mm(&self) -> [f64; 4] {
        let ((dx, dy), (ox, oy)) = (self.dpi, self.offset);
        let right = self.paper_px.0 - self.printable_px.0 - ox;
        let bottom = self.paper_px.1 - self.printable_px.1 - oy;
        // 0.01mm 単位で切り上げる（小さく見積もって、印刷できない所に描かないように）
        [(ox, dx), (oy, dy), (right, dx), (bottom, dy)].map(|(v, d)| {
            let e = (v.max(0) as f64 * 25.4 / d as f64 * 100.0 - 1e-6).ceil() / 100.0;
            e + 0.0 // 縁なしの -0.0 を 0.0 に（Python では整数を経て 0.0 になる）
        })
    }

    pub fn orientation(&self) -> &'static str { if self.paper_px.0 > self.paper_px.1 { lay::LANDSCAPE } else { lay::PORTRAIT } }
}

/// cap(番号) で GetDeviceCaps の値を読む関数から、用紙と印刷できる範囲を読む。
pub fn page_metrics(cap: impl Fn(i32) -> i32) -> Result<PageMetrics> {
    let pair = |a, b| (cap(a) as i64, cap(b) as i64);
    let m = PageMetrics { dpi: pair(LOGPIXELSX, LOGPIXELSY), offset: pair(PHYSICALOFFSETX, PHYSICALOFFSETY),
        paper_px: pair(PHYSICALWIDTH, PHYSICALHEIGHT), printable_px: pair(HORZRES, VERTRES) };
    if [m.dpi, m.paper_px, m.printable_px].iter().any(|v| v.0 <= 0 || v.1 <= 0) {
        return Err(print_error("プリンターの用紙の大きさを読み取れません"));
    }
    Ok(m)
}

// ---------------------------------------------------------------- プリンターを選ぶ

/// プリンターの設定（DEVMODE）の向き・用紙・部数を書き換えた写しを返す。
pub fn patch_devmode(devmode: &[u8], orientation: Option<&str>, a4: bool, copies: Option<i64>) -> Vec<u8> {
    let mut buf = devmode.to_vec();
    if buf.len() < DM_MIN_SIZE {
        return buf;
    }
    let mut short = |at: usize, v: i16| buf[at..at + 2].copy_from_slice(&v.to_le_bytes());
    let mut fields = u32::from_le_bytes(devmode[AT_FIELDS..AT_FIELDS + 4].try_into().unwrap());
    if let Some(o) = orientation {
        short(AT_ORIENT, if o == lay::LANDSCAPE { DMORIENT_LANDSCAPE } else { DMORIENT_PORTRAIT });
        fields |= DM_ORIENTATION;
    }
    if a4 {
        short(AT_PAPER, DMPAPER_A4);
        fields = (fields | DM_PAPERSIZE) & !(DM_PAPERLENGTH | DM_PAPERWIDTH);
    }
    if let Some(n) = copies {
        short(AT_COPIES, n.clamp(1, 9999) as i16);
        short(AT_COLLATE, DMCOLLATE_TRUE); // 1 部ずつまとめて出す
        fields |= DM_COPIES | DM_COLLATE;
    }
    buf[AT_FIELDS..AT_FIELDS + 4].copy_from_slice(&fields.to_le_bytes());
    buf
}

/// (用紙番号, 向き, 部数) を DEVMODE から読む。
pub fn read_devmode(devmode: &[u8]) -> (i16, &'static str, i16) {
    if devmode.len() < AT_COPIES + 2 {
        return (0, lay::PORTRAIT, 1);
    }
    let short = |at: usize| i16::from_le_bytes([devmode[at], devmode[at + 1]]);
    let orient = if short(AT_ORIENT) == DMORIENT_LANDSCAPE { lay::LANDSCAPE } else { lay::PORTRAIT };
    (short(AT_PAPER), orient, short(AT_COPIES).max(1))
}

/// 数字だけの文字列を数にする（Python の `isdigit()` と `int()`）。数字でなければ None。大きすぎる数は i64 の上限。
fn digits(s: &str) -> Option<Result<i64>> {
    use regex::Regex;
    use std::sync::LazyLock;
    static ND: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^\p{Nd}$").unwrap());
    // isdigit() は真だが int() にはできない文字（²・① など）
    const NOT_DECIMAL: [(u32, u32); 20] = [
        (0xb2, 0xb3), (0xb9, 0xb9), (0x1369, 0x1371), (0x19da, 0x19da), (0x2070, 0x2070), (0x2074, 0x2079), (0x2080, 0x2089),
        (0x2460, 0x2468), (0x2474, 0x247c), (0x2488, 0x2490), (0x24ea, 0x24ea), (0x24f5, 0x24fd), (0x24ff, 0x24ff), (0x2776, 0x277e),
        (0x2780, 0x2788), (0x278a, 0x2792), (0x10a40, 0x10a43), (0x10e60, 0x10e68), (0x11052, 0x1105a), (0x1f100, 0x1f10a)];
    let is_nd = |n: u32| char::from_u32(n).is_some_and(|c| ND.is_match(c.encode_utf8(&mut [0; 4])));
    // Nd の数字は 0〜9 が 10 個ずつ続けて並ぶので、並びの先頭からの数で値が分かる
    let value = |n: u32| is_nd(n).then(|| (1..).take_while(|i| is_nd(n - i)).count() as i64 % 10);
    let (mut total, mut bad) = (0i64, false);
    for n in s.chars().map(u32::from) {
        match value(n) {
            Some(d) => total = total.saturating_mul(10).saturating_add(d),
            None if NOT_DECIMAL.iter().any(|r| (r.0..=r.1).contains(&n)) => bad = true,
            None => return None,
        }
    }
    if s.is_empty() { None } else if bad {
        Some(Err(PcError::value(format!("invalid literal for int() with base 10: {}", py::str_repr(s)))))
    } else { Some(Ok(total)) }
}

/// 「2」「2-5」「2〜5」のようなページの指定を (はじめ, おわり) にする。範囲外はエラー。
pub fn parse_pages(text: &str, page_count: i64) -> Result<(i64, i64)> {
    let cleaned: String = text.chars().filter(|c| *c != ' ').map(|c| match c {
        '〜' | '～' | 'ー' | '－' => '-',
        '０'..='９' => char::from(b'0' + (c as u32 - '０' as u32) as u8),
        c => c,
    }).collect();
    let parts: Vec<_> = cleaned.split('-').map(digits).collect();
    let (first, last) = match parts.len() {
        1 | 2 if parts.iter().all(Option::is_some) => {
            let n = parts.into_iter().flatten().collect::<Result<Vec<_>>>()?;
            (n[0], n[n.len() - 1])
        }
        _ => return Err(PcError::value("ページは「2」や「2-5」のように入れてください")),
    };
    if !(1 <= first && first <= last && last <= page_count) {
        return Err(PcError::value(format!("ページは 1〜{page_count} の間で入れてください")));
    }
    Ok((first, last))
}

/// このパソコンのプリンター（ネットワークのプリンターも）。いつも使うプリンターが先頭。
pub fn list_printers() -> Result<Vec<PrinterInfo>> { list_printers_with(&*gdi::api()?) }

pub fn list_printers_with(api: &dyn Api) -> Result<Vec<PrinterInfo>> {
    let names = api.enum_printers(PRINTER_ENUM_LOCAL | PRINTER_ENUM_CONNECTIONS)
        .map_err(|e| print_error(format!("プリンターの一覧を取得できません（エラー {e}）")))?;
    let default = api.default_printer();
    let mut printers: Vec<PrinterInfo> = names.into_iter().filter(|n| !n.is_empty()).map(|name| PrinterInfo { is_default: name == default, name }).collect();
    printers.sort_by_cached_key(|p| (!p.is_default, p.is_pdf(), p.name.to_lowercase()));
    let labels: Vec<String> = printers.iter().map(PrinterInfo::label).collect();
    let event = json!({"type": "printers", "printers": printers.iter().map(|p| &p.name).collect::<Vec<_>>(), "default": default});
    plog_event!(Level::Info, LOGGER, event, "プリンター: {}", if labels.is_empty() { "なし".into() } else { labels.join("、") });
    Ok(printers)
}

/// DocumentProperties を呼ぶ。戻り値は (結果, 新しい DEVMODE)。
fn document_properties(api: &dyn Api, name: &str, devmode_in: Option<&[u8]>, mut mode: u32, owner_hwnd: Handle) -> Result<(i32, Vec<u8>)> {
    let handle = api.open_printer(name)
        .ok_or_else(|| print_error(format!("プリンター「{name}」を開けません（エラー {}）", api.last_error())))?;
    let source = devmode_in.filter(|d| !d.is_empty());
    let result = (|| {
        let size = api.document_properties(0, handle, name, None, None, 0);
        if size <= 0 {
            return Err(print_error(format!("プリンター「{name}」の設定を読み取れません")));
        }
        let mut out = vec![0u8; (size as usize).max(source.map_or(0, <[u8]>::len))];
        if source.is_some() { mode |= DM_IN_BUFFER; }
        let result = api.document_properties(owner_hwnd, handle, name, Some(&mut out), source, mode | DM_OUT_BUFFER);
        if result < 0 {
            return Err(print_error(format!("プリンター「{name}」の設定を読み取れません（{result}）")));
        }
        out.truncate(size as usize);
        Ok((result, out))
    })();
    api.close_printer(handle);
    result
}

/// プリンターの設定（DEVMODE）。用紙は A4、向きはアプリの設定にそろえる。
///
/// devmode を渡すと（「プリンターの設定…」で変えたもの）、それを土台にする。
pub fn printer_settings(name: &str, orientation: &str, devmode: Option<&[u8]>) -> Result<Vec<u8>> {
    printer_settings_with(&*gdi::api()?, name, orientation, devmode)
}

pub fn printer_settings_with(api: &dyn Api, name: &str, orientation: &str, devmode: Option<&[u8]>) -> Result<Vec<u8>> {
    let patched = match devmode {
        None => patch_devmode(&document_properties(api, name, None, 0, 0)?.1, Some(orientation), true, None),
        Some(d) => patch_devmode(d, Some(orientation), false, None),
    };
    Ok(document_properties(api, name, Some(&patched), 0, 0)?.1) // プリンターに合う形に直してもらう
}

/// プリンターのメーカーの設定画面（用紙トレイ・画質など）を出す。キャンセルなら None。
pub fn edit_printer_settings(owner_hwnd: Handle, name: &str, devmode: &[u8]) -> Result<Option<Vec<u8>>> {
    edit_printer_settings_with(&*gdi::api()?, owner_hwnd, name, devmode)
}

pub fn edit_printer_settings_with(api: &dyn Api, owner_hwnd: Handle, name: &str, devmode: &[u8]) -> Result<Option<Vec<u8>>> {
    let (result, changed) = document_properties(api, name, Some(devmode), DM_IN_PROMPT, owner_hwnd)?;
    Ok((result == IDOK).then_some(changed))
}

/// プリンターが自分で刷れる部数の上限（1 なら、部数はアプリが繰り返して送る）。
pub fn max_copies(name: &str, devmode: Option<&[u8]>) -> Result<i64> { Ok(max_copies_with(&*gdi::api()?, name, devmode)) }

pub fn max_copies_with(api: &dyn Api, name: &str, devmode: Option<&[u8]>) -> i64 {
    api.device_capabilities(name, DC_COPIES, devmode.filter(|d| !d.is_empty())).max(1) as i64
}

/// CreateDC したものを、使い終わったら必ず閉じる
struct Dc<'a> { api: &'a dyn Api, hdc: Handle }
impl<'a> Dc<'a> {
    fn open(api: &'a dyn Api, name: &str, devmode: &[u8]) -> Result<Self> {
        let hdc = api.create_dc(name, devmode);
        if hdc == 0 {
            return Err(print_error(format!("プリンター「{name}」を開けません（電源・接続を確かめてください）")));
        }
        Ok(Dc { api, hdc })
    }
    fn metrics(&self) -> Result<PageMetrics> { page_metrics(|index| self.api.get_device_caps(self.hdc, index)) }
}
impl Drop for Dc<'_> { fn drop(&mut self) { self.api.delete_dc(self.hdc); } }

/// プリンターが印刷できない縁（ミリ。左・上・右・下）と、そのときの用紙の向き。
///
/// プレビューを印刷と同じ余白で並べるために使う（別スレッドで呼んでよい）。
pub fn printable_edges(name: &str, orientation: &str, devmode: Option<&[u8]>) -> Result<([f64; 4], &'static str)> {
    printable_edges_with(&*gdi::api()?, name, orientation, devmode)
}

pub fn printable_edges_with(api: &dyn Api, name: &str, orientation: &str, devmode: Option<&[u8]>) -> Result<([f64; 4], &'static str)> {
    let settings = printer_settings_with(api, name, orientation, devmode)?;
    let metrics = Dc::open(api, name, &settings)?.metrics()?;
    Ok((metrics.edges_mm(), metrics.orientation()))
}

/// 印刷に使う設定をそろえる（別スレッドで呼んでよい。ネットワークのプリンターは少し時間がかかる）。
pub fn prepare(name: &str, orientation: &str, devmode: Option<&[u8]>, from_page: i64, to_page: i64, copies: i64, output: Option<&str>) -> Result<PrinterChoice> {
    prepare_with(&*gdi::api()?, name, orientation, devmode, from_page, to_page, copies, output)
}

#[allow(clippy::too_many_arguments)]
pub fn prepare_with(api: &dyn Api, name: &str, orientation: &str, devmode: Option<&[u8]>, from_page: i64, to_page: i64, copies: i64, output: Option<&str>) -> Result<PrinterChoice> {
    let devmode = printer_settings_with(api, name, orientation, devmode)?;
    let (devmode, repeat) = if copies > 1 && max_copies_with(api, name, Some(&devmode)) >= copies {
        (patch_devmode(&devmode, None, false, Some(copies)), 1) // プリンターが部数分を刷る
    } else {
        (patch_devmode(&devmode, None, false, Some(1)), copies) // アプリが同じページを繰り返して送る
    };
    let (paper, orient, _) = read_devmode(&devmode);
    let event = json!({"type": "printer_prepared", "device": name, "paper": paper, "orientation": orient, "copies": copies, "repeat": repeat,
        "pages": [from_page, to_page], "output": output});
    plog_event!(Level::Info, LOGGER, event, "プリンターの設定: {}（用紙 {}・{}・{} 部{}・{}〜{} ページ{}）", name,
        if paper == DMPAPER_A4 { "A4".into() } else { format!("番号 {paper}") }, if orient == lay::LANDSCAPE { "横" } else { "縦" }, copies,
        if repeat > 1 { "（アプリが繰り返す）" } else { "" }, from_page, to_page,
        output.filter(|o| !o.is_empty()).map(|o| format!("・保存先 {o}")).unwrap_or_default());
    Ok(PrinterChoice { device: name.into(), devmode, from_page, to_page, copies, repeat, output: output.map(String::from) })
}

// ---------------------------------------------------------------- 描く

struct DcPainter<'a> {
    api: &'a dyn Api,
    hdc: Handle,
    dpi: (i64, i64),
    offset: (i64, i64),
    /// (文字の大きさ（0.01mm 単位）, 太字) → フォント。作った順
    fonts: Vec<((i64, bool), Handle)>,
    gray: Handle,
    line: Handle,
}

impl<'a> DcPainter<'a> {
    fn new(dc: &Dc<'a>, metrics: &PageMetrics) -> Self {
        let (api, hdc) = (dc.api, dc.hdc);
        let gray = api.create_solid_brush(0x00E6E6E6);
        let line = api.create_solid_brush(0x00999999);
        api.set_bk_mode(hdc, TRANSPARENT);
        api.set_text_color(hdc, 0x00000000);
        api.set_stretch_blt_mode(hdc, HALFTONE);
        api.set_brush_org(hdc, 0, 0); // HALFTONE を使うときの決まり
        DcPainter { api, hdc, dpi: metrics.dpi, offset: metrics.offset, fonts: vec![], gray, line }
    }

    fn rect(&self, r: &Rect) -> Box4 {
        let (x, y, w, h) = lay::to_device(r, self.dpi, self.offset);
        Box4 { left: x as i32, top: y as i32, right: (x + w) as i32, bottom: (y + h) as i32 }
    }

    fn font(&mut self, height_mm: f64, bold: bool) -> Handle {
        let key = (py::round(height_mm * 100.0), bold);
        if let Some(f) = self.fonts.iter().find(|f| f.0 == key) {
            return f.1;
        }
        let px = py::round(height_mm / 25.4 * self.dpi.1 as f64).max(8) as i32;
        let font = self.api.create_font(&Font { height: -px, weight: if bold { 700 } else { 400 }, charset: SHIFTJIS_CHARSET, face: FONT_FACE });
        self.fonts.push((key, font));
        font
    }
}

impl Painter for DcPainter<'_> {
    fn dpi(&self) -> (i64, i64) { self.dpi }

    fn text(&mut self, text: &str, r: &Rect, height_mm: f64, align: Align, bold: bool) {
        if text.is_empty() {
            return;
        }
        let font = self.font(height_mm, bold);
        let old = self.api.select_object(self.hdc, font);
        let align = if align == Align::Left { DT_LEFT } else { DT_CENTER };
        self.api.draw_text(self.hdc, text, self.rect(r), align | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX | DT_END_ELLIPSIS);
        self.api.select_object(self.hdc, old);
    }

    fn placeholder(&mut self, r: &Rect, message: &str) {
        let bx = self.rect(r);
        self.api.fill_rect(self.hdc, bx, self.gray);
        self.api.frame_rect(self.hdc, bx, self.line);
        self.text(message, r, lay::PLACEHOLDER_TEXT_MM, Align::Center, false);
    }

    /// 写真を描く。大きな写真は横長の帯に分けて送る（プリンターによっては一度に送れる量に限りがある）。
    fn image(&mut self, raster: &Raster, r: &Rect) -> Result<()> {
        let (x, y, w, h) = lay::to_device(r, self.dpi, self.offset);
        let stride = raster.width * 4;
        let rows_per_strip = (STRIP_BYTES / stride).max(1);
        let at = |row: usize| y + py::round((row as i64 * h) as f64 / raster.height as f64);
        let mut top = 0;
        while top < raster.height {
            let bottom = raster.height.min(top + rows_per_strip);
            let (y0, y1) = (at(top), at(bottom));
            let rows = (bottom - top) as i32;
            let header = DibHeader { width: raster.width as i32, height: -rows, planes: 1, bit_count: 32 }; // 上の行から順
            let lines = self.api.stretch_dibits(self.hdc, x as i32, y0 as i32, w as i32, (y1 - y0).max(1) as i32, 0, 0, raster.width as i32, rows,
                &raster.data[top * stride..bottom * stride], &header, 0, SRCCOPY);
            if lines <= 0 {
                return Err(print_error("プリンターへ写真を送れませんでした（StretchDIBits）"));
            }
            top = bottom;
        }
        Ok(())
    }
}

impl Drop for DcPainter<'_> {
    fn drop(&mut self) {
        for (_, font) in &self.fonts {
            self.api.delete_object(*font);
        }
        self.api.delete_object(self.gray);
        self.api.delete_object(self.line);
    }
}

/// 進み具合：(終わった枚数（1 枚の途中は小数）, 全部の枚数, 説明)
pub type Progress<'a> = &'a mut dyn FnMut(f64, usize, &str);

/// 選ばれたプリンターに印刷する。1 枚読めなくても止めず、その場所に「読み込めません」と描く。
pub fn print_photos(choice: &PrinterChoice, photos: &[PrintPhoto], settings: &PrintSettings, cancel: Option<&Cancel>, progress: Option<Progress>) -> Result<PrintOutcome> {
    print_photos_with(&*gdi::api()?, choice, photos, settings, cancel, progress)
}

pub fn print_photos_with(api: &dyn Api, choice: &PrinterChoice, photos: &[PrintPhoto], settings: &PrintSettings, cancel: Option<&Cancel>,
                         progress: Option<Progress>) -> Result<PrintOutcome> {
    let started = Instant::now();
    let mut outcome = PrintOutcome { device: choice.device.clone(), ..Default::default() };
    let dc = Dc::open(api, &choice.device, &choice.devmode)?;
    let result = send(&dc, choice, photos, settings, cancel, progress, &mut outcome);
    drop(dc);
    note_activity("待機中");
    match result {
        Ok(true) => {}
        Ok(false) => return Ok(outcome), // 印刷を始める前に、プリンターの画面でキャンセルされた
        Err(e) if e.is_cancelled() => outcome.cancelled = true,
        Err(e) => return Err(e),
    }
    outcome.seconds = started.elapsed().as_secs_f64();
    let event = json!({"type": "print_end", "pages": outcome.pages, "photos": outcome.photos, "errors": outcome.issues.len(),
        "cancelled": outcome.cancelled, "notes": outcome.notes});
    plog_event!(Level::Info, LOGGER, event, "印刷終了: {}（{} ページ・{} 枚・エラー {}・{:.1} 秒{}）", choice.device, outcome.pages, outcome.photos,
        outcome.issues.len(), outcome.seconds, if outcome.cancelled { "・中止" } else { "" });
    Ok(outcome)
}

/// 全部のページを送る。プリンターの画面でキャンセルされて始まらなかったら Ok(false)。
fn send(dc: &Dc, choice: &PrinterChoice, photos: &[PrintPhoto], settings: &PrintSettings, cancel: Option<&Cancel>, progress: Option<Progress>,
        outcome: &mut PrintOutcome) -> Result<bool> {
    let check = || cancel.map_or(Ok(()), Cancel::check);
    let (api, hdc) = (dc.api, dc.hdc);
    let metrics = dc.metrics()?;
    let (dpi, paper_mm, edges) = (metrics.dpi, metrics.paper_mm(), metrics.edges_mm());
    let paper = (paper_mm.0.min(paper_mm.1), paper_mm.0.max(paper_mm.1));
    // プリンターの画面で用紙や向きが変えられたときは、実際の用紙に合わせて並べ直す。
    // 余白は、このプリンターが印刷できない縁を見て決める（縁が余白より広い辺だけ広げる）
    let actual = PrintSettings { orientation: metrics.orientation().into(), paper_mm: paper, printer_edges_mm: edges, ..settings.clone() };
    for (side, edge, used) in lay::widened_sides(&actual) {
        outcome.notes.push(format!("このプリンターは{side}の端から {edge:.1}mm が印刷できないため、{side}の余白を {used:.1}mm にしました"));
    }
    if actual.orientation != settings.orientation {
        outcome.notes.push("プリンターの画面で用紙の向きが変えられたため、その向きで並べ直しました".into());
    }
    if (paper.0 - lay::A4_MM.0).abs() > 3.0 || (paper.1 - lay::A4_MM.1).abs() > 3.0 {
        outcome.notes.push(format!("用紙が A4 ではありません（{:.0}×{:.0}mm）。その用紙に合わせて並べました", paper_mm.0, paper_mm.1));
    }
    let frame = lay::page_frame(&actual)?;
    let pages = plan_pages(photos, &actual, Some(&frame))?;
    // 送る前に、全部のページの描くものが余白の内側・印刷できる範囲の内側にあるかを点の単位で確かめる
    let problems = fit_problems(&pages, &frame, &actual, Some(dpi), metrics.offset, Some(metrics.printable_px));
    if let Some(first) = problems.first() {
        let event = json!({"type": "print_fit_failed", "problems": problems.iter().take(20).collect::<Vec<_>>(), "edges_mm": edges});
        plog_event!(Level::Error, LOGGER, event, "余白に収まらないため印刷しません: {}", problems[..problems.len().min(5)].join(" / "));
        return Err(print_error(format!("用紙の余白に収まらないものがあるため、印刷を止めました：{first}")));
    }
    // プリンターが部数に対応していないときは、1 部ずつ（全部のページを）繰り返して送る
    let chosen: Vec<_> = pages.iter().filter(|p| (choice.from_page..=choice.to_page).contains(&(p.number as i64))).collect();
    let selected = chosen.repeat(choice.repeat.max(1) as usize);
    let total: usize = selected.iter().map(|p| p.placed.len()).sum();
    let tenth = |v: f64| format!("{v:.1}").parse::<f64>().unwrap_or(v);
    let event = json!({"type": "print_start", "device": choice.device, "dpi": [dpi.0, dpi.1], "offset": [metrics.offset.0, metrics.offset.1],
        "printable_px": [metrics.printable_px.0, metrics.printable_px.1], "edges_mm": edges, "margins_mm": lay::margins(&actual),
        "paper_mm": [tenth(paper_mm.0), tenth(paper_mm.1)], "pages": selected.len(), "photos": total, "settings": settings.to_json()});
    plog_event!(Level::Info, LOGGER, event, "印刷開始: {}（{} dpi・用紙 {:.0}×{:.0}mm・{} ページ・{} 枚）", choice.device, dpi.0, paper_mm.0, paper_mm.1,
        selected.len(), total);
    // PDF の保存先（ふつうのプリンターでは None）
    if api.start_doc(hdc, "Photo Cleaner 写真の印刷", choice.output.as_deref()) <= 0 {
        let error = api.last_error();
        if error == ERROR_CANCELLED { // プリンターの保存先の画面などでキャンセルされた
            outcome.cancelled = true;
            return Ok(false);
        }
        return Err(print_error(format!("印刷を始められません（エラー {error}）")));
    }

    let mut painter = DcPainter::new(dc, &metrics);
    let done = Cell::new(0usize);
    let progress = std::cell::RefCell::new(progress);
    let report = |part: f64, text: &str| if let Some(p) = progress.borrow_mut().as_mut() { p(part, total, text); };
    let sent = (|| {
        for page in &selected {
            check()?;
            if api.start_page(hdc) <= 0 {
                return Err(print_error("ページを始められません（StartPage）"));
            }
            let mut on_photo = |placed: &Placed| {
                check()?;
                report(done.get() as f64, &placed.photo.name());
                done.set(done.get() + 1);
                note_activity(&format!("印刷: {}", py::disp(&placed.photo.path)));
                Ok(())
            };
            let mut on_step = |placed: &Placed, part: f64, text: &str| {
                check()?;
                report((done.get() - 1) as f64 + part, &format!("{}ページ目・{}／{total}枚目：{}（{text}）", page.number, done.get(), placed.photo.name()));
                Ok(())
            };
            let (drawn, issues) = draw_page(&mut painter, page, &frame, &actual, Some(&mut on_photo), Some(&mut on_step))?;
            outcome.photos += drawn;
            outcome.issues.extend(issues);
            if api.end_page(hdc) <= 0 {
                return Err(print_error("ページを送れませんでした（EndPage）"));
            }
            outcome.pages += 1;
        }
        if api.end_doc(hdc) <= 0 {
            return Err(print_error("印刷を終えられませんでした（EndDoc）"));
        }
        Ok(true)
    })();
    if sent.is_err() {
        api.abort_doc(hdc);
    } else {
        report(total as f64, "プリンターへ送りました");
    }
    sent
}
