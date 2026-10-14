"""ドライブ（SD カード・USB・C: など）の中から「写真が入っているフォルダ」を探す。

デジカメのカードは DCIM\\100CANON のように深い場所に写真があり、どこにあるか
分かりにくい。ここではドライブの中を順に調べ、写真のあるフォルダだけを
枚数・撮影期間（ファイルの日時）付きで返す。ファイルは読むだけで、何も書き換えない。

- Windows・Program Files・AppData など、写真を置かないシステムのフォルダは調べない
- ジャンクション・シンボリックリンクはたどらない（同じ場所を何度も数えないため）
- 20KB 未満の小さな画像（アプリのアイコンなど）は写真として数えない
"""

from __future__ import annotations

import logging
import os
import re
import stat
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional

from core.imaging.converter import INPUT_EXTENSIONS
from core.photo_scanner import natural_key
from utils.file_utils import Cancelled, check_cancel

logger = logging.getLogger(__name__)

MIN_PHOTO_BYTES = 20 * 1024
MAX_DEPTH = 32
RAW_EXTENSIONS = {".cr2", ".cr3", ".crw", ".nef", ".nrw", ".arw", ".srf", ".sr2", ".orf", ".rw2", ".raf",
                  ".dng", ".pef", ".srw", ".x3f", ".3fr", ".iiq"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".avi", ".mts", ".m2ts", ".mpg", ".mpeg", ".wmv", ".3gp", ".m4v"}

# 写真を置かないシステムのフォルダ（大文字・小文字は区別しない）
SKIP_NAMES = {
    "$recycle.bin", "system volume information", "windows", "program files", "program files (x86)",
    "programdata", "appdata", "$windows.~bt", "$windows.~ws", "$winreagent", "$sysreset", "recovery",
    "msocache", "perflogs", "config.msi", "windows.old", "intel", "amd", "nvidia", "drivers",
    "node_modules", "__pycache__", ".git", ".svn", ".trash", ".trashes", ".spotlight-v100", ".fseventsd",
    "lost+found", "proc", "sys", "dev", "snap",
}
# デジカメの写真フォルダの名前（DCF 規格：「100CANON」「101MSDCF」のように数字 3 けた＋英数字 5 文字）
_DCF_FOLDER = re.compile(r"^[1-9]\d\d[0-9A-Za-z_]{5}$")

_REPARSE_POINT = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT（ジャンクション・シンボリックリンク）
_HIDDEN_SYSTEM = 0x2 | 0x4  # 隠し属性とシステム属性の両方が付いたフォルダは調べない


@dataclass
class PhotoFolder:
    path: Path
    count: int = 0  # 写真（変換・印刷できる画像）の枚数
    total_bytes: int = 0
    oldest: float = 0.0  # ファイルの更新日時（デジカメでは撮影日時とほぼ同じ）
    newest: float = 0.0
    raw_count: int = 0  # RAW（この画面では選べない）
    video_count: int = 0
    first: Optional[Path] = None  # 先頭の写真（見本に使う）

    @property
    def is_camera(self) -> bool:
        """デジカメ・スマホの写真フォルダらしいか（DCIM の中・「100CANON」など）。"""
        parts = [p.casefold() for p in self.path.parts]
        return "dcim" in parts or "camera" in parts or bool(_DCF_FOLDER.match(self.path.name))

    def period(self) -> str:
        if not self.oldest:
            return ""
        first = time.strftime("%Y/%m/%d", time.localtime(self.oldest))
        last = time.strftime("%Y/%m/%d", time.localtime(self.newest))
        return first if first == last else f"{first}〜{last}"


@dataclass
class FinderResult:
    root: Path
    folders: List[PhotoFolder] = field(default_factory=list)
    scanned_dirs: int = 0
    unreadable_dirs: int = 0
    cancelled: bool = False
    seconds: float = 0.0

    @property
    def photo_count(self) -> int:
        return sum(f.count for f in self.folders)


def sort_folders(folders: List[PhotoFolder]) -> List[PhotoFolder]:
    """カメラの写真フォルダを先に、その中は新しい順。"""
    return sorted(folders, key=lambda f: (not f.is_camera, -f.newest, natural_key(str(f.path))))


def _skip_dir(entry: os.DirEntry) -> bool:
    name = entry.name.casefold()
    if name in SKIP_NAMES or name.startswith("$"):
        return True
    if name.startswith(".") and name not in (".", ".."):
        return True  # 隠しフォルダ（macOS・Linux の設定など）
    try:
        st = entry.stat(follow_symlinks=False)
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    attributes = getattr(st, "st_file_attributes", 0)
    if attributes & _REPARSE_POINT or attributes & _HIDDEN_SYSTEM == _HIDDEN_SYSTEM:
        return True
    return False


def find_photo_folders(root: Path, cancel: Optional[threading.Event] = None,
                       progress: Optional[Callable[[int, int, str, float], None]] = None,
                       on_found: Optional[Callable[[PhotoFolder], None]] = None) -> FinderResult:
    """root の中で写真のあるフォルダを探す。見つかるたびに on_found を呼ぶ（画面に順に出すため）。

    progress(調べたフォルダ数, 見つかった写真の枚数, いま調べているフォルダ, 進み具合の目安 0〜1)
    進み具合の目安は、1 段目・2 段目のフォルダのうち何番目まで来たかから見積もる
    （フォルダの数は調べ終わるまで分からないため。中の量の違いで速さは変わる）。
    中止されたときも、それまでに見つかった分を返す（cancelled=True）。
    """
    root = Path(root)
    started = time.monotonic()
    result = FinderResult(root)
    photos = 0
    last_report = 0.0
    # 進み具合の目安：(1 段目の何番目, 1 段目の数, 2 段目の何番目, 2 段目の数)
    stack = [(root, 0, (0, 1, 0, 1))]
    try:
        while stack:
            check_cancel(cancel)
            folder, depth, pos = stack.pop()
            result.scanned_dirs += 1
            now = time.monotonic()
            if progress and now - last_report > 0.2:
                last_report = now
                k, top, j, second = pos
                progress(result.scanned_dirs, photos, str(folder), min(0.99, (k + j / second) / top))
            try:
                with os.scandir(folder) as it:
                    entries = list(it)
            except OSError:
                result.unreadable_dirs += 1
                continue
            found = PhotoFolder(folder)
            subfolders = []
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if depth < MAX_DEPTH and not _skip_dir(entry):
                            subfolders.append(Path(entry.path))
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    suffix = os.path.splitext(entry.name)[1].lower()
                    if suffix in RAW_EXTENSIONS:
                        found.raw_count += 1
                        continue
                    if suffix in VIDEO_EXTENSIONS:
                        found.video_count += 1
                        continue
                    if suffix not in INPUT_EXTENSIONS or entry.name.startswith("._"):
                        continue
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if st.st_size < MIN_PHOTO_BYTES:
                    continue
                found.count += 1
                found.total_bytes += st.st_size
                found.oldest = min(found.oldest or st.st_mtime, st.st_mtime)
                found.newest = max(found.newest, st.st_mtime)
                if found.first is None or natural_key(entry.name) < natural_key(found.first.name):
                    found.first = Path(entry.path)
            if found.count or found.raw_count:
                result.folders.append(found)
                photos += found.count
                if on_found:
                    on_found(found)
            # 名前順に調べる（stack は後ろから取り出すので逆順に積む）
            subfolders.sort(key=lambda p: natural_key(p.name))
            n = len(subfolders)
            if depth == 0:
                children = [(sub, (i, max(1, n), 0, 1)) for i, sub in enumerate(subfolders)]
            elif depth == 1:
                children = [(sub, (pos[0], pos[1], i, max(1, n))) for i, sub in enumerate(subfolders)]
            else:
                children = [(sub, pos) for sub in subfolders]
            stack.extend((sub, depth + 1, p) for sub, p in reversed(children))
    except Cancelled:
        result.cancelled = True
    result.folders = sort_folders(result.folders)
    result.seconds = time.monotonic() - started
    logger.info("写真のあるフォルダを探しました: %s → %d フォルダ・%d 枚（%d フォルダを調べ、%.1f 秒%s）", root,
                len(result.folders), result.photo_count, result.scanned_dirs, result.seconds,
                "・中止" if result.cancelled else "",
                extra={"event": {"type": "photo_finder", "root": str(root), "folders": len(result.folders),
                                 "photos": result.photo_count, "scanned": result.scanned_dirs,
                                 "unreadable": result.unreadable_dirs, "cancelled": result.cancelled}})
    return result


def list_photos(folder: Path) -> List[Path]:
    """フォルダの中の写真（変換・印刷できる画像）を名前順で返す。サブフォルダは見ない。"""
    photos = []
    try:
        with os.scandir(folder) as it:
            for entry in it:
                try:
                    if (entry.is_file(follow_symlinks=False) and not entry.name.startswith("._")
                            and os.path.splitext(entry.name)[1].lower() in INPUT_EXTENSIONS):
                        photos.append(Path(entry.path))
                except OSError:
                    continue
    except OSError as exc:
        logger.warning("フォルダを開けません: %s (%s)", folder, exc)
        raise
    photos.sort(key=lambda p: natural_key(p.name))
    return photos
