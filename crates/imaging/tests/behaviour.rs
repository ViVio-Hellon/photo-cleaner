//! 前からある試験（tests/test_imaging.py・test_batch.py・test_enhance.py・test_gui_support.py）の場面。
use std::path::{Path, PathBuf};
use std::sync::atomic::Ordering;

use chrono::TimeZone;
use pc_base::diagnostics::{S_APPLEDOUBLE, W_NOT_AN_IMAGE};
use pc_base::errors::Kind;
use pc_base::models::{ERROR, SKIPPED, WARNING};
use pc_base::{py, Cancel};
use pc_imaging::batch::{self, collect_images, convert_many, BatchOptions, SizeRule};
use pc_imaging::converter::{self, ConvertRequest, ResizeSpec};
use pc_imaging::enhance::{self as en, enhance, Options};
use pc_imaging::raster::{self as rs, Raster};
use pc_imaging::{geometry as geo, gif_codec, png_codec, thumbnail, webp_codec, wic};

fn noise(width: usize, height: usize, alpha: Option<u8>) -> Raster {
    let mut s = 88172645463325252u64 ^ (width * 7919 + height) as u64;
    let mut next = || { s ^= s << 13; s ^= s >> 7; s ^= s << 17; (s >> 24) as u8 };
    let mut data: Vec<u8> = (0..width * height * 4).map(|_| next()).collect();
    if let Some(a) = alpha { data.iter_mut().skip(3).step_by(4).for_each(|v| *v = a); }
    Raster::new(width, height, data).unwrap()
}
fn pixel(r: &Raster, x: usize, y: usize) -> &[u8] { &r.data[(y * r.width + x) * 4..][..4] }
/// 同じ行を並べた灰色の画像
fn gray(row: &[u8], height: usize) -> Raster {
    let line: Vec<u8> = row.iter().flat_map(|v| [*v, *v, *v, 255]).collect();
    Raster::new(row.len(), height, line.repeat(height)).unwrap()
}
fn run(r: &Raster, mode: &str, strength: i64) -> Raster { enhance(r, mode, Options { strength, ..Default::default() }).unwrap() }
fn samples(name: &str) -> Vec<u8> {
    let v: serde_json::Value = serde_json::from_str(include_str!("golden/samples.json")).unwrap();
    let s = v[name].as_str().unwrap().to_string();
    (0..s.len()).step_by(2).map(|i| u8::from_str_radix(&s[i..i + 2], 16).unwrap()).collect()
}

struct Dir(PathBuf);
impl Dir {
    fn new(name: &str) -> Dir {
        wic::DISABLED.store(true, Ordering::Relaxed);
        let d = std::env::temp_dir().join(format!("pc-imaging-{name}-{}", std::process::id())).join("写真");
        std::fs::create_dir_all(&d).unwrap();
        Dir(d)
    }
    fn write(&self, name: &str, data: &[u8]) -> PathBuf {
        let p = self.0.join(name);
        std::fs::create_dir_all(p.parent().unwrap()).unwrap();
        std::fs::write(&p, data).unwrap();
        p
    }
    fn png(&self, name: &str, w: usize, h: usize) -> PathBuf { self.write(name, &png_codec::encode_png(&noise(w, h, Some(255))).unwrap()) }
    fn beside(&self, name: &str) -> PathBuf { self.0.parent().unwrap().join(name) }
}
impl Drop for Dir { fn drop(&mut self) { let _ = std::fs::remove_dir_all(self.0.parent().unwrap()); } }

// ---------------------------------------------------------------- 画素

#[test]
fn rotations_and_orientation() {
    let r = noise(3, 2, None);
    let r90 = rs::rotate_90(&r);
    assert_eq!((r90.width, r90.height), (2, 3));
    assert_eq!(pixel(&r90, 1, 0), pixel(&r, 0, 0)); // 左上は、時計回りで右上へ
    assert_eq!(pixel(&rs::rotate_270(&r), 0, 2), pixel(&r, 0, 0));
    assert_eq!(pixel(&rs::rotate_180(&r), 2, 1), pixel(&r, 0, 0));
    assert_eq!(pixel(&rs::flip_horizontal(&r), 2, 0), pixel(&r, 0, 0));
    assert_eq!(pixel(&rs::flip_vertical(&r), 0, 1), pixel(&r, 0, 0));
    // 向き 6 の写真（横長に記録・縦長に表示）は、時計回りに 90 度で正しくなる
    assert_eq!(rs::apply_orientation(r.clone(), 6), r90);
    for o in 1..9 {
        let out = rs::apply_orientation(r.clone(), o);
        assert_eq!((out.width, out.height), rs::oriented_size(3, 2, o));
    }
}

#[test]
fn crop_pad_flatten_resize() {
    let r = noise(5, 4, None);
    let c = rs::crop(&r, 1, 1, 3, 2).unwrap();
    assert_eq!(pixel(&c, 0, 0), pixel(&r, 1, 1));
    let p = rs::pad(&c, 7, 6, 2, 2).unwrap();
    assert_eq!(pixel(&p, 0, 0), [255; 4]);
    assert_eq!(pixel(&p, 2, 2), pixel(&c, 0, 0));
    assert!(rs::flatten(r.clone()).is_opaque());
    assert_eq!(rs::crop(&r, 4, 0, 3, 1).unwrap_err().kind, Kind::Value);
    let solid = Raster::new(10, 6, [16, 32, 48, 255].repeat(60)).unwrap();
    assert_eq!(rs::resize(&solid, 3, 2).unwrap().data, [16, 32, 48, 255].repeat(6)); // 単色は単色のまま
    assert_eq!(rs::check_size(70_000, 10).unwrap_err().kind, Kind::ImageTooLarge);
}

#[test]
fn geometry() {
    assert_eq!(geo::size_from_ratio(Some((16, 9)), (4032, 3024), Some(1920), None).unwrap(), (1920, 1080));
    assert_eq!(geo::size_from_ratio(Some((3, 4)), (4032, 3024), None, Some(1600)).unwrap(), (1200, 1600));
    assert_eq!(geo::size_from_ratio(None, (4032, 3024), Some(1000), None).unwrap(), (1000, 750)); // 元の比率
    assert_eq!(geo::parse_ratio("16：9").unwrap(), (16, 9));
    assert_eq!(geo::parse_ratio("1.91:1").unwrap(), (191, 100));
    assert!(geo::parse_ratio("abc").is_err());
    let plan = geo::plan((4032, 3024), Some((1920, 1080)), geo::FIT_CROP).unwrap();
    assert_eq!((plan.crop, plan.scaled, plan.needs_pad()), ((0, 378, 4032, 2268), (1920, 1080), false)); // 上下を同じだけ切る
    let plan = geo::plan((3024, 4032), Some((1080, 1080)), geo::FIT_PAD).unwrap();
    assert_eq!((plan.scaled, plan.offset, plan.needs_pad()), ((810, 1080), (135, 0), true));
    let plan = geo::plan((100, 50), Some((100, 50)), geo::FIT_CROP).unwrap();
    assert!(!(plan.needs_crop() || plan.needs_scale() || plan.needs_pad()));
    assert!(geo::validate_size(0, 10).is_err() && geo::validate_size(20_000, 10).is_err());
}

#[test]
fn codecs() {
    for alpha in [Some(255), None] {
        let r = noise(13, 9, alpha);
        let data = png_codec::encode_png(&r).unwrap();
        assert_eq!(png_codec::read_size(&data).unwrap(), Some((13, 9)));
        assert_eq!(png_codec::decode_png(&data).unwrap(), r);
    }
    assert_eq!(png_codec::decode_png(&samples("tiff.png")).unwrap().width, 8);
    let mut few = noise(64, 48, Some(255));
    few.data.chunks_exact_mut(4).for_each(|p| { p[0] &= 0xC0; p[1] &= 0x80; p[2] &= 0xC0; });
    let data = gif_codec::encode_gif(&few);
    assert_eq!(gif_codec::read_size(&data).unwrap(), Some((64, 48)));
    assert_eq!(gif_codec::decode_gif(&data).unwrap(), few); // 256 色までは、そのままの色
    assert_eq!(gif_codec::decode_gif(&gif_codec::encode_gif(&noise(50, 40, Some(255)))).unwrap().width, 50);
    let data = webp_codec::encode_webp(&noise(17, 11, None), None).unwrap();
    assert_eq!(u32::from_le_bytes(data[4..8].try_into().unwrap()) as usize + 8, data.len());
    assert_eq!(webp_codec::read_size(&data), Some((17, 11)));
    let wide = Raster::new(16_385, 1, vec![0; 16_385 * 4]).unwrap();
    assert_eq!(webp_codec::encode_webp(&wide, None).unwrap_err().kind, Kind::ImageTooLarge);
    let lengths = webp_codec::code_lengths(&(0..30).map(|i| 1u64 << i).collect::<Vec<_>>(), 15); // 偏りが大きいと長くなりがち
    assert!(lengths.iter().all(|n| *n <= 15));
    assert_eq!(lengths.iter().map(|n| 0.5f64.powi(*n as i32)).sum::<f64>(), 1.0); // 符号として完全
}

#[test]
fn thumbnails() {
    let ppm = |buf: &[u8]| thumbnail::bgra_to_ppm(buf, 2, 1);
    assert_eq!(ppm(&[10, 20, 30, 255, 1, 2, 3, 255]), b"P6 2 1 255\n\x1e\x14\x0a\x03\x02\x01");
    assert_eq!(ppm(&[10, 20, 30, 0, 1, 2, 3, 0])[11..], [30, 20, 10, 3, 2, 1]); // 透明度が全部 0 = 透明度なしの画像
    assert_eq!(ppm(&[0, 0, 0, 0, 0, 0, 200, 255])[11..], [255, 255, 255, 200, 0, 0]); // 完全に透明な画素と、不透明な赤
    assert_eq!(thumbnail::shrink_factor(100, 80, 320), 1);
    assert_eq!(thumbnail::shrink_factor(4032, 3024, 320), 13);
    let rgb: Vec<u8> = (0..5 * 3 * 3).collect();
    assert_eq!(thumbnail::subsample(&rgb, 5, 2), (3, 2, vec![0, 1, 2, 6, 7, 8, 12, 13, 14, 30, 31, 32, 36, 37, 38, 42, 43, 44]));
    if !cfg!(windows) {
        assert!(matches!(thumbnail::load_preview(Path::new("a.png"), 320), Ok(thumbnail::PreviewImage::Png(_))));
        assert!(thumbnail::load_preview(Path::new("a.HEIC"), 320).unwrap_err().contains("Windows"));
    }
}

// ---------------------------------------------------------------- 1 枚の変換

fn request(source: &Path, target: &str) -> ConvertRequest {
    ConvertRequest { source: source.into(), target: target.into(), output_dir: None, quality: 90, resize: None }
}

#[test]
fn convert_never_overwrites() {
    let d = Dir::new("convert");
    let src = d.png("photo.png", 40, 30);
    let original = std::fs::read(&src).unwrap();
    let names: Vec<String> = ["png", "webp", "gif", "webp"].iter().map(|t| {
        let r = converter::convert(&request(&src, t), None).unwrap();
        assert_eq!((r.width, r.height), (40, 30));
        py::name(&r.output)
    }).collect();
    assert_eq!(names, ["photo_変換.png", "photo.webp", "photo.gif", "photo_1.webp"]); // 既存の photo.webp は上書きしない
    assert_eq!(std::fs::read(&src).unwrap(), original); // 元の画像はそのまま
    for fit in [geo::FIT_CROP, geo::FIT_PAD] {
        let r = converter::convert(&ConvertRequest { resize: Some(ResizeSpec { width: 20, height: 20, fit: fit.into() }), ..request(&src, "png") }, None).unwrap();
        let image = png_codec::decode_png(&std::fs::read(&r.output).unwrap()).unwrap();
        assert_eq!((image.width, image.height), (20, 20));
        assert!(py::name(&r.output).contains("_20x20"));
        assert_eq!(pixel(&image, 0, 0) == [255; 4], fit == geo::FIT_PAD); // 上下に白い余白
    }
}

#[test]
fn orientation_is_read_and_applied() {
    let d = Dir::new("orientation");
    let src = d.write("photo.png", &samples("orient6.png"));
    let info = converter::probe(&src).unwrap();
    assert_eq!((info.width, info.height, info.stored_size), (30, 40, (40, 30)));
    let r = converter::convert(&request(&src, "png"), None).unwrap();
    let image = png_codec::decode_png(&std::fs::read(r.output).unwrap()).unwrap();
    assert_eq!((image.width, image.height), (30, 40));
    let info = converter::probe(&d.write("IMG_0001.HEIC", &samples("rot3.HEIC"))).unwrap();
    // 反時計回りに 270 度 = 時計回りに 90 度
    assert_eq!((info.rotation, info.orientation, info.width, info.height), (3, 6, 3024, 4032));
}

#[test]
fn jpeg_needs_windows() {
    let d = Dir::new("jpeg");
    let png = d.png("photo.png", 4, 3);
    assert_eq!(converter::convert(&request(&png, "jpg"), None).unwrap_err().kind, Kind::CodecUnavailable);
    let jpeg = d.write("a.jpg", &samples("small.jpg"));
    assert_eq!(converter::convert(&request(&jpeg, "png"), None).unwrap_err().kind, Kind::CodecUnavailable);
    assert_eq!(std::fs::read_dir(&d.0).unwrap().count(), 2);
}

// ---------------------------------------------------------------- まとめて変換

#[test]
fn folder_is_searched_by_content() {
    let d = Dir::new("collect");
    let a = d.png("a.png", 8, 6);
    let sub = d.png("2024/夏/b.png", 8, 6);
    let disguised = d.write("c.jpg", &samples("plain.png")); // 中身は PNG（拡張子と中身が違う）
    d.write("fake.jpg", b"this is text"); // 拡張子だけ画像
    d.write("memo.txt", b"x");
    d.write("._a.png", b"\0\x05\x16\x07");
    d.png("PhotoCleaner_変換_20240101_000000/old.png", 8, 6); // 前回の出力は探さない
    d.png("重複/dup.png", 8, 6);
    let found = collect_images(&[d.0.clone()], true, None, None).unwrap();
    assert_eq!(found.items.iter().map(|i| &i.path).collect::<Vec<_>>(), [&a, &disguised, &sub]);
    assert_eq!(found.items[1].format, "png");
    assert_eq!(found.items[2].relative_folder(), Path::new("2024").join("夏"));
    let mut codes: Vec<_> = found.issues.iter().map(|i| (py::name(Path::new(&i.path)), i.level.as_str(), i.code.as_str())).collect();
    codes.sort();
    assert_eq!(codes, [("._a.png".into(), SKIPPED, S_APPLEDOUBLE), ("fake.jpg".into(), WARNING, W_NOT_AN_IMAGE)]); // 画像以外は数えるだけ
    assert_eq!((found.folders, found.skipped, found.has_folders()), (1, 2, true));
    assert_eq!(collect_images(&[d.0.clone()], false, None, None).unwrap().items.len(), 2);
    let stop = Cancel::new();
    stop.set();
    assert_eq!(collect_images(&[d.0.clone()], true, Some(&stop), None).unwrap_err().kind, Kind::Cancelled);
    let mut texts = Vec::new();
    collect_images(&[d.0.clone()], true, None, Some(&mut |_, _, _, t| texts.push(t.to_string()))).unwrap();
    assert!(texts[0].contains("フォルダを調べました"));
}

#[test]
fn files_and_duplicates() {
    let d = Dir::new("files");
    let a = d.png("a.png", 8, 6);
    let memo = d.write("memo.txt", b"x");
    let found = collect_images(&[memo, a.clone(), d.0.clone(), a.clone(), d.0.join("無い.png")], true, None, None).unwrap();
    assert_eq!(found.items.len(), 1);
    assert_eq!(found.items[0].relative_folder(), Path::new(""));
    let levels: Vec<_> = found.issues.iter().map(|i| (py::name(Path::new(&i.path)), i.level.as_str())).collect();
    assert_eq!(levels, [("memo.txt".into(), SKIPPED), ("無い.png".into(), ERROR)]); // 直接指定したものは一覧に出す
    let now = chrono::Local.with_ymd_and_hms(2024, 7, 1, 9, 30, 0).unwrap();
    assert_eq!(batch::default_output_dir(&[a.clone()], now), None);
    assert_eq!(batch::default_output_dir(&[a, d.0.clone()], now), Some(d.0.join("PhotoCleaner_変換_20240701_093000")));
}

/// リンクのファイルは調べる。リンクのフォルダには入らないが、ジャンクションには入る（前の版と同じ）
#[test]
fn links() {
    let d = Dir::new("links");
    d.png("本/a.png", 8, 6);
    let places = d.0.join("探す");
    std::fs::create_dir_all(&places).unwrap();
    let names = |d: &Path| collect_images(&[d.into()], true, None, None).unwrap().items.iter().map(|i| py::name(&i.path)).collect::<Vec<_>>();
    #[cfg(unix)]
    {
        std::os::unix::fs::symlink(d.0.join("本"), places.join("フォルダ")).unwrap();
        std::os::unix::fs::symlink(d.0.join("本/a.png"), places.join("b.png")).unwrap();
        std::os::unix::fs::symlink("無い", places.join("c.png")).unwrap();
        assert_eq!(names(&places), ["b.png"]);
    }
    #[cfg(windows)]
    {
        let made = std::process::Command::new("cmd").args(["/c", "mklink", "/J"]).arg(places.join("別名")).arg(d.0.join("本")).status();
        if made.is_ok_and(|s| s.success()) {
            assert_eq!(names(&places), ["a.png"]);
        }
    }
}

#[test]
fn size_rules() {
    let rule = SizeRule { ratio: None, width: Some(1000), height: None, fit: geo::FIT_CROP.into() };
    assert_eq!(rule.target((4000, 3000)).unwrap(), (1000, 750));
    assert_eq!(rule.target((3000, 4000)).unwrap(), (1000, 1333));
    let rule = SizeRule { ratio: Some((16, 9)), width: None, height: Some(1080), fit: geo::FIT_PAD.into() };
    assert_eq!(rule.target((4000, 3000)).unwrap(), (1920, 1080));
}

#[test]
fn structure_errors_and_reports() {
    let d = Dir::new("batch");
    let a = d.png("a.png", 40, 30);
    d.png("2024/b.png", 30, 40);
    d.write("2024/c.jpg", &samples("small.jpg")); // この環境では読めない
    let found = collect_images(&[d.0.clone()], true, None, None).unwrap();
    let out = batch::default_output_dir(&[d.0.clone()], chrono::Local::now()).unwrap();
    let options = BatchOptions { size_rule: Some(SizeRule { ratio: None, width: Some(20), height: None, fit: geo::FIT_CROP.into() }),
        output_dir: Some(out.clone()), report_dir: Some(d.beside("logs")), run_id: "run-1".into(), ..BatchOptions::new("png") };
    let r = convert_many(&found.items, &options, None, None);
    assert_eq!((r.results.len(), r.error_count(), r.cancelled), (2, 1, false));
    assert!(out.join("a_20x15.png").exists() && a.exists());
    let image = png_codec::decode_png(&std::fs::read(out.join("2024").join("b_20x27.png")).unwrap()).unwrap();
    assert_eq!((image.width, image.height), (20, 27));
    let csv = std::fs::read_to_string(r.report_path.unwrap()).unwrap();
    let rows: Vec<&str> = csv.split("\r\n").collect();
    assert_eq!(rows[0], "\u{feff}実行ID,結果,エラーコード,元ファイル,変換後,幅,高さ,バイト数,詳細");
    assert!(rows[1].starts_with(&format!("run-1,成功,,{}", a.display())) && rows[2].starts_with("run-1,成功,,"));
    assert!(rows[3].contains(",エラー,E401,") && rows[3].contains(",,,,,この環境では JPEG を読み込めません"));
    assert!(r.why_sheet_path.unwrap().exists());
    // 前回の出力フォルダは、次に探すときに含めない
    assert_eq!(collect_images(&[d.0.clone()], true, None, None).unwrap().items.len(), 3);
    // 出力先が無ければ、元と同じフォルダ。1 枚のときは CSV を作らない
    let one = convert_many(&found.items[..1], &BatchOptions { report_dir: Some(d.beside("logs")), ..BatchOptions::new("gif") }, None, None);
    assert_eq!(one.results[0].output, d.0.join("a.gif"));
    assert_eq!(one.report_path, None);
}

#[test]
fn progress_and_cancel() {
    let d = Dir::new("progress");
    let items = collect_images(&[d.png("a.png", 64, 48), d.png("b.png", 64, 48)], true, None, None).unwrap().items;
    let options = |t: &str| BatchOptions { output_dir: Some(d.beside("out")), ..BatchOptions::new(t) };
    let mut seen = Vec::new();
    convert_many(&items, &options("webp"), None, Some(&mut |_, current, _, _| seen.push(current)));
    assert!(seen.is_sorted()); // 戻らない
    assert!(seen.iter().any(|c| 0.0 < *c && *c < 1.0) && seen.iter().any(|c| 1.0 < *c && *c < 2.0)); // 途中も知らせる
    let stop = Cancel::new();
    let r = convert_many(&items, &options("png"), Some(&stop), Some(&mut |_, done, _, _| if done == 1.0 { stop.set() }));
    assert!(r.cancelled);
    assert_eq!(r.results.len(), 1); // 終わった分は残る
}

// ---------------------------------------------------------------- くっきりさせる加工

#[test]
fn stronger_means_more() {
    // ぼやけた輪郭：強さを上げるほど、暗い側はより暗くなる
    let row = [vec![60; 10], vec![90, 130, 170], vec![200; 10]].concat();
    let image = gray(&row, 6);
    for mode in [en::SHARP, en::STRONG] {
        let dark = en::LEVELS.map(|lv| run(&image, mode, lv).data[(2 * row.len() + 10) * 4]);
        assert!(dark.is_sorted_by(|a, b| a >= b) && dark[0] > dark[4], "{mode}");
    }
    let sharp = run(&image, en::STRONG, 3);
    let at = |x: usize| sharp.data[(2 * row.len() + x) * 4];
    assert!(at(10) < 90 && at(12) > 170 && at(0) == 60); // 離れた所は変わらない
    // 滑らかには、強さを上げるほど、拡大でぼやけた輪郭（ゆるい坂）が締まって急になる
    let ramp: Vec<u8> = [vec![20; 16], (0..13).map(|k| (20 + 235 * k / 12) as u8).collect(), vec![255; 16]].concat();
    let steep = en::LEVELS.map(|strength| {
        let out = enhance(&gray(&ramp, 4), en::SMOOTH, Options { strength, scale: 4.0, ..Default::default() }).unwrap();
        (1..ramp.len()).map(|x| pixel(&out, x, 1)[0].abs_diff(pixel(&out, x - 1, 1)[0])).max().unwrap() as u32
    });
    assert!(steep.is_sorted() && steep[4] > steep[0] * 2);
    // 薄い輪郭で、強さ 1 と 5 の効き方が 3 倍以上ちがう
    let row = [vec![100; 12], vec![115, 130, 145], vec![160; 12]].concat();
    for mode in [en::SHARP, en::STRONG] {
        let change = en::LEVELS.map(|lv| {
            let out = run(&gray(&row, 6), mode, lv);
            (0..row.len()).map(|x| pixel(&out, x, 2)[0].abs_diff(row[x]) as u32).sum::<u32>()
        });
        assert!(change.is_sorted() && change[4] > change[0] * 3, "{mode}");
    }
}

#[test]
fn grain_and_levels() {
    let speckle = |spread: u8| {
        let mut r = noise(80, 60, Some(255));
        r.data.chunks_exact_mut(4).for_each(|p| { let v = 128 - spread + p[0] % (2 * spread + 1); p[..3].fill(v); });
        r
    };
    let width = |r: &Raster| { let v = r.data.iter().step_by(4); v.clone().max().unwrap() - v.min().unwrap() };
    let grainy = speckle(2);
    assert!(width(&run(&grainy, en::STRONG, 5)) <= width(&grainy) + 2); // 細かなざらつきは強めない
    let flat = gray(&[128; 80], 60);
    assert_eq!(en::estimate_grain(&flat), 0.0);
    assert!(en::estimate_grain(&speckle(20)) > en::estimate_grain(&speckle(6)));
    assert_eq!(en::auto_threshold(&flat, en::CLEAR), 4); // ざらつきがなくても下限は残す
    assert_eq!(en::auto_threshold(&speckle(120), en::STRONG), 40); // 上限で、輪郭まで消さない
    assert_eq!(en::estimate_grain(&gray(&[0; 2], 2)), 0.0); // 小さすぎる写真
    assert_eq!([1.0, 2.0, 4.0, 8.0, 16.0, 40.0].map(en::smooth_box), [4, 4, 8, 16, 32, 32]);
    assert_eq!((en::clamp_level(0), en::clamp_level(9)), (1, 5));
    let nearly_flat = gray(&(120..130).collect::<Vec<_>>(), 1);
    let span = |gain| { let (lo, hi) = en::measure_levels(&nearly_flat, gain).unwrap()[0]; hi - lo };
    assert!(span(en::max_gain_for(1)) > span(en::max_gain_for(5)) && 255.0 / span(3.0) as f64 <= 3.01);
    let dull = Raster::new(12, 10, (70..190).flat_map(|v| [v, v, v, 255]).collect()).unwrap();
    let levels = en::measure_levels(&dull, 3.0).unwrap();
    assert!(levels.iter().all(|(lo, hi)| (lo - 70).abs() <= 1 && (hi - 190).abs() <= 1));
    let wide = en::apply_levels(&dull, &levels, 1.0);
    assert_eq!(width(&wide), 255);
    assert_eq!(en::measure_levels(&gray(&(0..=255).collect::<Vec<_>>(), 1), 3.0), None); // もう十分に幅がある
    let out = en::apply_levels(&gray(&[0, 128, 255], 1), &[(0, 255); 3], 1.5);
    assert!(out.data[0] == 0 && out.data[4] < 128 && out.data[8] == 255); // 中間だけ暗く
    // 少し黄ばんだ紙に灰色の文字：紙は白に、文字は色付かない
    let paper = Raster::new(10, 10, [[60, 75, 85, 255].repeat(30), [185, 200, 210, 255].repeat(70)].concat()).unwrap();
    let out = en::apply_levels(&paper, &en::measure_levels(&paper, 3.0).unwrap(), 1.0);
    assert_eq!(pixel(&out, 9, 9), [255; 4]);
    assert!(out.data[0] == out.data[1] && out.data[1] == out.data[2]);
    // 白の無い写真（夕焼け）は、色ごとに合わせず色味を保つ
    let sunset = Raster::new(10, 10, [[40, 90, 200, 255].repeat(50), [20, 60, 160, 255].repeat(50)].concat()).unwrap();
    let levels = en::measure_levels(&sunset, 3.0).unwrap();
    assert!(levels.iter().all(|l| l.1 == levels[0].1));
}

#[test]
fn enhance_basics() {
    let image = noise(31, 29, Some(128));
    for mode in [en::SHARP, en::CLEAR, en::STRONG, en::SMOOTH] {
        let out = run(&image, mode, 3);
        assert_eq!(enhance(&image, mode, Options { band_rows: 3, ..Default::default() }).unwrap(), out); // 帯の分け方で変わらない
        assert!(out.data.iter().skip(3).step_by(4).all(|a| *a == 128)); // 透明度はそのまま
        let flat = Raster::new(9, 7, [10, 120, 250, 255].repeat(63)).unwrap();
        assert!(mode == en::CLEAR || run(&flat, mode, 3) == flat); // 平らな所は変わらない
    }
    assert_eq!(run(&image, en::NONE, 3), image);
    // 白黒の市松模様（ピクセル化したギザギザ）
    let checks = Raster::new(10, 10, (0..100).flat_map(|i| [[255, 255, 255, 255], [0, 0, 0, 255]][(i % 10 + i / 10) % 2]).collect()).unwrap();
    let rough = |r: &Raster| (4..r.data.len()).step_by(4).map(|i| r.data[i].abs_diff(r.data[i - 4]) as u32).sum::<u32>();
    assert!(rough(&run(&checks, en::SMOOTH, 3)) < rough(&checks) / 4);
    let mut rows = Vec::new();
    let mut f = |a, b| { rows.push((a, b)); Ok(()) };
    enhance(&noise(9, 20, Some(255)), en::SHARP, Options { band_rows: 6, progress: Some(&mut f), ..Default::default() }).unwrap();
    assert_eq!(rows, [(6, 20), (12, 20), (18, 20), (20, 20)]);
    let mut stop = |_, _| Err(pc_base::PcError::cancelled());
    assert!(enhance(&image, en::SHARP, Options { progress: Some(&mut stop), ..Default::default() }).is_err()); // 印刷の中止で止まる
    assert_eq!(en::MODES.iter().filter(|m| en::needs_upscale(m.0)).count(), 1);
    assert_eq!(en::MODES.map(|m| m.1), ["なし", "シャープ", "鮮明", "強く", "滑らかに"]);
}
