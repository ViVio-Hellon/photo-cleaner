"""フォルダごと・複数まとめての変換のテスト。"""

import csv
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path

from core.diagnostics import S_APPLEDOUBLE, W_NOT_AN_IMAGE
from core.imaging import batch, geometry, png_codec
from core.models import ERROR, SKIPPED, WARNING
from tests import builders as b


class BatchTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "写真"
        self.root.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def png(self, relative: str, width: int = 8, height: int = 6) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b.make_png(width=width, height=height))
        return path


class CollectTest(BatchTestBase):
    def test_folder_is_searched_by_content(self):
        a = self.png("a.png")
        sub = self.png("2024/夏/b.png")
        disguised = self.root / "c.jpg"  # 中身は PNG（拡張子と中身が違う）
        disguised.write_bytes(b.make_png())
        (self.root / "fake.jpg").write_bytes(b"this is text")  # 拡張子だけ画像
        (self.root / "memo.txt").write_text("x")
        (self.root / "._a.png").write_bytes(b"\0\5\26\7")
        self.png("PhotoCleaner_変換_20240101_000000/old.png")  # 前回の出力は探さない
        self.png("重複/dup.png")

        found = batch.collect_images([self.root])
        self.assertEqual([i.path for i in found.items], [a, disguised, sub])
        self.assertEqual(found.items[1].format, "png")
        self.assertEqual(found.items[2].relative_folder(), Path("2024/夏"))
        self.assertEqual(found.folders, 1)
        codes = {Path(i.path).name: (i.level, i.code) for i in found.issues}
        self.assertEqual(codes["fake.jpg"], (WARNING, W_NOT_AN_IMAGE))
        self.assertEqual(codes["._a.png"], (SKIPPED, S_APPLEDOUBLE))
        self.assertNotIn("memo.txt", codes)  # フォルダ内の画像以外は数えるだけ
        self.assertEqual(found.skipped, 2)

    def test_without_subfolders(self):
        a = self.png("a.png")
        self.png("sub/b.png")
        self.assertEqual([i.path for i in batch.collect_images([self.root], recursive=False).items], [a])

    def test_files_and_duplicates(self):
        a = self.png("a.png")
        memo = self.root / "memo.txt"
        memo.write_text("x")
        found = batch.collect_images([memo, a, self.root, a, self.root / "無い.png"])
        self.assertEqual([i.path for i in found.items], [a])
        self.assertEqual(found.items[0].relative_folder(), Path())
        levels = {Path(i.path).name: i.level for i in found.issues}
        self.assertEqual(levels["memo.txt"], SKIPPED)  # 直接指定したものは一覧に出す
        self.assertEqual(levels["無い.png"], ERROR)

    def test_cancel(self):
        self.png("a.png")
        stop = threading.Event()
        stop.set()
        with self.assertRaises(Exception):
            batch.collect_images([self.root], cancel=stop)

    def test_default_output_dir(self):
        now = datetime(2024, 7, 1, 9, 30, 0)
        a = self.png("a.png")
        self.assertIsNone(batch.default_output_dir([a], now))
        self.assertEqual(batch.default_output_dir([a, self.root], now),
                         self.root / "PhotoCleaner_変換_20240701_093000")


class SizeRuleTest(unittest.TestCase):
    def test_original_ratio_per_image(self):
        rule = batch.SizeRule(None, width=1000)
        self.assertEqual(rule.target((4000, 3000)), (1000, 750))
        self.assertEqual(rule.target((3000, 4000)), (1000, 1333))

    def test_fixed_ratio(self):
        rule = batch.SizeRule((16, 9), height=1080, fit=geometry.FIT_PAD)
        self.assertEqual(rule.target((4000, 3000)), (1920, 1080))


class ConvertManyTest(BatchTestBase):
    def test_structure_errors_and_reports(self):
        self.png("a.png", 40, 30)
        self.png("2024/b.png", 30, 40)
        (self.root / "2024" / "c.jpg").write_bytes(b.make_jpeg(width=10, height=10))  # この環境では読めない
        found = batch.collect_images([self.root])
        out = batch.default_output_dir([self.root])
        logs = Path(self.tmp.name) / "logs"
        result = batch.convert_many(found.items, "png", size_rule=batch.SizeRule(None, width=20),
                                    output_dir=out, report_dir=logs, run_id="run-1")

        self.assertEqual(len(result.results), 2)
        self.assertEqual(result.error_count, 1)
        self.assertFalse(result.cancelled)
        self.assertTrue((out / "a_20x15.png").exists())
        made = out / "2024" / "b_20x27.png"
        image = png_codec.decode_png(made.read_bytes())
        self.assertEqual((image.width, image.height), (20, 27))
        self.assertTrue((self.root / "a.png").exists())  # 元の画像はそのまま

        with open(result.report_path, encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual([r["結果"] for r in rows], ["成功", "成功", ERROR])
        self.assertEqual(rows[2]["エラーコード"], "E401")
        self.assertTrue(result.why_sheet_path.exists())

        # 前回の出力フォルダは、次に探すときに含めない
        self.assertEqual(len(batch.collect_images([self.root]).items), 3)

    def test_same_folder_when_no_output_dir(self):
        a = self.png("a.png")
        result = batch.convert_many(batch.collect_images([a]).items, "gif")
        self.assertEqual(result.results[0].output, self.root / "a.gif")
        self.assertIsNone(result.report_path)  # 1 枚のときは CSV を作らない

    def test_progress_moves_within_each_image(self):
        items = batch.collect_images([self.png("a.png", 64, 48), self.png("b.png", 64, 48)]).items
        seen = []
        batch.convert_many(items, "webp", output_dir=Path(self.tmp.name) / "out",
                           progress=lambda stage, current, total, text: seen.append(current))
        self.assertEqual(seen, sorted(seen))  # 戻らない
        self.assertTrue(any(0 < c < 1 for c in seen))  # 1 枚目の途中も知らせる
        self.assertTrue(any(1 < c < 2 for c in seen))

    def test_collect_reports_folders(self):
        self.png("a/1.png")
        self.png("b/2.png")
        messages = []
        from unittest import mock
        with mock.patch.object(batch.time, "monotonic", side_effect=[float(i) for i in range(100)]):
            batch.collect_images([self.root], progress=lambda stage, current, total, text: messages.append(text))
        self.assertTrue(messages)
        self.assertIn("フォルダを調べました", messages[-1])

    def test_cancel_keeps_finished_files(self):
        items = batch.collect_images([self.png("a.png"), self.png("b.png")]).items
        stop = threading.Event()

        def progress(stage, done, total, text):
            if done == 1:
                stop.set()

        result = batch.convert_many(items, "png", output_dir=Path(self.tmp.name) / "out", cancel=stop,
                                    progress=progress)
        self.assertTrue(result.cancelled)
        self.assertEqual(len(result.results), 1)


if __name__ == "__main__":
    unittest.main()
