"""ファイル・フォルダから変換する画像を集め、まとめて変換する。

フォルダは中身を 1 つずつ調べる（拡張子だけで決めず、ファイルの先頭を読んで
本当に画像かを確かめる）。1 枚の失敗で全体を止めず、エラーはログ・CSV・
なぜなぜ分析シートに残す。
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
from typing import Callable, Iterable, List, Optional, Tuple

from core.diagnostics import (S_APPLEDOUBLE, S_UNSUPPORTED, W_NOT_AN_IMAGE, record_failure, record_notice,
                              write_why_sheet)
from core.imaging import converter, geometry
from core.models import ERROR, SKIPPED, WARNING, FileIssue
from core.photo_scanner import natural_key
from utils.file_utils import Cancelled, check_cancel, unique_path
from utils import log_names
from utils.logging_utils import note_activity, terminal_tag

logger = logging.getLogger(__name__)

OUTPUT_PREFIX = "PhotoCleaner_変換"
# 探さないフォルダ（このツールが作ったもの）
EXCLUDED_PREFIXES = (OUTPUT_PREFIX, "PhotoCleaner_出力", "重複")

ProgressCallback = Callable[[str, int, int, str], None]


@dataclass
class ImageItem:
    path: Path
    root: Path  # 出力先で元のフォルダ構成を再現するための基準
    format: str = ""

    def relative_folder(self) -> Path:
        try:
            return self.path.parent.relative_to(self.root)
        except ValueError:
            return Path()


@dataclass
class Collection:
    items: List[ImageItem] = field(default_factory=list)
    issues: List[FileIssue] = field(default_factory=list)
    folders: int = 0
    skipped: int = 0  # 画像でないファイル（.txt・.mov など）

    @property
    def has_folders(self) -> bool:
        return self.folders > 0


def _excluded(name: str) -> bool:
    return any(name.startswith(prefix) for prefix in EXCLUDED_PREFIXES)


def collect_images(sources: Iterable[Path], recursive: bool = True,
                   cancel: Optional[threading.Event] = None,
                   progress: Optional[ProgressCallback] = None) -> Collection:
    """ファイル・フォルダから、変換できる画像を集める（同じファイルは 1 回だけ）。"""
    result = Collection()
    seen = set()
    scanned = [0]
    last = [0.0]

    def report(where: str) -> None:
        now = time.monotonic()
        if progress and now - last[0] > 0.2:
            last[0] = now
            progress("collect", len(result.items), 0,
                     f"画像を探しています… {len(result.items):,}枚（{scanned[0]:,}フォルダを調べました）\n{where}")

    def add(path: Path, root: Path, explicit: bool) -> None:
        key = os.path.normcase(os.path.abspath(str(path)))
        if key in seen:
            return
        seen.add(key)
        if path.name.startswith("._"):
            result.issues.append(record_notice(logger, path, "変換（画像を探す）", "macOS の付随ファイルのため対象外です",
                                               SKIPPED, S_APPLEDOUBLE))
            result.skipped += 1
            return
        if path.suffix.lower() not in converter.INPUT_EXTENSIONS:
            result.skipped += 1
            if explicit:  # 直接指定されたファイルだけ、対象外として一覧に出す
                result.issues.append(record_notice(logger, path, "変換（画像を探す）", "画像ではないため対象外です",
                                                   SKIPPED, S_UNSUPPORTED))
            return
        try:
            with open(path, "rb") as f:
                head = f.read(64)
        except OSError as exc:
            result.issues.append(record_failure(logger, path, "変換（画像を探す）", exc))
            return
        fmt = converter.detect(head)
        if fmt is None:
            result.issues.append(record_notice(
                logger, path, "変換（画像を探す）", "拡張子は画像ですが、中身が画像ではないため対象外です",
                WARNING, W_NOT_AN_IMAGE))
            return
        result.items.append(ImageItem(path, root, fmt))
        report(str(path.parent))

    def walk(folder: Path, root: Path) -> None:
        check_cancel(cancel)
        scanned[0] += 1
        report(str(folder))
        try:
            with os.scandir(folder) as it:
                entries = sorted(it, key=lambda e: natural_key(e.name))
        except OSError as exc:
            result.issues.append(record_failure(logger, folder, "変換（画像を探す）", exc, symptom="フォルダを開けません"))
            return
        subfolders = []
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    if recursive and not _excluded(entry.name):
                        subfolders.append(Path(entry.path))
                elif entry.is_file():
                    add(Path(entry.path), root, explicit=False)
            except OSError as exc:
                result.issues.append(record_failure(logger, entry.path, "変換（画像を探す）", exc))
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
            result.issues.append(record_failure(logger, source, "変換（画像を探す）",
                                                FileNotFoundError(2, "ファイル・フォルダが見つかりません", str(source))))
    logger.info("変換する画像を探しました: 画像 %d 枚 / フォルダ %d / 画像以外 %d 件", len(result.items), result.folders,
                result.skipped, extra={"event": {"type": "convert_collect", "sources": [str(s) for s in sources],
                                                 "recursive": recursive, "images": len(result.items),
                                                 "skipped": result.skipped}})
    return result


def default_output_dir(sources: List[Path], now: Optional[datetime] = None) -> Optional[Path]:
    """フォルダを含むときは、最初のフォルダの中に「PhotoCleaner_変換_日時」を作る。

    ファイルだけのときは None（元の画像と同じフォルダに保存）。
    """
    folders = [Path(s) for s in sources if Path(s).is_dir()]
    if not folders:
        return None
    return folders[0] / f"{OUTPUT_PREFIX}_{(now or datetime.now()):%Y%m%d_%H%M%S}"


@dataclass
class SizeRule:
    """サイズの決め方。縦横比と、幅か高さの片方（もう片方は画像ごとに比率から決める）。"""

    ratio: Optional[Tuple[int, int]]  # None = それぞれの画像の元の比率
    width: Optional[int] = None
    height: Optional[int] = None
    fit: str = geometry.FIT_CROP

    def target(self, source: Tuple[int, int]) -> Tuple[int, int]:
        size = geometry.size_from_ratio(self.ratio, source, width=self.width, height=self.height)
        geometry.validate_size(*size)
        return size


@dataclass
class BatchResult:
    results: List[converter.ConvertResult] = field(default_factory=list)
    issues: List[FileIssue] = field(default_factory=list)
    total: int = 0
    cancelled: bool = False
    seconds: float = 0.0
    output_dir: Optional[Path] = None
    report_path: Optional[Path] = None
    why_sheet_path: Optional[Path] = None

    @property
    def error_count(self) -> int:
        return sum(1 for i in self.issues if i.level == ERROR)


def convert_many(items: List[ImageItem], target: str, quality: int = 90, size_rule: Optional[SizeRule] = None,
                 output_dir: Optional[Path] = None, cancel: Optional[threading.Event] = None,
                 progress: Optional[ProgressCallback] = None, report_dir: Optional[Path] = None,
                 run_id: str = "") -> BatchResult:
    """画像をまとめて変換する。output_dir を指定したときは、元のフォルダ構成をその中に再現する。"""
    started = time.monotonic()
    result = BatchResult(total=len(items), output_dir=output_dir)
    try:
        for i, item in enumerate(items):
            head = f"{item.path.name}（{i + 1:,}／{len(items):,}枚）"
            if progress:
                progress("convert", i, len(items), head)
            check_cancel(cancel)

            def step(stage: str, done: int, total: int, text: str, i=i, head=head) -> None:
                # 1 枚の中の進み具合：読み込みまでを 3 割、書き出しを 7 割とみなす
                part = 0.05 if stage == "decode" else 0.3 + 0.7 * (done / total if total else 0.0)
                if progress:
                    progress("convert", i + min(part, 0.99), len(items), f"{head}：{text}")
            note_activity(f"変換: {item.path}")
            try:
                resize = None
                if size_rule is not None:
                    info = converter.probe(item.path)
                    w, h = size_rule.target((info.width, info.height))
                    resize = converter.ResizeSpec(w, h, size_rule.fit)
                folder = output_dir / item.relative_folder() if output_dir else None
                result.results.append(converter.convert(
                    converter.ConvertRequest(item.path, target, folder, quality, resize), step))
            except Exception as exc:  # 1 枚の失敗で全体を止めない
                result.issues.append(record_failure(logger, item.path, "変換", exc, context={
                    "target": target, "quality": quality,
                    "size_rule": size_rule.__dict__ if size_rule else None, "output_dir": str(output_dir or "")}))
    except Cancelled:
        result.cancelled = True
        logger.info("変換を中止しました（%d / %d 枚まで）", len(result.results) + result.error_count, len(items))
    finally:
        note_activity("待機中")
    result.seconds = time.monotonic() - started
    if report_dir is not None and len(items) > 1:
        try:
            result.report_path = write_convert_report(result, report_dir, run_id)
            if result.error_count:
                result.why_sheet_path = write_why_sheet(result.issues, report_dir, run_id)
        except OSError as exc:
            record_failure(logger, report_dir, "変換レポートの保存", exc)
    logger.info("まとめて変換: %d 枚中 成功 %d / エラー %d / %.1f 秒%s", len(items), len(result.results),
                result.error_count, result.seconds, "（中止）" if result.cancelled else "",
                extra={"event": {"type": "convert_batch_end", "total": len(items), "ok": len(result.results),
                                 "errors": result.error_count, "cancelled": result.cancelled,
                                 "report": str(result.report_path or "")}})
    return result


def write_convert_report(result: BatchResult, folder: Path, run_id: str = "") -> Path:
    """変換の結果を CSV（Excel で開ける UTF-8 BOM 付き）で保存する。"""
    folder.mkdir(parents=True, exist_ok=True)
    path = unique_path(folder / log_names.report_file(log_names.REPORT_CONVERT, datetime.now(), terminal_tag()))
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["実行ID", "結果", "エラーコード", "元ファイル", "変換後", "幅", "高さ", "バイト数", "詳細"])
        for r in result.results:
            writer.writerow([run_id, "成功", "", r.source, r.output, r.width, r.height, r.size_bytes,
                             " / ".join(r.notes)])
        for issue in result.issues:
            writer.writerow([issue.run_id or run_id, issue.level, issue.code, issue.path, "", "", "", "",
                             issue.message + (f"（番号 {issue.event_id}）" if issue.event_id else "")])
    return path
