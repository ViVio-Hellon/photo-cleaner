"""ファイル操作の安全性のテスト。"""

import errno
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core.errors import VerificationError
from utils import file_utils as fu


class FileUtilsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_unique_path(self):
        target = self.root / "a.jpg"
        self.assertEqual(fu.unique_path(target), target)
        target.write_bytes(b"1")
        (self.root / "a_1.jpg").write_bytes(b"2")
        self.assertEqual(fu.unique_path(target), self.root / "a_2.jpg")

    def test_safe_move_never_overwrites(self):
        src = self.root / "src.jpg"
        dest = self.root / "dest.jpg"
        src.write_bytes(b"src")
        dest.write_bytes(b"dest")
        with self.assertRaises(FileExistsError):
            fu.safe_move(src, dest)
        self.assertEqual(dest.read_bytes(), b"dest")
        self.assertEqual(src.read_bytes(), b"src")

    def test_write_new_file(self):
        dest = self.root / "out.jpg"
        fu.write_new_file(dest, b"data", times=(1_700_000_000, 1_700_000_000))
        self.assertEqual(dest.read_bytes(), b"data")
        self.assertEqual(int(dest.stat().st_mtime), 1_700_000_000)
        with self.assertRaises(FileExistsError):
            fu.write_new_file(dest, b"other")
        self.assertEqual(dest.read_bytes(), b"data")

    def test_write_failure_leaves_nothing(self):
        dest = self.root / "out.jpg"
        with mock.patch.object(fu, "sha256_file", return_value="0" * 64):
            with self.assertRaises(VerificationError):
                fu.write_new_file(dest, b"data")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_describe_error(self):
        self.assertIn("空き容量", fu.describe_error(OSError(errno.ENOSPC, "full")))
        self.assertIn("権限", fu.describe_error(PermissionError(errno.EACCES, "denied")))
        self.assertIn("見つかりません", fu.describe_error(FileNotFoundError(errno.ENOENT, "missing")))
        busy = OSError(errno.EACCES, "busy")
        busy.winerror = 32
        self.assertIn("使用中", fu.describe_error(busy))

    def test_format_size(self):
        self.assertEqual(fu.format_size(512), "512 B")
        self.assertEqual(fu.format_size(1536), "1.5 KB")
        self.assertEqual(fu.format_size(3 * 1024 ** 3), "3.0 GB")


class SettingsTest(unittest.TestCase):
    def test_load_defaults_and_overrides(self):
        import json

        import config

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text(json.dumps({"duplicate_folder_name": "dup", "default_options": {"remove_exif": True},
                                        "hash_chunk_size_kb": "bad"}), encoding="utf-8")
            with mock.patch.object(config, "settings_path", return_value=path):
                s = config.load_settings()
            self.assertEqual(s.duplicate_folder_name, "dup")
            self.assertTrue(s.remove_exif)
            self.assertEqual(s.hash_chunk_size_kb, 1024)
            path.write_text("{broken", encoding="utf-8")
            with mock.patch.object(config, "settings_path", return_value=path):
                self.assertEqual(config.load_settings().duplicate_folder_name, "重複")

    def test_log_dir_setting(self):
        """ログの出力パス（log_dir）。空ならこの端末の logs。前の名前 log_folder も読む。"""
        import json

        import config

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"

            def load(data):
                path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                with mock.patch.object(config, "settings_path", return_value=path):
                    config.LOAD_WARNINGS.clear()
                    return config.load_settings()
            self.assertEqual(config.Settings().log_dir, "")
            self.assertEqual(load({"log_dir": ""}).log_dir, "")
            self.assertEqual(config.LOAD_WARNINGS, [])  # 空は不正ではない
            self.assertEqual(load({"log_dir": r" \\server\共有\logs "}).log_dir, r"\\server\共有\logs")
            self.assertEqual(load({"log_folder": "logs"}).log_dir, "")  # 前の既定は、この端末の logs と同じ
            self.assertEqual(load({"log_folder": r"D:\ログ"}).log_dir, r"D:\ログ")
            self.assertEqual(load({"log_folder": r"D:\ログ", "log_dir": r"E:\新"}).log_dir, r"E:\新")
            # 保存すると log_dir になり、前の名前は消える（ほかの項目はそのまま）
            path.write_text(json.dumps({"log_folder": "logs", "duplicate_folder_name": "dup"}), encoding="utf-8")
            with mock.patch.object(config, "settings_path", return_value=path):
                config.save_settings({"log_dir": r"\\server\logs"}, remove=[config.LEGACY_LOG_KEY])
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved, {"duplicate_folder_name": "dup", "log_dir": r"\\server\logs"})


if __name__ == "__main__":
    unittest.main()
