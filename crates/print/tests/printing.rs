//! A4 に並べて印刷する機能の試験（tests/test_printing.py と同じ場面）。
//! プリンターへの出力はここでは動かせないため、同じ描く手順を確認用の画像に描いて、写真の位置・大きさ・文字を確かめる。

use std::path::PathBuf;
use std::sync::atomic::{AtomicU32, Ordering};

use pc_base::errors::Kind;
use pc_base::PcError;
use pc_imaging::{png_codec, Raster};
use pc_print::job::{inspect_photos, plan_pages};
use pc_print::layout::{self as lay, page_frame, PrintSettings, Rect};
use pc_print::render::{draw_page, load_for_print, RasterPainter};
use pc_print::win_printer::{self as wp, PrinterInfo};

struct Dir(PathBuf);
impl Dir {
    fn new() -> Self {
        static N: AtomicU32 = AtomicU32::new(0);
        let d = std::env::temp_dir().join(format!("pc-print-{}-{}", std::process::id(), N.fetch_add(1, Ordering::Relaxed)));
        std::fs::create_dir_all(&d).unwrap();
        Dir(d)
    }
    fn write(&self, name: &str, data: &[u8]) -> PathBuf {
        std::fs::write(self.0.join(name), data).unwrap();
        self.0.join(name)
    }
    fn solid(&self, name: &str, w: usize, h: usize, (r, g, b): (u8, u8, u8)) -> PathBuf {
        self.write(name, &png(w, h, |_| [b, g, r, 255]))
    }
}
impl Drop for Dir { fn drop(&mut self) { let _ = std::fs::remove_dir_all(&self.0); } }

fn png(w: usize, h: usize, pixel: impl Fn(usize) -> [u8; 4]) -> Vec<u8> {
    png_codec::encode_png(&Raster::new(w, h, (0..w * h).flat_map(|i| pixel(i % w)).collect()).unwrap()).unwrap()
}
fn pixel_at(p: &RasterPainter, x: i64, y: i64) -> (u8, u8, u8) {
    let i = (y as usize * p.width + x as usize) * 4;
    (p.data[i + 2], p.data[i + 1], p.data[i])
}
fn close(a: f64, b: f64) { assert!((a - b).abs() < 1e-7, "{a} ≠ {b}"); }
fn base(arrangement: &str) -> PrintSettings { PrintSettings { arrangement: arrangement.into(), ..Default::default() } }

#[test]
fn four_on_a4_portrait() {
    let f = page_frame(&PrintSettings { page_numbers: false, margin_mm: 10.0, ..base("4") }).unwrap();
    assert_eq!(f.per_page(), 4);
    let (first, last) = (f.slots[0].photo, f.slots[3].photo);
    close(first.x, 10.0);
    close(first.y, 10.0);
    close(last.right(), 200.0);
    close(last.bottom(), 287.0);
    close(first.w, (190.0 - 4.0) / 2.0);
}

#[test]
fn landscape_swaps_grid() {
    let columns = |f: &lay::PageFrame| { let mut v: Vec<String> = f.slots.iter().map(|s| s.cell.x.to_string()).collect(); v.sort(); v.dedup(); v.len() };
    let portrait = page_frame(&base("6")).unwrap();
    let landscape = page_frame(&PrintSettings { orientation: lay::LANDSCAPE.into(), ..base("6") }).unwrap();
    assert_eq!((portrait.size, landscape.size), ((210.0, 297.0), (297.0, 210.0)));
    assert_eq!((columns(&portrait), columns(&landscape)), (2, 3)); // 縦は 2 列 × 3 行、横は 3 列 × 2 行
}

#[test]
fn title_caption_footer() {
    let f = page_frame(&PrintSettings { title: "記録".into(), caption: lay::CAPTION_NAME.into(), margin_mm: 10.0, ..base("1") }).unwrap();
    assert!(f.title.is_some() && f.footer.is_some());
    let caption = f.slots[0].caption.unwrap();
    close(f.slots[0].photo.y, 10.0 + lay::TITLE_MM);
    close(caption.h, lay::CAPTION_MM);
    close(caption.bottom(), 297.0 - 10.0 - lay::FOOTER_MM);
}

#[test]
fn fixed_size_photos() {
    let f = page_frame(&base("L")).unwrap();
    assert_eq!(f.per_page(), 4); // A4 縦に L 判は 2 × 2
    for s in &f.slots {
        close(s.photo.w, 89.0);
        close(s.photo.h, 127.0);
        assert!(s.photo.x >= 10.0);
    }
    let two = page_frame(&base("2L")).unwrap();
    assert_eq!(two.per_page(), 2); // 横向きの枠にすれば 2 枚入る
    close(two.slots[0].photo.w, 178.0);
    assert_eq!(page_frame(&PrintSettings { margin_mm: 60.0, ..base("2L") }).unwrap_err().kind, Kind::Value);
}

#[test]
fn paginate() {
    let f = page_frame(&base("4")).unwrap();
    assert_eq!(lay::paginate(&(0..9).collect::<Vec<_>>(), &f).iter().map(Vec::len).collect::<Vec<_>>(), [4, 4, 1]);
    assert_eq!((lay::page_count(9, &f), lay::page_count(0, &f)), (3, 0));
}

#[test]
fn place_and_rotate() {
    let bx = Rect::new(0.0, 0.0, 100.0, 50.0);
    assert!(lay::should_rotate((3000, 4000), bx, true));
    assert!(!lay::should_rotate((3000, 4000), bx, false));
    assert!(!lay::should_rotate((4000, 3000), bx, true));
    let whole = lay::place((4000, 3000), bx, lay::FIT_WHOLE, false);
    close(whole.h, 50.0);
    close(whole.w, 50.0 * 4.0 / 3.0);
    close(whole.x, (100.0 - whole.w) / 2.0); // 真ん中に置く
    assert_eq!(lay::place((4000, 3000), bx, lay::FIT_FILL, false), bx);
}

#[test]
fn decode_size() {
    // A4 いっぱい（190mm）に 600dpi で描く → 300dpi 相当で読み込む
    let (mm, px) = ((190.0, 142.5), (4488, 3366));
    let size = |source, rotate, upscale| lay::decode_size(source, px, mm, lay::FIT_WHOLE, rotate, lay::MAX_PRINT_DPI, upscale);
    let full = 190.0 / 25.4 * 300.0;
    assert!((size((4000, 3000), false, false).0 as f64 - full).abs() <= 2.0);
    assert_eq!(size((400, 300), false, false), (400, 300)); // 小さな写真は拡大しない（プリンターに任せる）
    assert!((size((400, 300), false, true).0 as f64 - full).abs() <= 2.0); // 加工するときは、印刷の細かさまで拡大する
    assert_eq!(size((300, 400), true, false), (400, 300)); // 回すときは、元の写真の縦横を入れ替えて考える
}

#[test]
fn to_device_and_captions() {
    let r = Rect::new(25.4, 50.8, 25.4, 12.7);
    assert_eq!(lay::to_device(&r, (600, 600), (0, 0)), (600, 1200, 600, 300));
    assert_eq!(lay::to_device(&r, (600, 600), (100, 50)), (500, 1150, 600, 300));
    let taken = Some("2024:07:01 09:30:15");
    assert_eq!(lay::format_taken(taken), "2024/07/01 09:30");
    assert_eq!(lay::format_taken(None), "");
    assert_eq!(lay::caption_text(lay::CAPTION_NAME_DATE, "a.jpg", taken), "a.jpg　2024/07/01 09:30");
    assert_eq!(lay::caption_text(lay::CAPTION_NAME_DATE, "a.jpg", None), "a.jpg");
    assert_eq!(lay::caption_text(lay::CAPTION_DATE, "a.jpg", None), "");
    assert_eq!(lay::caption_text(lay::CAPTION_NONE, "a.jpg", taken), "");
}

#[test]
fn draws_photos_in_place() {
    let d = Dir::new();
    let files = [d.solid("red.png", 400, 300, (220, 20, 20)), d.solid("blue.png", 300, 400, (20, 20, 220)), d.write("broken.jpg", b"\xff\xd8\xffbroken")];
    let photos = inspect_photos(&files, None, None).unwrap();
    assert_eq!(photos.iter().map(|p| p.ok()).collect::<Vec<_>>(), [true, true, false]);
    let s = PrintSettings { caption: lay::CAPTION_NAME.into(), title: "第2ライン".into(), ..base("4") };
    let f = page_frame(&s).unwrap();
    let pages = plan_pages(&photos, &s, Some(&f)).unwrap();
    assert_eq!(pages.len(), 1);
    let mut painter = RasterPainter::new(f.size, 50);
    let (drawn, issues) = draw_page(&mut painter, &pages[0], &f, &s, None, None).unwrap();
    assert_eq!((drawn, issues.len()), (2, 1));
    assert_eq!(painter.placeholders, ["読み込めません：broken.jpg"]);
    for (placed, color) in pages[0].placed.iter().zip([(220, 20, 20), (20, 20, 220)]) {
        let (x, y, w, h) = lay::to_device(&placed.drawn, painter.dpi, (0, 0));
        assert_eq!(pixel_at(&painter, x + w / 2, y + h / 2), color);
        assert_eq!(pixel_at(&painter, x + 2, y + 2), color);
    }
    // 写真全体を入れる：横長の写真は枠の上下に紙の白が残る
    let (x, y, w, _) = lay::to_device(&pages[0].placed[0].slot.photo, painter.dpi, (0, 0));
    assert_eq!(pixel_at(&painter, x + w / 2, y + 1), (255, 255, 255));
    assert_eq!(painter.texts.iter().map(|t| t.0.as_str()).collect::<Vec<_>>(), ["第2ライン", "red.png", "blue.png", "broken.jpg", "1 / 1"]);
}

#[test]
fn fill_and_rotate() {
    let d = Dir::new();
    let photos = inspect_photos(&[d.solid("wide.png", 400, 100, (30, 160, 60))], None, None).unwrap();
    let fill = |a: &str| PrintSettings { fit: lay::FIT_FILL.into(), auto_rotate: true, page_numbers: false, ..base(a) };
    assert!(!plan_pages(&photos, &fill("2"), None).unwrap()[0].placed[0].rotate); // 2 枚並べの枠は横長なので回さない
    let s = fill("1");
    let f = page_frame(&s).unwrap();
    let pages = plan_pages(&photos, &s, Some(&f)).unwrap();
    assert!(pages[0].placed[0].rotate); // 1 枚の枠は縦長なので、横長の写真を回す
    let mut painter = RasterPainter::new(f.size, 30);
    draw_page(&mut painter, &pages[0], &f, &s, None, None).unwrap();
    let (at, decoded) = painter.images[0];
    assert_eq!(at, lay::to_device(&f.slots[0].photo, painter.dpi, (0, 0))); // 枠いっぱい
    assert!(decoded.1 > decoded.0); // 回した結果、縦長で読み込んでいる
    assert_eq!(pixel_at(&painter, at.0 + 1, at.1 + 1), (30, 160, 60));
}

#[test]
fn enhance_upscales_then_sharpens() {
    let d = Dir::new();
    let photos = inspect_photos(&[d.solid("small.png", 40, 30, (90, 90, 90))], None, None).unwrap();
    for (mode, upscale) in [("none", false), ("sharp", false), ("strong", false), ("smooth", true)] {
        let s = PrintSettings { page_numbers: false, enhance: mode.into(), ..base("1") };
        let f = page_frame(&s).unwrap();
        let mut painter = RasterPainter::new(f.size, 40);
        assert_eq!(draw_page(&mut painter, &plan_pages(&photos, &s, None).unwrap()[0], &f, &s, None, None).unwrap().0, 1);
        let ((x, y, w, h), decoded) = painter.images[0];
        if upscale { // 滑らかに：印刷の細かさまで拡大してからならす（縦横比を保つための 1 点の違いは許す）
            assert!((decoded.0 as i64 - w).abs() <= 1 && (decoded.1 as i64 - h).abs() <= 1);
        } else { // 元の細かさで加工し、拡大はプリンターに任せる
            assert_eq!(decoded, (40, 30));
        }
        assert_eq!(pixel_at(&painter, x + w / 2, y + h / 2), (90, 90, 90));
    }
}

#[test]
fn steps_and_cancel_within_one_photo() {
    let d = Dir::new();
    let photos = inspect_photos(&[d.solid("p.png", 60, 40, (10, 200, 10))], None, None).unwrap();
    let s = PrintSettings { page_numbers: false, enhance: "strong".into(), ..base("1") };
    let f = page_frame(&s).unwrap();
    let page = &plan_pages(&photos, &s, None).unwrap()[0];
    let mut steps = vec![];
    draw_page(&mut RasterPainter::new(f.size, 30), page, &f, &s, None, Some(&mut |_, part, t| { steps.push((part, t.to_string())); Ok(()) })).unwrap();
    assert!(steps.is_sorted_by(|a, b| a.0 <= b.0)); // 戻らない
    assert_eq!((steps[0].0, steps.last().unwrap().0), (0.0, 0.9));
    assert!(steps.iter().any(|t| t.1.contains("強く"))); // 加工中であることを知らせる
    assert!(steps.iter().any(|t| t.1.contains("強さ3")));

    // 中止は「読み込めません」として記録しない
    let mut painter = RasterPainter::new(f.size, 30);
    let stopped = draw_page(&mut painter, page, &f, &s, None, Some(&mut |_, part, _| if part > 0.0 { Err(PcError::cancelled()) } else { Ok(()) }));
    assert!(stopped.unwrap_err().is_cancelled());
    assert!(painter.placeholders.is_empty());
}

#[test]
fn strength_reaches_print() {
    // ぼやけた縦の境目：強さを上げるほど、境目の暗い側が暗く印刷される
    let row: Vec<u8> = [vec![60; 30], vec![90, 130, 170], vec![200; 30]].concat();
    let d = Dir::new();
    let photos = inspect_photos(&[d.write("edge.png", &png(row.len(), 40, |x| [row[x], row[x], row[x], 255]))], None, None).unwrap();
    let value = |level| {
        let s = PrintSettings { page_numbers: false, enhance: "strong".into(), enhance_level: level, ..base("1") };
        let page = &plan_pages(&photos, &s, None).unwrap()[0];
        let image = load_for_print(&page.placed[0], &s, (50, 50), &mut |_, _| Ok(())).unwrap();
        image.data[(20 * image.width + 30) * 4]
    };
    assert!(value(1) > value(5));
}

#[test]
fn page_numbers_across_pages() {
    let d = Dir::new();
    let paths: Vec<_> = (0..5).map(|i| d.solid(&format!("{i}.png"), 40, 30, (i * 20, 0, 0))).collect();
    let pages = plan_pages(&inspect_photos(&paths, None, None).unwrap(), &base("2"), None).unwrap();
    assert_eq!(pages.iter().map(|p| p.footer_text()).collect::<Vec<_>>(), ["1 / 3", "2 / 3", "3 / 3"]);
    assert_eq!(pages.iter().map(|p| p.placed.len()).collect::<Vec<_>>(), [2, 2, 1]);
    let v = pages[0].to_json(); // 画面の見本に渡す形
    assert_eq!((v["placed"][1]["photo"]["name"].as_str(), v["placed"][0]["drawn"]["w"].as_f64()), (Some("1.png"), Some(pages[0].placed[0].drawn.w)));
}

#[test]
fn settings_go_through_json() {
    let s = PrintSettings { title: "記録".into(), margin_mm: 7.5, printer_edges_mm: [1.0, 2.0, 3.0, 4.0], enhance_level: 5, ..base("L") };
    assert_eq!(PrintSettings::from_json(&s.to_json()), s);
    assert_eq!(PrintSettings::from_json(&serde_json::json!({})), PrintSettings::default());
}

#[test]
fn devmode() {
    let mut data = vec![0u8; 220];
    data[72] = 0x4 | 0x8; // 用紙の長さ・幅の指定が入っている
    let patched = wp::patch_devmode(&data, Some(lay::LANDSCAPE), true, Some(3));
    assert_eq!(wp::read_devmode(&patched), (9, lay::LANDSCAPE, 3));
    let fields = u32::from_le_bytes(patched[72..76].try_into().unwrap());
    assert_eq!(fields, wp::DM_ORIENTATION | wp::DM_PAPERSIZE | wp::DM_COPIES | wp::DM_COLLATE); // 長さ・幅の指定は外す
    assert_eq!(patched[100..102], [1, 0]); // 1 部ずつまとめて
    assert_eq!(patched.len(), data.len()); // プリンター固有の部分はそのまま
    assert_eq!(wp::read_devmode(&wp::patch_devmode(&patched, Some(lay::PORTRAIT), false, None)), (9, lay::PORTRAIT, 3));
    assert_eq!(wp::patch_devmode(b"short", Some(lay::PORTRAIT), false, None), b"short");
    assert_eq!(wp::read_devmode(b""), (0, lay::PORTRAIT, 1));
}

#[test]
fn parse_pages() {
    for (text, expected) in [("2", (2, 2)), ("2-4", (2, 4)), ("２〜５", (2, 5)), (" 1 - 3 ", (1, 3))] {
        assert_eq!(wp::parse_pages(text, 5).unwrap(), expected);
    }
    for bad in ["", "0", "3-2", "6", "a", "1-2-3"] {
        assert_eq!(wp::parse_pages(bad, 5).unwrap_err().kind, Kind::Value, "{bad}");
    }
}

#[test]
fn printer_names() {
    let p = |name: &str, is_default| PrinterInfo { name: name.into(), is_default };
    assert!(p("Microsoft Print to PDF", false).is_pdf());
    assert!(!p("LASER LP-100", false).is_pdf());
    assert!(p("LASER LP-100", true).label().contains("いつも使う"));
    assert_eq!(wp::is_available(), cfg!(windows));
}
