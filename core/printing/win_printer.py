"""Windows のプリンターで印刷する（winspool と GDI を ctypes で使う。追加ライブラリなし）。

流れ:
    1. list_printers()：プリンターの一覧（いつも使うプリンターが先頭）
       プリンター・部数・ページは、印刷の画面（gui/print_window.py）の中で選ぶ。
       Windows 11 の印刷の画面（PrintDlg）は、このようなアプリでは右側に
       「このアプリは印刷プレビューをサポートしていません」と出てしまうため使わない。
       見本はアプリの中のプレビューで確かめる
    2. edit_printer_settings()：「プリンターの設定…」で、プリンターのメーカーの設定画面
       （用紙トレイ・画質など）を出す。prepare()：印刷に使う設定（DEVMODE）をそろえる
    3. print_photos()：選ばれたプリンターに 1 ページずつ描く（別スレッドで動かしてよい）
       写真はプリンターの細かさ（最大 300dpi 相当）に合わせて読み込み、StretchDIBits で描く。
       「Microsoft Print to PDF」のときは、保存先をアプリで聞いてから渡す

写真ファイルは読むだけで、書き換えない。
"""

from __future__ import annotations

import ctypes
import logging
import math
import struct
import sys
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Callable, List, Optional, Sequence, Tuple

from core.models import FileIssue
from core.printing import layout as lay
from core.printing.job import PrintPhoto, fit_problems, plan_pages
from core.printing.render import ALIGN_LEFT, PainterError, draw_page
from utils.file_utils import Cancelled, check_cancel
from utils.logging_utils import note_activity

logger = logging.getLogger(__name__)


class PrintError(PainterError):
    """プリンターの失敗（写真 1 枚の問題ではないので、印刷全体を止める）。"""


@dataclass
class PrinterInfo:
    name: str
    is_default: bool = False

    @property
    def is_pdf(self) -> bool:
        return "pdf" in self.name.lower()

    def label(self) -> str:
        return self.name + ("（いつも使うプリンター）" if self.is_default else "")


@dataclass
class PrinterChoice:
    device: str  # プリンター名
    devmode: bytes  # プリンターの設定（用紙・向き・部数など）
    from_page: int
    to_page: int
    copies: int = 1
    repeat: int = 1  # プリンターが部数に対応していないとき、アプリが同じページを繰り返して送る回数
    output: Optional[str] = None  # PDF などファイルに出すときの保存先


@dataclass
class PrintOutcome:
    device: str
    pages: int = 0
    photos: int = 0
    issues: List[FileIssue] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    cancelled: bool = False
    seconds: float = 0.0


def is_available() -> bool:
    return sys.platform.startswith("win")


# ---------------------------------------------------------------- 定数

PRINTER_ENUM_LOCAL = 0x2
PRINTER_ENUM_CONNECTIONS = 0x4
DM_OUT_BUFFER, DM_IN_PROMPT, DM_IN_BUFFER = 0x2, 0x4, 0x8
IDOK = 1
DC_COPIES = 18

DM_ORIENTATION = 0x1
DM_PAPERSIZE = 0x2
DM_PAPERLENGTH = 0x4
DM_PAPERWIDTH = 0x8
DMORIENT_PORTRAIT = 1
DMORIENT_LANDSCAPE = 2
DMPAPER_A4 = 9
DM_COPIES = 0x100
DM_COLLATE = 0x8000
DMCOLLATE_TRUE = 1
# DEVMODEW の中の位置（バイト）
_DM_FIELDS, _DM_ORIENT, _DM_PAPER, _DM_COPIES, _DM_COLLATE = 72, 76, 78, 86, 100
_DM_MIN_SIZE = 104

HORZRES, VERTRES, LOGPIXELSX, LOGPIXELSY = 8, 10, 88, 90
PHYSICALWIDTH, PHYSICALHEIGHT, PHYSICALOFFSETX, PHYSICALOFFSETY = 110, 111, 112, 113
HALFTONE = 4
SRCCOPY = 0x00CC0020
DT_LEFT, DT_CENTER, DT_VCENTER, DT_SINGLELINE, DT_NOPREFIX, DT_END_ELLIPSIS = 0x0, 0x1, 0x4, 0x20, 0x800, 0x8000
TRANSPARENT = 1
SHIFTJIS_CHARSET = 128
ERROR_CANCELLED = 1223
STRIP_BYTES = 16 * 1024 * 1024  # 大きな写真は、この大きさごとに分けてプリンターへ送る
FONT_FACE = "Meiryo UI"


def _api():
    """Win32 API の関数を、引数の型を付けて用意する。"""
    from ctypes import wintypes

    class PRINTER_INFO_4W(ctypes.Structure):
        _fields_ = [("pPrinterName", wintypes.LPWSTR), ("pServerName", wintypes.LPWSTR),
                    ("Attributes", wintypes.DWORD)]

    class DOCINFOW(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_int), ("lpszDocName", wintypes.LPCWSTR), ("lpszOutput", wintypes.LPCWSTR),
                    ("lpszDatatype", wintypes.LPCWSTR), ("fwType", wintypes.DWORD)]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
                    ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD),
                    ("biCompression", wintypes.DWORD), ("biSizeImage", wintypes.DWORD),
                    ("biXPelsPerMeter", wintypes.LONG), ("biYPelsPerMeter", wintypes.LONG),
                    ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]

    class API:
        pass

    api = API()
    api.PRINTER_INFO_4W, api.DOCINFOW, api.BITMAPINFOHEADER, api.RECT = (PRINTER_INFO_4W, DOCINFOW,
                                                                       BITMAPINFOHEADER, wintypes.RECT)
    winspool = ctypes.WinDLL("winspool.drv", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    user32 = ctypes.WinDLL("user32")
    for name, args, res in (
            ("EnumPrintersW", [wintypes.DWORD, wintypes.LPWSTR, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                               ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
            ("GetDefaultPrinterW", [wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
            ("OpenPrinterW", [wintypes.LPWSTR, ctypes.POINTER(wintypes.HANDLE), ctypes.c_void_p], wintypes.BOOL),
            ("ClosePrinter", [wintypes.HANDLE], wintypes.BOOL),
            ("DocumentPropertiesW", [wintypes.HWND, wintypes.HANDLE, wintypes.LPWSTR, ctypes.c_void_p,
                                     ctypes.c_void_p, wintypes.DWORD], wintypes.LONG),
            ("DeviceCapabilitiesW", [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.WORD, ctypes.c_void_p,
                                     ctypes.c_void_p], ctypes.c_int)):
        fn = getattr(winspool, name)
        fn.argtypes, fn.restype = args, res
    for name, args, res in (
            ("CreateDCW", [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p], wintypes.HDC),
            ("DeleteDC", [wintypes.HDC], wintypes.BOOL),
            ("StartDocW", [wintypes.HDC, ctypes.POINTER(DOCINFOW)], ctypes.c_int),
            ("StartPage", [wintypes.HDC], ctypes.c_int),
            ("EndPage", [wintypes.HDC], ctypes.c_int),
            ("EndDoc", [wintypes.HDC], ctypes.c_int),
            ("AbortDoc", [wintypes.HDC], ctypes.c_int),
            ("GetDeviceCaps", [wintypes.HDC, ctypes.c_int], ctypes.c_int),
            ("SetStretchBltMode", [wintypes.HDC, ctypes.c_int], ctypes.c_int),
            ("SetBrushOrgEx", [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_void_p], wintypes.BOOL),
            ("StretchDIBits", [wintypes.HDC] + [ctypes.c_int] * 8 + [ctypes.c_void_p, ctypes.c_void_p,
                                                                     wintypes.UINT, wintypes.DWORD], ctypes.c_int),
            ("CreateFontW", [ctypes.c_int] * 5 + [wintypes.DWORD] * 8 + [wintypes.LPCWSTR], wintypes.HFONT),
            ("SelectObject", [wintypes.HDC, wintypes.HGDIOBJ], wintypes.HGDIOBJ),
            ("DeleteObject", [wintypes.HGDIOBJ], wintypes.BOOL),
            ("SetBkMode", [wintypes.HDC, ctypes.c_int], ctypes.c_int),
            ("SetTextColor", [wintypes.HDC, wintypes.DWORD], wintypes.DWORD),
            ("CreateSolidBrush", [wintypes.DWORD], wintypes.HBRUSH)):
        fn = getattr(gdi32, name)
        fn.argtypes, fn.restype = args, res
    user32.DrawTextW.argtypes = [wintypes.HDC, wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(wintypes.RECT),
                                 wintypes.UINT]
    user32.DrawTextW.restype = ctypes.c_int
    user32.FillRect.argtypes = [wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.HBRUSH]
    user32.FillRect.restype = ctypes.c_int
    user32.FrameRect.argtypes = [wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.HBRUSH]
    user32.FrameRect.restype = ctypes.c_int
    api.winspool, api.gdi32, api.user32 = winspool, gdi32, user32
    return api


@dataclass
class PageMetrics:
    """プリンターの用紙と、印刷できる範囲（GetDeviceCaps の値。点）。"""

    dpi: Tuple[int, int]
    offset: Tuple[int, int]  # 用紙の左上から、印刷できる範囲の左上まで
    paper_px: Tuple[int, int]  # 用紙全体
    printable_px: Tuple[int, int]  # 印刷できる範囲

    @property
    def paper_mm(self) -> Tuple[float, float]:
        return self.paper_px[0] / self.dpi[0] * 25.4, self.paper_px[1] / self.dpi[1] * 25.4

    @property
    def edges_mm(self) -> Tuple[float, float, float, float]:
        """印刷できない縁（ミリ。左・上・右・下）。"""
        (dx, dy), (ox, oy) = self.dpi, self.offset
        right = self.paper_px[0] - self.printable_px[0] - ox
        bottom = self.paper_px[1] - self.printable_px[1] - oy
        # 0.01mm 単位で切り上げる（小さく見積もって、印刷できない所に描かないように）
        return tuple(math.ceil(max(0, v) * 25.4 / d * 100 - 1e-6) / 100  # type: ignore[return-value]
                     for v, d in ((ox, dx), (oy, dy), (right, dx), (bottom, dy)))

    @property
    def orientation(self) -> str:
        return lay.LANDSCAPE if self.paper_px[0] > self.paper_px[1] else lay.PORTRAIT


def page_metrics(cap) -> PageMetrics:
    """cap(番号) で GetDeviceCaps の値を読む関数から、用紙と印刷できる範囲を読む。"""
    metrics = PageMetrics((cap(LOGPIXELSX), cap(LOGPIXELSY)), (cap(PHYSICALOFFSETX), cap(PHYSICALOFFSETY)),
                          (cap(PHYSICALWIDTH), cap(PHYSICALHEIGHT)), (cap(HORZRES), cap(VERTRES)))
    if min(metrics.dpi) <= 0 or min(metrics.paper_px) <= 0 or min(metrics.printable_px) <= 0:
        raise PrintError("プリンターの用紙の大きさを読み取れません")
    return metrics


# ---------------------------------------------------------------- プリンターを選ぶ

def patch_devmode(devmode: bytes, orientation: Optional[str] = None, a4: bool = False,
                  copies: Optional[int] = None) -> bytes:
    """プリンターの設定（DEVMODE）の向き・用紙・部数を書き換えた写しを返す。"""
    buf = bytearray(devmode)
    if len(buf) < _DM_MIN_SIZE:
        return bytes(buf)
    fields = struct.unpack_from("<I", buf, _DM_FIELDS)[0]
    if orientation is not None:
        struct.pack_into("<h", buf, _DM_ORIENT,
                         DMORIENT_LANDSCAPE if orientation == lay.LANDSCAPE else DMORIENT_PORTRAIT)
        fields |= DM_ORIENTATION
    if a4:
        struct.pack_into("<h", buf, _DM_PAPER, DMPAPER_A4)
        fields = (fields | DM_PAPERSIZE) & ~(DM_PAPERLENGTH | DM_PAPERWIDTH)
    if copies is not None:
        struct.pack_into("<h", buf, _DM_COPIES, max(1, min(copies, 9999)))
        struct.pack_into("<h", buf, _DM_COLLATE, DMCOLLATE_TRUE)  # 1 部ずつまとめて出す
        fields |= DM_COPIES | DM_COLLATE
    struct.pack_into("<I", buf, _DM_FIELDS, fields)
    return bytes(buf)


def read_devmode(devmode: bytes):
    """(用紙番号, 向き, 部数) を DEVMODE から読む。"""
    if len(devmode) < _DM_COPIES + 2:
        return 0, lay.PORTRAIT, 1
    orient, paper = struct.unpack_from("<hh", devmode, _DM_ORIENT)
    copies = struct.unpack_from("<h", devmode, _DM_COPIES)[0]
    return paper, (lay.LANDSCAPE if orient == DMORIENT_LANDSCAPE else lay.PORTRAIT), max(1, copies)


def parse_pages(text: str, page_count: int) -> Tuple[int, int]:
    """「2」「2-5」「2〜5」のようなページの指定を (はじめ, おわり) にする。範囲外は ValueError。"""
    cleaned = text.replace("〜", "-").replace("～", "-").replace("ー", "-").replace("－", "-").replace(" ", "")
    cleaned = cleaned.translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    parts = [p for p in cleaned.split("-")] if cleaned else []
    if len(parts) == 1 and parts[0].isdigit():
        first = last = int(parts[0])
    elif len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
        first, last = int(parts[0]), int(parts[1])
    else:
        raise ValueError("ページは「2」や「2-5」のように入れてください")
    if not 1 <= first <= last <= page_count:
        raise ValueError(f"ページは 1〜{page_count} の間で入れてください")
    return first, last


def list_printers() -> List[PrinterInfo]:
    """このパソコンのプリンター（ネットワークのプリンターも）。いつも使うプリンターが先頭。"""
    from ctypes import wintypes

    api = _api()
    flags = PRINTER_ENUM_LOCAL | PRINTER_ENUM_CONNECTIONS
    needed, count = wintypes.DWORD(), wintypes.DWORD()
    api.winspool.EnumPrintersW(flags, None, 4, None, 0, ctypes.byref(needed), ctypes.byref(count))
    names: List[str] = []
    if needed.value:
        buf = ctypes.create_string_buffer(needed.value)
        if not api.winspool.EnumPrintersW(flags, None, 4, buf, needed.value, ctypes.byref(needed),
                                          ctypes.byref(count)):
            raise PrintError(f"プリンターの一覧を取得できません（エラー {ctypes.get_last_error()}）")
        items = ctypes.cast(buf, ctypes.POINTER(api.PRINTER_INFO_4W))
        names = [items[i].pPrinterName for i in range(count.value) if items[i].pPrinterName]
    size = wintypes.DWORD(0)
    api.winspool.GetDefaultPrinterW(None, ctypes.byref(size))
    default = ""
    if size.value:
        text = ctypes.create_unicode_buffer(size.value)
        if api.winspool.GetDefaultPrinterW(text, ctypes.byref(size)):
            default = text.value
    printers = [PrinterInfo(name, name == default) for name in names]
    printers.sort(key=lambda p: (not p.is_default, p.is_pdf, p.name.casefold()))
    logger.info("プリンター: %s", "、".join(p.label() for p in printers) or "なし",
                extra={"event": {"type": "printers", "printers": [p.name for p in printers], "default": default}})
    return printers


def _document_properties(name: str, devmode_in: Optional[bytes], mode: int, owner_hwnd: int = 0):
    """DocumentProperties を呼ぶ。戻り値は (結果, 新しい DEVMODE)。"""
    from ctypes import wintypes

    api = _api()
    handle = wintypes.HANDLE()
    if not api.winspool.OpenPrinterW(name, ctypes.byref(handle), None):
        raise PrintError(f"プリンター「{name}」を開けません（エラー {ctypes.get_last_error()}）")
    try:
        size = api.winspool.DocumentPropertiesW(None, handle, name, None, None, 0)
        if size <= 0:
            raise PrintError(f"プリンター「{name}」の設定を読み取れません")
        out = ctypes.create_string_buffer(max(size, len(devmode_in or b"")))
        source = ctypes.create_string_buffer(devmode_in, len(devmode_in)) if devmode_in else None
        if source is not None:
            mode |= DM_IN_BUFFER
        result = api.winspool.DocumentPropertiesW(owner_hwnd or None, handle, name, out, source,
                                                  mode | DM_OUT_BUFFER)
        if result < 0:
            raise PrintError(f"プリンター「{name}」の設定を読み取れません（{result}）")
        return result, out.raw[:size]
    finally:
        api.winspool.ClosePrinter(handle)


def printer_settings(name: str, orientation: str, devmode: Optional[bytes] = None) -> bytes:
    """プリンターの設定（DEVMODE）。用紙は A4、向きはアプリの設定にそろえる。

    devmode を渡すと（「プリンターの設定…」で変えたもの）、それを土台にする。
    """
    if devmode is None:
        _, devmode = _document_properties(name, None, 0)
        devmode = patch_devmode(devmode, orientation, a4=True)
    else:
        devmode = patch_devmode(devmode, orientation)
    _, checked = _document_properties(name, devmode, 0)  # プリンターに合う形に直してもらう
    return checked


def edit_printer_settings(owner_hwnd: int, name: str, devmode: bytes) -> Optional[bytes]:
    """プリンターのメーカーの設定画面（用紙トレイ・画質など）を出す。キャンセルなら None。"""
    result, changed = _document_properties(name, devmode, DM_IN_PROMPT, owner_hwnd)
    return changed if result == IDOK else None


def max_copies(name: str, devmode: Optional[bytes] = None) -> int:
    """プリンターが自分で刷れる部数の上限（1 なら、部数はアプリが繰り返して送る）。"""
    api = _api()
    source = ctypes.create_string_buffer(devmode, len(devmode)) if devmode else None
    result = api.winspool.DeviceCapabilitiesW(name, None, DC_COPIES, None, source)
    return max(1, result)


def printable_edges(name: str, orientation: str, devmode: Optional[bytes] = None
                    ) -> Tuple[Tuple[float, float, float, float], str]:
    """プリンターが印刷できない縁（ミリ。左・上・右・下）と、そのときの用紙の向き。

    プレビューを印刷と同じ余白で並べるために使う（別スレッドで呼んでよい）。
    """
    api = _api()
    settings = printer_settings(name, orientation, devmode)
    buf = ctypes.create_string_buffer(settings, len(settings))
    hdc = api.gdi32.CreateDCW(None, name, None, buf)
    if not hdc:
        raise PrintError(f"プリンター「{name}」を開けません（電源・接続を確かめてください）")
    try:
        metrics = page_metrics(lambda index: api.gdi32.GetDeviceCaps(hdc, index))
    finally:
        api.gdi32.DeleteDC(hdc)
    return metrics.edges_mm, metrics.orientation


def prepare(name: str, orientation: str, devmode: Optional[bytes], from_page: int, to_page: int, copies: int,
            output: Optional[str] = None) -> PrinterChoice:
    """印刷に使う設定をそろえる（別スレッドで呼んでよい。ネットワークのプリンターは少し時間がかかる）。"""
    devmode = printer_settings(name, orientation, devmode)
    repeat = 1
    if copies > 1 and max_copies(name, devmode) >= copies:
        devmode = patch_devmode(devmode, copies=copies)  # プリンターが部数分を刷る
    else:
        devmode = patch_devmode(devmode, copies=1)
        repeat = copies  # アプリが同じページを繰り返して送る
    paper, orient, _ = read_devmode(devmode)
    logger.info("プリンターの設定: %s（用紙 %s・%s・%d 部%s・%d〜%d ページ%s）", name,
                "A4" if paper == DMPAPER_A4 else f"番号 {paper}", "横" if orient == lay.LANDSCAPE else "縦",
                copies, "（アプリが繰り返す）" if repeat > 1 else "", from_page, to_page,
                f"・保存先 {output}" if output else "",
                extra={"event": {"type": "printer_prepared", "device": name, "paper": paper, "orientation": orient,
                                 "copies": copies, "repeat": repeat, "pages": [from_page, to_page],
                                 "output": output}})
    return PrinterChoice(name, devmode, from_page, to_page, copies, repeat, output)


# ---------------------------------------------------------------- 描く

class _Painter:
    def __init__(self, api, hdc, dpi, offset):
        self.api, self.hdc, self.dpi, self.offset = api, hdc, dpi, offset
        self.fonts = {}
        self.gray = api.gdi32.CreateSolidBrush(0x00E6E6E6)
        self.line = api.gdi32.CreateSolidBrush(0x00999999)
        api.gdi32.SetBkMode(hdc, TRANSPARENT)
        api.gdi32.SetTextColor(hdc, 0x00000000)
        api.gdi32.SetStretchBltMode(hdc, HALFTONE)
        api.gdi32.SetBrushOrgEx(hdc, 0, 0, None)  # HALFTONE を使うときの決まり

    def rect(self, r: lay.Rect):
        x, y, w, h = lay.to_device(r, self.dpi, self.offset)
        return self.api.RECT(x, y, x + w, y + h)

    def font(self, height_mm: float, bold: bool = False):
        key = (round(height_mm, 2), bold)
        if key not in self.fonts:
            px = max(8, round(height_mm / 25.4 * self.dpi[1]))
            self.fonts[key] = self.api.gdi32.CreateFontW(-px, 0, 0, 0, 700 if bold else 400, 0, 0, 0,
                                                         SHIFTJIS_CHARSET, 0, 0, 0, 0, FONT_FACE)
        return self.fonts[key]

    def text(self, text: str, r: lay.Rect, height_mm: float, align: str = "center", bold: bool = False) -> None:
        if not text:
            return
        old = self.api.gdi32.SelectObject(self.hdc, self.font(height_mm, bold))
        try:
            box = self.rect(r)
            flags = (DT_LEFT if align == ALIGN_LEFT else DT_CENTER) | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX
            self.api.user32.DrawTextW(self.hdc, text, -1, ctypes.byref(box), flags | DT_END_ELLIPSIS)
        finally:
            self.api.gdi32.SelectObject(self.hdc, old)

    def placeholder(self, r: lay.Rect, message: str) -> None:
        box = self.rect(r)
        self.api.user32.FillRect(self.hdc, ctypes.byref(box), self.gray)
        self.api.user32.FrameRect(self.hdc, ctypes.byref(box), self.line)
        self.text(message, r, lay.PLACEHOLDER_TEXT_MM)

    def image(self, raster, r: lay.Rect) -> None:
        """写真を描く。大きな写真は横長の帯に分けて送る（プリンターによっては一度に送れる量に限りがある）。"""
        x, y, w, h = lay.to_device(r, self.dpi, self.offset)
        stride = raster.width * 4
        rows_per_strip = max(1, STRIP_BYTES // stride)
        header = self.api.BITMAPINFOHEADER()
        header.biSize = ctypes.sizeof(self.api.BITMAPINFOHEADER)
        header.biWidth = raster.width
        header.biPlanes = 1
        header.biBitCount = 32
        top = 0
        while top < raster.height:
            bottom = min(raster.height, top + rows_per_strip)
            y0 = y + round(top * h / raster.height)
            y1 = y + round(bottom * h / raster.height)
            header.biHeight = -(bottom - top)  # 上の行から順
            bits = ctypes.create_string_buffer(raster.data[top * stride:bottom * stride], (bottom - top) * stride)
            lines = self.api.gdi32.StretchDIBits(self.hdc, x, y0, w, max(1, y1 - y0), 0, 0, raster.width,
                                                 bottom - top, bits, ctypes.byref(header), 0, SRCCOPY)
            if lines <= 0:
                raise PrintError("プリンターへ写真を送れませんでした（StretchDIBits）")
            top = bottom

    def close(self) -> None:
        for font in self.fonts.values():
            self.api.gdi32.DeleteObject(font)
        self.api.gdi32.DeleteObject(self.gray)
        self.api.gdi32.DeleteObject(self.line)


def print_photos(choice: PrinterChoice, photos: Sequence[PrintPhoto], settings: lay.PrintSettings,
                 cancel: Optional[threading.Event] = None,
                 progress: Optional[Callable[[int, int, str], None]] = None) -> PrintOutcome:
    """選ばれたプリンターに印刷する。1 枚読めなくても止めず、その場所に「読み込めません」と描く。"""
    api = _api()
    started = time.monotonic()
    outcome = PrintOutcome(choice.device)
    devmode = ctypes.create_string_buffer(choice.devmode, len(choice.devmode))
    hdc = api.gdi32.CreateDCW(None, choice.device, None, devmode)
    if not hdc:
        raise PrintError(f"プリンター「{choice.device}」を開けません（電源・接続を確かめてください）")
    painter = None
    doc_started = False
    try:
        metrics = page_metrics(lambda index: api.gdi32.GetDeviceCaps(hdc, index))
        dpi, offset, paper_mm = metrics.dpi, metrics.offset, metrics.paper_mm
        # プリンターの画面で用紙や向きが変えられたときは、実際の用紙に合わせて並べ直す。
        # 余白は、このプリンターが印刷できない縁を見て決める（縁が余白より広い辺だけ広げる）
        actual = replace(settings, orientation=metrics.orientation, paper_mm=(min(paper_mm), max(paper_mm)),
                         printer_edges_mm=metrics.edges_mm)
        for side, edge, used in lay.widened_sides(actual):
            outcome.notes.append(f"このプリンターは{side}の端から {edge:.1f}mm が印刷できないため、"
                                 f"{side}の余白を {used:.1f}mm にしました")
        if actual.orientation != settings.orientation:
            outcome.notes.append("プリンターの画面で用紙の向きが変えられたため、その向きで並べ直しました")
        if abs(min(paper_mm) - lay.A4_MM[0]) > 3 or abs(max(paper_mm) - lay.A4_MM[1]) > 3:
            outcome.notes.append(f"用紙が A4 ではありません（{paper_mm[0]:.0f}×{paper_mm[1]:.0f}mm）。"
                                 "その用紙に合わせて並べました")
        frame = lay.page_frame(actual)
        pages = plan_pages(photos, actual, frame)
        # 送る前に、全部のページの描くものが余白の内側・印刷できる範囲の内側にあるかを点の単位で確かめる
        problems = fit_problems(pages, frame, actual, dpi, offset, metrics.printable_px)
        if problems:
            logger.error("余白に収まらないため印刷しません: %s", " / ".join(problems[:5]),
                         extra={"event": {"type": "print_fit_failed", "problems": problems[:20],
                                          "edges_mm": list(metrics.edges_mm)}})
            raise PrintError("用紙の余白に収まらないものがあるため、印刷を止めました：" + problems[0])
        # プリンターが部数に対応していないときは、1 部ずつ（全部のページを）繰り返して送る
        selected = [p for p in pages if choice.from_page <= p.number <= choice.to_page] * max(1, choice.repeat)
        total = sum(len(p.placed) for p in selected)
        logger.info("印刷開始: %s（%d dpi・用紙 %.0f×%.0fmm・%d ページ・%d 枚）", choice.device, dpi[0], *paper_mm,
                    len(selected), total, extra={"event": {
                        "type": "print_start", "device": choice.device, "dpi": list(dpi), "offset": list(offset),
                        "printable_px": list(metrics.printable_px), "edges_mm": list(metrics.edges_mm),
                        "margins_mm": list(lay.margins(actual)),
                        "paper_mm": [round(paper_mm[0], 1), round(paper_mm[1], 1)], "pages": len(selected),
                        "photos": total, "settings": settings.__dict__}})
        info = api.DOCINFOW()
        info.cbSize = ctypes.sizeof(api.DOCINFOW)
        info.lpszDocName = "Photo Cleaner 写真の印刷"
        info.lpszOutput = choice.output  # PDF の保存先（ふつうのプリンターでは None）
        if api.gdi32.StartDocW(hdc, ctypes.byref(info)) <= 0:
            if ctypes.get_last_error() == ERROR_CANCELLED:  # プリンターの保存先の画面などでキャンセルされた
                outcome.cancelled = True
                return outcome
            raise PrintError(f"印刷を始められません（エラー {ctypes.get_last_error()}）")
        doc_started = True
        painter = _Painter(api, hdc, dpi, offset)
        done = 0

        def on_photo(placed) -> None:
            nonlocal done
            check_cancel(cancel)
            done += 1
            if progress:
                progress(done - 1, total, f"{placed.photo.path.name}")
            note_activity(f"印刷: {placed.photo.path}")

        for page in selected:
            check_cancel(cancel)
            if api.gdi32.StartPage(hdc) <= 0:
                raise PrintError("ページを始められません（StartPage）")
            def on_step(placed, part: float, text: str, number=page.number) -> None:
                check_cancel(cancel)
                if progress:
                    progress(done - 1 + part, total,
                             f"{number}ページ目・{done}／{total}枚目：{placed.photo.path.name}（{text}）")

            drawn, issues = draw_page(painter, page, frame, actual, on_photo, on_step)
            outcome.photos += drawn
            outcome.issues.extend(issues)
            if api.gdi32.EndPage(hdc) <= 0:
                raise PrintError("ページを送れませんでした（EndPage）")
            outcome.pages += 1
        if api.gdi32.EndDoc(hdc) <= 0:
            raise PrintError("印刷を終えられませんでした（EndDoc）")
        doc_started = False
        if progress:
            progress(total, total, "プリンターへ送りました")
    except Cancelled:
        outcome.cancelled = True
    finally:
        if doc_started:
            api.gdi32.AbortDoc(hdc)
        if painter is not None:
            painter.close()
        api.gdi32.DeleteDC(hdc)
        note_activity("待機中")
    outcome.seconds = time.monotonic() - started
    logger.info("印刷終了: %s（%d ページ・%d 枚・エラー %d・%.1f 秒%s）", choice.device, outcome.pages, outcome.photos,
                len(outcome.issues), outcome.seconds, "・中止" if outcome.cancelled else "",
                extra={"event": {"type": "print_end", "pages": outcome.pages, "photos": outcome.photos,
                                 "errors": len(outcome.issues), "cancelled": outcome.cancelled,
                                 "notes": outcome.notes}})
    return outcome

