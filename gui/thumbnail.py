"""写真のプレビュー用の縮小画像づくり（画面の部品から独立させ、テストできるようにしている）。

tkinter が自分で表示できるのは PNG だけで、JPEG・HEIC は表示できない。
そこで Windows では、エクスプローラーのサムネイルと同じ仕組み
（IShellItemImageFactory）に縮小画像を作ってもらい、画素データ（PPM）に
変換して表示する。追加ライブラリは不要で、エクスプローラーでサムネイルが出る
写真なら表示できる（HEIC は「HEIF 画像拡張機能」が必要な場合がある）。

写真ファイルは読むだけで、書き換えない。
Windows 以外（開発環境など）では、PNG だけを tkinter で直接表示する。
"""

from __future__ import annotations

import ctypes
import logging
import math
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

PREVIEW_SIZE = 320  # 表示する大きさ（長い辺のピクセル数）


@dataclass
class PreviewImage:
    kind: str  # "ppm"（画素データ）または "png"（PNG ファイルを tkinter で直接読む）
    data: bytes = b""
    path: Optional[Path] = None


def bgra_to_ppm(buf: bytes, width: int, height: int) -> bytes:
    """Windows の 32 ビット画素（青・緑・赤・透明度の順）を PPM に変換する。

    透明な部分は白の背景に重ねる。透明度がすべて 0 の画像は、
    透明度を持たない（不透明な）画像として扱う（Windows のサムネイルでよくある形）。
    """
    count = width * height
    buf = bytes(buf[:count * 4])
    alpha = buf[3::4]
    rgb = bytearray(count * 3)
    rgb[0::3] = buf[2::4]
    rgb[1::3] = buf[1::4]
    rgb[2::3] = buf[0::4]
    if alpha.count(255) != count and alpha.count(0) != count:
        for i, a in enumerate(alpha):
            if a != 255:  # 透明度付き（あらかじめ掛け算済み）の画素を白背景に重ねる
                white = 255 - a
                for c in range(3):
                    rgb[i * 3 + c] = min(255, rgb[i * 3 + c] + white)
    return b"P6 %d %d 255\n" % (width, height) + bytes(rgb)


def shrink_factor(width: int, height: int, size: int = PREVIEW_SIZE) -> int:
    """tkinter の subsample（整数分の 1 に縮小）で size に収まる倍率。"""
    return max(1, math.ceil(max(width, height) / size))


def load_preview(path: Path, size: int = PREVIEW_SIZE) -> Tuple[Optional[PreviewImage], str]:
    """プレビュー用の画像を作る。作れないときは (None, 理由)。"""
    if sys.platform.startswith("win"):
        try:
            ppm = _windows_thumbnail(path, size)
            if ppm:
                return PreviewImage("ppm", ppm), ""
        except Exception as exc:
            logger.info("プレビューを作れませんでした: %s (%s)", path, exc)
        if path.suffix.lower() in (".heic", ".heif"):
            return None, ("プレビューできません。HEIC を表示するには、Microsoft Store の"
                          "「HEIF 画像拡張機能」が必要な場合があります。")
        return None, "プレビューできません（画像が壊れている可能性があります）。"
    if path.suffix.lower() == ".png":
        return PreviewImage("png", path=path), ""
    return None, "この環境では JPEG・HEIC のプレビューはできません（Windows で表示できます）。"


# ---------------------------------------------------------------- Windows のサムネイル

_IID_IShellItemImageFactory = "bcc18b79-ba16-442f-80c4-8a59c30c463b"
_SIIGBF_THUMBNAILONLY = 0x08  # 画像を作れないときに、アイコンで代用しない


def _windows_thumbnail(path: Path, size: int) -> Optional[bytes]:
    import uuid
    from ctypes import wintypes

    class SIZE(ctypes.Structure):
        _fields_ = [("cx", wintypes.LONG), ("cy", wintypes.LONG)]

    class BITMAP(ctypes.Structure):
        _fields_ = [("bmType", wintypes.LONG), ("bmWidth", wintypes.LONG), ("bmHeight", wintypes.LONG),
                    ("bmWidthBytes", wintypes.LONG), ("bmPlanes", wintypes.WORD),
                    ("bmBitsPixel", wintypes.WORD), ("bmBits", ctypes.c_void_p)]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
                    ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD),
                    ("biCompression", wintypes.DWORD), ("biSizeImage", wintypes.DWORD),
                    ("biXPelsPerMeter", wintypes.LONG), ("biYPelsPerMeter", wintypes.LONG),
                    ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]

    class BITMAPINFO(ctypes.Structure):
        _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 4)]

    ole32 = ctypes.WinDLL("ole32")
    shell32 = ctypes.WinDLL("shell32")
    gdi32 = ctypes.WinDLL("gdi32")
    user32 = ctypes.WinDLL("user32")

    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole32.CoInitializeEx.restype = ctypes.c_long
    shell32.SHCreateItemFromParsingName.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p,
                                                    ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    shell32.SHCreateItemFromParsingName.restype = ctypes.c_long
    gdi32.GetObjectW.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p]
    gdi32.GetObjectW.restype = ctypes.c_int
    gdi32.GetDIBits.argtypes = [wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
                                ctypes.c_void_p, ctypes.POINTER(BITMAPINFO), wintypes.UINT]
    gdi32.GetDIBits.restype = ctypes.c_int
    gdi32.DeleteObject.argtypes = [wintypes.HANDLE]
    user32.GetDC.argtypes = [wintypes.HWND]
    user32.GetDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]

    ole32.CoInitializeEx(None, 0x2)  # このスレッドで COM を使う（STA）
    iid = ctypes.create_string_buffer(uuid.UUID(_IID_IShellItemImageFactory).bytes_le, 16)
    factory = ctypes.c_void_p()
    hr = shell32.SHCreateItemFromParsingName(str(Path(path).resolve()), None, iid, ctypes.byref(factory))
    if hr < 0 or not factory.value:
        raise OSError(f"SHCreateItemFromParsingName 0x{hr & 0xFFFFFFFF:08X}")
    vtable = ctypes.cast(factory, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    get_image = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, SIZE, ctypes.c_int,
                                   ctypes.POINTER(wintypes.HBITMAP))(vtable[3])
    release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])
    hbitmap = wintypes.HBITMAP()
    try:
        hr = get_image(factory, SIZE(size, size), _SIIGBF_THUMBNAILONLY, ctypes.byref(hbitmap))
        if hr < 0 or not hbitmap:
            raise OSError(f"GetImage 0x{hr & 0xFFFFFFFF:08X}")
    finally:
        release(factory)
    try:
        bmp = BITMAP()
        if not gdi32.GetObjectW(hbitmap, ctypes.sizeof(bmp), ctypes.byref(bmp)):
            raise OSError("GetObject")
        width, height = bmp.bmWidth, abs(bmp.bmHeight)
        info = BITMAPINFO()
        info.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        info.bmiHeader.biWidth = width
        info.bmiHeader.biHeight = -height  # 上から下の順で受け取る
        info.bmiHeader.biPlanes = 1
        info.bmiHeader.biBitCount = 32
        pixels = ctypes.create_string_buffer(width * height * 4)
        hdc = user32.GetDC(None)
        try:
            lines = gdi32.GetDIBits(hdc, hbitmap, 0, height, pixels, ctypes.byref(info), 0)
        finally:
            user32.ReleaseDC(None, hdc)
        if lines != height:
            raise OSError("GetDIBits")
        return bgra_to_ppm(pixels.raw, width, height)
    finally:
        gdi32.DeleteObject(hbitmap)
