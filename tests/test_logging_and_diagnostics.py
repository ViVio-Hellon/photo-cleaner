"""ログ（後追い・なぜなぜ分析）と、エラー診断のテスト。"""

import csv
import errno
import json
import logging
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from core import diagnostics as dg
from core.errors import CorruptImageError, VerificationError
from core.imaging.errors import CodecUnavailableError, ConversionError, DecodeError, ImageTooLargeError
from core.models import ERROR
from utils import logging_utils as lu


class DiagnosisTest(unittest.TestCase):
    def test_classify(self):
        busy = PermissionError(errno.EACCES, "busy")
        busy.winerror = 32
        cases = [
            (busy, "E101"),
            (PermissionError(errno.EACCES, "denied"), "E102"),
            (FileNotFoundError(errno.ENOENT, "missing"), "E103"),
            (OSError(errno.ENOSPC, "full"), "E104"),
            (FileExistsError(errno.EEXIST, "exists"), "E105"),
            (CorruptImageError("broken"), "E302"),
            (VerificationError("gps left"), "E304"),
            (MemoryError(), "E901"),
            (ZeroDivisionError("bug"), "E999"),
            (CodecUnavailableError("no codec"), "E401"),
            (DecodeError("broken"), "E402"),
            (ConversionError("write"), "E403"),
            (ImageTooLargeError("big"), "E404"),
        ]
        for exc, code in cases:
            with self.subTest(code=code):
                self.assertEqual(dg.classify(exc), code)
                self.assertIn(code, dg.CATALOG)

    def test_why_chain_follows_causes(self):
        try:
            try:
                raise PermissionError(errno.EACCES, "denied", "C:/写真/IMG_0001.HEIC")
            except PermissionError as inner:
                raise CorruptImageError("構造を読み取れません") from inner
        except CorruptImageError as exc:
            diag = dg.diagnose(exc)
        self.assertEqual(diag.code, "E302")
        self.assertIn("構造を読み取れません", diag.whys[0])
        self.assertIn("アクセス権限", diag.whys[1])  # なぜ2 は、元になった例外
        self.assertTrue(any(w.startswith("（考えられる原因）") for w in diag.whys))
        self.assertLessEqual(len(diag.whys), dg.MAX_WHYS)
        self.assertIn("PermissionError", " ".join(diag.technical["chain"]))
        self.assertIn("Traceback", diag.technical["traceback"])

    def test_why_sheet(self):
        logger = logging.getLogger("test")
        issue = dg.record_failure(logger, "C:/写真/a.jpg", "GPS 削除", CorruptImageError("壊れています"))
        with tempfile.TemporaryDirectory() as tmp:
            path = dg.write_why_sheet([issue], Path(tmp), "run-1")
            with open(path, encoding="utf-8-sig") as f:
                rows = list(csv.reader(f))
        header = rows[0]
        self.assertEqual(header, dg.WHY_SHEET_COLUMNS)
        row = dict(zip(header, rows[1]))
        self.assertEqual(row["エラーコード"], "E302")
        self.assertEqual(row["分類"], "画像が壊れている可能性")
        self.assertEqual(row["現象"], "GPS 削除に失敗")
        self.assertTrue(row["なぜ1"])
        self.assertEqual(row["真の原因（記入）"], "")
        self.assertEqual(issue.level, ERROR)


class LoggingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "ログ"

    def tearDown(self):
        root = logging.getLogger()
        for handler in list(lu._state["handlers"]):
            root.removeHandler(handler)
            handler.close()
        lu._state["handlers"] = []
        if lu._state["crash_file"] is not None:
            import faulthandler
            faulthandler.disable()
            lu._state["crash_file"].close()
            lu._state["crash_file"] = None
        self.tmp.cleanup()

    def read_jsonl(self, folder: Path):
        files = list(folder.glob("photo_cleaner_*.jsonl"))
        self.assertEqual(len(files), 1)
        return [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]

    def test_logs_go_to_configured_folder_with_run_id(self):
        folder = lu.setup_logging(self.dir)
        self.assertEqual(folder, self.dir)
        logger = logging.getLogger("photo_cleaner.test")
        with lu.run_context("process") as run_id:
            dg.record_failure(logger, "C:/a.jpg", "重複の退避", OSError(errno.ENOSPC, "full"),
                              context={"size": 123})
        records = self.read_jsonl(folder)
        failed = [r for r in records if r.get("type") == "file_failed"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["run_id"], run_id)
        self.assertEqual(failed[0]["code"], "E104")
        self.assertEqual(failed[0]["context"], {"size": 123})
        self.assertTrue(failed[0]["whys"])
        text = next(folder.glob("photo_cleaner_*.log")).read_text(encoding="utf-8")
        self.assertIn(f"[{run_id}]", text)
        self.assertIn("[E104]", text)
        self.assertIn("なぜ:", text)

    def test_reconfigure_switches_folder(self):
        lu.setup_logging(self.dir)
        other = Path(self.tmp.name) / "別の場所"
        lu.setup_logging(other)
        logging.getLogger("photo_cleaner.test").info("切り替え後")
        self.assertIn("切り替え後", next(other.glob("photo_cleaner_*.log")).read_text(encoding="utf-8"))
        self.assertEqual(lu.current_log_dir(), other)

    def test_unwritable_folder_falls_back(self):
        blocker = Path(self.tmp.name) / "file"
        blocker.write_text("x")
        with mock.patch.object(lu, "fallback_log_dir", return_value=Path(self.tmp.name) / "fallback"):
            folder = lu.setup_logging(blocker / "logs")  # ファイルの下にはフォルダを作れない
        self.assertEqual(folder, Path(self.tmp.name) / "fallback")

    def test_resolve_log_dir(self):
        app = Path(self.tmp.name)
        self.assertEqual(lu.resolve_log_dir("logs", app), app / "logs")
        with mock.patch.dict(os.environ, {"PC_TEST_DIR": str(app / "env")}):
            self.assertEqual(lu.resolve_log_dir("${PC_TEST_DIR}/x" if os.name != "nt" else "%PC_TEST_DIR%/x", app),
                             app / "env" / "x")
        self.assertEqual(lu.resolve_log_dir(str(app / "abs"), Path("/elsewhere")), app / "abs")

    def test_old_logs_are_cleaned(self):
        self.dir.mkdir(parents=True)
        old = self.dir / "photo_cleaner_20200101.log"
        keep = self.dir / "photo_cleaner_20991231.log"
        mine = self.dir / "メモ.txt"
        report = self.dir / "変換結果_20200101_000000.csv"
        for p in (old, keep, mine, report):
            p.write_text("x")
        past = time.time() - 100 * 86400
        os.utime(old, (past, past))
        os.utime(mine, (past, past))
        os.utime(report, (past, past))
        self.assertEqual(lu.cleanup_old_logs(self.dir, 90), 2)
        self.assertFalse(report.exists())
        self.assertFalse(old.exists())
        self.assertTrue(keep.exists())
        self.assertTrue(mine.exists())  # このツールが作ったもの以外は消さない

    def test_previous_abnormal_exit_is_detected(self):
        folder = lu.setup_logging(self.dir)
        self.assertIsNone(lu.check_previous_run(folder))
        lu.note_activity("GPS 削除: C:/写真/IMG_0001.HEIC")
        # 正常終了しないまま、次に起動した
        message = lu.check_previous_run(folder)
        self.assertIn("正常に終了しませんでした", message)
        self.assertIn("IMG_0001.HEIC", message)
        lu.mark_clean_exit()
        self.assertIsNone(lu.check_previous_run(folder))


if __name__ == "__main__":
    unittest.main()
