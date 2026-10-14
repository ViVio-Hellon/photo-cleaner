"""Windows のプリンターで印刷する（印刷の画面 PrintDlg と GDI を ctypes で使う。追加ライブラリなし）。

流れ:
    1. choose_printer()：いつものプリンターの画面を出す（用紙 A4・向きを先に設定しておく）
       プリンター・部数・ページ範囲はここで選べる。「Microsoft Print to PDF」を選べば PDF にできる
    2. print_photos()：選ばれたプリンターに 1 ページずつ描く（別スレッドで動かしてよい）
       写真はプリンターの細かさ（最大 300dpi 相当）に合わせて読み込み、StretchDIBits で描く

写真ファイルは読むだけで、書き換えない。
"""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Callable, List, Optional, Sequence

from core.models import FileIssue
from core.printing import layout as lay
from core.printing.job import PrintPhoto, plan_pages
from core.printing.render import ALIGN_LEFT, PainterError, draw_page
from utils.file_utils import Cancelled, check_cancel
from utils.logging_utils import note_activity

logger = logging.getLogger(__name__)


class PrintError(PainterError):
    """プリンターの失敗（写真 1 枚の問題ではないので、印刷全体を止める）。"""


class NoPrinterError(PrintError):
    pass


@dataclass
class PrinterChoice:
    device: str  # プリンター名
    devmode: bytes  # プリンターの設定（用紙・向き・部数など）
    from_page: int
    to_page: int
    copies: int = 1
    paper_code: int = 0  # DEVMODE の用紙番号（A4 = 9）
    orientation: str = lay.PORTRAIT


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

PD_ALLPAGES = 0x0
PD_NOSELECTION = 0x4
PD_PAGENUMS = 0x2
PD_RETURNDEFAULT = 0x400
PD_USEDEVMODECOPIESANDCOLLATE = 0x40000
PD_HIDEPRINTTOFILE = 0x100000
PD_NOCURRENTPAGE = 0x800000
PDERR_NODEFAULTPRN = 0x1008
PDERR_NODEVICES = 0x1007

DM_ORIENTATION = 0x1
DM_PAPERSIZE = 0x2
DM_PAPERLENGTH = 0x4
DM_PAPERWIDTH = 0x8
DMORIENT_PORTRAIT = 1
DMORIENT_LANDSCAPE = 2
DMPAPER_A4 = 9
# DEVMODEW の中の位置（バイト）
_DM_SIZE, _DM_EXTRA, _DM_FIELDS, _DM_ORIENT, _DM_PAPER, _DM_COPIES = 68, 70, 72, 76, 78, 86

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

    class PRINTDLGW(ctypes.Structure):
        # commdlg.h は 32 ビット版だけ 1 バイト詰め
        _pack_ = 1 if ctypes.sizeof(ctypes.c_void_p) == 4 else 8
        _fields_ = [("lStructSize", wintypes.DWORD), ("hwndOwner", wintypes.HWND),
                    ("hDevMode", ctypes.c_void_p), ("hDevNames", ctypes.c_void_p), ("hDC", wintypes.HDC),
                    ("Flags", wintypes.DWORD), ("nFromPage", wintypes.WORD), ("nToPage", wintypes.WORD),
                    ("nMinPage", wintypes.WORD), ("nMaxPage", wintypes.WORD), ("nCopies", wintypes.WORD),
                    ("hInstance", wintypes.HINSTANCE), ("lCustData", wintypes.LPARAM),
                    ("lpfnPrintHook", ctypes.c_void_p), ("lpfnSetupHook", ctypes.c_void_p),
                    ("lpPrintTemplateName", wintypes.LPCWSTR), ("lpSetupTemplateName", wintypes.LPCWSTR),
                    ("hPrintTemplate", ctypes.c_void_p), ("hSetupTemplate", ctypes.c_void_p)]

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
    api.PRINTDLGW, api.DOCINFOW, api.BITMAPINFOHEADER, api.RECT = PRINTDLGW, DOCINFOW, BITMAPINFOHEADER, wintypes.RECT
    comdlg32 = ctypes.WinDLL("comdlg32")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    user32 = ctypes.WinDLL("user32")
    comdlg32.PrintDlgW.argtypes = [ctypes.POINTER(PRINTDLGW)]
    comdlg32.PrintDlgW.restype = wintypes.BOOL
    comdlg32.CommDlgExtendedError.restype = wintypes.DWORD
    for name, args, res in (("GlobalLock", [ctypes.c_void_p], ctypes.c_void_p),
                            ("GlobalUnlock", [ctypes.c_void_p], wintypes.BOOL),
                            ("GlobalSize", [ctypes.c_void_p], ctypes.c_size_t),
                            ("GlobalFree", [ctypes.c_void_p], ctypes.c_void_p)):
        fn = getattr(kernel32, name)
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
    api.comdlg32, api.kernel32, api.gdi32, api.user32 = comdlg32, kernel32, gdi32, user32
    return api


# ---------------------------------------------------------------- プリンターを選ぶ

def _patch_devmode(api, handle, orientation: str) -> None:
    """プリンターの設定を「A4・指定の向き」にしておく（画面で変えることもできる）。"""
    ptr = api.kernel32.GlobalLock(handle)
    if not ptr:
        return
    try:
        fields = ctypes.c_uint32.from_address(ptr + _DM_FIELDS)
        ctypes.c_int16.from_address(ptr + _DM_ORIENT).value = (
            DMORIENT_LANDSCAPE if orientation == lay.LANDSCAPE else DMORIENT_PORTRAIT)
        ctypes.c_int16.from_address(ptr + _DM_PAPER).value = DMPAPER_A4
        fields.value = (fields.value | DM_ORIENTATION | DM_PAPERSIZE) & ~(DM_PAPERLENGTH | DM_PAPERWIDTH)
    finally:
        api.kernel32.GlobalUnlock(handle)


def _global_bytes(api, handle) -> bytes:
    ptr = api.kernel32.GlobalLock(handle)
    if not ptr:
        raise PrintError("プリンターの設定を読み取れません")
    try:
        size = ctypes.c_uint16.from_address(ptr + _DM_SIZE).value + ctypes.c_uint16.from_address(ptr + _DM_EXTRA).value
        size = min(size, api.kernel32.GlobalSize(handle)) or api.kernel32.GlobalSize(handle)
        return ctypes.string_at(ptr, size)
    finally:
        api.kernel32.GlobalUnlock(handle)


def _device_name(api, handle) -> str:
    ptr = api.kernel32.GlobalLock(handle)
    if not ptr:
        raise PrintError("プリンター名を読み取れません")
    try:
        offset = ctypes.c_uint16.from_address(ptr + 2).value  # DEVNAMES.wDeviceOffset（文字数）
        return ctypes.wstring_at(ptr + offset * 2)
    finally:
        api.kernel32.GlobalUnlock(handle)


def read_devmode(devmode: bytes):
    """(用紙番号, 向き, 部数) を DEVMODE から読む。"""
    if len(devmode) < _DM_COPIES + 2:
        return 0, lay.PORTRAIT, 1
    import struct

    orient, paper = struct.unpack_from("<hh", devmode, _DM_ORIENT)
    copies = struct.unpack_from("<h", devmode, _DM_COPIES)[0]
    return paper, (lay.LANDSCAPE if orient == DMORIENT_LANDSCAPE else lay.PORTRAIT), max(1, copies)


def choose_printer(owner_hwnd: int, pages: int, orientation: str) -> Optional[PrinterChoice]:
    """プリンターの画面を出す。キャンセルされたら None。プリンターが無ければ NoPrinterError。"""
    api = _api()
    pd = api.PRINTDLGW()
    pd.lStructSize = ctypes.sizeof(api.PRINTDLGW)
    pd.hwndOwner = owner_hwnd or None
    pd.Flags = PD_RETURNDEFAULT
    if not api.comdlg32.PrintDlgW(ctypes.byref(pd)):
        code = api.comdlg32.CommDlgExtendedError()
        if code in (PDERR_NODEFAULTPRN, PDERR_NODEVICES):
            raise NoPrinterError("プリンターが設定されていません")
        raise PrintError(f"プリンターの情報を取得できません（コード 0x{code:04X}）")
    try:
        _patch_devmode(api, pd.hDevMode, orientation)
        pd.Flags = PD_USEDEVMODECOPIESANDCOLLATE | PD_NOSELECTION | PD_HIDEPRINTTOFILE | PD_NOCURRENTPAGE
        pd.nMinPage, pd.nMaxPage = 1, max(1, pages)
        pd.nFromPage, pd.nToPage = 1, max(1, pages)
        pd.nCopies = 1
        if not api.comdlg32.PrintDlgW(ctypes.byref(pd)):
            code = api.comdlg32.CommDlgExtendedError()
            if code == 0:
                return None  # キャンセル
            raise PrintError(f"プリンターの画面でエラーが起きました（コード 0x{code:04X}）")
        if pd.hDC:
            api.gdi32.DeleteDC(pd.hDC)  # 念のため（PD_RETURNDC は付けていない）
        device = _device_name(api, pd.hDevNames)
        devmode = _global_bytes(api, pd.hDevMode)
        first, last = (pd.nFromPage, pd.nToPage) if pd.Flags & PD_PAGENUMS else (1, max(1, pages))
        paper, orient, copies = read_devmode(devmode)
        choice = PrinterChoice(device, devmode, max(1, first), min(max(1, pages), max(first, last)), copies,
                               paper, orient)
        logger.info("プリンターを選びました: %s（用紙 %s・%s・%d 部・%d〜%d ページ）", device,
                    "A4" if paper == DMPAPER_A4 else f"番号 {paper}", "横" if orient == lay.LANDSCAPE else "縦",
                    copies, choice.from_page, choice.to_page,
                    extra={"event": {"type": "printer_chosen", "device": device, "paper": paper,
                                     "orientation": orient, "copies": copies,
                                     "pages": [choice.from_page, choice.to_page]}})
        return choice
    finally:
        for handle in (pd.hDevMode, pd.hDevNames):
            if handle:
                api.kernel32.GlobalFree(handle)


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
        self.text(message, r, 3.0)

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
        cap = api.gdi32.GetDeviceCaps
        dpi = (cap(hdc, LOGPIXELSX), cap(hdc, LOGPIXELSY))
        offset = (cap(hdc, PHYSICALOFFSETX), cap(hdc, PHYSICALOFFSETY))
        paper_px = (cap(hdc, PHYSICALWIDTH), cap(hdc, PHYSICALHEIGHT))
        if min(dpi) <= 0 or min(paper_px) <= 0:
            raise PrintError("プリンターの用紙の大きさを読み取れません")
        paper_mm = (paper_px[0] / dpi[0] * 25.4, paper_px[1] / dpi[1] * 25.4)
        # プリンターの画面で用紙や向きが変えられたときは、実際の用紙に合わせて並べ直す
        actual = replace(settings, orientation=lay.LANDSCAPE if paper_mm[0] > paper_mm[1] else lay.PORTRAIT,
                         paper_mm=(min(paper_mm), max(paper_mm)))
        if actual.orientation != settings.orientation:
            outcome.notes.append("プリンターの画面で用紙の向きが変えられたため、その向きで並べ直しました")
        if abs(min(paper_mm) - lay.A4_MM[0]) > 3 or abs(max(paper_mm) - lay.A4_MM[1]) > 3:
            outcome.notes.append(f"用紙が A4 ではありません（{paper_mm[0]:.0f}×{paper_mm[1]:.0f}mm）。"
                                 "その用紙に合わせて並べました")
        pages = plan_pages(photos, actual)
        selected = [p for p in pages if choice.from_page <= p.number <= choice.to_page]
        total = sum(len(p.placed) for p in selected)
        logger.info("印刷開始: %s（%d dpi・用紙 %.0f×%.0fmm・%d ページ・%d 枚）", choice.device, dpi[0], *paper_mm,
                    len(selected), total, extra={"event": {
                        "type": "print_start", "device": choice.device, "dpi": list(dpi), "offset": list(offset),
                        "paper_mm": [round(paper_mm[0], 1), round(paper_mm[1], 1)], "pages": len(selected),
                        "photos": total, "settings": settings.__dict__}})
        info = api.DOCINFOW()
        info.cbSize = ctypes.sizeof(api.DOCINFOW)
        info.lpszDocName = "Photo Cleaner 写真の印刷"
        if api.gdi32.StartDocW(hdc, ctypes.byref(info)) <= 0:
            if ctypes.get_last_error() == ERROR_CANCELLED:  # PDF の保存先の画面でキャンセルされた
                outcome.cancelled = True
                return outcome
            raise PrintError(f"印刷を始められません（エラー {ctypes.get_last_error()}）")
        doc_started = True
        painter = _Painter(api, hdc, dpi, offset)
        frame = lay.page_frame(actual)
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

