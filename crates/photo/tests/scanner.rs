//! 写真の検索と、完全一致の重複検出（前の版の test_scanner_and_duplicates）。
#[allow(dead_code)]
mod common;

use common::{fixture, Folder};
use pc_base::models::{PhotoFile, SKIPPED};
use pc_photo::duplicate_checker::{find_exact_duplicates, representative_key, DuplicateResult, Infos};
use pc_photo::metadata_cleaner::MetadataInfo;
use pc_photo::photo_scanner::{natural_key, PhotoScanner, ScanResult};
use std::path::{Path, PathBuf};

fn scan(sources: &[&Path], recursive: bool) -> ScanResult {
    let exts = [".jpg", ".jpeg", ".heic", ".heif", ".png"].map(String::from);
    let sources: Vec<PathBuf> = sources.iter().map(|p| p.to_path_buf()).collect();
    PhotoScanner::new(&exts, "重複", "PhotoCleaner_出力").scan(&sources, recursive, None, &mut |_, _, _, _| {}).unwrap()
}
fn names(r: &ScanResult) -> Vec<String> { r.files.iter().map(PhotoFile::name).collect() }
fn duplicates(files: &[PhotoFile]) -> DuplicateResult {
    find_exact_duplicates(files, &Infos::new(), "重複", None, &mut |_, _, _, _| {}, 1 << 20).unwrap()
}

#[test]
fn extensions_are_case_insensitive() {
    let d = Folder::new("ext");
    for n in ["IMG_0001.JPG", "IMG_0002.JPEG", "IMG_0003.HEIC", "IMG_0004.HEIF", "IMG_0005.PNG", "IMG_0006.jpg", "IMG_0007.MOV", "memo.txt"] { d.write(n, b"x"); }
    let r = scan(&[&d], false);
    assert_eq!(r.files.len(), 6);
    let skipped: Vec<_> = r.issues.iter().filter(|i| i.level == SKIPPED).map(|i| pc_base::py::name(Path::new(&i.path))).collect();
    assert_eq!(skipped, ["IMG_0007.MOV", "memo.txt"]);
}

#[test]
fn subfolders_and_exclusions() {
    let d = Folder::new("sub");
    for n in ["a.jpg", "写真A/b.heic", "写真A/深い/c.png", "重複/old.jpg", "PhotoCleaner_出力_20240101_000000/a.jpg", "._a.jpg"] { d.write(n, b"1"); }
    assert_eq!(names(&scan(&[&d], false)), ["a.jpg"]);
    let r = scan(&[&d], true);
    assert_eq!(names(&r), ["a.jpg", "b.heic", "c.png"]);
    assert_eq!(r.files[2].relative_path(), Path::new("写真A").join("深い").join("c.png"));
}

#[test]
fn counted_once_and_in_natural_order() {
    let d = Folder::new("order");
    for n in ["IMG_10.jpg", "IMG_2.jpg", "IMG_1.jpg"] { d.write(n, n.as_bytes()); }
    assert_eq!(names(&scan(&[&d, &d.join("IMG_2.jpg"), &d], false)), ["IMG_1.jpg", "IMG_2.jpg", "IMG_10.jpg"]);
    assert!(natural_key("a2").unwrap() < natural_key("a10").unwrap());
    let r = scan(&[&d.join("ない")], false);
    assert_eq!((r.files.len(), r.issues.len()), (0, 1));
}

#[test]
fn file_name_is_not_used() {
    let d = Folder::new("dup");
    let heic = fixture("heic_a");
    for n in ["IMG_0001.HEIC", "IMG_0001_コピー.HEIC", "photo123.HEIC"] { d.write(n, &heic); }
    d.write("IMG_0002.HEIC", &fixture("heic_b")); // 同じサイズ・別の写真
    d.write("IMG_0001.JPG", &fixture("jpeg_gps"));
    let r = duplicates(&scan(&[&d], true).files);
    assert_eq!((r.groups.len(), r.duplicate_count()), (1, 2));
    assert_eq!(r.groups[0].representative.name(), "IMG_0001.HEIC");
    assert_eq!(r.groups[0].duplicates.iter().map(PhotoFile::name).collect::<Vec<_>>(), ["photo123.HEIC", "IMG_0001_コピー.HEIC"]);
}

#[test]
fn same_name_different_content_is_not_duplicate() {
    let d = Folder::new("same");
    d.write("A/IMG_0001.JPG", &fixture("jpeg_plain"));
    d.write("B/IMG_0001.JPG", &fixture("jpeg_seed2"));
    assert!(duplicates(&scan(&[&d], true).files).groups.is_empty());
}

#[test]
fn copies_are_not_chosen() {
    let d = Folder::new("copy");
    let data = fixture("jpeg_plain");
    for n in ["IMG_0005 (1).JPG", "IMG_0005 - コピー.JPG", "IMG_0005.JPG"] { d.write(n, &data); }
    assert_eq!(duplicates(&scan(&[&d], true).files).groups[0].representative.name(), "IMG_0005.JPG");
    let (c, a) = (d.write("重複/a.jpg", &data), d.write("b/a.jpg", &data));
    assert_eq!(duplicates(&scan(&[&c, &a], true).files).groups[0].representative.path, a);
}

#[test]
fn representative_prefers_higher_resolution() {
    let d = Folder::new("rep");
    d.write("a_small.jpg", b"x");
    d.write("b_large.jpg", b"y");
    let mut files = scan(&[&d], true).files;
    let info = |w| MetadataInfo { width: Some(w), height: Some(10), has_exif: true, ..Default::default() };
    files.sort_by_key(|p| representative_key(p, Some(&info(if p.name() == "b_large.jpg" { 20 } else { 10 })), "重複"));
    assert_eq!(files[0].name(), "b_large.jpg");
}
