"""画面まわりの部品（進み具合・ドラッグ＆ドロップ・起動時の引数）のテスト。

Windows の API そのものは Windows でしか動かないため、
パスを取り出す手順は偽の API に差し替えて確かめる。
"""

import ctypes
import sys
import unittest
from pathlib import Path

import main
from gui import progress as pg
from gui import win_dnd


class FakeDragApi:
    """DragQueryFileW / DragFinish の代わり。"""

    def __init__(self, paths, fail_at=None):
        self.paths = paths
        self.fail_at = fail_at
        self.finished = []

    def query(self, hdrop, index, buf, size):
        if index == win_dnd.QUERY_COUNT:
            return len(self.paths)
        if index == self.fail_at:
            raise OSError("broken")
        path = self.paths[index]
        if buf is None:
            return len(path)
        ctypes.memmove(buf, ctypes.create_unicode_buffer(path, size), ctypes.sizeof(buf))
        return min(len(path), size - 1)

    def finish(self, hdrop):
        self.finished.append(hdrop)


class DropTest(unittest.TestCase):
    def test_read_multiple_paths(self):
        paths = [r"C:\写真\2024", r"C:\写真\IMG_0001.HEIC", r"D:\長い名前のフォルダ\IMG 0002 (1).JPG"]
        api = FakeDragApi(paths)
        self.assertEqual(win_dnd.read_dropped_paths(1234, api.query, api.finish), paths)
        self.assertEqual(api.finished, [1234])

    def test_finish_is_always_called(self):
        api = FakeDragApi([r"C:\a.jpg", r"C:\b.jpg"], fail_at=1)
        with self.assertRaises(OSError):
            win_dnd.read_dropped_paths(99, api.query, api.finish)
        self.assertEqual(api.finished, [99])  # 失敗しても Windows のメモリは解放する

    @unittest.skipIf(sys.platform.startswith("win"), "Windows 以外での動作の確認")
    def test_disabled_outside_windows(self):
        target = win_dnd.FileDropTarget(root=None, on_drop=lambda paths: None)
        self.assertFalse(win_dnd.is_supported())
        self.assertFalse(target.enable())
        target.disable()  # 何もしない（例外も出さない）

    def test_startup_paths(self):
        self.assertEqual(main.startup_paths([r"C:\写真", '"D:\\a b\\c.jpg"', "  "]),
                         [Path(r"C:\写真"), Path(r"D:\a b\c.jpg")])


class ProgressTest(unittest.TestCase):
    def make(self, stages):
        now = {"t": 0.0}
        tracker = pg.ProgressTracker(stages, clock=lambda: now["t"])
        return tracker, now

    def test_one_bar_across_stages(self):
        tracker, _ = self.make(pg.ANALYSIS_STAGES)
        self.assertAlmostEqual(tracker.update("scan", 1, 1), 0.1)
        self.assertAlmostEqual(tracker.update("inspect", 50, 100), 0.4)
        self.assertAlmostEqual(tracker.update("hash", 10, 10), 1.0)
        self.assertEqual(tracker.step_label("inspect"), "手順 2/3 GPS・形式の確認")

    def test_never_goes_back(self):
        tracker, _ = self.make(pg.ANALYSIS_STAGES)
        tracker.update("inspect", 80, 100)
        self.assertAlmostEqual(tracker.update("scan", 0, 5), tracker.fraction)
        self.assertGreater(tracker.fraction, 0.5)

    def test_processing_stages(self):
        only_clean = pg.processing_stages(0, 100)
        self.assertEqual([s.key for s in only_clean], ["clean"])
        self.assertEqual(pg.ProgressTracker(only_clean).step_label("clean"), "手順 1/1 GPS・EXIF の削除")
        both = pg.processing_stages(10, 100)
        self.assertEqual([s.key for s in both], ["move", "clean"])
        self.assertEqual(both[-1].end, 1.0)
        self.assertEqual([s.key for s in pg.processing_stages(0, 0)], ["move"])  # 何もしない場合も壊れない

    def test_remaining_time(self):
        tracker, now = self.make(pg.processing_stages(0, 100))
        self.assertIsNone(tracker.remaining())
        now["t"] = 30.0
        tracker.update("clean", 25, 100)
        self.assertAlmostEqual(tracker.remaining(), 90.0)
        self.assertEqual(tracker.time_text(), "経過 30秒 ／ 残り 約1分30秒")

    def test_format_duration(self):
        self.assertEqual(pg.format_duration(5), "5秒")
        self.assertEqual(pg.format_duration(125), "2分05秒")
        self.assertEqual(pg.format_duration(3 * 3600 + 60), "3時間01分")


if __name__ == "__main__":
    unittest.main()


class PreviewTest(unittest.TestCase):
    def test_bgra_to_ppm_opaque(self):
        from gui import thumbnail as preview
        buf = bytes([10, 20, 30, 255, 1, 2, 3, 255])  # 青・緑・赤・透明度 × 2 画素
        self.assertEqual(preview.bgra_to_ppm(buf, 2, 1), b"P6 2 1 255\n" + bytes([30, 20, 10, 3, 2, 1]))

    def test_bgra_to_ppm_without_alpha_is_opaque(self):
        from gui import thumbnail as preview
        buf = bytes([10, 20, 30, 0, 1, 2, 3, 0])  # 透明度が全部 0 = 透明度なしの画像
        self.assertEqual(preview.bgra_to_ppm(buf, 2, 1)[-6:], bytes([30, 20, 10, 3, 2, 1]))

    def test_bgra_to_ppm_transparent_on_white(self):
        from gui import thumbnail as preview
        buf = bytes([0, 0, 0, 0, 0, 0, 200, 255])  # 完全に透明な画素と、不透明な赤
        self.assertEqual(preview.bgra_to_ppm(buf, 2, 1)[-6:], bytes([255, 255, 255, 200, 0, 0]))

    def test_shrink_factor(self):
        from gui import thumbnail as preview
        self.assertEqual(preview.shrink_factor(100, 80, 320), 1)
        self.assertEqual(preview.shrink_factor(4032, 3024, 320), 13)

    @unittest.skipIf(sys.platform.startswith("win"), "Windows 以外での動作の確認")
    def test_load_preview_outside_windows(self):
        from gui import thumbnail as preview
        image, _ = preview.load_preview(Path("a.png"))
        self.assertEqual(image.kind, "png")
        image, message = preview.load_preview(Path("a.HEIC"))
        self.assertIsNone(image)
        self.assertIn("Windows", message)
