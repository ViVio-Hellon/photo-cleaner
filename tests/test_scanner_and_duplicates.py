"""写真の検索と、完全一致の重複検出のテスト。"""

import tempfile
import unittest
from pathlib import Path

from core.duplicate_checker import find_exact_duplicates, representative_key
from core.photo_scanner import PhotoScanner, natural_key
from core.models import SKIPPED
from tests import builders as b

EXTS = {".jpg", ".jpeg", ".heic", ".heif", ".png"}


def write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


class ScannerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.scanner = PhotoScanner(EXTS, "重複", "PhotoCleaner_出力")

    def tearDown(self):
        self.tmp.cleanup()

    def names(self, result):
        return [f.path.name for f in result.files]

    def test_extensions_case_insensitive(self):
        for name in ("IMG_0001.JPG", "IMG_0002.JPEG", "IMG_0003.HEIC", "IMG_0004.HEIF", "IMG_0005.PNG",
                     "IMG_0006.jpg", "IMG_0007.MOV", "memo.txt"):
            write(self.root / name, b"x")
        result = self.scanner.scan([self.root])
        self.assertEqual(len(result.files), 6)
        skipped = [i for i in result.issues if i.level == SKIPPED]
        self.assertEqual(sorted(Path(i.path).name for i in skipped), ["IMG_0007.MOV", "memo.txt"])

    def test_subfolders_and_exclusions(self):
        write(self.root / "a.jpg", b"1")
        write(self.root / "写真A" / "b.heic", b"2")
        write(self.root / "写真A" / "深い" / "c.png", b"3")
        write(self.root / "重複" / "old.jpg", b"4")
        write(self.root / "PhotoCleaner_出力_20240101_000000" / "a.jpg", b"5")
        write(self.root / "._a.jpg", b"6")
        self.assertEqual(self.names(self.scanner.scan([self.root], recursive=False)), ["a.jpg"])
        self.assertEqual(self.names(self.scanner.scan([self.root], recursive=True)), ["a.jpg", "b.heic", "c.png"])

    def test_same_file_is_counted_once(self):
        photo = write(self.root / "a.jpg", b"1")
        result = self.scanner.scan([self.root, photo, self.root])
        self.assertEqual(len(result.files), 1)

    def test_natural_order(self):
        for name in ("IMG_10.jpg", "IMG_2.jpg", "IMG_1.jpg"):
            write(self.root / name, name.encode())
        self.assertEqual(self.names(self.scanner.scan([self.root])), ["IMG_1.jpg", "IMG_2.jpg", "IMG_10.jpg"])
        self.assertLess(natural_key("a2"), natural_key("a10"))

    def test_missing_source(self):
        result = self.scanner.scan([self.root / "ない"])
        self.assertEqual(result.files, [])
        self.assertEqual(len(result.issues), 1)

    def test_relative_path(self):
        write(self.root / "sub" / "a.jpg", b"1")
        photo = self.scanner.scan([self.root], recursive=True).files[0]
        self.assertEqual(photo.relative_path(), Path("sub") / "a.jpg")


class DuplicateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.scanner = PhotoScanner(EXTS, "重複", "PhotoCleaner_出力")

    def tearDown(self):
        self.tmp.cleanup()

    def scan(self):
        return self.scanner.scan([self.root], recursive=True).files

    def test_file_name_is_not_used(self):
        heic = b.make_heic(b.iphone_tiff(), seed=1)
        write(self.root / "IMG_0001.HEIC", heic)
        write(self.root / "IMG_0001_コピー.HEIC", heic)
        write(self.root / "photo123.HEIC", heic)
        write(self.root / "IMG_0002.HEIC", b.make_heic(b.iphone_tiff(), seed=2))  # 同じサイズ・別の写真
        result = find_exact_duplicates(self.scan())
        self.assertEqual(len(result.groups), 1)
        group = result.groups[0]
        self.assertEqual(group.representative.name, "IMG_0001.HEIC")
        self.assertEqual(sorted(d.name for d in group.duplicates), ["IMG_0001_コピー.HEIC", "photo123.HEIC"])
        self.assertEqual(result.duplicate_count, 2)

    def test_same_name_different_content_is_not_duplicate(self):
        write(self.root / "A" / "IMG_0001.JPG", b.make_jpeg(seed=1))
        write(self.root / "B" / "IMG_0001.JPG", b.make_jpeg(seed=2))
        self.assertEqual(find_exact_duplicates(self.scan()).groups, [])

    def test_different_formats_are_not_duplicates(self):
        write(self.root / "IMG_0001.HEIC", b.make_heic(b.iphone_tiff()))
        write(self.root / "IMG_0001.JPG", b.make_jpeg(b.iphone_tiff()))
        self.assertEqual(find_exact_duplicates(self.scan()).groups, [])

    def test_copy_like_names_are_not_chosen(self):
        data = b.make_jpeg(seed=3)
        write(self.root / "IMG_0005 (1).JPG", data)
        write(self.root / "IMG_0005 - コピー.JPG", data)
        write(self.root / "IMG_0005.JPG", data)
        group = find_exact_duplicates(self.scan()).groups[0]
        self.assertEqual(group.representative.name, "IMG_0005.JPG")

    def test_file_in_duplicate_folder_is_not_chosen(self):
        data = b.make_jpeg(seed=4)
        a = write(self.root / "a.jpg", data)
        c = write(self.root / "重複" / "a.jpg", data)
        files = PhotoScanner(EXTS, "重複", "PhotoCleaner_出力").scan([c, a]).files
        group = find_exact_duplicates(files).groups[0]
        self.assertEqual(group.representative.path, a)

    def test_representative_rule_prefers_higher_resolution(self):
        class Info:
            def __init__(self, pixels):
                self.pixels = pixels
                self.has_exif = True

        write(self.root / "a_small.jpg", b"x")
        write(self.root / "b_large.jpg", b"y")
        scanned = self.scan()
        infos = {"a_small.jpg": Info(100), "b_large.jpg": Info(200)}
        ordered = sorted(scanned, key=lambda p: representative_key(p, infos[p.name]))
        self.assertEqual(ordered[0].name, "b_large.jpg")

if __name__ == "__main__":
    unittest.main()
