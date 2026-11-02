"""ファイル・フォルダから音声を集め、まとめて加工する（core/audio/effects.py）。

フォルダは中身を 1 つずつ調べる（拡張子だけで決めず、ファイルの先頭を読んで本当に音声かを確かめる）。
1 ファイルの失敗で全体を止めず、エラーはログ・CSV・なぜなぜ分析シート・エラーの記録（番号つき）に残す。
"""

from __future__ import annotations

import csv
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, List, Optional

from core.audio import boost, effects as fx
from core.diagnostics import (S_APPLEDOUBLE, S_PARTIAL, S_UNSUPPORTED, W_NOT_AUDIO, record_failure, record_notice,
                              write_why_sheet)
from core.models import ERROR, SKIPPED, WARNING, FileIssue
from core.photo_scanner import natural_key
from utils.file_utils import Cancelled, check_cancel, unique_path
from utils import log_names
from utils.logging_utils import note_activity, terminal_tag

logger = logging.getLogger(__name__)

OUTPUT_PREFIX = "PhotoCleaner_音声加工"
EXCLUDED_PREFIXES = (OUTPUT_PREFIX, "PhotoCleaner_音量アップ")
STAGE_COLLECT = "音声の加工（音声を探す）"
STAGE = "音声の加工"

ProgressCallback = Callable[[str, float, int, str], None]


@dataclass
class AudioItem:
    info: boost.AudioInfo
    root: Path  # 出力先で元のフォルダ構成を再現するための基準

    @property
    def path(self) -> Path:
        return self.info.path

    def relative_folder(self) -> Path:
        try:
            return self.path.parent.relative_to(self.root)
        except ValueError:
            return Path()


@dataclass
class Collection:
    items: List[AudioItem] = field(default_factory=list)
    issues: List[FileIssue] = field(default_factory=list)
    folders: int = 0
    skipped: int = 0

    @property
    def seconds(self) -> float:
        return sum(item.info.seconds for item in self.items)


def collect_audio(sources: Iterable[Path], recursive: bool = True, cancel: Optional[threading.Event] = None,
                  progress: Optional[ProgressCallback] = None) -> Collection:
    """ファイル・フォルダから、音量を上げられる音声を集める（同じファイルは 1 回だけ）。長さも調べる。"""
    result = Collection()
    seen = set()
    last = [0.0]

    def report(where: str) -> None:
        now = time.monotonic()
        if progress and now - last[0] > 0.2:
            last[0] = now
            progress("collect", len(result.items), 0, f"音声を探しています… {len(result.items):,}件\n{where}")

    def add(path: Path, root: Path, explicit: bool) -> None:
        key = os.path.normcase(os.path.abspath(str(path)))
        if key in seen:
            return
        seen.add(key)
        if path.name.startswith(".~") and ".partial" in path.name:
            # 書いている途中で止まった（強制終了・電源断など）ときに残る一時ファイル。中身は途中までなので使わない
            result.issues.append(record_notice(logger, path, STAGE_COLLECT, "書きかけの一時ファイル（前に途中で止まったもの）"
                                               "のため対象外です。消してかまいません", SKIPPED, S_PARTIAL))
            result.skipped += 1
            return
        if path.name.startswith("._"):
            result.issues.append(record_notice(logger, path, STAGE_COLLECT, "macOS の付随ファイルのため対象外です",
                                               SKIPPED, S_APPLEDOUBLE))
            result.skipped += 1
            return
        if path.suffix.lower() not in boost.INPUT_EXTENSIONS or fx.is_output_name(path.stem):
            result.skipped += 1
            if explicit:
                result.issues.append(record_notice(logger, path, STAGE_COLLECT, "音声ではないため対象外です",
                                                   SKIPPED, S_UNSUPPORTED))
            return
        check_cancel(cancel)
        try:
            with open(path, "rb") as f:
                fmt = boost.detect(f.read(64))
            if fmt is None:
                result.issues.append(record_notice(
                    logger, path, STAGE_COLLECT, "拡張子は音声ですが、中身が音声ではないため対象外です",
                    WARNING, W_NOT_AUDIO))
                return
            result.items.append(AudioItem(boost.probe(path, fmt), root))
        except Exception as exc:
            result.issues.append(record_failure(logger, path, STAGE_COLLECT, exc))
            return
        report(str(path.parent))

    def walk(folder: Path, root: Path) -> None:
        check_cancel(cancel)
        report(str(folder))
        try:
            with os.scandir(folder) as it:
                entries = sorted(it, key=lambda e: natural_key(e.name))
        except OSError as exc:
            result.issues.append(record_failure(logger, folder, STAGE_COLLECT, exc, symptom="フォルダを開けません"))
            return
        subfolders = []
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    if recursive and not entry.name.startswith(EXCLUDED_PREFIXES):
                        subfolders.append(Path(entry.path))
                elif entry.is_file():
                    add(Path(entry.path), root, explicit=False)
            except OSError as exc:
                result.issues.append(record_failure(logger, entry.path, STAGE_COLLECT, exc))
        for sub in subfolders:
            walk(sub, root)

    for source in sources:
        source = Path(source)
        check_cancel(cancel)
        if source.is_dir():
            result.folders += 1
            walk(source, source)
        elif source.exists():
            add(source, source.parent, explicit=True)
        else:
            result.issues.append(record_failure(logger, source, STAGE_COLLECT,
                                                FileNotFoundError(2, "ファイル・フォルダが見つかりません", str(source))))
    logger.info("加工する音声を探しました: %d 件（合計 %.0f 秒）/ フォルダ %d / 対象外 %d 件", len(result.items),
                result.seconds, result.folders, result.skipped,
                extra={"event": {"type": "audio_collect", "sources": [str(s) for s in sources],
                                 "items": len(result.items), "skipped": result.skipped}})
    return result


def default_output_dir(sources: List[Path], now: Optional[datetime] = None) -> Optional[Path]:
    """フォルダを含むときは、最初のフォルダの中に「PhotoCleaner_音声加工_日時」を作る。

    ファイルだけのときは None（元の音声と同じフォルダに「名前_加工」などで保存）。
    """
    folders = [Path(s) for s in sources if Path(s).is_dir()]
    if not folders:
        return None
    return folders[0] / f"{OUTPUT_PREFIX}_{(now or datetime.now()):%Y%m%d_%H%M%S}"


@dataclass
class BatchResult:
    results: List[fx.Output] = field(default_factory=list)
    issues: List[FileIssue] = field(default_factory=list)
    total: int = 0
    jobs: int = 0
    cancelled: bool = False
    seconds: float = 0.0
    output_dir: Optional[Path] = None
    report_path: Optional[Path] = None
    why_sheet_path: Optional[Path] = None

    @property
    def error_count(self) -> int:
        return sum(1 for i in self.issues if i.level == ERROR)

    @property
    def done_jobs(self) -> int:
        return len({tuple(r.sources) for r in self.results})


def process_many(items: List[AudioItem], effects: fx.Effects, output_dir: Optional[Path] = None,
                 cancel: Optional[threading.Event] = None, progress: Optional[ProgressCallback] = None,
                 report_dir: Optional[Path] = None, run_id: str = "") -> BatchResult:
    """音声をまとめて加工する。結合のときは全部を一覧の順に 1 つにつなぐ。

    output_dir を指定したときは、元のフォルダ構成をその中に再現する（結合のときは output_dir の直下）。
    """
    started = time.monotonic()
    jobs = [list(items)] if effects.join and items else [[item] for item in items]
    result = BatchResult(total=len(items), jobs=len(jobs), output_dir=output_dir)
    total_seconds = sum(max(1.0, item.info.seconds) for item in items) or 1.0
    done_seconds = 0.0
    try:
        for i, job in enumerate(jobs):
            first = job[0]
            head = (f"{len(job):,}件をつないでいます" if len(job) > 1 else
                    f"{first.path.name}（{i + 1:,}／{len(jobs):,}件）")
            length = sum(max(1.0, item.info.seconds) for item in job)
            check_cancel(cancel)

            def step(part: float, text: str, head=head, base=done_seconds, length=length) -> None:
                if progress:
                    progress("audio", (base + length * min(part, 0.999)) / total_seconds * len(jobs), len(jobs),
                             f"{head}：{text}")
            step(0.0, "読み込んでいます")
            note_activity(f"音声の加工: {first.path}")
            try:
                if output_dir:
                    folder = output_dir if len(job) > 1 else output_dir / first.relative_folder()
                else:
                    folder = first.path.parent
                result.results.extend(fx.process([item.info for item in job], folder, effects, cancel, step))
            except Cancelled:
                raise
            except Exception as exc:  # 1 ファイルの失敗で全体を止めない
                result.issues.append(record_failure(logger, first.path, STAGE, exc, context={
                    "effects": effects.describe(), "files": [str(item.path) for item in job],
                    "format": first.info.format, "rate": first.info.rate, "channels": first.info.channels,
                    "seconds": first.info.seconds, "output_dir": str(output_dir or "")}))
            done_seconds += length
    except Cancelled:
        result.cancelled = True
        logger.info("音声の加工を中止しました（%d / %d 件まで）", result.done_jobs + result.error_count, len(jobs))
    finally:
        note_activity("待機中")
    result.seconds = time.monotonic() - started
    if report_dir is not None and (len(jobs) > 1 or len(result.results) > 1):
        try:
            result.report_path = write_report(result, report_dir, effects, run_id)
            if result.error_count:
                result.why_sheet_path = write_why_sheet(result.issues, report_dir, run_id)
        except OSError as exc:
            record_failure(logger, report_dir, "音声の加工の結果の保存", exc)
    logger.info("まとめて音声の加工: %d 件中 成功 %d / エラー %d / %.1f 秒%s（%s）", len(jobs), result.done_jobs,
                result.error_count, result.seconds, "（中止）" if result.cancelled else "", effects.describe(),
                extra={"event": {"type": "audio_batch_end", "total": len(jobs), "ok": result.done_jobs,
                                 "errors": result.error_count, "cancelled": result.cancelled,
                                 "effects": effects.describe(), "report": str(result.report_path or "")}})
    return result


def write_report(result: BatchResult, folder: Path, effects: fx.Effects, run_id: str = "") -> Path:
    """結果を CSV（Excel で開ける UTF-8 BOM 付き）で保存する。"""
    folder.mkdir(parents=True, exist_ok=True)
    path = unique_path(folder / log_names.report_file(log_names.REPORT_AUDIO, datetime.now(), terminal_tag()))
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["実行ID", "結果", "エラーコード", "元ファイル", "保存したファイル", "加工", "長さ（秒）",
                         "話し声の大きさ・前（dB）", "話し声の大きさ・後（dB）", "上げた量（dB）", "いちばん大きい所（dB）", "詳細"])
        for r in result.results:
            source = str(r.source) if len(r.sources) == 1 else f"{r.source} ほか {len(r.sources) - 1} 件（結合）"
            writer.writerow([run_id, "成功", "", source, r.output, r.effects, f"{r.seconds:.1f}", f"{r.before_db:.1f}",
                             f"{r.after_db:.1f}", f"{r.gain_db:+.1f}", f"{r.peak_db:.1f}", " / ".join(r.notes)])
        for issue in result.issues:
            writer.writerow([issue.run_id or run_id, issue.level, issue.code, issue.path, "", effects.describe(), "",
                             "", "", "", "", issue.message + (f"（番号 {issue.event_id}）" if issue.event_id else "")])
    return path
