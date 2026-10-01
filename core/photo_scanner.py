"""指定されたファイル・フォルダから、処理対象の写真を探す。

- 拡張子の大文字・小文字は区別しない（IMG_0001.JPG も .jpg として扱う）
- 同じファイルを二重に数えない
- 本ツールが作った「重複」フォルダと出力フォルダの中は探さない
- macOS が作る「._IMG_0001.HEIC」のような付随ファイルは写真ではないので除外する
"""

from __future__ import annotations

import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, List, Optional, Set

import logging

from core.diagnostics import S_APPLEDOUBLE, S_UNSUPPORTED, W_EMPTY_FILE, record_failure, record_notice
from core.models import SKIPPED, WARNING, FileIssue, PhotoFile
from utils.file_utils import ProgressCallback, check_cancel

logger = logging.getLogger(__name__)


@dataclass
class ScanResult:
    files: List[PhotoFile] = field(default_factory=list)
    issues: List[FileIssue] = field(default_factory=list)


def natural_key(text: str):
    """「IMG_2.JPG」が「IMG_10.JPG」より先に来る並び順。"""
    return [int(part) if part.isdigit() else part.casefold() for part in re.split(r"(\d+)", text)]


class PhotoScanner:
    def __init__(self, extensions: Iterable[str], duplicate_folder_name: str, output_folder_prefix: str):
        self.extensions = {e.lower() for e in extensions}
        self.duplicate_folder_name = duplicate_folder_name
        self.output_folder_prefix = output_folder_prefix

    def is_excluded_dir(self, name: str) -> bool:
        return name == self.duplicate_folder_name or name.startswith(self.output_folder_prefix)

    def is_supported(self, path: Path) -> bool:
        return path.suffix.lower() in self.extensions

    def scan(self, sources: List[Path], recursive: bool = False,
             cancel: Optional[threading.Event] = None,
             progress: Optional[ProgressCallback] = None) -> ScanResult:
        result = ScanResult()
        seen: Set[str] = set()

        def add(path: Path, root: Path) -> None:
            key = os.path.normcase(os.path.abspath(str(path)))
            if key in seen:
                return
            seen.add(key)
            if path.name.startswith("._"):
                result.issues.append(record_notice(logger, path, "読み込み", "macOS の付随ファイルのため対象外です",
                                                   SKIPPED, S_APPLEDOUBLE))
                return
            if not self.is_supported(path):
                result.issues.append(record_notice(logger, path, "読み込み", "対応していない形式のため対象外です",
                                                   SKIPPED, S_UNSUPPORTED))
                return
            try:
                st = path.stat()
            except OSError as exc:
                result.issues.append(record_failure(logger, path, "読み込み", exc))
                return
            if st.st_size == 0:
                result.issues.append(record_notice(logger, path, "読み込み", "ファイルが空（0 バイト）です",
                                                   WARNING, W_EMPTY_FILE))
            result.files.append(PhotoFile(path, st.st_size, st.st_mtime, root, len(result.files)))
            if progress and len(result.files) % 100 == 0:
                report()

        total = len(sources)
        current = {"index": 0, "name": ""}

        def report() -> None:
            if progress:
                progress("scan", current["index"], total,
                         f"{current['name']}（{current['index'] + 1:,}／{total:,}件目）"
                         f" 見つかった写真 {len(result.files):,}枚")

        for index, source in enumerate(sources):
            check_cancel(cancel)
            source = Path(source)
            current["index"], current["name"] = index, source.name or str(source)
            report()
            if source.is_dir():
                self._walk(source, source, recursive, add, result, cancel)
            elif source.exists():
                add(source, source.parent)
            else:
                result.issues.append(record_failure(
                    logger, source, "読み込み",
                    FileNotFoundError(2, "ファイル・フォルダが見つかりません", str(source))))
        if progress:
            progress("scan", total, total, f"見つかった写真 {len(result.files):,}枚")
        return result

    def _walk(self, folder: Path, root: Path, recursive: bool, add, result: ScanResult,
              cancel: Optional[threading.Event]) -> None:
        check_cancel(cancel)
        try:
            with os.scandir(folder) as it:
                entries = sorted(it, key=lambda e: natural_key(e.name))
        except OSError as exc:
            result.issues.append(record_failure(logger, folder, "読み込み", exc, symptom="フォルダを開けません"))
            return
        subfolders = []
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    if recursive and not self.is_excluded_dir(entry.name):
                        subfolders.append(Path(entry.path))
                elif entry.is_file():
                    add(Path(entry.path), root)
            except OSError as exc:
                result.issues.append(record_failure(logger, entry.path, "読み込み", exc))
        for sub in subfolders:
            self._walk(sub, root, recursive, add, result, cancel)
