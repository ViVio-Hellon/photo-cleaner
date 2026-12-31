//! 処理全体（読み込み → 重複の退避 → GPS 削除 → 結果）。前の版の test_photo_processor と同じ場面。
//! 特に「元写真を削除しない」「上書きしない」「失敗を成功と数えない」を確認する。
#[allow(dead_code)]
mod common;

use common::{fixture, names_under, Folder};
use pc_base::config::Settings;
use pc_base::errors::{Cancel, Kind};
use pc_base::file_utils::{mtime, sha256_bytes};
use pc_photo::metadata_cleaner::inspect_file;
use pc_photo::photo_processor::{default_output_dir, free_space, AnalysisResult, PhotoProcessor, ProcessOptions, ProcessResult};
use std::collections::BTreeSet;
use std::path::{Path, PathBuf};

struct Case { dir: Folder, photos: PathBuf, output: PathBuf, processor: PhotoProcessor }

impl Case {
    fn new() -> Self {
        let dir = Folder::new("process");
        for (n, f) in [("IMG_0001.HEIC", "heic_full"), ("IMG_0001_copy.HEIC", "heic_full"), ("IMG_0001_old.HEIC", "heic_full"), ("IMG_0002.JPG", "jpeg_gps"), ("IMG_0003.PNG", "png_plain")] {
            dir.write(&format!("写真フォルダ/{n}"), &fixture(f));
        }
        dir.write("写真フォルダ/broken.jpg", b"\xff\xd8\xff\xe1\x00\x10Exif\x00\x00MM");
        dir.write("写真フォルダ/memo.txt", b"memo");
        Case { photos: dir.join("写真フォルダ"), output: dir.join("出力"), processor: PhotoProcessor::new(Settings::default()), dir }
    }
    fn analyze(&self) -> AnalysisResult { self.processor.analyze(&[self.photos.clone()], false, None, &mut |_, _, _, _| {}).unwrap() }
    fn process(&self, a: &AnalysisResult, organize: bool, gps: bool, exif: bool) -> ProcessResult {
        let o = ProcessOptions { organize_duplicates: organize, remove_gps: gps, remove_exif: exif, output_dir: Some(self.output.clone()) };
        self.processor.process(a, &o, None, &mut |_, _, _, _| {}, Some(&self.dir.join("logs"))).unwrap()
    }
    fn photo(&self, n: &str) -> PathBuf { self.photos.join(n) }
}
fn hashes(d: &Path) -> BTreeSet<String> { names_under(d).iter().map(|n| sha256_bytes(&std::fs::read(d.join(n)).unwrap())).collect() }

#[test]
fn full_process() {
    let c = Case::new();
    let before = hashes(&c.photos);
    let a = c.analyze();
    assert_eq!((a.loaded(), a.duplicate_count(), a.gps_count(), a.error_count(), a.groups.len()), (6, 2, 4, 1, 1));
    assert_eq!(a.groups[0].representative.name(), "IMG_0001.HEIC");
    let r = c.process(&a, true, true, false);

    // 重複は「重複」フォルダへ移動しただけ（中身は 1 つも失われていない）。元写真は無変更
    assert_eq!(names_under(&c.photo("重複")), ["IMG_0001_copy.HEIC", "IMG_0001_old.HEIC"]);
    assert_eq!(std::fs::read(c.photo("IMG_0001.HEIC")).unwrap(), fixture("heic_full"));
    assert_eq!(hashes(&c.photos), before);

    // 出力先には GPS を消したコピー。更新日時を引き継ぐ。書きかけは残らない
    assert_eq!(names_under(&c.output), ["IMG_0001.HEIC", "IMG_0002.JPG", "IMG_0003.PNG"]);
    for n in names_under(&c.output) { assert!(!inspect_file(&c.output.join(n)).unwrap().has_gps); }
    assert_eq!(std::fs::read(c.output.join("IMG_0003.PNG")).unwrap(), fixture("png_plain"));
    assert_eq!(mtime(&c.output.join("IMG_0002.JPG")).unwrap() as i64, 1_700_000_000);

    assert_eq!((r.loaded, r.duplicates_found, r.duplicates_moved, r.kept), (6, 2, 2, 4));
    assert_eq!((r.gps_removed, r.saved, r.error_count(), r.cancelled), (2, 3, 1, false)); // broken.jpg は失敗として数える

    let text = std::fs::read_to_string(r.report_path.unwrap()).unwrap();
    assert!(text.starts_with("\u{feff}実行ID,処理,結果,"));
    assert!(text.lines().skip(1).all(|l| l.starts_with(&r.run_id)));
    assert!(text.contains(",重複の退避,成功,") && text.lines().any(|l| l.contains("broken.jpg") && l.contains(",失敗,E302,")));
    // エラーがあったので、なぜなぜ分析シートも作られる
    let sheet = std::fs::read_to_string(r.why_sheet_path.unwrap()).unwrap();
    assert!(sheet.starts_with("\u{feff}No,番号,発生日時,実行ID,段階,ファイル,エラーコード,分類") && sheet.lines().count() == 2 && sheet.contains(",E302,"));
}

#[test]
fn each_option_alone() {
    let c = Case::new();
    let r = c.process(&c.analyze(), true, false, false);
    assert!(!c.output.exists() && r.duplicates_moved == 2 && r.saved == 0);

    let c = Case::new();
    let r = c.process(&c.analyze(), false, true, false);
    assert!(!c.photo("重複").exists());
    assert_eq!((r.duplicates_moved, r.saved, r.gps_removed), (0, 5, 4)); // 重複も含めて全部コピー（broken を除く）

    let c = Case::new();
    let o = ProcessOptions { output_dir: None, ..Default::default() };
    assert_eq!(c.processor.process(&c.analyze(), &o, None, &mut |_, _, _, _| {}, None).unwrap_err().kind, Kind::Value);
}

#[test]
fn changed_after_analysis_is_not_moved() {
    let c = Case::new();
    let a = c.analyze();
    std::fs::write(c.photo("IMG_0001_copy.HEIC"), b"changed").unwrap();
    let r = c.process(&a, true, false, false);
    assert!(c.photo("IMG_0001_copy.HEIC").exists() && r.duplicates_moved == 1);
    assert!(r.issues.iter().any(|i| i.path.contains("IMG_0001_copy") && i.is_error()));

    let c = Case::new();
    let a = c.analyze();
    std::fs::write(c.photo("IMG_0001.HEIC"), b"changed").unwrap(); // 代表が変わったら、そのグループは動かさない
    assert_eq!(c.process(&a, true, false, false).duplicates_moved, 0);
    assert!(c.photo("IMG_0001_copy.HEIC").exists() && c.photo("IMG_0001_old.HEIC").exists());
}

#[test]
fn existing_files_are_never_overwritten() {
    let c = Case::new();
    let old = c.dir.write("写真フォルダ/重複/IMG_0001_copy.HEIC", b"previous");
    let out = c.dir.write("出力/IMG_0002.JPG", b"existing output");
    c.process(&c.analyze(), true, true, false);
    assert_eq!(std::fs::read(old).unwrap(), b"previous");
    assert!(c.photo("重複").join("IMG_0001_copy_1.HEIC").exists());
    assert_eq!(std::fs::read(out).unwrap(), b"existing output");
    assert!(!inspect_file(&c.output.join("IMG_0002_1.JPG")).unwrap().has_gps);
}

#[test]
fn cancel_stops_before_moving() {
    let c = Case::new();
    let a = c.analyze();
    let cancel = Cancel::new();
    cancel.set();
    let o = ProcessOptions { output_dir: Some(c.output.clone()), ..Default::default() };
    let r = c.processor.process(&a, &o, Some(&cancel), &mut |_, _, _, _| {}, None).unwrap();
    assert!(r.cancelled && r.duplicates_moved == 0 && c.photo("IMG_0001_copy.HEIC").exists());
}

#[test]
fn subfolders_keep_structure_and_default_output() {
    let c = Case::new();
    c.dir.write("写真フォルダ/2024/05/IMG_0100.JPG", &fixture("jpeg_gps100"));
    let a = c.processor.analyze(&[c.photos.clone()], true, None, &mut |_, _, _, _| {}).unwrap();
    c.process(&a, true, true, false);
    assert!(c.output.join("2024").join("05").join("IMG_0100.JPG").exists());

    let at = chrono::NaiveDate::from_ymd_opt(2024, 5, 1).unwrap().and_hms_opt(12, 0, 0);
    assert_eq!(default_output_dir(&[c.photos.clone()], "PhotoCleaner_出力", at).unwrap(), c.photos.join("PhotoCleaner_出力_20240501_120000"));
    assert_eq!(default_output_dir(&[c.photo("IMG_0002.JPG")], "X", at).unwrap().parent().unwrap(), c.photos);
    assert_eq!(default_output_dir(&[], "X", at), None);
    assert!(free_space(&c.output.join("まだ無い")).is_some_and(|n| n > 0));
}
