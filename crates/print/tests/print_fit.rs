//! 印刷が余白（既定 5mm）の内側に確実に収まるかを、全部の組み合わせで確かめる試験（tests/test_print_fit.py と同じ場面）。
//!
//! プリンターはここでは動かせないため、印刷と同じ描く手順（render::draw_page）を「描いた範囲を点（ドット）で記録するだけの
//! 描く先」に描き、次を確かめる。
//!   ・どの写真・文字・ページ番号・「読み込めません」の枠も、用紙の端から余白（5mm 以上）の内側にある
//!   ・プリンターが物理的に印刷できない縁があれば、その外（印刷できる範囲）にも出ない
//!   ・文字は 1 行の高さが枠に入る（DrawText は枠で切るので、枠が低いと文字が欠ける）

use pc_base::errors::Kind;
use pc_base::{py, Result};
use pc_imaging::converter::SourceInfo;
use pc_imaging::Raster;
use pc_print::job::{fit_problems, plan_pages, Placed, PrintPhoto};
use pc_print::layout::{self as lay, page_frame, PageFrame, PrintSettings, Rect};
use pc_print::render::{draw_page, Align, Painter, Step};
use pc_print::win_printer::{self as wp, PageMetrics};

/// プリンターの印刷できない縁（ミリ。左・上・右・下）
const EDGES: [[f64; 4]; 6] = [
    [0.0, 0.0, 0.0, 0.0],     // Microsoft Print to PDF など（縁なし）
    [4.23, 4.23, 4.23, 4.23], // よくあるレーザープリンター（1/6 インチ）
    [3.0, 3.0, 3.0, 5.0],     // インクジェット（下が 5mm ちょうど）
    [3.4, 3.0, 3.4, 12.7],    // 下が広いインクジェット（1/2 インチ）
    [6.35, 6.35, 6.35, 6.35], // 縁が 5mm より広いプリンター
    [5.0, 4.99, 5.01, 0.0],   // 境目ちょうどの値
];
const DPIS: [(i64, i64); 4] = [(600, 600), (300, 300), (360, 360), (1200, 600)];
const MARGINS: [f64; 4] = [5.0, 10.0, 15.0, 20.0];
const PHOTO_SIZES: [(usize, usize); 7] = [(4032, 3024), (3024, 4032), (1000, 1000), (6000, 400), (400, 6000), (640, 480), (17, 23)];

fn photos() -> Vec<PrintPhoto> {
    let mut v: Vec<PrintPhoto> = PHOTO_SIZES.iter().enumerate().map(|(i, &(width, height))| {
        let name = format!("IMG_{i:04}_とても長いファイル名の写真_第2ライン段替え作業の記録.jpg");
        let info = SourceInfo { path: name.clone().into(), format: "jpeg", width, height, orientation: 1, stored_size: (0, 0), rotation: 0,
            file_size: 0, taken: Some("2024:07:01 09:30:15".into()) };
        PrintPhoto::new(name, Some(info))
    }).collect();
    v.insert(3, PrintPhoto::new("壊れた写真.jpg", None)); // 読めない写真（灰色の枠と文字）
    v
}

/// 用紙と縁から、プリンターが返す GetDeviceCaps の値を作る。
fn simulated_printer(paper_mm: (f64, f64), edges: [f64; 4], dpi: (i64, i64)) -> PageMetrics {
    let (dx, dy) = (dpi.0 as f64, dpi.1 as f64);
    let px = (py::round(paper_mm.0 / 25.4 * dx), py::round(paper_mm.1 / 25.4 * dy));
    let dots = |e: f64, d: f64| (e / 25.4 * d).ceil() as i64;
    let [left, top, right, bottom] = [dots(edges[0], dx), dots(edges[1], dy), dots(edges[2], dx), dots(edges[3], dy)];
    wp::page_metrics(|index| (match index {
        wp::LOGPIXELSX => dpi.0,
        wp::LOGPIXELSY => dpi.1,
        wp::PHYSICALWIDTH => px.0,
        wp::PHYSICALHEIGHT => px.1,
        wp::PHYSICALOFFSETX => left,
        wp::PHYSICALOFFSETY => top,
        wp::HORZRES => px.0 - left - right,
        wp::VERTRES => px.1 - top - bottom,
        _ => unreachable!(),
    }) as i32).unwrap()
}

/// 描いた範囲を、プリンターの点で記録するだけの描く先（win_printer と同じ呼ばれ方）。
struct DotPainter { dpi: (i64, i64), offset: (i64, i64), drawn: Vec<(i64, i64, i64, i64)>, short_text: Vec<String> }

impl Painter for DotPainter {
    fn dpi(&self) -> (i64, i64) { self.dpi }
    fn image(&mut self, _: &Raster, rect: &Rect) -> Result<()> {
        self.drawn.push(lay::to_device(rect, self.dpi, self.offset));
        Ok(())
    }
    fn text(&mut self, text: &str, rect: &Rect, height_mm: f64, _: Align, _: bool) {
        self.drawn.push(lay::to_device(rect, self.dpi, self.offset));
        if height_mm * lay::TEXT_LINE > rect.h + 1e-9 { // 1 行の高さが枠に入らない文字
            self.short_text.push(text.into());
        }
    }
    fn placeholder(&mut self, rect: &Rect, message: &str) { // 枠を塗ってから文字を書く
        self.drawn.push(lay::to_device(rect, self.dpi, self.offset));
        self.text(message, rect, lay::PLACEHOLDER_TEXT_MM, Align::Center, false);
    }
    fn load(&mut self, _: &Placed, _: &PrintSettings, _: Step) -> Result<Raster> { Raster::new(1, 1, vec![128, 128, 128, 255]) } // 写真の中身は読まない
}

/// 記録した点の範囲が、余白の内側・印刷できる範囲の内側にあるか。
fn check_page_dots(p: &DotPainter, m: &PageMetrics, s: &PrintSettings) {
    let (width, height) = s.page_size();
    let [left, top, right, bottom] = lay::margins(s);
    for &(x, y, w, h) in &p.drawn {
        let at = |v: i64, d: i64| v as f64 * 25.4 / d as f64;
        let (x0, y0) = (at(x + m.offset.0, m.dpi.0), at(y + m.offset.1, m.dpi.1));
        let (x1, y1) = (at(x + m.offset.0 + w, m.dpi.0), at(y + m.offset.1 + h, m.dpi.1));
        // プリンターが印刷できる範囲の内側
        let ok = x >= 0 && y >= 0 && x + w <= m.printable_px.0 && y + h <= m.printable_px.1
            // 用紙の端からの余白の内側（点を用紙の上のミリに戻して比べる）
            && x0 >= left - 1e-9 && y0 >= top - 1e-9 && x1 <= width - right + 1e-9 && y1 <= height - bottom + 1e-9
            // どの辺も、指定した余白（5mm など）より内側
            && x0 >= s.margin_mm - 1e-9 && y1 <= height - s.margin_mm + 1e-9;
        assert!(ok, "点 {:?} がはみ出し: {s:?} {m:?}", (x, y, w, h));
    }
    assert!(p.short_text.is_empty(), "{:?}: {s:?}", p.short_text);
}

#[test]
fn every_combination_fits_inside_margin() {
    // 並べ方 12 種 × 向き × 文字 × タイトル × ページ番号 × 合わせ方 × 回す × 余白 4 種 × プリンターの縁 6 種 × 細かさ 4 種
    let photos = photos();
    let (mut all, mut checked, mut pages_drawn, mut skipped) = (0, 0, 0, 0);
    for index in 0..12 * 2 * 2 * 2 * 2 * 2 * 2 * 4 {
        let mut rest = index;
        let mut pick = |n: usize| { let i = rest % n; rest /= n; i };
        let arrangement = &lay::ARRANGEMENTS[pick(12)];
        let base = PrintSettings {
            arrangement: arrangement.key.into(),
            orientation: [lay::PORTRAIT, lay::LANDSCAPE][pick(2)].into(),
            caption: [lay::CAPTION_NONE, lay::CAPTION_NAME_DATE][pick(2)].into(),
            title: "第2ライン 段替え作業の記録".repeat(3 * pick(2)),
            page_numbers: pick(2) == 0,
            fit: [lay::FIT_WHOLE, lay::FIT_FILL][pick(2)].into(),
            auto_rotate: pick(2) == 1,
            margin_mm: MARGINS[pick(4)],
            ..Default::default()
        };
        for (edges, dpi) in EDGES.iter().flat_map(|e| DPIS.map(|d| (*e, d))) {
            all += 1;
            let m = simulated_printer(base.page_size(), edges, dpi);
            let s = PrintSettings { printer_edges_mm: m.edges_mm(), ..base.clone() };
            let f = match page_frame(&s) {
                Ok(f) => f,
                Err(e) => { // 大きな余白で L 判などが入らない：並べる前に断る（画面に理由を出す）
                    skipped += 1;
                    assert_eq!(e.kind, Kind::Value);
                    assert!(arrangement.cell_mm.is_some() || s.margin_mm >= 15.0, "{s:?}");
                    continue;
                }
            };
            let pages = plan_pages(&photos, &s, Some(&f)).unwrap();
            // 印刷の前の確かめ（印刷で使うものと同じ）が「全部収まる」と言う
            assert_eq!(fit_problems(&pages, &f, &s, Some(m.dpi), m.offset, Some(m.printable_px)), Vec::<String>::new());
            // 実際に描く手順で描き、点の範囲を確かめる（最初と最後のページ）
            let last = pages.len() - 1;
            for page in [&pages[0]].into_iter().chain((last > 0).then(|| &pages[last])) {
                let mut painter = DotPainter { dpi: m.dpi, offset: m.offset, drawn: vec![], short_text: vec![] };
                draw_page(&mut painter, page, &f, &s, None, None).unwrap();
                check_page_dots(&painter, &m, &s);
                pages_drawn += 1;
            }
            checked += 1;
        }
    }
    assert_eq!(all, 73_728);
    // 前の版（Python）で同じ組み合わせを数えた値
    assert_eq!((checked, pages_drawn, skipped), PYTHON_COUNTS);
}
const PYTHON_COUNTS: (usize, usize, usize) = (73_728, 114_480, 0);

#[test]
fn default_margin_is_5mm() {
    let s = PrintSettings { arrangement: "1".into(), page_numbers: false, ..Default::default() };
    assert_eq!(s.margin_mm, 5.0);
    let photo = page_frame(&s).unwrap().slots[0].photo;
    assert!((photo.x - 5.0).abs() < 1e-7 && (photo.bottom() - 292.0).abs() < 1e-7);
}

#[test]
fn wide_printer_edge_widens_only_that_side() {
    let s = PrintSettings { arrangement: "1".into(), page_numbers: false, printer_edges_mm: [4.23, 4.23, 4.23, 12.7], ..Default::default() };
    assert_eq!(lay::margins(&s), [5.0, 5.0, 5.0, 12.7 + lay::EDGE_SAFETY_MM]);
    assert_eq!(lay::widened_sides(&s), [("下", 12.7, 12.7 + lay::EDGE_SAFETY_MM)]);
    let photo = page_frame(&s).unwrap().slots[0].photo;
    assert!((photo.x - 5.0).abs() < 1e-7 && (photo.bottom() - (297.0 - 13.2)).abs() < 1e-7);
}

#[test]
fn edges_read_from_printer() {
    let m = simulated_printer((210.0, 297.0), [4.23, 4.23, 4.23, 12.7], (600, 600));
    let [left, _, _, bottom] = m.edges_mm();
    assert!(left >= 4.23 && (12.7..12.8).contains(&bottom)); // 切り上げ（小さく見積もらない）
    assert_eq!(m.orientation(), lay::PORTRAIT);
    assert_eq!(simulated_printer((297.0, 210.0), [0.0; 4], (300, 300)).orientation(), lay::LANDSCAPE);
    assert_eq!(wp::page_metrics(|_| 0).unwrap_err().kind, Kind::Print);
}

#[test]
fn rounding_never_goes_outside() {
    for dpi in [72, 96, 203, 300, 360, 600, 720, 1200, 2400] {
        for mm in [5.0, 5.01, 4.99, 12.345, 100.0, 292.0] {
            let (x, y, w, h) = lay::to_device(&Rect::new(mm, mm, 3.3, 7.7), (dpi, dpi), (0, 0));
            let at = |v: i64| v as f64 / dpi as f64 * 25.4;
            assert!(at(x) >= mm - 1e-9 && at(x + w) <= mm + 3.3 + 1e-9 && at(y + h) <= mm + 7.7 + 1e-9);
        }
    }
}

#[test]
fn check_catches_layout_that_ignores_printer_edges() {
    // 縁を見ずに 5mm で並べたものを、下 12.7mm が印刷できないプリンターに出そうとすると、止める
    let s = PrintSettings::default();
    let f = page_frame(&s).unwrap();
    let pages = plan_pages(&photos(), &s, Some(&f)).unwrap();
    let m = simulated_printer((210.0, 297.0), [4.23, 4.23, 4.23, 12.7], (600, 600));
    let problems = fit_problems(&pages, &f, &s, Some(m.dpi), m.offset, Some(m.printable_px));
    assert!(problems.iter().any(|p| p.contains("印刷できる範囲からはみ出します")), "{problems:?}");
    // 余白を小さくしたつもりのずれ（枠が余白の外）も見つける
    let bad = PageFrame { footer: Some(Rect::new(3.0, 288.0, 204.0, 6.0)), ..f };
    assert!(fit_problems(&[], &bad, &s, None, (0, 0), None).iter().any(|p| p.contains("ページ番号")));
}
