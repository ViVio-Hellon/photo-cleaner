//! 「写真を探す」の試験（tests/test_photo_finder.py・tests/test_finder_window.py と同じ場面）。
mod common;

use std::path::{Path, PathBuf};
use std::time::{Duration, UNIX_EPOCH};

use common::FakeSource;
use pc_base::{py, Cancel};
use pc_places::drive_watch::{DriveWatch, Select};
use pc_places::drives::{self, Place, KIND_FIXED, KIND_FOLDER, KIND_NETWORK, KIND_REMOVABLE};
use pc_places::photo_finder::{self as pf, find_photo_folders, PhotoFolder};

fn big(path: PathBuf) -> PathBuf {
    std::fs::create_dir_all(path.parent().unwrap()).unwrap();
    std::fs::write(&path, [b"\xff\xd8\xff".to_vec(), vec![b'x'; 30_000]].concat()).unwrap();
    path
}

#[test]
fn finds_camera_folders_first() {
    let root = common::temp("camera");
    let canon = root.join("DCIM").join("100CANON");
    for name in ["IMG_0000.JPG", "IMG_0001.JPG", "IMG_0002.JPG", "IMG_0009.CR2", "MVI_0001.MP4"] {
        big(canon.join(name));
    }
    let scan = big(root.join("書類").join("scan.png"));
    std::fs::File::options().write(true).open(scan).unwrap().set_modified(UNIX_EPOCH + Duration::from_secs(4_000_000_000)).unwrap(); // 書類のほうが新しい
    std::fs::create_dir(root.join("アプリ")).unwrap();
    std::fs::write(root.join("アプリ").join("icon.png"), [b'0'; 100]).unwrap(); // 小さな画像は数えない
    big(root.join("AppData").join("cache.jpg")); // システムのフォルダは調べない
    big(root.join(".hidden").join("a.jpg"));
    let mut found = 0;
    let r = find_photo_folders(&root, None, None, Some(&mut |_| found += 1)).unwrap();
    assert_eq!(r.folders.iter().map(|f| f.path.clone()).collect::<Vec<_>>(), [canon, root.join("書類")]);
    let camera = &r.folders[0];
    assert!(camera.is_camera() && !r.folders[1].is_camera());
    assert_eq!((camera.count, camera.raw_count, camera.video_count), (3, 1, 1));
    assert_eq!(py::name(camera.first.as_ref().unwrap()), "IMG_0000.JPG");
    assert_eq!((r.photo_count(), found), (4, 2));
    assert!(!camera.period().is_empty());
    std::fs::remove_dir_all(root).unwrap();
}

#[test]
fn progress_estimate_moves_forward() {
    let root = common::temp("progress");
    for top in ["A", "B", "C", "D"] {
        for sub in ["1", "2", "3"] {
            big(root.join(top).join(sub).join("a.jpg"));
        }
    }
    let mut reports = vec![];
    pf::find_reporting_every(Duration::ZERO, &root, None, Some(&mut |_, _, _, part| reports.push(part)), None).unwrap();
    assert_eq!(reports.len(), 17); // 根元 + 4 + 12 フォルダ
    assert!(reports.is_sorted()); // 戻らない
    assert!(*reports.last().unwrap() > 0.8 && *reports.last().unwrap() <= 0.99);
    std::fs::remove_dir_all(root).unwrap();
}

#[cfg(unix)]
#[test]
fn symlinks_are_not_followed() {
    let root = common::temp("links");
    big(root.join("写真").join("a.jpg"));
    std::os::unix::fs::symlink(root.join("写真"), root.join("リンク")).unwrap();
    let r = find_photo_folders(&root, None, None, None).unwrap();
    assert_eq!(r.folders.iter().map(|f| py::name(&f.path)).collect::<Vec<_>>(), ["写真"]);
    std::fs::remove_dir_all(root).unwrap();
}

#[test]
fn cancel_and_unreadable() {
    let root = common::temp("cancel");
    big(root.join("a").join("1.jpg"));
    let stop = Cancel::new();
    stop.set();
    assert!(find_photo_folders(&root, Some(&stop), None, None).unwrap().cancelled);
    let gone = find_photo_folders(&root.join("無い"), None, None, None).unwrap();
    assert_eq!((gone.scanned_dirs, gone.unreadable_dirs, gone.folders.len()), (1, 1, 0));
    std::fs::remove_dir_all(root).unwrap();
}

#[test]
fn list_photos() {
    let root = common::temp("list");
    for name in ["IMG_10.JPG", "IMG_2.JPG", "memo.txt", "._IMG_2.JPG", "IMG_3.heic"] {
        big(root.join(name));
    }
    assert_eq!(pf::list_photos(&root).unwrap().iter().map(|p| py::name(p)).collect::<Vec<_>>(), ["IMG_2.JPG", "IMG_3.heic", "IMG_10.JPG"]);
    assert!(pf::list_photos(&root.join("無い")).unwrap_err().is_not_found());
    std::fs::remove_dir_all(root).unwrap();
}

#[test]
fn camera_folder_names() {
    for (name, expected) in [("100CANON", true), ("101MSDCF", true), ("100_FUJI", true), ("1000_資料", false), ("写真", false)] {
        assert_eq!(PhotoFolder::new(Path::new("X:/").join(name)).is_camera(), expected, "{name}");
    }
}

#[test]
fn titles_and_bytes() {
    let card = Place { label: "CANON_DC".into(), total: 32 << 30, free: 20 << 30, has_dcim: true, ..Place::new("E:\\", KIND_REMOVABLE) };
    assert_eq!(card.short_title(), "E:  CANON_DC");
    assert!(card.title().contains("SDカード"));
    assert!(card.note().contains("DCIM") && card.note().contains("12.0GB / 32.0GB"));
    assert_eq!(Place { ready: false, ..Place::new("F:\\", KIND_REMOVABLE) }.note(), "カード・ディスクが入っていません");
    assert_eq!(Place { label: "ピクチャ".into(), ..Place::new("C:/Users/a/Pictures", KIND_FOLDER) }.title(), "ピクチャ");
    assert_eq!([512, 1536, 5 << 30].map(|n: i64| drives::format_bytes(n)), ["512B", "2KB", "5.0GB"]);
}

#[test]
fn list_drives_works_here() {
    assert!(!drives::list_drives().is_empty());
    assert_eq!(drives::drive_mask(), drives::drive_mask());
    drives::common_folders();
}

// ---------------------------------------------------------------- ドライブが付いたり外れたりしても、勝手に探し直さない

/// 「ピクチャ」を選んで見ているところ
struct Watching { source: FakeSource, watch: DriveWatch<FakeSource>, pictures: PathBuf }

fn c() -> Place { Place::new("C:\\", KIND_FIXED) }
fn z() -> Place { Place::new("Z:\\", KIND_NETWORK) }
fn e() -> Place { Place { label: "CANON".into(), has_dcim: true, ..Place::new("E:\\", KIND_REMOVABLE) } }

impl Watching {
    fn new() -> Self {
        let pictures = PathBuf::from("/home/a/Pictures");
        let source = FakeSource::default();
        source.0.borrow_mut().folders = vec![Place { label: "ピクチャ".into(), ..Place::new(&pictures, KIND_FOLDER) }];
        let mut w = Watching { watch: DriveWatch::new(source.clone()), source, pictures };
        w.set(vec![c()]);
        assert_eq!(w.watch.load(true, false).select, Select::None);
        assert_eq!(w.watch.select(&w.pictures, false), Select::Scan(w.pictures.clone()));
        w
    }
    fn set(&mut self, drives: Vec<Place>) {
        let mut s = self.source.0.borrow_mut();
        s.mask = drives.iter().map(|p| 1 << (p.path.to_str().unwrap().as_bytes()[0] - b'A')).sum();
        s.drives = drives;
    }
    /// 1 回の見張り。何を選んだか（一覧を作り直さなければ None）
    fn poll(&mut self, drives: Vec<Place>) -> Option<Select> {
        self.set(drives);
        self.watch.watch(false).map(|u| u.select)
    }
    fn listed(&self) -> Vec<String> {
        let mut v: Vec<String> = self.watch.places().filter(|p| p.is_drive()).map(|p| py::disp(&p.path)).collect();
        v.sort();
        v
    }
}

#[test]
fn flapping_network_drive_is_ignored() {
    let mut w = Watching::new();
    for _ in 0..3 { // 1 回の見張りでだけ見える
        assert_eq!(w.poll(vec![c(), z()]), None);
        assert_eq!(w.poll(vec![c()]), None);
    }
    assert_eq!(w.listed(), ["C:\\"]);
    assert_eq!(w.watch.place().unwrap().path, w.pictures);
}

#[test]
fn network_drive_is_listed_but_not_scanned_and_current_place_is_kept() {
    let mut w = Watching::new();
    let keep = Some(Select::Keep(w.pictures.clone())); // 探し直さない・フォルダも読み直さない
    assert_eq!(w.poll(vec![c(), z()]), None);
    assert_eq!(w.poll(vec![c(), z()]), keep); // 続けて見えたら一覧に出す
    assert_eq!(w.listed(), ["C:\\", "Z:\\"]);
    assert_eq!(w.poll(vec![c()]), None);
    assert_eq!(w.poll(vec![c()]), keep);
    assert_eq!(w.listed(), ["C:\\"]);
    assert_eq!(w.watch.place().unwrap().path, w.pictures);
}

#[test]
fn inserted_card_is_still_selected_and_scanned() {
    let mut w = Watching::new();
    assert_eq!(w.poll(vec![c(), e()]), None);
    w.set(vec![c(), e()]);
    let update = w.watch.watch(true).unwrap();
    assert_eq!(update.select, Select::Scan("E:\\".into()));
    assert_eq!(update.message.as_deref(), Some("新しくつながった E: を見つけました。"));
    assert_eq!(update.to_json()["groups"][0]["places"][0]["text"], "E:  CANON　★カメラの写真");
    assert_eq!(w.watch.place().unwrap().path, Path::new("E:\\"));
}

#[test]
fn only_camera_card_is_scanned_on_open() {
    let source = FakeSource::default();
    source.0.borrow_mut().drives = vec![c(), e()];
    assert_eq!(DriveWatch::new(source.clone()).load(true, false).select, Select::Scan("E:\\".into()));
    source.0.borrow_mut().drives.push(Place { path: "F:\\".into(), ..e() }); // 2 枚あるときは、人が選ぶ
    assert_eq!(DriveWatch::new(source).load(true, false).select, Select::None);
}
