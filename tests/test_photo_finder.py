"""「写真を探す」のテスト（ドライブの中から写真のあるフォルダを探す）。"""

import os
import tempfile
import threading
import unittest
from pathlib import Path

from core import drives, photo_finder


def big(path: Path, size: int = 30_000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xd8\xff" + b"x" * size)
    return path


class FinderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "E"
        self.root.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_finds_camera_folders_first(self):
        for i in range(3):
            big(self.root / "DCIM" / "100CANON" / f"IMG_{i:04d}.JPG")
        big(self.root / "DCIM" / "100CANON" / "IMG_0009.CR2")
        big(self.root / "DCIM" / "100CANON" / "MVI_0001.MP4")
        big(self.root / "書類" / "scan.png")
        os.utime(self.root / "書類" / "scan.png", (4_000_000_000, 4_000_000_000))  # 書類のほうが新しい
        (self.root / "アプリ").mkdir()
        (self.root / "アプリ" / "icon.png").write_bytes(b"\x89PNG" + b"0" * 100)  # 小さな画像は数えない
        big(self.root / "AppData" / "cache.jpg")  # システムのフォルダは調べない
        big(self.root / ".hidden" / "a.jpg")
        found = []
        result = photo_finder.find_photo_folders(self.root, on_found=found.append)
        names = [str(f.path.relative_to(self.root)) for f in result.folders]
        self.assertEqual(names, [os.path.join("DCIM", "100CANON"), "書類"])
        camera = result.folders[0]
        self.assertTrue(camera.is_camera)
        self.assertEqual((camera.count, camera.raw_count, camera.video_count), (3, 1, 1))
        self.assertEqual(camera.first.name, "IMG_0000.JPG")
        self.assertFalse(result.folders[1].is_camera)
        self.assertEqual(result.photo_count, 4)
        self.assertEqual(len(found), 2)
        self.assertTrue(camera.period())

    def test_progress_estimate_moves_forward(self):
        for top in ("A", "B", "C", "D"):
            for sub in ("1", "2", "3"):
                big(self.root / top / sub / "a.jpg")
        reports = []
        clock = [0.0]

        def fake_monotonic():
            clock[0] += 1.0  # 毎回「0.2 秒より後」にして、全部のフォルダで知らせを受け取る
            return clock[0]

        from unittest import mock
        with mock.patch.object(photo_finder.time, "monotonic", fake_monotonic):
            photo_finder.find_photo_folders(self.root, progress=lambda d, p, path, part: reports.append(part))
        self.assertEqual(len(reports), 17)  # 根元 + 4 + 12 フォルダ
        self.assertEqual(reports, sorted(reports))  # 戻らない
        self.assertLessEqual(max(reports), 0.99)
        self.assertGreater(reports[-1], 0.8)

    def test_symlinks_are_not_followed(self):
        big(self.root / "写真" / "a.jpg")
        try:
            os.symlink(self.root / "写真", self.root / "リンク", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("シンボリックリンクを作れない環境")
        result = photo_finder.find_photo_folders(self.root)
        self.assertEqual([f.path.name for f in result.folders], ["写真"])

    def test_cancel_returns_partial(self):
        big(self.root / "a" / "1.jpg")
        stop = threading.Event()
        stop.set()
        result = photo_finder.find_photo_folders(self.root, cancel=stop)
        self.assertTrue(result.cancelled)

    def test_list_photos(self):
        folder = self.root / "DCIM" / "100CANON"
        for name in ("IMG_10.JPG", "IMG_2.JPG", "memo.txt", "._IMG_2.JPG", "IMG_3.heic"):
            big(folder / name, 10)
        self.assertEqual([p.name for p in photo_finder.list_photos(folder)], ["IMG_2.JPG", "IMG_3.heic", "IMG_10.JPG"])

    def test_camera_folder_names(self):
        for name, expected in (("100CANON", True), ("101MSDCF", True), ("100_FUJI", True), ("1000_資料", False),
                               ("写真", False)):
            with self.subTest(name=name):
                self.assertEqual(photo_finder.PhotoFolder(Path("X:/") / name).is_camera, expected)


class DrivesTest(unittest.TestCase):
    def test_titles(self):
        card = drives.Place(Path("E:\\"), drives.KIND_REMOVABLE, label="CANON_DC", total=32 * 2 ** 30,
                            free=20 * 2 ** 30, has_dcim=True)
        self.assertEqual(card.short_title(), "E:  CANON_DC")
        self.assertIn("SDカード", card.title())
        self.assertIn("DCIM", card.note())
        self.assertIn("12.0GB / 32.0GB", card.note())
        empty = drives.Place(Path("F:\\"), drives.KIND_REMOVABLE, ready=False)
        self.assertEqual(empty.note(), "カード・ディスクが入っていません")
        folder = drives.Place(Path("C:/Users/a/Pictures"), drives.KIND_FOLDER, label="ピクチャ")
        self.assertEqual(folder.title(), "ピクチャ")

    def test_format_bytes(self):
        self.assertEqual(drives.format_bytes(512), "512B")
        self.assertEqual(drives.format_bytes(1536), "2KB")
        self.assertEqual(drives.format_bytes(5 * 2 ** 30), "5.0GB")

    def test_list_drives_works_here(self):
        places = drives.list_drives()
        self.assertTrue(places)
        self.assertIsInstance(drives.drive_mask(), int)


if __name__ == "__main__":
    unittest.main()
