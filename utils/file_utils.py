"""ファイル操作の共通処理（安全な移動・保存・ハッシュ計算・エラー表示）。

「元写真を勝手に削除しない」「既存ファイルを上書きしない」ことを、
この層で保証する。削除は、自分で作った一時ファイルの後片付けに限る。
"""

from __future__ import annotations

import errno
import hashlib
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Callable, Optional

from core.errors import CorruptImageError, FileChangedError, PhotoCleanerError, VerificationError

CHUNK_SIZE = 1024 * 1024


class Cancelled(Exception):
    """ユーザーが中止した。"""


def check_cancel(cancel: Optional[threading.Event]) -> None:
    if cancel is not None and cancel.is_set():
        raise Cancelled()


def sha256_file(path: Path, cancel: Optional[threading.Event] = None, chunk_size: int = CHUNK_SIZE) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            check_cancel(cancel)
            block = f.read(chunk_size)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def partial_hash(path: Path, length: int = 64 * 1024) -> str:
    """先頭部分だけのハッシュ（完全一致の候補を素早く絞り込むため）。"""
    with open(path, "rb") as f:
        return hashlib.sha256(f.read(length)).hexdigest()


def unique_path(target: Path) -> Path:
    """同名ファイルがあれば「名前_1.拡張子」のように番号を付けた、未使用のパスを返す。"""
    if not target.exists():
        return target
    stem, suffix = target.stem, target.suffix
    n = 1
    while True:
        candidate = target.with_name(f"{stem}_{n}{suffix}")
        if not candidate.exists():
            return candidate
        n += 1


def safe_move(src: Path, dest: Path) -> None:
    """ファイルを移動する（上書きは絶対にしない）。

    同じドライブ内の「名前の変更」で移動するため、途中でコピーや削除は発生しない。
    """
    if dest.exists():
        raise FileExistsError(errno.EEXIST, "移動先に同名のファイルがあります", str(dest))
    os.rename(src, dest)  # Windows では移動先が存在すると失敗する（上書きしない）


def write_new_file(dest: Path, data: bytes, expected_sha256: Optional[str] = None,
                   times: Optional[tuple] = None) -> None:
    """新しいファイルを安全に保存する。

    一時ファイルに書き込み → ディスクへ確実に書き出し → 読み直して内容を確認 →
    正式な名前に変更、の順で行う。途中で失敗しても中途半端なファイルは残さない。
    """
    if dest.exists():
        raise FileExistsError(errno.EEXIST, "保存先に同名のファイルがあります", str(dest))
    digest = expected_sha256 or hashlib.sha256(data).hexdigest()
    tmp = unique_path(dest.with_name(f".~{dest.name}.partial"))
    created = False
    try:
        with open(tmp, "xb") as f:
            created = True
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if sha256_file(tmp) != digest:
            raise VerificationError("保存したファイルの内容が一致しません（ディスクエラーの可能性）")
        if times is not None:
            os.utime(tmp, times)
        if dest.exists():
            raise FileExistsError(errno.EEXIST, "保存先に同名のファイルがあります", str(dest))
        os.rename(tmp, dest)
    except BaseException:
        try:
            if created and tmp.exists():
                tmp.unlink()  # この関数で作った一時ファイルだけを片付ける
        except OSError:
            pass
        raise


def ensure_unchanged(path: Path, size: int, mtime: float) -> None:
    """読み込み後にファイルが変更・移動されていないか確認する。"""
    try:
        st = path.stat()
    except FileNotFoundError:
        raise FileChangedError("ファイルが見つかりません（読み込み後に移動・削除された可能性があります）")
    if st.st_size != size or abs(st.st_mtime - mtime) > 1e-3:
        raise FileChangedError("読み込み後にファイルが変更されました。もう一度読み込んでください")


# Windows のエラー番号
_WIN_ACCESS_DENIED = 5
_WIN_SHARING_VIOLATION = 32
_WIN_LOCK_VIOLATION = 33
_WIN_DISK_FULL = 112
_WIN_NOT_SAME_DEVICE = 17
_WIN_PATH_TOO_LONG = 206


def describe_error(exc: BaseException) -> str:
    """例外を、画面に出す日本語の説明に変換する。"""
    if isinstance(exc, CorruptImageError):
        return f"画像が壊れている可能性があります（{exc}）"
    if isinstance(exc, PhotoCleanerError):
        return str(exc)
    if isinstance(exc, OSError):
        winerror = getattr(exc, "winerror", None)
        if winerror in (_WIN_SHARING_VIOLATION, _WIN_LOCK_VIOLATION):
            return "ファイルが他のアプリで使用中です"
        if winerror == _WIN_DISK_FULL or exc.errno == errno.ENOSPC:
            return "保存先の空き容量が不足しています"
        if winerror == _WIN_NOT_SAME_DEVICE or exc.errno == errno.EXDEV:
            return "別のドライブへは移動できません"
        if winerror == _WIN_PATH_TOO_LONG or exc.errno == errno.ENAMETOOLONG:
            return "ファイルのパスが長すぎます"
        if isinstance(exc, PermissionError) or winerror == _WIN_ACCESS_DENIED:
            return "アクセス権限がありません（読み取り専用・使用中の可能性があります）"
        if isinstance(exc, FileNotFoundError):
            return "ファイルが見つかりません"
        if isinstance(exc, FileExistsError):
            return "同名のファイルが既にあるため、上書きせずに中止しました"
        return f"ファイル操作に失敗しました（{exc.strerror or exc}）"
    if isinstance(exc, MemoryError):
        return "メモリが不足しています"
    return f"予期しないエラー: {exc.__class__.__name__}: {exc}"


def format_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024 or unit == "GB":
            return f"{num:,.0f} {unit}" if unit == "B" else f"{num:,.1f} {unit}"
        num /= 1024
    return f"{num:,.1f} TB"


def open_in_explorer(path: Path, select: bool = False) -> None:
    """エクスプローラーでフォルダを開く（select=True ならファイルを選択状態で表示）。"""
    if sys.platform.startswith("win"):
        if select and path.exists():
            subprocess.Popen(["explorer", "/select,", str(path)])
        else:
            os.startfile(str(path if path.is_dir() else path.parent))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path if path.is_dir() else path.parent)])
    else:
        subprocess.Popen(["xdg-open", str(path if path.is_dir() else path.parent)])


def open_file(path: Path) -> None:
    if sys.platform.startswith("win"):
        os.startfile(str(path))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


ProgressCallback = Callable[[str, int, int, str], None]
