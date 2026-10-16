"""処理全体（読み込み → 重複の退避 → GPS 削除 → 結果）のテスト。

特に「元写真を削除しない」「上書きしない」「失敗を成功と数えない」を確認する。
"""

import csv
import errno
import hashlib
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from config import Settings
from core import photo_processor as pp
from core.metadata_cleaner import inspect_file
from core.models import ERROR
from tests import builders as b


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def all_hashes(folder: Path):
    return {sha(p) for p in folder.rglob("*") if p.is_file()}


class ProcessorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.photos = self.root / "写真フォルダ"
        self.photos.mkdir()
        heic = b.make_heic(b.iphone_tiff(), b.XMP_WITH_GPS, seed=1)
        (self.photos / "IMG_0001.HEIC").write_bytes(heic)
        (self.photos / "IMG_0001_copy.HEIC").write_bytes(heic)
        (self.photos / "IMG_0001_old.HEIC").write_bytes(heic)
        (self.photos / "IMG_0002.JPG").write_bytes(b.make_jpeg(b.iphone_tiff(), seed=2))
        (self.photos / "IMG_0003.PNG").write_bytes(b.make_png(seed=3))
        (self.photos / "broken.jpg").write_bytes(b"\xff\xd8\xff\xe1\x00\x10Exif\x00\x00MM")
        (self.photos / "memo.txt").write_text("memo", encoding="utf-8")
        self.processor = pp.PhotoProcessor(Settings())
        self.output = self.root / "出力"
        self.reports = self.root / "logs"

    def tearDown(self):
        self.tmp.cleanup()

    def analyze(self, **kwargs):
        return self.processor.analyze([self.photos], recursive=False, **kwargs)

    def test_analyze_counts(self):
        a = self.analyze()
        self.assertEqual(a.loaded, 6)
        self.assertEqual(a.duplicate_count, 2)
        self.assertEqual(a.gps_count, 4)  # HEIC 3 枚（うち 2 枚は重複）+ JPEG 1 枚
        self.assertEqual(a.error_count, 1)  # broken.jpg
        self.assertEqual(len(a.groups), 1)
        self.assertEqual(a.groups[0].representative.name, "IMG_0001.HEIC")

    def test_full_process(self):
        before = all_hashes(self.photos)
        original_heic = sha(self.photos / "IMG_0001.HEIC")
        a = self.analyze()
        options = pp.ProcessOptions(True, True, False, self.output)
        r = self.processor.process(a, options, report_dir=self.reports)

        # 重複は「重複」フォルダへ移動しただけ（削除していない）
        dup_folder = self.photos / "重複"
        self.assertEqual(sorted(p.name for p in dup_folder.iterdir()), ["IMG_0001_copy.HEIC", "IMG_0001_old.HEIC"])
        self.assertTrue((self.photos / "IMG_0001.HEIC").exists())
        self.assertEqual(sha(self.photos / "IMG_0001.HEIC"), original_heic)  # 元写真は無変更
        self.assertEqual(all_hashes(self.photos), before)  # 中身は 1 つも失われていない

        # 出力先には GPS を消したコピー
        out_names = sorted(p.name for p in self.output.iterdir())
        self.assertEqual(out_names, ["IMG_0001.HEIC", "IMG_0002.JPG", "IMG_0003.PNG"])
        for p in self.output.iterdir():
            self.assertFalse(inspect_file(p).has_gps, p.name)
        self.assertEqual((self.output / "IMG_0003.PNG").read_bytes(), (self.photos / "IMG_0003.PNG").read_bytes())
        self.assertEqual(int((self.output / "IMG_0002.JPG").stat().st_mtime),
                         int((self.photos / "IMG_0002.JPG").stat().st_mtime))  # 更新日時を引き継ぐ

        # 結果の数
        self.assertEqual((r.loaded, r.duplicates_found, r.duplicates_moved, r.kept), (6, 2, 2, 4))
        self.assertEqual(r.gps_removed, 2)
        self.assertEqual(r.saved, 3)
        self.assertEqual(r.error_count, 1)  # broken.jpg は失敗として数える
        self.assertFalse(r.cancelled)

        # レポート
        self.assertTrue(r.report_path.exists())
        with open(r.report_path, encoding="utf-8-sig") as f:
            rows = list(csv.reader(f))
        self.assertEqual(rows[0][:3], ["実行ID", "処理", "結果"])
        self.assertTrue(r.run_id and all(row[0] == r.run_id for row in rows[1:]))
        self.assertTrue(any(row[1] == "重複の退避" and row[2] == "成功" for row in rows))
        self.assertTrue(any("broken.jpg" in row[4] and row[2] == "失敗" and row[3] == "E302" for row in rows))

        # エラーがあったので、なぜなぜ分析シートも作られる
        self.assertTrue(r.why_sheet_path.exists())
        with open(r.why_sheet_path, encoding="utf-8-sig") as f:
            sheet = list(csv.reader(f))
        self.assertEqual(sheet[0][:8], ["No", "番号", "発生日時", "実行ID", "段階", "ファイル", "エラーコード", "分類"])
        self.assertEqual(len(sheet), 2)
        self.assertEqual(sheet[1][6], "E302")
        self.assertTrue(sheet[1][9])  # なぜ1 が埋まっている

    def test_no_temporary_files_left(self):
        a = self.analyze()
        self.processor.process(a, pp.ProcessOptions(True, True, True, self.output))
        self.assertFalse([p for p in self.output.rglob("*") if p.name.endswith(".partial")])

    def test_organize_only_creates_no_output(self):
        a = self.analyze()
        r = self.processor.process(a, pp.ProcessOptions(True, False, False, self.output))
        self.assertFalse(self.output.exists())
        self.assertEqual(r.duplicates_moved, 2)
        self.assertEqual(r.saved, 0)

    def test_gps_only_keeps_duplicates_in_place(self):
        a = self.analyze()
        r = self.processor.process(a, pp.ProcessOptions(False, True, False, self.output))
        self.assertFalse((self.photos / "重複").exists())
        self.assertEqual(r.duplicates_moved, 0)
        self.assertEqual(r.saved, 5)  # 重複も含めて全部コピー（broken を除く）
        self.assertEqual(r.gps_removed, 4)

    def test_changed_after_analysis_is_not_moved(self):
        a = self.analyze()
        (self.photos / "IMG_0001_copy.HEIC").write_bytes(b"changed")
        r = self.processor.process(a, pp.ProcessOptions(True, False, False, None))
        self.assertTrue((self.photos / "IMG_0001_copy.HEIC").exists())
        self.assertEqual(r.duplicates_moved, 1)
        self.assertTrue(any("IMG_0001_copy" in i.path and i.level == ERROR for i in r.issues))

    def test_changed_representative_skips_group(self):
        a = self.analyze()
        (self.photos / "IMG_0001.HEIC").write_bytes(b"changed")
        r = self.processor.process(a, pp.ProcessOptions(True, False, False, None))
        self.assertEqual(r.duplicates_moved, 0)
        self.assertTrue((self.photos / "IMG_0001_copy.HEIC").exists())
        self.assertTrue((self.photos / "IMG_0001_old.HEIC").exists())

    def test_existing_files_are_never_overwritten(self):
        dup_folder = self.photos / "重複"
        dup_folder.mkdir()
        (dup_folder / "IMG_0001_copy.HEIC").write_bytes(b"previous")
        self.output.mkdir()
        (self.output / "IMG_0002.JPG").write_bytes(b"existing output")
        a = self.analyze()
        self.processor.process(a, pp.ProcessOptions(True, True, False, self.output))
        self.assertEqual((dup_folder / "IMG_0001_copy.HEIC").read_bytes(), b"previous")
        self.assertTrue((dup_folder / "IMG_0001_copy_1.HEIC").exists())
        self.assertEqual((self.output / "IMG_0002.JPG").read_bytes(), b"existing output")
        self.assertFalse(inspect_file(self.output / "IMG_0002_1.JPG").has_gps)

    def test_disk_full_continues(self):
        a = self.analyze()
        calls = {"n": 0}
        real = pp.write_new_file

        def flaky(dest, data, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError(errno.ENOSPC, "No space left on device")
            return real(dest, data, **kwargs)

        with mock.patch.object(pp, "write_new_file", flaky):
            r = self.processor.process(a, pp.ProcessOptions(True, True, False, self.output))
        self.assertEqual(r.saved, 2)
        self.assertTrue(any("空き容量" in i.message for i in r.issues))

    def test_cancel(self):
        a = self.analyze()
        cancel = threading.Event()
        cancel.set()
        r = self.processor.process(a, pp.ProcessOptions(True, True, False, self.output), cancel=cancel)
        self.assertTrue(r.cancelled)
        self.assertEqual(r.duplicates_moved, 0)
        self.assertTrue((self.photos / "IMG_0001_copy.HEIC").exists())

    def test_subfolders_keep_structure(self):
        sub = self.photos / "2024" / "05"
        sub.mkdir(parents=True)
        (sub / "IMG_0100.JPG").write_bytes(b.make_jpeg(b.iphone_tiff(), seed=100))
        a = self.processor.analyze([self.photos], recursive=True)
        self.processor.process(a, pp.ProcessOptions(True, True, False, self.output))
        self.assertTrue((self.output / "2024" / "05" / "IMG_0100.JPG").exists())

    def test_default_output_dir(self):
        from datetime import datetime
        out = pp.default_output_dir([self.photos], "PhotoCleaner_出力", datetime(2024, 5, 1, 12, 0, 0))
        self.assertEqual(out, self.photos / "PhotoCleaner_出力_20240501_120000")
        file_out = pp.default_output_dir([self.photos / "IMG_0002.JPG"], "X", datetime(2024, 5, 1))
        self.assertEqual(file_out.parent, self.photos)


if __name__ == "__main__":
    unittest.main()
