//! A4 の用紙に写真を並べる位置の計算（画面・プリンターから独立した計算だけ）。
//!
//! 長さはすべてミリメートル（用紙の左上が原点）。プリンターに出すときは to_device() でプリンターの点（ドット）に直す。
//!
//! 余白（既定 5mm）の内側に必ず収める:
//!   ・余白は用紙の端から測る。プリンターには物理的に印刷できない縁（レーザーで約 4.2mm、インクジェットは下だけ
//!     5mm を超える機種もある）があるので、縁が余白より広い辺は、その辺だけ「縁 + 0.5mm」まで余白を広げる（margins()）
//!   ・ミリ → 点の丸めは、いつも内側へ寄せる（左・上は切り上げ、右・下は切り捨て）
//!   ・印刷の前に、描くものすべてが余白の内側・プリンターが印刷できる範囲の内側にあるかを点の単位で確かめる（job::fit_problems）

use pc_base::{py, PcError, Result};
use pc_imaging::geometry;
use serde_json::{json, Value};

pub const A4_MM: (f64, f64) = (210.0, 297.0);
pub const PORTRAIT: &str = "portrait";
pub const LANDSCAPE: &str = "landscape";

/// 写真全体を枠に入れる（枠に余白が出ることがある）
pub const FIT_WHOLE: &str = geometry::FIT_PAD;
/// 枠いっぱいに入れる（はみ出す部分は切る）
pub const FIT_FILL: &str = geometry::FIT_CROP;

pub const CAPTION_NONE: &str = "none";
pub const CAPTION_NAME: &str = "name";
pub const CAPTION_DATE: &str = "date";
pub const CAPTION_NAME_DATE: &str = "name_date";
pub const CAPTIONS: [(&str, &str); 4] = [
    (CAPTION_NONE, "入れない"),
    (CAPTION_NAME, "ファイル名"),
    (CAPTION_DATE, "撮影日"),
    (CAPTION_NAME_DATE, "ファイル名と撮影日"),
];

/// ページ上のタイトルの高さ
pub const TITLE_MM: f64 = 10.0;
/// ページ番号の高さ
pub const FOOTER_MM: f64 = 6.0;
/// 写真の下の文字の高さ
pub const CAPTION_MM: f64 = 5.0;
// 文字の大きさ（ミリ）。枠の高さに対して、1 行が実際に使う高さ（文字の大きさ × TEXT_LINE）が収まる大きさにする
pub const TITLE_TEXT_MM: f64 = TITLE_MM * 0.5;
pub const FOOTER_TEXT_MM: f64 = FOOTER_MM * 0.5;
pub const CAPTION_TEXT_MM: f64 = CAPTION_MM * 0.6;
pub const PLACEHOLDER_TEXT_MM: f64 = 3.0;
/// 文字の大きさに対する 1 行の高さの目安（メイリオ UI は約 1.3。余裕を見て 1.45）
pub const TEXT_LINE: f64 = 1.45;
pub const DEFAULT_MARGIN_MM: f64 = 5.0;
/// プリンターの印刷できない縁が余白より広いとき、縁からさらに空ける分
pub const EDGE_SAFETY_MM: f64 = 0.5;
pub const SIDE_NAMES: [&str; 4] = ["左", "上", "右", "下"];
/// 写真をこれより細かく読み込まない（メモリ節約。写真の印刷には十分）
pub const MAX_PRINT_DPI: i64 = 300;

// Python の max / min（同じ大きさなら先のほう）
fn max(a: f64, b: f64) -> f64 { if b > a { b } else { a } }
fn min(a: f64, b: f64) -> f64 { if b < a { b } else { a } }

/// Python の `str.strip()`
pub(crate) fn strip(s: &str) -> &str { s.trim_matches(|c: char| c.is_whitespace() || ('\x1c'..='\x1f').contains(&c)) }

/// 並べ方。grid（縦向きの用紙での 列×行）か、cell_mm（写真 1 枚の大きさ）のどちらか。
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Arrangement {
    pub key: &'static str,
    pub label: &'static str,
    pub grid: Option<(i64, i64)>,
    pub cell_mm: Option<(f64, f64)>,
}

const fn grid(key: &'static str, label: &'static str, cols: i64, rows: i64) -> Arrangement {
    Arrangement { key, label, grid: Some((cols, rows)), cell_mm: None }
}
const fn cell(key: &'static str, label: &'static str, w: f64, h: f64) -> Arrangement {
    Arrangement { key, label, grid: None, cell_mm: Some((w, h)) }
}

pub const ARRANGEMENTS: [Arrangement; 12] = [
    grid("1", "1枚（大きく）", 1, 1),
    grid("2", "2枚", 1, 2),
    grid("4", "4枚", 2, 2),
    grid("6", "6枚", 2, 3),
    grid("8", "8枚", 2, 4),
    grid("9", "9枚", 3, 3),
    grid("12", "12枚", 3, 4),
    grid("16", "16枚", 4, 4),
    grid("20", "20枚", 4, 5),
    cell("L", "L判の大きさ（89×127mm）", 89.0, 127.0),
    cell("2L", "2L判の大きさ（127×178mm）", 127.0, 178.0),
    cell("card", "名刺の大きさ（55×91mm）", 55.0, 91.0),
];

/// ARRANGEMENT_BY_KEY.get(key)
pub fn arrangement_by_key(key: &str) -> Option<&'static Arrangement> {
    static ALL: [Arrangement; 12] = ARRANGEMENTS;
    ALL.iter().find(|a| a.key == key)
}
/// 知らない並べ方は、先頭（1 枚）として扱う
fn arrangement_of(settings: &PrintSettings) -> &'static Arrangement {
    arrangement_by_key(&settings.arrangement).unwrap_or_else(|| arrangement_by_key("1").unwrap())
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Rect {
    pub x: f64,
    pub y: f64,
    pub w: f64,
    pub h: f64,
}

impl Rect {
    pub const fn new(x: f64, y: f64, w: f64, h: f64) -> Self { Rect { x, y, w, h } }
    pub fn right(&self) -> f64 { self.x + self.w }
    pub fn bottom(&self) -> f64 { self.y + self.h }
    pub fn inset(&self, d: f64) -> Rect {
        Rect::new(self.x + d, self.y + d, max(0.0, self.w - 2.0 * d), max(0.0, self.h - 2.0 * d))
    }
    pub fn to_json(&self) -> Value { json!({"x": self.x, "y": self.y, "w": self.w, "h": self.h}) }
}

#[derive(Debug, Clone, PartialEq)]
pub struct PrintSettings {
    pub orientation: String,
    pub arrangement: String,
    pub fit: String,
    /// 写真の向き（縦長・横長）を枠に合わせて回す（横向きに印刷されることがある）
    pub auto_rotate: bool,
    pub caption: String,
    /// 各ページの上に入れる文字（空なら入れない）
    pub title: String,
    pub page_numbers: bool,
    /// 用紙の端からの余白（どの辺も）
    pub margin_mm: f64,
    pub gap_mm: f64,
    /// 縦向きの幅・高さ
    pub paper_mm: (f64, f64),
    /// 文字をくっきりさせる加工（pc_imaging::enhance の MODES）
    pub enhance: String,
    /// 加工の強さ 1〜5（3 がふつう）
    pub enhance_level: i64,
    /// プリンターが物理的に印刷できない縁（ミリ。左・上・右・下。この用紙の向きで）。分からなければ 0
    pub printer_edges_mm: [f64; 4],
}

impl Default for PrintSettings {
    fn default() -> Self {
        PrintSettings {
            orientation: PORTRAIT.into(),
            arrangement: "4".into(),
            fit: FIT_WHOLE.into(),
            auto_rotate: false,
            caption: CAPTION_NONE.into(),
            title: String::new(),
            page_numbers: true,
            margin_mm: DEFAULT_MARGIN_MM,
            gap_mm: 4.0,
            paper_mm: A4_MM,
            enhance: "none".into(),
            enhance_level: 3,
            printer_edges_mm: [0.0; 4],
        }
    }
}

impl PrintSettings {
    pub fn page_size(&self) -> (f64, f64) {
        let (w, h) = self.paper_mm;
        if self.orientation == LANDSCAPE { (h, w) } else { (w, h) }
    }

    /// Python の `settings.__dict__` と同じ並び（記録と画面で使う）
    pub fn to_json(&self) -> Value {
        json!({"orientation": self.orientation, "arrangement": self.arrangement, "fit": self.fit,
            "auto_rotate": self.auto_rotate, "caption": self.caption, "title": self.title,
            "page_numbers": self.page_numbers, "margin_mm": self.margin_mm, "gap_mm": self.gap_mm,
            "paper_mm": [self.paper_mm.0, self.paper_mm.1], "enhance": self.enhance,
            "enhance_level": self.enhance_level, "printer_edges_mm": self.printer_edges_mm})
    }

    /// 画面から受け取った設定。無い欄・形の違う欄は既定値
    pub fn from_json(v: &Value) -> Self {
        let mut s = PrintSettings::default();
        let text = |k: &str, to: &mut String| if let Some(x) = v[k].as_str() { *to = x.into() };
        let flag = |k: &str, to: &mut bool| if let Some(x) = v[k].as_bool() { *to = x };
        let number = |x: &Value, to: &mut f64| if let Some(x) = x.as_f64() { *to = x };
        text("orientation", &mut s.orientation);
        text("arrangement", &mut s.arrangement);
        text("fit", &mut s.fit);
        flag("auto_rotate", &mut s.auto_rotate);
        text("caption", &mut s.caption);
        text("title", &mut s.title);
        flag("page_numbers", &mut s.page_numbers);
        number(&v["margin_mm"], &mut s.margin_mm);
        number(&v["gap_mm"], &mut s.gap_mm);
        number(&v["paper_mm"][0], &mut s.paper_mm.0);
        number(&v["paper_mm"][1], &mut s.paper_mm.1);
        text("enhance", &mut s.enhance);
        if let Some(x) = v["enhance_level"].as_i64() { s.enhance_level = x; }
        for i in 0..4 { number(&v["printer_edges_mm"][i], &mut s.printer_edges_mm[i]); }
        s
    }
}

/// 写真 1 枚の置き場所。
#[derive(Debug, Clone, PartialEq)]
pub struct Slot {
    /// 写真と文字を合わせた枠
    pub cell: Rect,
    /// 写真を入れる枠
    pub photo: Rect,
    pub caption: Option<Rect>,
}

impl Slot {
    pub fn to_json(&self) -> Value {
        json!({"cell": self.cell.to_json(), "photo": self.photo.to_json(), "caption": self.caption.map(|r| r.to_json())})
    }
}

/// 1 ページの枠組み（どのページも同じ）。
#[derive(Debug, Clone, PartialEq, Default)]
pub struct PageFrame {
    pub size: (f64, f64),
    pub slots: Vec<Slot>,
    pub title: Option<Rect>,
    pub footer: Option<Rect>,
}

impl PageFrame {
    pub fn per_page(&self) -> usize { self.slots.len() }
    /// 画面の見本用（ミリの位置をそのまま）
    pub fn to_json(&self) -> Value {
        json!({"size": [self.size.0, self.size.1], "slots": self.slots.iter().map(Slot::to_json).collect::<Vec<_>>(),
            "title": self.title.map(|r| r.to_json()), "footer": self.footer.map(|r| r.to_json()), "per_page": self.per_page()})
    }
}

/// 実際に使う余白（左・上・右・下）。プリンターの印刷できない縁が余白より広い辺だけ広げる。
pub fn margins(settings: &PrintSettings) -> [f64; 4] {
    let margin = max(0.0, settings.margin_mm);
    settings.printer_edges_mm.map(|edge| if edge > 0.0 { max(margin, edge + EDGE_SAFETY_MM) } else { margin })
}

/// 余白を広げた辺の (辺の名前, 印刷できない縁, 使う余白)。
pub fn widened_sides(settings: &PrintSettings) -> Vec<(&'static str, f64, f64)> {
    let used = margins(settings);
    (0..4)
        .filter(|&i| used[i] > max(0.0, settings.margin_mm) + 1e-9)
        .map(|i| (SIDE_NAMES[i], settings.printer_edges_mm[i], used[i]))
        .collect()
}

/// 余白の内側（描くものはすべて、この中に収める）。
pub fn inner_area(settings: &PrintSettings) -> Rect {
    let (width, height) = settings.page_size();
    let [left, top, right, bottom] = margins(settings);
    Rect::new(left, top, width - left - right, height - top - bottom)
}

/// 設定から、1 ページの中の写真・文字の置き場所を決める。
pub fn page_frame(settings: &PrintSettings) -> Result<PageFrame> {
    let too_wide = || PcError::value("余白が大きすぎて、写真を置く場所がありません");
    let arrangement = arrangement_of(settings);
    let inner = inner_area(settings);
    let gap = max(0.0, settings.gap_mm);
    let mut frame = PageFrame { size: settings.page_size(), ..Default::default() };
    if inner.w <= 10.0 || inner.h <= 10.0 {
        return Err(too_wide());
    }
    let (mut top, mut bottom) = (inner.y, inner.bottom());
    if !strip(&settings.title).is_empty() {
        frame.title = Some(Rect::new(inner.x, top, inner.w, TITLE_MM));
        top += TITLE_MM;
    }
    if settings.page_numbers {
        frame.footer = Some(Rect::new(inner.x, bottom - FOOTER_MM, inner.w, FOOTER_MM));
        bottom -= FOOTER_MM;
    }
    let area = Rect::new(inner.x, top, inner.w, bottom - top);
    if area.w <= 10.0 || area.h <= 10.0 {
        return Err(too_wide());
    }
    let caption_h = if settings.caption != CAPTION_NONE { CAPTION_MM } else { 0.0 };

    let (cols, rows, cell_w, cell_h, left, start);
    if let Some((cw, ch)) = arrangement.cell_mm {
        // 決まった大きさの写真を、入るだけ並べる（用紙の向きに合わせて写真の枠も回す）
        let fits = |(w, h): (f64, f64)| {
            let n = |v: f64| (v.floor() as i64).max(0);
            (n((area.w + gap) / (w + gap)), n((area.h + gap) / (h + caption_h + gap)))
        };
        let score = |s: (f64, f64)| (fits(s).0 * fits(s).1, s.0 <= s.1);
        let best = if score((ch, cw)) > score((cw, ch)) { (ch, cw) } else { (cw, ch) };
        (cols, rows) = fits(best);
        if cols * rows == 0 {
            return Err(PcError::value(format!("{} の写真は、この用紙・余白では入りません", arrangement.label)));
        }
        (cell_w, cell_h) = (best.0, best.1 + caption_h);
        let used_w = cols as f64 * cell_w + (cols - 1) as f64 * gap;
        let used_h = rows as f64 * cell_h + (rows - 1) as f64 * gap;
        left = area.x + (area.w - used_w) / 2.0;
        start = area.y + (area.h - used_h) / 2.0;
    } else {
        let (c, r) = arrangement.grid.unwrap_or((1, 1));
        (cols, rows) = if settings.orientation == LANDSCAPE { (r, c) } else { (c, r) };
        cell_w = (area.w - gap * (cols - 1) as f64) / cols as f64;
        cell_h = (area.h - gap * (rows - 1) as f64) / rows as f64;
        if cell_w <= 5.0 || cell_h - caption_h <= 5.0 {
            return Err(PcError::value("写真の枠が小さすぎます（余白や枚数を減らしてください）"));
        }
        (left, start) = (area.x, area.y);
    }
    for r in 0..rows {
        for c in 0..cols {
            let cell = Rect::new(left + c as f64 * (cell_w + gap), start + r as f64 * (cell_h + gap), cell_w, cell_h);
            let photo = Rect::new(cell.x, cell.y, cell.w, cell.h - caption_h);
            let caption = (caption_h != 0.0).then(|| Rect::new(cell.x, photo.bottom(), cell.w, caption_h));
            frame.slots.push(Slot { cell, photo, caption });
        }
    }
    Ok(frame)
}

pub fn page_count(photo_count: usize, frame: &PageFrame) -> usize {
    if photo_count == 0 { 0 } else { photo_count.div_ceil(frame.per_page()).max(1) }
}

pub fn paginate<T: Clone>(items: &[T], frame: &PageFrame) -> Vec<Vec<T>> {
    items.chunks(frame.per_page()).map(<[T]>::to_vec).collect()
}

/// 写真と枠の向き（縦長・横長）が違えば、90 度回したほうが大きく入る。
pub fn should_rotate(source: (i64, i64), bx: Rect, auto_rotate: bool) -> bool {
    let (sw, sh) = source;
    if !auto_rotate || sw == sh || (bx.w - bx.h).abs() < 1e-6 {
        return false;
    }
    (sw > sh) != (bx.w > bx.h)
}

fn turned(source: (i64, i64), rotate: bool) -> (i64, i64) { if rotate { (source.1, source.0) } else { source } }

/// 写真を枠に入れたときに、写真が実際に描かれる範囲（ミリ）。
pub fn place(source: (i64, i64), bx: Rect, fit: &str, rotate: bool) -> Rect {
    let (sw, sh) = turned(source, rotate);
    if fit == FIT_FILL || sw <= 0 || sh <= 0 {
        return bx;
    }
    let scale = min(bx.w / sw as f64, bx.h / sh as f64);
    let (w, h) = (sw as f64 * scale, sh as f64 * scale);
    Rect::new(bx.x + (bx.w - w) / 2.0, bx.y + (bx.h - h) / 2.0, w, h)
}

/// 写真を読み込む大きさ（ピクセル）。描く範囲と同じ比率で、
///
/// - 元の写真より大きくしない（拡大はプリンターに任せる）。ただし upscale のときは、
///   印刷の細かさまでこちらで高画質に拡大する（拡大してから文字をくっきりさせる加工をするため）
/// - max_dpi より細かくしない（大きな写真でメモリを使いすぎない）
pub fn decode_size(source: (i64, i64), dest_px: (i64, i64), dest_mm: (f64, f64), fit: &str, rotate: bool, max_dpi: i64, upscale: bool) -> (i64, i64) {
    let (dw, dh) = (dest_px.0.max(1) as f64, dest_px.1.max(1) as f64);
    let (sw, sh) = turned(source, rotate);
    let cap_w = dest_mm.0 / 25.4 * max_dpi as f64;
    let cap_h = dest_mm.1 / 25.4 * max_dpi as f64;
    let mut factor = min(min(1.0, cap_w / dw), cap_h / dh);
    if sw > 0 && sh > 0 && !upscale {
        // 描く範囲に対して、元の写真が何倍に引き伸ばされるか
        let (a, b) = (dw / sw as f64, dh / sh as f64);
        let stretch = if fit == FIT_FILL { max(a, b) } else { min(a, b) };
        if stretch > 1.0 {
            factor = min(factor, 1.0 / stretch);
        }
    }
    (py::round(dw * factor).max(1), py::round(dh * factor).max(1))
}

/// ミリを点にする。範囲の始まり（low）は切り上げ、終わりは切り捨て（範囲の外へ出さない）。
fn inward(mm: f64, dpi: f64, low: bool) -> i64 {
    let dots = mm / 25.4 * dpi;
    if low { (dots - 1e-6).ceil() as i64 } else { (dots + 1e-6).floor() as i64 }
}

/// ミリの範囲を、プリンターの点 (x, y, 幅, 高さ) にする。offset は印刷できない縁の大きさ（点）。
///
/// 丸めは内側へ寄せるので、点にした範囲が元のミリの範囲からはみ出すことはない。
pub fn to_device(rect: &Rect, dpi: (i64, i64), offset: (i64, i64)) -> (i64, i64, i64, i64) {
    let (dx, dy) = (dpi.0 as f64, dpi.1 as f64);
    let x0 = inward(rect.x, dx, true) - offset.0;
    let y0 = inward(rect.y, dy, true) - offset.1;
    let x1 = inward(rect.right(), dx, false) - offset.0;
    let y1 = inward(rect.bottom(), dy, false) - offset.1;
    (x0, y0, (x1 - x0).max(1), (y1 - y0).max(1))
}

/// 写真の下に入れる文字。撮影日が分からないときはファイル名だけにする。
pub fn caption_text(kind: &str, name: &str, taken: Option<&str>) -> String {
    let date = format_taken(taken);
    match kind {
        CAPTION_NAME => name.into(),
        CAPTION_DATE => date,
        CAPTION_NAME_DATE if date.is_empty() => name.into(),
        CAPTION_NAME_DATE => format!("{name}　{date}"),
        _ => String::new(),
    }
}

/// EXIF の「2024:07:01 09:30:00」を「2024/07/01 09:30」にする。
pub fn format_taken(taken: Option<&str>) -> String {
    let chars: Vec<char> = taken.unwrap_or("").chars().collect();
    if chars.len() < 10 {
        return String::new();
    }
    let date = chars[..10].iter().collect::<String>().replace(':', "/");
    let clock: String = if chars.len() >= 16 { chars[11..16].iter().collect() } else { String::new() };
    strip(&format!("{date} {clock}")).into()
}

pub fn describe(settings: &PrintSettings, frame: &PageFrame, photo_count: usize) -> String {
    let arrangement = arrangement_of(settings);
    let direction = if settings.orientation == PORTRAIT { "縦" } else { "横" };
    let each = format!("{}枚ずつ", frame.per_page());
    let how = if arrangement.grid.is_some() { each } else { format!("{}で{each}", arrangement.label) };
    format!("{}枚 → {}ページ（A4 {direction}・{how}）", py::comma(photo_count as i128), py::comma(page_count(photo_count, frame) as i128))
}
