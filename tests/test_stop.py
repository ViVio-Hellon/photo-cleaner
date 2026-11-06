"""止まらない処理・起動の失敗で、Python が残り続けないことのテスト。"""

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import main
from gui.stop_wait import StopWait
from utils import event_log, log_writer
from utils import logging_utils as lu


class StopWaitTest(unittest.TestCase):
    def test_asks_after_the_limit_and_again_after_waiting_more(self):
        now = [100.0]
        wait = StopWait(limit=20, clock=lambda: now[0])
        self.assertFalse(wait.should_ask())  # まだ合図を出していない
        wait.start()
        now[0] += 19
        self.assertFalse(wait.should_ask())
        now[0] += 1
        self.assertTrue(wait.should_ask())
        wait.wait_more()  # 「いいえ（もう少し待つ）」
        self.assertFalse(wait.should_ask())
        now[0] += 20
        self.assertTrue(wait.should_ask())
        self.assertEqual(wait.waited(), 40)  # 最初からの秒数


class ForcedExitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.local = Path(self.tmp.name) / "この PC"
        lu.setup_logging(Path(self.tmp.name) / "logs", local_dir=self.local)

    def tearDown(self):
        lu.shutdown_logging()
        log_writer.reset()
        self.tmp.cleanup()

    def test_forced_exit_is_recorded_with_a_number(self):
        lu.check_previous_run()
        marker = self.local / "photocleaner" / f"photocleaner_起動中_{lu.terminal_tag()}.json"
        self.assertTrue(marker.exists())
        event_id = lu.mark_forced_exit("止まらなかった画面：印刷")
        self.assertRegex(event_id, r"^E\d{4}-\d{4}-[0-9A-Z]{3}$")
        self.assertFalse(marker.exists())  # 次の起動で二重に知らせない
        target, _ = event_log.find(event_id)
        self.assertEqual(target["label"], "強制終了")
        self.assertIn("印刷", target["message"])

    def test_release_files_closes_everything_in_the_app_folder(self):
        lu.check_previous_run()
        self.assertIsNotNone(lu._state["crash_file"])
        lu.release_files()
        self.assertIsNone(lu._state["crash_file"])
        self.assertIsNone(lu.current_log_dir())
        self.assertFalse((self.local / "photocleaner" / f"photocleaner_起動中_{lu.terminal_tag()}.json").exists())


class SecondLaunchTest(unittest.TestCase):
    """起動中の印：番号と起動時刻の両方が合うときだけ「動いている」とみなす（番号の使い回しで誤らない）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.local = Path(self.tmp.name) / "この PC"
        lu.setup_logging(Path(self.tmp.name) / "logs", local_dir=self.local)
        self.marker = self.local / "photocleaner" / f"photocleaner_起動中_{lu.terminal_tag()}.json"

    def tearDown(self):
        lu.shutdown_logging()
        log_writer.reset()
        self.tmp.cleanup()

    def write(self, data, mtime=None):
        import json
        self.marker.parent.mkdir(parents=True, exist_ok=True)
        self.marker.write_text(json.dumps(data), encoding="utf-8")
        if mtime is not None:
            os.utime(self.marker, (mtime, mtime))

    def test_marker_records_pid_and_start_time(self):
        import json
        lu.check_previous_run()
        data = json.loads(self.marker.read_text(encoding="utf-8"))
        self.assertEqual(data["pid"], os.getpid())
        self.assertAlmostEqual(data["process_started"], lu.process_start_time(os.getpid()), delta=1)

    def test_other_running_instance_is_not_reported_and_its_marker_is_kept(self):
        import subprocess, sys, time
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(other.kill)
        time.sleep(0.3)
        mine = {"pid": other.pid, "process_started": lu.process_start_time(other.pid), "activity": "印刷"}
        self.write(mine)
        before = self.marker.read_bytes()
        self.assertIsNone(lu.check_previous_run())  # 二重に起動しただけ：異常終了と言わない
        lu.note_activity("待機中")
        lu.mark_clean_exit()
        self.assertEqual(self.marker.read_bytes(), before)  # 相手の印を書き換えない・消さない

    def test_reused_pid_is_not_taken_for_a_running_instance(self):
        import subprocess, sys, time
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(other.kill)
        time.sleep(0.3)
        # 同じ番号だが起動時刻が違う（再起動のあと、別のプログラムが番号を使い回した）
        self.write({"pid": other.pid, "process_started": lu.process_start_time(other.pid) - 3600, "activity": "印刷"})
        self.assertIn("正常に終了しませんでした", lu.check_previous_run())
        # 前の版の印（起動時刻なし）：印を書いたあとに起動したプロセスは、書いた本人ではない
        self.write({"pid": other.pid, "activity": "印刷"}, mtime=time.time() - 3600)
        self.assertIn("正常に終了しませんでした", lu.check_previous_run())
        # 前の版の印で、書く前から動いているプロセス：本人とみなす
        self.write({"pid": other.pid, "activity": "印刷"}, mtime=time.time() + 5)
        self.assertIsNone(lu.check_previous_run())

    def test_dead_pid_and_broken_marker(self):
        self.write({"pid": 999999999, "process_started": 1.0})
        self.assertIn("正常に終了しませんでした", lu.check_previous_run())
        self.write({"pid": "x"})
        self.assertIn("正常に終了しませんでした", lu.check_previous_run())


class StartupFailureTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cwd = os.getcwd()

    def tearDown(self):
        os.chdir(self.cwd)
        lu.shutdown_logging()
        self.tmp.cleanup()

    def test_reason_is_shown_and_written_and_app_folder_is_left(self):
        shown = []
        logs = Path(self.tmp.name) / "logs"
        os.chdir(main.APP_DIR)
        with mock.patch.object(main, "_show_fatal", side_effect=shown.append), \
                mock.patch.object(main, "_startup_log_dirs", return_value=[logs]), \
                mock.patch.dict(os.environ, {"LOCALAPPDATA": self.tmp.name}):
            code = main.startup_failed("部品を読み込めませんでした", ModuleNotFoundError("No module named 'gui'"))
        self.assertEqual(code, 1)
        self.assertIn("No module named 'gui'", shown[0])
        self.assertIn("フォルダを入れ直してください", shown[0])
        written = next(logs.glob("photocleaner_起動できなかった_*.log"))
        self.assertIn(str(written), shown[0])
        self.assertIn("ModuleNotFoundError", written.read_text(encoding="utf-8"))
        self.assertNotEqual(Path(os.getcwd()).resolve(), main.APP_DIR)  # アプリのフォルダを掴まない

    def test_startup_failure_log_follows_the_naming_rule(self):
        from utils import log_names
        self.assertEqual(main.TOOL_ID, log_names.TOOL_ID)
        dirs = main._startup_log_dirs()
        self.assertTrue(all(d.name == log_names.TOOL_ID and d.parent.name == "logs" for d in dirs))
        with mock.patch.object(main, "_startup_log_dirs", return_value=[Path(self.tmp.name) / "photocleaner"]):
            written = Path(main.write_startup_failure("試し", RuntimeError("x")))
        self.assertEqual(written.name, log_names.startup_failed_file(lu.terminal_tag()))

    def test_broken_settings_do_not_leave_python_silently(self):
        shown = []
        with mock.patch.object(main, "_show_fatal", side_effect=shown.append), \
                mock.patch.object(main, "_startup_log_dirs", return_value=[Path(self.tmp.name)]), \
                mock.patch("config.load_settings", side_effect=PermissionError(13, "denied")):
            self.assertEqual(main.main(), 1)
        self.assertIn("設定とログの準備ができませんでした", shown[0])

    def test_screen_that_cannot_be_built_is_not_left_behind(self):
        try:
            import tkinter as tk
            probe = tk.Tk()
            probe.destroy()
        except Exception:
            self.skipTest("画面を出せない環境")
        from gui import home_window as hw

        def broken(self, root, *args, **kwargs):
            raise FileNotFoundError(2, "見つかりません", "gui/settings_dialog.py")
        with mock.patch.object(hw.HomeWindow, "__init__", broken):
            with self.assertRaises(FileNotFoundError):
                hw.run(mock.Mock(), Path(self.tmp.name))
        self.assertIsNone(tk._default_root)  # 作りかけの画面を残さない


class HomeStopTest(unittest.TestCase):
    """終了を押しても処理が止まらないとき、待ち続けずに強制的に終えるか聞く。"""

    def setUp(self):
        try:
            import tkinter as tk
            self.root = tk.Tk()
        except Exception:
            self.skipTest("画面を出せない環境")
        from gui import home_window as hw
        import config
        self.hw = hw
        self.root.withdraw()
        self.home = hw.HomeWindow(self.root, config.Settings(), Path(tempfile.gettempdir()))
        self.stuck = mock.Mock()
        self.stuck.is_working.return_value = True
        self.stuck.title.return_value = "印刷"
        self.home._working = lambda: [self.stuck] if self.stuck.is_working() else []

    def tearDown(self):
        try:
            self.root.destroy()
        except Exception:
            pass

    def pump(self, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.root.update()
            time.sleep(0.02)

    def test_stuck_work_asks_and_force_quits(self):
        answers = [True, True]  # 中止して終了する → 強制的に終了する
        with mock.patch.object(self.hw.messagebox, "askyesno", side_effect=lambda *a, **k: answers.pop(0)), \
                mock.patch.object(self.hw, "mark_forced_exit", return_value="E1016-0000-AAA") as marked, \
                mock.patch.object(self.hw.os, "_exit", side_effect=SystemExit(3)) as killed:
            self.home.stop_wait.limit = 0.3
            try:
                self.home._on_close()
                self.pump(1.0)
            except SystemExit:
                pass
        self.stuck.stop_work.assert_called_once()  # 止める合図は出した
        marked.assert_called_once()
        self.assertIn("印刷", marked.call_args[0][0])
        killed.assert_called_once_with(3)

    def test_choosing_to_wait_asks_again_later_and_closes_when_work_stops(self):
        answers = [True, False]  # 中止して終了する → もう少し待つ
        with mock.patch.object(self.hw.messagebox, "askyesno", side_effect=lambda *a, **k: answers.pop(0)), \
                mock.patch.object(self.hw.os, "_exit") as killed:
            self.home.stop_wait.limit = 0.3
            self.home._on_close()
            self.pump(0.6)
            self.assertEqual(answers, [])  # 1 回聞いた
            self.stuck.is_working.return_value = False  # 処理が止まった
            self.pump(0.5)
        killed.assert_not_called()
        with self.assertRaises(Exception):
            self.root.winfo_exists()  # ふつうに閉じた


if __name__ == "__main__":
    unittest.main()
