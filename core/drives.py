"""パソコンにつながっているドライブ（C: ・SD カード・USB メモリ・ネットワーク）の一覧。

Windows では Win32 API（GetLogicalDrives など）を ctypes で呼ぶ。追加ライブラリは不要。
カードを入れていないカードリーダーや、ディスクの入っていない CD ドライブで
「ディスクを挿入してください」の画面が出ないよう、エラー表示を止めてから調べる。

注意: スマートフォンや一部のデジタルカメラは「MTP」という方式でつながり、
ドライブ文字（E: など）が付かないため、この一覧には出ない。
"""

from __future__ import annotations

import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

logger = logging.getLogger(__name__)

KIND_REMOVABLE = "removable"
KIND_FIXED = "fixed"
KIND_NETWORK = "network"
KIND_CDROM = "cdrom"
KIND_RAM = "ram"
KIND_FOLDER = "folder"  # ドライブではなく「ピクチャ」などのよく使う場所
KIND_UNKNOWN = "unknown"

KIND_NAMES = {
    KIND_REMOVABLE: "SDカード・USB",
    KIND_FIXED: "ローカルディスク",
    KIND_NETWORK: "ネットワーク",
    KIND_CDROM: "CD・DVD",
    KIND_RAM: "RAMディスク",
    KIND_FOLDER: "よく使う場所",
    KIND_UNKNOWN: "ドライブ",
}

# GetDriveTypeW の戻り値
_DRIVE_TYPES = {2: KIND_REMOVABLE, 3: KIND_FIXED, 4: KIND_NETWORK, 5: KIND_CDROM, 6: KIND_RAM}


@dataclass
class Place:
    """写真を探す場所（ドライブ、または「ピクチャ」などのフォルダ）。"""

    path: Path
    kind: str
    label: str = ""  # ボリュームのラベル（SD カードなら「CANON_DC」など）
    total: int = 0  # 容量（バイト）。分からなければ 0
    free: int = 0
    ready: bool = True  # カードやディスクが入っているか
    has_dcim: bool = False  # 直下に DCIM（デジカメが写真を入れるフォルダ）がある

    @property
    def kind_name(self) -> str:
        return KIND_NAMES.get(self.kind, KIND_NAMES[KIND_UNKNOWN])

    @property
    def is_drive(self) -> bool:
        return self.kind != KIND_FOLDER

    def title(self) -> str:
        """一覧に出す名前。例「E:  SDカード・USB（CANON_DC）」。"""
        if not self.is_drive:
            return self.label or self.path.name
        name = drive_name(self.path)
        detail = self.label or self.kind_name
        if self.label:
            detail = f"{self.kind_name}・{self.label}"
        return f"{name}  {detail}"

    def short_title(self) -> str:
        """種類ごとにまとめて並べるときの名前。例「E:  CANON_DC」。"""
        if not self.is_drive:
            return self.label or self.path.name
        return f"{drive_name(self.path)}  {self.label}" if self.label else drive_name(self.path)

    def note(self) -> str:
        if not self.ready:
            return "カード・ディスクが入っていません"
        parts = []
        if self.has_dcim:
            parts.append("カメラの写真（DCIM）あり")
        if self.total:
            parts.append(f"{format_bytes(self.total - self.free)} / {format_bytes(self.total)} 使用")
        return "・".join(parts)


def format_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f}{unit}" if unit in ("B", "KB") else f"{value:.1f}{unit}"
        value /= 1024
    return f"{size}B"  # pragma: no cover


def drive_name(path: Path) -> str:
    text = str(path)
    if len(text) >= 2 and text[1] == ":":
        return text[:2].upper()
    return text


def _has_dcim(root: Path) -> bool:
    try:
        return (root / "DCIM").is_dir()
    except OSError:
        return False


# ---------------------------------------------------------------- Windows

def drive_mask() -> int:
    """つながっているドライブのビット列（A: = 1, B: = 2, C: = 4 …）。変化を見張るのに使う。"""
    if not sys.platform.startswith("win"):
        return hash(tuple(str(p.path) for p in _posix_drives())) & 0xFFFFFFFF
    import ctypes

    return int(ctypes.WinDLL("kernel32").GetLogicalDrives())


def _windows_drives() -> List[Place]:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetDriveTypeW.restype = wintypes.UINT
    kernel32.GetVolumeInformationW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD,
                                               ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
                                               ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR, wintypes.DWORD]
    kernel32.GetVolumeInformationW.restype = wintypes.BOOL
    kernel32.GetDiskFreeSpaceExW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_ulonglong),
                                             ctypes.POINTER(ctypes.c_ulonglong), ctypes.POINTER(ctypes.c_ulonglong)]
    kernel32.GetDiskFreeSpaceExW.restype = wintypes.BOOL
    kernel32.SetErrorMode.argtypes = [wintypes.UINT]
    kernel32.SetErrorMode.restype = wintypes.UINT

    # SEM_FAILCRITICALERRORS | SEM_NOOPENFILEERRORBOX：「ディスクを挿入してください」を出さない
    previous = kernel32.SetErrorMode(0x0001 | 0x8000)
    places: List[Place] = []
    try:
        mask = kernel32.GetLogicalDrives()
        for i in range(26):
            if not mask & (1 << i):
                continue
            root = f"{chr(65 + i)}:\\"
            kind = _DRIVE_TYPES.get(kernel32.GetDriveTypeW(root), KIND_UNKNOWN)
            place = Place(Path(root), kind)
            label = ctypes.create_unicode_buffer(261)
            if kernel32.GetVolumeInformationW(root, label, 261, None, None, None, None, 0):
                place.label = label.value
                total, free = ctypes.c_ulonglong(), ctypes.c_ulonglong()
                if kernel32.GetDiskFreeSpaceExW(root, None, ctypes.byref(total), ctypes.byref(free)):
                    place.total, place.free = total.value, free.value
                if kind != KIND_NETWORK:  # USB 接続のカードリーダーは「固定」になることもあるので全部見る
                    place.has_dcim = _has_dcim(Path(root))
            else:
                place.ready = False  # カードの入っていないカードリーダーなど
            places.append(place)
    finally:
        kernel32.SetErrorMode(previous)
    return places


_KNOWN_FOLDERS = (
    ("ピクチャ", "33E28130-4E1E-4676-835A-98395C3BC3BB", "Pictures"),
    ("デスクトップ", "B4BFCC3A-DB2C-424C-B029-7FE99A87C641", "Desktop"),
    ("ダウンロード", "374DE290-123F-4565-9164-39C4925E467B", "Downloads"),
)


def _known_folder(guid: str) -> Optional[Path]:
    import ctypes
    import uuid
    from ctypes import wintypes

    shell32 = ctypes.WinDLL("shell32")
    ole32 = ctypes.WinDLL("ole32")
    shell32.SHGetKnownFolderPath.argtypes = [ctypes.c_char_p, wintypes.DWORD, wintypes.HANDLE,
                                             ctypes.POINTER(ctypes.c_wchar_p)]
    shell32.SHGetKnownFolderPath.restype = ctypes.c_long
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    out = ctypes.c_wchar_p()
    hr = shell32.SHGetKnownFolderPath(uuid.UUID(guid).bytes_le, 0, None, ctypes.byref(out))
    try:
        return Path(out.value) if hr >= 0 and out.value else None
    finally:
        if out:
            ole32.CoTaskMemFree(ctypes.cast(out, ctypes.c_void_p))


def common_folders() -> List[Place]:
    """「ピクチャ」「デスクトップ」「ダウンロード」（OneDrive に移されていても本当の場所を使う）。"""
    places: List[Place] = []
    seen = set()
    for name, guid, fallback in _KNOWN_FOLDERS:
        path: Optional[Path] = None
        if sys.platform.startswith("win"):
            try:
                path = _known_folder(guid)
            except Exception as exc:
                logger.debug("既知のフォルダを取得できません: %s (%s)", name, exc)
        if path is None:
            path = Path.home() / fallback
        key = os.path.normcase(str(path))
        if key in seen or not path.is_dir():
            continue
        seen.add(key)
        places.append(Place(path, KIND_FOLDER, label=name))
    return places


# ---------------------------------------------------------------- Windows 以外（開発環境）

def _posix_drives() -> List[Place]:
    places = [Place(Path("/"), KIND_FIXED, label="ルート")]
    for base in (Path("/media"), Path("/mnt"), Path("/run/media"), Path("/Volumes")):
        try:
            children = sorted(base.iterdir()) if base.is_dir() else []
        except OSError:
            continue
        for child in children:
            # /media/ユーザー名/カード のように 1 段深いこともある
            targets = [child]
            try:
                if child.is_dir() and not os.path.ismount(child) and base.name in ("media", "run"):
                    targets = sorted(p for p in child.iterdir() if p.is_dir()) or [child]
            except OSError:
                pass
            for target in targets:
                if target.is_dir():
                    places.append(Place(target, KIND_REMOVABLE, label=target.name, has_dcim=_has_dcim(target)))
    return places


def list_drives() -> List[Place]:
    """つながっているドライブの一覧（A: から順）。"""
    try:
        drives = _windows_drives() if sys.platform.startswith("win") else _posix_drives()
    except Exception as exc:  # 一覧が取れなくても、画面は開けるようにする
        logger.warning("ドライブの一覧を取得できませんでした: %s", exc)
        drives = []
    logger.info("ドライブ: %s", "、".join(f"{p.title()}（{p.note() or '-'}）" for p in drives) or "なし",
                extra={"event": {"type": "drives", "drives": [
                    {"path": str(p.path), "kind": p.kind, "label": p.label, "ready": p.ready, "dcim": p.has_dcim,
                     "total": p.total} for p in drives]}})
    return drives
