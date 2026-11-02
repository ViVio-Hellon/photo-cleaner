"""出来事の記録（番号つき・PC ごと・裏で書く・逃げ先）と、なぜなぜのテスト。"""

import csv
import errno
import json
import logging
import os
import random
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

from core import diagnostics as dg
from utils import event_log, event_rules as rule, log_names as names, log_writer
from utils import logging_utils as lu


class RulesTest(unittest.TestCase):
    def test_id_has_kind_date_time_and_readable_tail(self):
        at = datetime(2026, 10, 16, 12, 53)
        ids = {rule.new_id(rule.KIND_ERROR, at, random.Random(n)) for n in range(200)}
        for event_id in ids:
            self.assertRegex(event_id, r"^E1016-1253-[0-9A-Z]{3}$")
            self.assertFalse(set(event_id[-3:]) & set("01IOLS58B"))  # 見間違える文字は使わない
            self.assertTrue(rule.is_id(event_id))
        self.assertGreater(len(ids), 150)
        self.assertTrue(rule.new_id(rule.KIND_WARN, at).startswith("W"))
        self.assertTrue(rule.new_id(rule.KIND_OP, at).startswith("O"))
        self.assertFalse(rule.is_id("E101"))

    def test_make_fills_every_field_and_clips(self):
        rec = rule.make(rule.KIND_ERROR, at=datetime(2026, 10, 16), message="x" * 900, code="E104")
        self.assertEqual(set(rule.FIELDS) - set(rec), set())
        self.assertEqual(rec["code"], "E104")
        self.assertLessEqual(len(rec["message"]), rule.MESSAGE_MAX + 1)
        self.assertEqual(rec["whys"], [])

    def test_select_and_timeline(self):
        base = datetime(2026, 10, 16, 12, 0)

        def at(minutes, kind, pc="A", **kw):
            return rule.make(kind, at=base + timedelta(minutes=minutes), terminal=pc, **kw)
        target = at(0, rule.KIND_ERROR, message="止まった")
        records = [at(-40, rule.KIND_OP, label="古すぎる"), at(-10, rule.KIND_OP, label="印刷を始める"),
                   at(-5, rule.KIND_OP, pc="B", label="別の PC"), target,
                   at(3, rule.KIND_WARN, message="後の警告"), at(9, rule.KIND_OP, label="遅すぎる")]
        steps = rule.timeline(records, target)
        self.assertEqual([s.get("label") or s.get("message") for s in steps], ["印刷を始める", "止まった", "後の警告"])
        self.assertEqual(rule.select(records), [target])
        self.assertEqual(len(rule.select(records, scope=rule.SCOPE_PROBLEMS)), 2)
        self.assertEqual(len(rule.select(records, scope=rule.SCOPE_ALL, terminal="B")), 1)
        self.assertEqual(rule.select(records, scope=rule.SCOPE_ALL, text="後の"), [records[4]])

    def test_analysis_is_cleaned(self):
        note = rule.clean_analysis({"whys": ["a" * 999, "b"], "status": "???", "by": "山田"})
        self.assertEqual(len(note["whys"]), rule.WHY_COUNT)
        self.assertEqual(len(note["whys"][0]), rule.NOTE_MAX)
        self.assertEqual(note["status"], rule.STATUS_OPEN)
        self.assertTrue(rule.is_open_error({"kind": rule.KIND_ERROR}, note))
        self.assertFalse(rule.is_open_error({"kind": rule.KIND_ERROR}, {"status": rule.STATUS_DONE}))
        self.assertFalse(rule.is_open_error({"kind": rule.KIND_WARN}, None))


class EventLogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.shared = base / "共有" / "logs"
        self.local = base / "この PC"
        lu.setup_logging(self.shared, local_dir=self.local, version="9.9")
        self.logger = logging.getLogger("photo_cleaner.test")
        self.tag = lu.terminal_tag()
        self.out = self.shared / names.TOOL_ID  # 出力パスの中の、このツールのフォルダ

    def tearDown(self):
        lu.shutdown_logging()
        log_writer.reset()
        self.tmp.cleanup()

    def events(self, folder=None):
        log_writer.flush()
        out = []
        for path in sorted((folder or self.out).glob(names.EVENT_GLOB)):
            out += [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        return out

    def test_failure_gets_number_and_lands_in_pc_file(self):
        with lu.run_context("process") as run_id:
            issue = dg.record_failure(self.logger, "E:/写真/a.jpg", "重複の退避", OSError(errno.ENOSPC, "full"))
        self.assertTrue(rule.is_id(issue.event_id))
        self.assertIn(issue.event_id, issue.number_text)
        log_writer.flush()
        files = [p.name for p in self.out.glob(names.EVENT_GLOB)]
        self.assertEqual(files, [f"photocleaner_出来事_{date.today():%Y-%m-%d}_{self.tag}.jsonl"])
        # 出力パスの直下には置かない（このツールのフォルダだけ）
        self.assertEqual([p.name for p in self.shared.iterdir()], [names.TOOL_ID])
        self.assertTrue(all(p.name.startswith("photocleaner_") for p in self.out.iterdir() if p.is_file()))
        rec = next(r for r in self.events() if r["id"] == issue.event_id)
        self.assertEqual((rec["kind"], rec["code"], rec["stage"], rec["path"]),
                         (rule.KIND_ERROR, "E104", "重複の退避", "E:/写真/a.jpg"))
        self.assertEqual(rec["run_id"], run_id)
        self.assertEqual(rec["screen"], event_log.SCREEN_CLEAN)
        self.assertEqual(rec["version"], "9.9")
        self.assertEqual(rec["app"], names.TOOL_ID)
        self.assertTrue(rec["whys"])
        self.assertTrue(rec["remedy"])
        # ふつうのログにも同じ番号が出る（二重に出来事にはしない）
        self.assertEqual(sum(1 for r in self.events() if r.get("code") == "E104"), 1)
        text = (self.out / f"photocleaner_{self.tag}_{date.today():%Y%m%d}.log").read_text(encoding="utf-8")
        self.assertTrue((self.out / f"photocleaner_記録_{self.tag}_{date.today():%Y%m%d}.jsonl").exists())
        self.assertIn(issue.event_id, text)

    def test_unexpected_error_points_at_our_code(self):
        try:
            {}["x"]
        except KeyError as exc:
            issue = dg.record_failure(self.logger, "", "印刷", exc)
        rec = next(r for r in self.events() if r["id"] == issue.event_id)
        self.assertIn("test_event_log.py", rec["where"])
        self.assertIn("KeyError", rec["cause"])
        self.assertIn("Traceback", rec["trace"])

    def test_warnings_from_logging_become_events_and_repeats_are_merged(self):
        for _ in range(5):
            self.logger.warning("プリンターの一覧を読めません: %s", "RPC")
        self.logger.info("ただの記録")  # INFO は出来事にしない
        warns = [r for r in self.events() if r["kind"] == rule.KIND_WARN]
        self.assertEqual(len(warns), 1)
        self.assertIn("RPC", warns[0]["message"])
        self.assertIn("test_event_log.py", warns[0]["where"])
        handler = event_log._handler
        key = next(iter(k for k in handler._seen if "プリンター" in k[1]))
        handler._seen[key][0] -= event_log.REPEAT_SECONDS + 1  # 1 分たった
        self.logger.warning("プリンターの一覧を読めません: %s", "RPC")
        warns = [r for r in self.events() if r["kind"] == rule.KIND_WARN]
        self.assertEqual(len(warns), 2)
        self.assertIn("ほか 4 件", warns[1]["count"])

    def test_operations_make_the_history(self):
        event_log.operation("印刷を始める", screen=event_log.SCREEN_PRINT)
        with lu.run_context("print"):
            issue = dg.record_failure(self.logger, "", "印刷", OSError(errno.EACCES, "denied"))
        target, records = event_log.find(issue.event_id)
        self.assertIsNotNone(target)
        steps = [rule.step_text(s) for s in rule.timeline(records, target)]
        self.assertTrue(any("印刷：印刷を始める" in s for s in steps))
        self.assertIn("エラー", steps[-1])

    def test_unreachable_folder_falls_back_and_retries(self):
        blocker = Path(self.tmp.name) / "file"
        blocker.write_text("x")
        want = blocker / "logs"  # ファイルの下にはフォルダを作れない（共有に届かないのと同じ）
        log_writer.put("a.txt", "1\n", want, self.local)
        log_writer.flush()
        self.assertEqual((self.local / "a.txt").read_text(encoding="utf-8"), "1\n")
        self.assertIn(str(want), log_writer.status()["reason"])
        # 届くようになっても、5 分たつまでは試さない（毎回待たされないように）
        blocker.unlink()
        log_writer.put("a.txt", "2\n", want, self.local)
        log_writer.flush()
        self.assertFalse((want / "a.txt").exists())
        # 5 分たったら、保存先に戻る
        log_writer._fallback["since"] = time.monotonic() - log_writer.RETRY_SECONDS - 1
        log_writer.put("a.txt", "3\n", want, self.local)
        log_writer.flush()
        self.assertEqual((want / "a.txt").read_text(encoding="utf-8"), "3\n")
        self.assertEqual(log_writer.status()["reason"], "")

    def test_events_written_to_the_fallback_are_still_listed(self):
        event_log.configure(Path(self.tmp.name) / "とどかない", self.local, 90, "9.9")
        with mock.patch.object(log_writer, "_write", side_effect=_fail_on("とどかない")):
            issue = dg.record_failure(self.logger, "x.jpg", "読み込み", OSError(errno.EIO, "io"))
            log_writer.flush()
        self.assertTrue(list(self.local.glob(names.EVENT_GLOB)))
        self.assertTrue(event_log.status()["fallback"])
        records = event_log.load(date.today(), date.today())
        self.assertIn(issue.event_id, [r["id"] for r in records])

    def test_analysis_is_appended_and_newest_wins(self):
        issue = dg.record_failure(self.logger, "a.jpg", "読み込み", OSError(errno.EIO, "io"))
        self.assertEqual(event_log.open_errors(), 1)
        event_log.save_analysis(issue.event_id, {"whys": ["SD カードの接触"], "status": rule.STATUS_DOING})
        time.sleep(1.1)
        event_log.save_analysis(issue.event_id, {"whys": ["SD カードの接触", "カードリーダーが古い"],
                                                 "measure": "リーダーを替える", "status": rule.STATUS_DONE,
                                                 "by": "山田"})
        notes = event_log.analyses()
        self.assertEqual(notes[issue.event_id]["status"], rule.STATUS_DONE)
        self.assertEqual(notes[issue.event_id]["whys"][1], "カードリーダーが古い")
        lines = (self.out / f"photocleaner_なぜなぜ_{self.tag}.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)  # 上書きせず足していく
        self.assertEqual(event_log.open_errors(), 0)

    def test_other_pcs_are_listed_and_exported(self):
        other = rule.make(rule.KIND_ERROR, at=datetime.now(), terminal="LINE-PC2", message="別の PC のエラー",
                          code="E401")
        (self.out / names.event_file(date.today(), "LINE-PC2")).write_text(
            json.dumps(other, ensure_ascii=False) + "\n{書きかけで切れた行\n", encoding="utf-8")
        mine = dg.record_failure(self.logger, "a.jpg", "読み込み", OSError(errno.EIO, "io"))
        records = event_log.load(date.today(), date.today())
        self.assertIn("LINE-PC2", event_log.terminals(records))
        shown = rule.select(records)
        self.assertEqual({r["id"] for r in shown}, {other["id"], mine.event_id})
        path = event_log.export_csv(shown, {mine.event_id: {"whys": ["なぜ"], "status": rule.STATUS_DONE}})
        self.assertEqual(path.parent, self.out / event_log.EXPORT_DIR)
        self.assertRegex(path.name, rf"^photocleaner_エラーの記録_\d{{8}}_\d{{6}}_{self.tag}\.csv$")
        with open(path, encoding="utf-8-sig") as f:
            rows = list(csv.reader(f))
        self.assertEqual(tuple(rows[0]), rule.CSV_HEADER)
        self.assertEqual(len(rows), 3)
        mine_row = next(r for r in rows if r[0] == mine.event_id)
        self.assertEqual(mine_row[rows[0].index("状態")], "対策済")
        self.assertEqual(mine_row[rows[0].index("なぜ1")], "なぜ")

    def test_purge_and_cleanup_touch_only_this_pc(self):
        old = date.today() - timedelta(days=400)
        day = date(2020, 1, 1)
        at = datetime(2020, 1, 1)
        local_out = self.local / names.TOOL_ID
        (self.shared / "nippou").mkdir(parents=True)
        files = {
            # いまの場所・いまの名前
            "mine_event": self.out / names.event_file(old, self.tag),
            "other_event": self.out / names.event_file(old, "LINE-PC2"),
            "mine_log": self.out / names.log_file(day, self.tag),
            "mine_record": self.out / names.record_file(day, self.tag),
            "mine_local_log": local_out / names.log_file(day, self.tag),
            "other_log": self.out / names.log_file(day, "LINE-PC2"),
            "similar_pc_log": self.out / names.log_file(day, self.tag + "_A"),  # 似た名前のほかの PC
            "mine_report": self.out / names.report_file(names.REPORT_PROCESS, at, self.tag),
            "mine_report_2": self.out / names.report_file(names.REPORT_AUDIO, at, self.tag).replace(".csv", "_1.csv"),
            "other_report": self.out / names.report_file(names.REPORT_PROCESS, at, "LINE-PC2"),
            # 前の場所・前の名前（自分の、この PC のものだけ片付ける。出来事_* は日報と同じ名前なので消さない）
            "legacy_mine_log": self.shared / f"photo_cleaner_20200101_{self.tag}.log",
            "legacy_mine_report": self.shared / f"処理結果_20200101_000000_{self.tag}.csv",
            "legacy_other_log": self.shared / "photo_cleaner_20200101_LINE-PC2.log",
            "legacy_event": self.shared / f"出来事_{old:%Y-%m-%d}_{self.tag}.jsonl",
            "legacy_note": self.shared / f"なぜなぜ_{self.tag}.jsonl",
            "legacy_unknown_pc_shared": self.shared / "photo_cleaner_20200101.log",  # どの PC か分からない
            "legacy_unknown_pc_local": self.local / "photo_cleaner_20200101.log",  # この PC の中なら自分のもの
            # ほかのツール（読まない・消さない）
            "nippou": self.shared / "nippou" / f"nippou_出来事_{old:%Y-%m-%d}_{self.tag}.jsonl",
            "nippou_root": self.shared / f"nippou_{self.tag}_20200101.log",
        }
        files = {k: Path(str(p)) for k, p in files.items()}
        past = time.time() - 400 * 86400
        for path in files.values():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}\n")
            os.utime(path, (past, past))
        self.assertEqual(event_log.purge(), 1)
        removed = lu.cleanup_old_logs(self.out, 90, extra_dirs=[local_out],
                                      legacy_dirs=[(self.shared, False), (self.local, True)])
        self.assertEqual(removed, 8)
        self.assertEqual({k for k, p in files.items() if p.exists()},
                         {"other_event", "other_log", "similar_pc_log", "other_report", "legacy_other_log",
                          "legacy_event", "legacy_note", "legacy_unknown_pc_shared", "nippou", "nippou_root"})
        # 出来事は保存日数が短くても 180 日は残す
        event_log.configure(self.out, self.local, 30)
        recent = self.out / names.event_file(date.today() - timedelta(days=100), self.tag)
        recent.write_text("{}\n")
        self.assertEqual(event_log.purge(), 0)
        self.assertTrue(recent.exists())

    def test_legacy_logs_are_read_but_not_written_or_removed(self):
        """前の場所・前の名前の自分の記録も一覧に出す。日報の記録は出さない。前の場所には書かない・消さない。"""
        today = date.today()
        mine = rule.make(rule.KIND_ERROR, at=datetime.now(), terminal="LINE-PC3", message="前の形の自分のエラー",
                         version="0.1.0", screen=event_log.SCREEN_PRINT)
        mine_no_version = rule.make(rule.KIND_ERROR, at=datetime.now(), terminal="LINE-PC3",
                                    message="版の無い自分のエラー", screen=event_log.SCREEN_AUDIO)
        nippou = rule.make(rule.KIND_ERROR, at=datetime.now(), terminal="LINE-PC3", message="日報のエラー",
                           version="4.41.0", screen="メニュー")
        nippou_no_version = rule.make(rule.KIND_ERROR, at=datetime.now(), terminal="LINE-PC3",
                                      message="版も画面も無い記録")
        for item in (mine, mine_no_version, nippou, nippou_no_version):
            item["app"] = ""
        legacy_event = self.shared / f"出来事_{today:%Y-%m-%d}_LINE-PC3.jsonl"
        legacy_local = self.local / f"出来事_{today:%Y-%m-%d}_{self.tag}.jsonl"
        legacy_note = self.shared / "なぜなぜ_LINE-PC3.jsonl"
        legacy_event.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n"
                                        for r in (mine, mine_no_version, nippou, nippou_no_version)), encoding="utf-8")
        local_mine = rule.make(rule.KIND_WARN, at=datetime.now(), terminal="X", message="この PC の前の警告",
                               version="0.1.0")
        legacy_local.write_text(json.dumps(local_mine, ensure_ascii=False) + "\n", encoding="utf-8")
        legacy_note.write_text(json.dumps({"id": mine["id"], "at": "2026-10-01T00:00:00", "whys": ["前のなぜ"],
                                           "status": rule.STATUS_DONE}, ensure_ascii=False) + "\n" +
                               json.dumps({"id": nippou["id"], "at": "2026-10-01T00:00:00", "app": "nippou",
                                           "whys": ["日報のなぜ"]}, ensure_ascii=False) + "\n", encoding="utf-8")
        before = {p: p.read_bytes() for p in (legacy_event, legacy_local, legacy_note)}
        new = dg.record_failure(self.logger, "a.jpg", "読み込み", OSError(errno.EIO, "io"))
        messages = {r["message"] for r in event_log.load(today, today)}
        self.assertTrue({"前の形の自分のエラー", "版の無い自分のエラー", "この PC の前の警告"} <= messages)
        self.assertFalse({"日報のエラー", "版も画面も無い記録"} & messages)
        self.assertIn(new.event_id, {r["id"] for r in event_log.load(today, today)})
        notes = event_log.analyses()
        self.assertEqual(notes[mine["id"]]["whys"], ["前のなぜ"])
        self.assertNotIn(nippou["id"], notes)
        event_log.purge(today + timedelta(days=1000))
        lu.cleanup_old_logs(self.out, 1, legacy_dirs=[(self.shared, False), (self.local, True)])
        log_writer.flush()
        self.assertEqual({p: p.read_bytes() for p in before}, before)  # 前の場所のファイルは変えない・消さない
        self.assertEqual(sorted(p.name for p in self.shared.iterdir()),
                         sorted([names.TOOL_ID, legacy_event.name, legacy_note.name]))  # 直下に新しく書かない

    def test_logging_does_not_wait_for_a_slow_folder(self):
        def slow(path, text):
            time.sleep(0.5)
        with mock.patch.object(log_writer, "_write", side_effect=slow):
            started = time.monotonic()
            for n in range(20):
                self.logger.warning("遅い共有フォルダ %d", n)
            self.assertLess(time.monotonic() - started, 0.4)  # 画面や処理は待たされない
            log_writer.flush(10)


_ORIGINAL_WRITE = log_writer._write


def _fail_on(word):
    """word を含む場所にだけ書けない（共有フォルダに届かないのと同じ）。"""
    def write(path, text):
        if word in str(path):
            raise OSError(errno.EHOSTUNREACH, "共有に届きません")
        return _ORIGINAL_WRITE(path, text)
    return write


if __name__ == "__main__":
    unittest.main()
