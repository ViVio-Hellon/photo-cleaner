"""写真処理の全体の流れ（読み込み → 解析 → 重複の退避 → GPS/EXIF 削除 → 結果）。

GUI から独立しているため、将来 EXE 化・コマンドライン化・機能追加をしても再利用できる。

安全のための約束:
- 元写真を削除しない。重複は同じフォルダ内の「重複」フォルダへ移動（名前変更）するだけ。
- 移動の直前に、代表写真と重複写真の中身（SHA-256）が今も一致することを確かめ直す。
- GPS / EXIF の削除は、元写真を読むだけで、書き換えたコピーを出力先へ保存する。
- 出力先では既存ファイルを上書きしない。
- 1 枚の失敗で全体を止めない。失敗は成功として数えない。
"""

from __future__ import annotations

import csv
import logging
import shutil
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from config import Settings
from core.duplicate_checker import DuplicateGroup, find_exact_duplicates
from core.errors import FileChangedError
from core.metadata_cleaner import EXTENSION_FORMATS, MetadataInfo, clean_bytes, inspect_file
from core.models import ERROR, WARNING, FileIssue, PhotoFile
from core.photo_scanner import PhotoScanner
from utils.file_utils import (Cancelled, ProgressCallback, check_cancel, describe_error,
                              ensure_unchanged, safe_move, sha256_file, unique_path, write_new_file)

logger = logging.getLogger(__name__)


@dataclass
class AnalysisResult:
    """読み込み・解析の結果（処理開始前に画面へ表示する内容）。"""

    sources: List[Path]
    recursive: bool
    files: List[PhotoFile] = field(default_factory=list)
    infos: Dict[str, MetadataInfo] = field(default_factory=dict)
    groups: List[DuplicateGroup] = field(default_factory=list)
    issues: List[FileIssue] = field(default_factory=list)
    cancelled: bool = False

    @property
    def loaded(self) -> int:
        return len(self.files)

    @property
    def duplicate_count(self) -> int:
        return sum(len(g.duplicates) for g in self.groups)

    @property
    def gps_count(self) -> int:
        return sum(1 for info in self.infos.values() if info.has_gps)

    @property
    def exif_count(self) -> int:
        return sum(1 for info in self.infos.values() if info.has_exif)

    @property
    def error_count(self) -> int:
        return sum(1 for i in self.issues if i.level == ERROR)

    def duplicate_paths(self) -> set:
        return {str(d.path) for g in self.groups for d in g.duplicates}

    def kept_files(self, organize_duplicates: bool) -> List[PhotoFile]:
        if not organize_duplicates:
            return list(self.files)
        dups = self.duplicate_paths()
        return [f for f in self.files if str(f.path) not in dups]


@dataclass
class ProcessOptions:
    organize_duplicates: bool = True
    remove_gps: bool = True
    remove_exif: bool = False
    output_dir: Optional[Path] = None

    @property
    def clean_metadata(self) -> bool:
        return self.remove_gps or self.remove_exif


@dataclass
class ActionRecord:
    """レポート（CSV）の 1 行。"""

    action: str
    result: str
    source: str
    destination: str = ""
    sha256: str = ""
    detail: str = ""


@dataclass
class ProcessResult:
    loaded: int = 0
    duplicates_found: int = 0
    duplicates_moved: int = 0
    kept: int = 0
    gps_found: int = 0
    gps_removed: int = 0
    exif_removed: int = 0
    saved: int = 0
    issues: List[FileIssue] = field(default_factory=list)
    records: List[ActionRecord] = field(default_factory=list)
    cancelled: bool = False
    output_dir: Optional[Path] = None
    report_path: Optional[Path] = None

    @property
    def error_count(self) -> int:
        return sum(1 for i in self.issues if i.level == ERROR)


def default_output_dir(sources: List[Path], prefix: str, now: Optional[datetime] = None) -> Optional[Path]:
    """出力先の既定値: 最初に指定したフォルダの中の「PhotoCleaner_出力_日時」。"""
    if not sources:
        return None
    first = Path(sources[0])
    base = first if first.is_dir() else first.parent
    stamp = (now or datetime.now()).strftime("%Y%m%d_%H%M%S")
    return base / f"{prefix}_{stamp}"


class PhotoProcessor:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.scanner = PhotoScanner(settings.extensions, settings.duplicate_folder_name,
                                    settings.output_folder_prefix)

    # ------------------------------------------------------------------ 解析
    def analyze(self, sources: List[Path], recursive: bool,
                cancel: Optional[threading.Event] = None,
                progress: Optional[ProgressCallback] = None) -> AnalysisResult:
        result = AnalysisResult([Path(s) for s in sources], recursive)
        try:
            scan = self.scanner.scan(result.sources, recursive, cancel, progress)
            result.files = scan.files
            result.issues.extend(scan.issues)

            total = len(result.files)
            for i, photo in enumerate(result.files, start=1):
                check_cancel(cancel)
                if progress:
                    progress("inspect", i - 1, total, f"{photo.name}（{i:,}／{total:,}枚）")
                if photo.size == 0:
                    continue
                try:
                    info = inspect_file(photo.path)
                    result.infos[str(photo.path)] = info
                    for warning in info.warnings:
                        result.issues.append(FileIssue(str(photo.path), "読み込み", warning, WARNING))
                    expected = EXTENSION_FORMATS.get(photo.path.suffix.lower())
                    if expected is not None and expected != info.format:
                        result.issues.append(FileIssue(
                            str(photo.path), "読み込み",
                            f"拡張子と中身の形式が異なります（中身は {info.format_name}）", WARNING))
                except Exception as exc:  # 1 枚の失敗で全体を止めない
                    result.issues.append(FileIssue(str(photo.path), "読み込み", describe_error(exc)))

            dup = find_exact_duplicates(result.files, result.infos, self.settings.duplicate_folder_name,
                                        cancel, progress, self.settings.hash_chunk_size_kb * 1024)
            result.groups = dup.groups
            result.issues.extend(dup.issues)
        except Cancelled:
            result.cancelled = True
        return result

    # ------------------------------------------------------------------ 処理
    def process(self, analysis: AnalysisResult, options: ProcessOptions,
                cancel: Optional[threading.Event] = None,
                progress: Optional[ProgressCallback] = None,
                report_dir: Optional[Path] = None) -> ProcessResult:
        result = ProcessResult(loaded=analysis.loaded, duplicates_found=analysis.duplicate_count)
        try:
            if options.organize_duplicates:
                self._move_duplicates(analysis, result, cancel, progress)
            if options.clean_metadata:
                if options.output_dir is None:
                    raise ValueError("出力先が指定されていません")
                result.output_dir = Path(options.output_dir)
                self._clean_metadata(analysis, options, result, cancel, progress)
        except Cancelled:
            result.cancelled = True
        result.kept = result.loaded - result.duplicates_moved
        if report_dir is not None:
            try:
                result.report_path = write_report(result, report_dir)
            except OSError as exc:
                logger.error("レポートを保存できませんでした: %s", exc)
        logger.info("処理終了: 読み込み=%d 重複=%d 退避=%d GPS削除=%d 保存=%d エラー=%d 中止=%s",
                    result.loaded, result.duplicates_found, result.duplicates_moved,
                    result.gps_removed, result.saved, result.error_count, result.cancelled)
        return result

    def _move_duplicates(self, analysis: AnalysisResult, result: ProcessResult,
                         cancel: Optional[threading.Event], progress: Optional[ProgressCallback]) -> None:
        total = analysis.duplicate_count
        done = 0
        for group in analysis.groups:
            check_cancel(cancel)
            rep = group.representative
            try:
                ensure_unchanged(rep.path, rep.size, rep.mtime)
                if sha256_file(rep.path, cancel) != group.sha256:
                    raise FileChangedError("代表写真の内容が変わっています")
            except Cancelled:
                raise
            except Exception as exc:
                message = f"代表写真 {rep.name} を確認できないため、このグループは退避しませんでした（{describe_error(exc)}）"
                for dup in group.duplicates:
                    self._issue(result, dup.path, "重複の退避", message)
                    result.records.append(ActionRecord("重複の退避", "未実施", str(dup.path), detail=message))
                done += len(group.duplicates)
                continue

            for dup in group.duplicates:
                check_cancel(cancel)
                done += 1
                if progress:
                    progress("move", done - 1, total, f"{dup.name}（{done:,}／{total:,}枚）")
                try:
                    ensure_unchanged(dup.path, dup.size, dup.mtime)
                    if sha256_file(dup.path, cancel) != group.sha256:
                        raise FileChangedError("重複写真の内容が変わっています")
                    dest_dir = dup.path.parent / self.settings.duplicate_folder_name
                    if dup.path.parent.name == self.settings.duplicate_folder_name:
                        # すでに「重複」フォルダの中にある場合は動かさない
                        result.duplicates_moved += 1
                        result.records.append(ActionRecord("重複の退避", "移動不要", str(dup.path),
                                                           str(dup.path), group.sha256,
                                                           f"代表: {rep.path}"))
                        continue
                    dest_dir.mkdir(exist_ok=True)
                    dest = unique_path(dest_dir / dup.name)
                    safe_move(dup.path, dest)
                    if not dest.exists() or dest.stat().st_size != dup.size:
                        raise FileChangedError(f"移動後のファイルを確認できません: {dest}")
                    result.duplicates_moved += 1
                    result.records.append(ActionRecord("重複の退避", "成功", str(dup.path), str(dest),
                                                       group.sha256, f"代表: {rep.path}"))
                    logger.info("重複を退避: %s -> %s", dup.path, dest)
                except Cancelled:
                    raise
                except Exception as exc:
                    message = describe_error(exc)
                    self._issue(result, dup.path, "重複の退避", message)
                    result.records.append(ActionRecord("重複の退避", "失敗", str(dup.path), detail=message))

    def _clean_metadata(self, analysis: AnalysisResult, options: ProcessOptions, result: ProcessResult,
                        cancel: Optional[threading.Event], progress: Optional[ProgressCallback]) -> None:
        targets = analysis.kept_files(options.organize_duplicates)
        output_dir = Path(options.output_dir)
        total = len(targets)
        action = "EXIF 削除" if options.remove_exif else "GPS 削除"
        for i, photo in enumerate(targets, start=1):
            check_cancel(cancel)
            if progress:
                progress("clean", i - 1, total, f"{photo.name}（{i:,}／{total:,}枚）")
            try:
                ensure_unchanged(photo.path, photo.size, photo.mtime)
                data = photo.path.read_bytes()
                if len(data) != photo.size:
                    raise FileChangedError("読み込み中にファイルが変更されました。もう一度読み込んでください")
                ensure_unchanged(photo.path, photo.size, photo.mtime)  # 読んでいる間に書き換えられていないか
                cleaned = clean_bytes(data, options.remove_gps, options.remove_exif)
                if cleaned.before.has_gps:
                    result.gps_found += 1
                dest = unique_path(output_dir / photo.relative_path())
                dest.parent.mkdir(parents=True, exist_ok=True)
                st = photo.path.stat()
                write_new_file(dest, cleaned.data, times=(st.st_atime, st.st_mtime))
                result.saved += 1
                result.gps_removed += 1 if cleaned.gps_removed else 0
                result.exif_removed += 1 if cleaned.exif_removed else 0
                detail = []
                if cleaned.gps_removed:
                    detail.append("GPS 削除（" + "・".join(cleaned.before.gps_places) + "）")
                if cleaned.exif_removed:
                    detail.append("EXIF 削除")
                if not cleaned.changed:
                    detail.append("削除する情報なし（そのままコピー）")
                result.records.append(ActionRecord(action, "成功", str(photo.path), str(dest), "",
                                                   " / ".join(detail)))
            except Cancelled:
                raise
            except Exception as exc:
                message = describe_error(exc)
                self._issue(result, photo.path, action, message)
                result.records.append(ActionRecord(action, "失敗", str(photo.path), detail=message))

    @staticmethod
    def _issue(result: ProcessResult, path: Path, stage: str, message: str) -> None:
        result.issues.append(FileIssue(str(path), stage, message, ERROR))
        logger.warning("%s に失敗: %s (%s)", stage, path, message)


def write_report(result: ProcessResult, report_dir: Path, now: Optional[datetime] = None) -> Path:
    """処理内容を CSV（Excel で開ける UTF-8 BOM 付き）で保存する。"""
    report_dir.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now()).strftime("%Y%m%d_%H%M%S")
    path = unique_path(report_dir / f"処理結果_{stamp}.csv")
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["処理", "結果", "元ファイル", "移動先・保存先", "SHA-256", "詳細"])
        for r in result.records:
            writer.writerow([r.action, r.result, r.source, r.destination, r.sha256, r.detail])
        recorded = {(r.source, r.action) for r in result.records}
        for issue in result.issues:
            if (issue.path, issue.stage) not in recorded:
                writer.writerow([issue.stage, issue.level, issue.path, "", "", issue.message])
    return path


def required_space(analysis: AnalysisResult, options: ProcessOptions) -> int:
    if not options.clean_metadata:
        return 0
    return sum(f.size for f in analysis.kept_files(options.organize_duplicates))


def free_space(path: Path) -> Optional[int]:
    probe = Path(path)
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        return shutil.disk_usage(probe).free
    except OSError:
        return None
