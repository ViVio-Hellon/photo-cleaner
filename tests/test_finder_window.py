"""写真を探す画面：ドライブが付いたり外れたりしても、勝手に探し直さない。

実機のログ（2026-11-03）で、ネットワークドライブ Z: が 2 秒だけ現れては消えるのを 10 秒ごとにくり返し、
そのたびに Z: を自動で探し直し、見ていた「ピクチャ」まで探し直していた。そのときの動きを、ドライブの一覧を
差し替えて再現する。
"""

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from core import drives, photo_finder

_root = None


class DriveFlappingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        global _root
        try:
            import tkinter as tk

            _root = tk.Tk()
            _root.withdraw()
        except Exception:  # 画面の無い環境
            raise unittest.SkipTest("画面が使えない環境")

    @classmethod
    def tearDownClass(cls):
        global _root
        if _root is not None:
            _root.destroy()  # ほかのテスト（作りかけの画面を残さない）を邪魔しない
            _root = None

    def setUp(self):
        from gui import photo_finder_window as pfw

        self.pfw = pfw
        self.tmp = tempfile.TemporaryDirectory()
        self.pictures = Path(self.tmp.name) / "Pictures"
        (self.pictures / "sub").mkdir(parents=True)
        (self.pictures / "sub" / "a.png").write_bytes(b"\x89PNG" + b"\0" * 30000)
        self.c = drives.Place(Path("C:\\"), drives.KIND_FIXED)
        self.z = drives.Place(Path("Z:\\"), drives.KIND_NETWORK)
        self.e = drives.Place(Path("E:\\"), drives.KIND_REMOVABLE, label="CANON", has_dcim=True)
        self.state = [self.c]
        self.scans, self.listed = [], []
        real_find, real_list = photo_finder.find_photo_folders, photo_finder.list_photos
        place = drives.Place(self.pictures, drives.KIND_FOLDER, label="ピクチャ")

        def find(root, cancel, progress=None, on_found=None):
            self.scans.append(str(root))
            return real_find(self.pictures, cancel, progress, on_found)

        patches = [
            mock.patch.object(pfw, "DRIVE_WATCH_MS", 10 ** 8),  # 見張りは手で回す
            mock.patch.object(drives, "list_drives", lambda: list(self.state)),
            mock.patch.object(drives, "drive_mask", lambda: hash(tuple(str(p.path) for p in self.state))),
            mock.patch.object(drives, "common_folders", lambda: [place]),
            mock.patch.object(photo_finder, "find_photo_folders", side_effect=find),
            mock.patch.object(photo_finder, "list_photos", side_effect=lambda p: (self.listed.append(p),
                                                                                   real_list(p))[1]),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.window = pfw.PhotoFinderWindow(_root, [])
        self.addCleanup(self.window.destroy)
        self.pump()
        iid = next(i for i, p in self.window.places.items() if p.path == self.pictures)
        self.window.place_tree.selection_set(iid)
        self.pump(1.0)
        self.assertEqual(len(self.scans), 1)
        self.scans.clear()
        self.listed.clear()

    def tearDown(self):
        self.tmp.cleanup()

    def pump(self, seconds=0.4):
        end = time.time() + seconds
        while time.time() < end:
            _root.update()
            time.sleep(0.02)

    def poll(self, state):
        self.state = state
        self.window._watch_drives()
        self.pump()

    def drives_listed(self):
        return sorted(str(p.path) for p in self.window.places.values() if p.is_drive)

    def test_flapping_network_drive_is_ignored(self):
        for _ in range(3):  # 1 回の見張りでだけ見える
            self.poll([self.c, self.z])
            self.poll([self.c])
        self.assertEqual(self.drives_listed(), ["C:\\"])
        self.assertEqual((self.scans, self.listed), ([], []))
        self.assertEqual(self.window.place.path, self.pictures)

    def test_network_drive_is_listed_but_not_scanned_and_current_place_is_kept(self):
        self.poll([self.c, self.z])
        self.poll([self.c, self.z])  # 続けて見えたら一覧に出す
        self.assertEqual(self.drives_listed(), ["C:\\", "Z:\\"])
        self.poll([self.c])
        self.poll([self.c])
        self.assertEqual(self.drives_listed(), ["C:\\"])
        self.assertEqual((self.scans, self.listed), ([], []))  # 探し直さない・フォルダも読み直さない
        self.assertEqual(self.window.place.path, self.pictures)

    def test_inserted_card_is_still_selected_and_scanned(self):
        self.poll([self.c, self.e])
        self.assertEqual(self.scans, [])
        self.poll([self.c, self.e])
        self.assertEqual(self.scans, ["E:\\"])
        self.assertEqual(self.window.place.path, Path("E:\\"))


if __name__ == "__main__":
    unittest.main()
