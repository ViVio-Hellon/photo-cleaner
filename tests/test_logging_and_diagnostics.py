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

        self.local = Path(self.tmp.name) / "この PC"

    def tearDown(self):
        lu.shutdown_logging()
        self.tmp.cleanup()

    def setup(self, folder):
        return lu.setup_logging(folder, local_dir=self.local)

    def read_jsonl(self, folder: Path):
        lu.flush_logs()
        files = list(folder.glob("photocleaner_記録_*.jsonl"))
        self.assertEqual(len(files), 1)
        return [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]

    def test_logs_go_to_configured_folder_with_run_id(self):
        folder = self.setup(self.dir)
        self.assertEqual(folder, self.dir / "photocleaner")  # 出力パスの中に、ツールのフォルダを作る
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
        text = next(folder.glob(f"photocleaner_{lu.terminal_tag()}_*.log")).read_text(encoding="utf-8")
        self.assertIn(f"[{run_id}]", text)
        self.assertIn("[E104]", text)
        self.assertIn("なぜ:", text)

    def test_reconfigure_switches_folder(self):
        self.setup(self.dir)
        other = Path(self.tmp.name) / "別の場所"
        self.setup(other)
        logging.getLogger("photo_cleaner.test").info("切り替え後")
        lu.flush_logs()
        tool = other / "photocleaner"
        self.assertIn("切り替え後", next(tool.glob("photocleaner_*.log")).read_text(encoding="utf-8"))
        self.assertEqual(lu.current_log_dir(), tool)
        # すでにツールのフォルダを指しているなら、二重にしない
        self.assertEqual(self.setup(tool), tool)

    def test_unwritable_folder_falls_back(self):
        blocker = Path(self.tmp.name) / "file"
        blocker.write_text("x")
        folder = self.setup(blocker / "logs")  # ファイルの下にはフォルダを作れない
        self.assertEqual(folder, self.local / "photocleaner")  # この PC の中の logs\photocleaner に同じ形で書く

    def test_resolve_log_dir(self):
        app = Path(self.tmp.name)
        self.assertEqual(lu.resolve_log_dir("logs", app), app / "logs")
        with mock.patch.dict(os.environ, {"PC_TEST_DIR": str(app / "env")}):
            self.assertEqual(lu.resolve_log_dir("${PC_TEST_DIR}/x" if os.name != "nt" else "%PC_TEST_DIR%/x", app),
                             app / "env" / "x")
        self.assertEqual(lu.resolve_log_dir(str(app / "abs"), Path("/elsewhere")), app / "abs")

    def test_log_root_blank_means_this_pc_logs(self):
        app = Path(self.tmp.name) / "アプリ"
        self.assertEqual(lu.log_root("", app), app / "logs")
        self.assertEqual(lu.log_root('  ""  ', app), app / "logs")
        self.assertEqual(lu.tool_log_dir("", app), app / "logs" / "photocleaner")
        self.assertEqual(lu.tool_log_dir(str(self.dir), app), self.dir / "photocleaner")
        self.assertEqual(lu.tool_log_dir("共有", app), app / "共有" / "photocleaner")  # 相対はアプリのフォルダから
        # この端末の logs に書けなければ %LOCALAPPDATA% の下（同じ形）
        blocker = Path(self.tmp.name) / "ro"
        blocker.write_text("x")
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(Path(self.tmp.name) / "LA")}):
            self.assertEqual(lu.tool_log_dir("", blocker),
                             Path(self.tmp.name) / "LA" / "PhotoCleaner" / "logs" / "photocleaner")

    def test_old_logs_are_cleaned(self):
        tool = self.dir / "photocleaner"
        tool.mkdir(parents=True)
        tag = lu.terminal_tag()
        old = tool / f"photocleaner_{tag}_20200101.log"
        keep = tool / f"photocleaner_{tag}_20991231.log"
        mine = tool / "メモ.txt"
        report = tool / f"photocleaner_変換結果_20200101_000000_{tag}.csv"
        for p in (old, keep, mine, report):
            p.write_text("x")
        past = time.time() - 100 * 86400
        os.utime(old, (past, past))
        os.utime(mine, (past, past))
        os.utime(report, (past, past))
        self.assertEqual(lu.cleanup_old_logs(tool, 90), 2)
        self.assertFalse(report.exists())
        self.assertFalse(old.exists())
        self.assertTrue(keep.exists())
        self.assertTrue(mine.exists())  # このツールが作ったもの以外は消さない

    def test_previous_abnormal_exit_is_detected(self):
        self.setup(self.dir)
        self.assertIsNone(lu.check_previous_run())
        lu.note_activity("GPS 削除: C:/写真/IMG_0001.HEIC")
        # 正常終了しないまま、次に起動した
        message = lu.check_previous_run()
        self.assertIn("正常に終了しませんでした", message)
        self.assertIn("IMG_0001.HEIC", message)
        self.assertRegex(message, r"番号：E\d{4}-\d{4}-[0-9A-Z]{3}")
        self.assertTrue((self.local / "photocleaner" / f"photocleaner_起動中_{lu.terminal_tag()}.json").exists())
        self.assertTrue((self.local / "photocleaner" / f"photocleaner_異常終了_{lu.terminal_tag()}.log").exists())
        lu.mark_clean_exit()
        self.assertIsNone(lu.check_previous_run())


if __name__ == "__main__":
    unittest.main()
