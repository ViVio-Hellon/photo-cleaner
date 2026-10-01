"""完全一致（画像データが同一）の重複写真を見つける。

判定はファイルの中身だけで行い、ファイル名は一切使わない。
    1. ファイルサイズが同じものだけを候補にする（サイズが違えば一致しない）
    2. 先頭 64KB のハッシュで候補をさらに絞る
    3. ファイル全体の SHA-256 が一致したものを重複とする

HEIC と JPEG のように形式が違う「同じ写真」は、ここでは重複としない
（見た目が似ている写真の判定は、将来の類似写真検出で別機能として扱う）。
"""

from __future__ import annotations

import re
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from core.metadata_cleaner import MetadataInfo
import logging

from core.diagnostics import record_failure
from core.models import FileIssue, PhotoFile
from utils.file_utils import ProgressCallback, check_cancel, partial_hash, sha256_file

logger = logging.getLogger(__name__)

# 「IMG_0001 - コピー.HEIC」「IMG_0001 (1).HEIC」「IMG_0001 copy.HEIC」などのコピーらしい名前
_COPY_NAME = re.compile(r"(コピー|複製|copy|\(\d+\)|（\d+）)", re.IGNORECASE)


@dataclass
class DuplicateGroup:
    sha256: str
    size: int
    representative: PhotoFile
    duplicates: List[PhotoFile] = field(default_factory=list)

    @property
    def all_files(self) -> List[PhotoFile]:
        return [self.representative] + self.duplicates


@dataclass
class DuplicateResult:
    groups: List[DuplicateGroup] = field(default_factory=list)
    issues: List[FileIssue] = field(default_factory=list)

    @property
    def duplicate_count(self) -> int:
        return sum(len(g.duplicates) for g in self.groups)


def representative_key(photo: PhotoFile, info: Optional[MetadataInfo], duplicate_folder_name: str = "重複"):
    """代表写真（残す 1 枚）を選ぶための並び順。小さいほど優先。

    1. 解像度が高い
    2. ファイルサイズが大きい
    3. メタデータ（EXIF など）が残っている
    4. 「重複」フォルダの中にないもの
    5. 「コピー」「(1)」などが付いていない名前
    6. 同じ条件なら先に見つけたもの

    完全一致の重複は中身が同じなので 1〜3 は同点になり、実際には 4〜6 で決まる。
    1〜3 は将来の類似写真検出（形式違い・縮小版など）で意味を持つ。
    """
    pixels = info.pixels if info else 0
    has_metadata = 1 if info and info.has_exif else 0
    in_dup_folder = 1 if photo.path.parent.name == duplicate_folder_name else 0
    copy_like = 1 if _COPY_NAME.search(photo.path.stem) else 0
    return (-pixels, -photo.size, -has_metadata, in_dup_folder, copy_like, photo.index)


def find_exact_duplicates(files: List[PhotoFile],
                          infos: Optional[Dict[str, MetadataInfo]] = None,
                          duplicate_folder_name: str = "重複",
                          cancel: Optional[threading.Event] = None,
                          progress: Optional[ProgressCallback] = None,
                          chunk_size: int = 1024 * 1024) -> DuplicateResult:
    infos = infos or {}
    result = DuplicateResult()

    by_size: Dict[int, List[PhotoFile]] = defaultdict(list)
    for photo in files:
        if photo.size > 0:
            by_size[photo.size].append(photo)
    candidates = [group for group in by_size.values() if len(group) > 1]
    total = sum(len(g) for g in candidates)
    done = 0

    def report(photo: PhotoFile) -> None:
        if progress:
            progress("hash", done, total, f"{photo.name}（{min(done + 1, total):,}／{total:,}枚）")

    for same_size in candidates:
        by_head: Dict[str, List[PhotoFile]] = defaultdict(list)
        for photo in same_size:
            check_cancel(cancel)
            try:
                by_head[partial_hash(photo.path)].append(photo)
            except OSError as exc:
                result.issues.append(record_failure(logger, photo.path, "重複チェック", exc))
        for same_head in by_head.values():
            if len(same_head) < 2:
                done += len(same_head)
                continue
            by_hash: Dict[str, List[PhotoFile]] = defaultdict(list)
            for photo in same_head:
                check_cancel(cancel)
                report(photo)
                try:
                    by_hash[sha256_file(photo.path, cancel, chunk_size)].append(photo)
                except OSError as exc:
                    result.issues.append(record_failure(logger, photo.path, "重複チェック", exc))
                done += 1
            for digest, same in by_hash.items():
                if len(same) < 2:
                    continue
                ordered = sorted(same, key=lambda p: representative_key(
                    p, infos.get(str(p.path)), duplicate_folder_name))
                result.groups.append(DuplicateGroup(digest, ordered[0].size, ordered[0], ordered[1:]))
                logger.debug("重複グループ %s…: 残す=%s / 退避=%s", digest[:12], ordered[0].path,
                             [str(p.path) for p in ordered[1:]], extra={"event": {
                                 "type": "duplicate_group", "sha256": digest, "keep": str(ordered[0].path),
                                 "move": [str(p.path) for p in ordered[1:]],
                                 "keys": {str(p.path): list(representative_key(
                                     p, infos.get(str(p.path)), duplicate_folder_name)) for p in ordered}}})
        done = min(done, total)

    result.groups.sort(key=lambda g: g.representative.index)
    return result
