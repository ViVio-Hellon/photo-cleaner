"""1 ページ分を描く手順（プリンターでも、確認用の画像でも同じ手順を使う）。

描く先（Painter）が用意するもの:
    dpi, offset           … 1 インチあたりの点の数と、印刷できない縁の大きさ（点）
    image(raster, rect)   … 写真を rect（ミリ）に描く
    text(text, rect, height_mm, align, bold)
    placeholder(rect, message)  … 読めない写真の代わりの灰色の枠
"""

from __future__ import annotations

import logging
from typing import List, Tuple

from core.diagnostics import record_failure
from core.imaging import converter, enhance as en, raster as rs
from core.models import FileIssue
from core.printing import layout as lay
from core.printing.job import PagePlan, Placed
from utils.file_utils import Cancelled

logger = logging.getLogger(__name__)

ALIGN_LEFT = "left"
ALIGN_CENTER = "center"


class PainterError(Exception):
    """描く先（プリンター）の失敗。写真 1 枚の問題ではないので、印刷全体を止める。"""


def draw_page(painter, page: PagePlan, frame: lay.PageFrame, settings: lay.PrintSettings,
              on_photo=None, on_step=None) -> Tuple[int, List[FileIssue]]:
    """1 ページを描く。戻り値は (描けた写真の枚数, 読めなかった写真のエラー)。

    on_photo(placed)              … 写真 1 枚に取りかかるとき
    on_step(placed, 割合, 説明)   … その 1 枚の中の進み具合（読み込み → 加工 → プリンターへ送る）
    """
    drawn, issues = 0, []
    if page.title and frame.title is not None:
        painter.text(page.title, frame.title, lay.TITLE_MM * 0.5, ALIGN_LEFT, True)
    for placed in page.placed:
        if on_photo:
            on_photo(placed)
        step = (lambda part, text, placed=placed: on_step(placed, part, text)) if on_step else None
        issue = draw_photo(painter, placed, settings, step)
        if issue is None:
            drawn += 1
        else:
            issues.append(issue)
        if placed.caption and placed.slot.caption is not None:
            painter.text(placed.caption, placed.slot.caption, lay.CAPTION_MM * 0.6, ALIGN_CENTER, False)
    if frame.footer is not None:
        painter.text(page.footer_text(), frame.footer, lay.FOOTER_MM * 0.5, ALIGN_CENTER, False)
    return drawn, issues


def draw_photo(painter, placed: Placed, settings: lay.PrintSettings, step=None):
    """写真 1 枚を描く。読めなければ灰色の枠を描いて、エラーを返す。"""
    photo = placed.photo
    if not photo.ok:
        painter.placeholder(placed.slot.photo, f"読み込めません：{photo.path.name}")
        return photo.issue or record_failure(logger, photo.path, "印刷", ValueError("写真を読み込めません"))
    try:
        image = load_for_print(placed, settings, painter.dpi, step)
    except Cancelled:
        raise  # 中止は、写真のエラーではない
    except Exception as exc:
        painter.placeholder(placed.slot.photo, f"読み込めません：{photo.path.name}")
        return record_failure(logger, photo.path, "印刷", exc)
    if step:
        step(0.9, "プリンターへ送っています")
    painter.image(image, placed.drawn)  # 描く先の失敗（PainterError）は、そのまま上へ
    return None


def load_for_print(placed: Placed, settings: lay.PrintSettings, dpi, step=None) -> rs.Raster:
    """印刷する大きさで写真を読み込み、選ばれていれば文字をくっきりさせる加工をする。

    step(割合, 説明) で 1 枚の中の進み具合を知らせる（読み込み 0〜4 割、加工 4〜9 割）。
    """
    photo = placed.photo
    if step:
        step(0.0, "読み込んでいます")
    _, _, w, h = lay.to_device(placed.drawn, dpi)
    upscale = en.needs_upscale(settings.enhance)
    size = lay.decode_size(photo.size, (w, h), (placed.drawn.w, placed.drawn.h), settings.fit, placed.rotate,
                           upscale=upscale)
    image = converter.load_fitted(photo.info, size, settings.fit, placed.rotate)
    if settings.enhance == en.NONE:
        return image
    name = f"{en.MODE_NAMES.get(settings.enhance, '')}・強さ{en.clamp_level(settings.enhance_level)}"
    if step:
        step(0.4, f"「{name}」の加工をしています")
    report = (lambda done, total: step(0.4 + 0.5 * done / total, f"「{name}」の加工をしています")) if step else None
    sw, sh = (photo.size[1], photo.size[0]) if placed.rotate else photo.size
    scale = max(size[0] / max(1, sw), size[1] / max(1, sh))  # 元の写真から何倍に拡大したか（滑らかに用）
    return en.enhance(image, settings.enhance, progress=report, strength=settings.enhance_level, scale=scale)


class RasterPainter:
    """確認用：ページを画像（BGRA）に描く。文字は描かず、何を書いたかを記録する。"""

    def __init__(self, page_mm: Tuple[float, float], dpi: int = 50):
        self.dpi = (dpi, dpi)
        self.offset = (0, 0)
        self.width = max(1, round(page_mm[0] / 25.4 * dpi))
        self.height = max(1, round(page_mm[1] / 25.4 * dpi))
        self.data = bytearray(b"\xff" * (self.width * self.height * 4))
        self.texts: List[Tuple[str, Tuple[int, int, int, int]]] = []
        self.placeholders: List[str] = []
        self.images: List[Tuple[Tuple[int, int, int, int], Tuple[int, int]]] = []  # (描いた範囲, 読み込んだ大きさ)

    def _fill(self, x: int, y: int, w: int, h: int, bgra: bytes) -> None:
        x0, y0 = max(0, x), max(0, y)
        x1, y1 = min(self.width, x + w), min(self.height, y + h)
        if x1 <= x0 or y1 <= y0:
            return
        row = bgra * (x1 - x0)
        for yy in range(y0, y1):
            start = (yy * self.width + x0) * 4
            self.data[start:start + len(row)] = row

    def image(self, raster: rs.Raster, rect: lay.Rect) -> None:
        x, y, w, h = lay.to_device(rect, self.dpi, self.offset)
        self.images.append(((x, y, w, h), (raster.width, raster.height)))
        if (raster.width, raster.height) != (w, h):
            raster = rs.resize(raster, w, h)  # プリンターが拡大・縮小するのと同じ
        for i in range(h):
            yy = y + i
            if not 0 <= yy < self.height:
                continue
            x0, x1 = max(0, x), min(self.width, x + w)
            if x1 <= x0:
                continue
            src = raster.data[(i * w + (x0 - x)) * 4:(i * w + (x1 - x)) * 4]
            start = (yy * self.width + x0) * 4
            self.data[start:start + len(src)] = src

    def text(self, text: str, rect: lay.Rect, height_mm: float, align: str = ALIGN_CENTER, bold: bool = False):
        self.texts.append((text, lay.to_device(rect, self.dpi, self.offset)))

    def placeholder(self, rect: lay.Rect, message: str) -> None:
        x, y, w, h = lay.to_device(rect, self.dpi, self.offset)
        self._fill(x, y, w, h, bytes((0xE6, 0xE6, 0xE6, 0xFF)))
        self.placeholders.append(message)

    def raster(self) -> rs.Raster:
        return rs.Raster(self.width, self.height, bytes(self.data))
