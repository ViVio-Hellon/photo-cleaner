"""A4 の用紙に写真を並べる位置の計算（画面・プリンターから独立した計算だけ）。

長さはすべてミリメートル（用紙の左上が原点）。プリンターに出すときは
to_device() でプリンターの点（ドット）に直す。

余白（既定 5mm）の内側に必ず収める:
  ・余白は用紙の端から測る。プリンターには物理的に印刷できない縁（レーザーで約 4.2mm、
    インクジェットは下だけ 5mm を超える機種もある）があるので、縁が余白より広い辺は、
    その辺だけ「縁 + 0.5mm」まで余白を広げる（margins()）
  ・ミリ → 点の丸めは、いつも内側へ寄せる（左・上は切り上げ、右・下は切り捨て）
  ・印刷の前に、描くものすべてが余白の内側・プリンターが印刷できる範囲の内側にあるかを
    点の単位で確かめる（core/printing/job.py の fit_problems）
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple

from core.imaging import geometry

A4_MM = (210.0, 297.0)
PORTRAIT = "portrait"
LANDSCAPE = "landscape"

FIT_WHOLE = geometry.FIT_PAD  # 写真全体を枠に入れる（枠に余白が出ることがある）
FIT_FILL = geometry.FIT_CROP  # 枠いっぱいに入れる（はみ出す部分は切る）

CAPTION_NONE = "none"
CAPTION_NAME = "name"
CAPTION_DATE = "date"
CAPTION_NAME_DATE = "name_date"
CAPTIONS = [
    (CAPTION_NONE, "入れない"),
    (CAPTION_NAME, "ファイル名"),
    (CAPTION_DATE, "撮影日"),
    (CAPTION_NAME_DATE, "ファイル名と撮影日"),
]

TITLE_MM = 10.0  # ページ上のタイトルの高さ
FOOTER_MM = 6.0  # ページ番号の高さ
CAPTION_MM = 5.0  # 写真の下の文字の高さ
# 文字の大きさ（ミリ）。枠の高さに対して、1 行が実際に使う高さ（文字の大きさ × TEXT_LINE）が収まる大きさにする
TITLE_TEXT_MM = TITLE_MM * 0.5
FOOTER_TEXT_MM = FOOTER_MM * 0.5
CAPTION_TEXT_MM = CAPTION_MM * 0.6
PLACEHOLDER_TEXT_MM = 3.0
TEXT_LINE = 1.45  # 文字の大きさに対する 1 行の高さの目安（メイリオ UI は約 1.3。余裕を見て 1.45）
DEFAULT_MARGIN_MM = 5.0
EDGE_SAFETY_MM = 0.5  # プリンターの印刷できない縁が余白より広いとき、縁からさらに空ける分
SIDE_NAMES = ("左", "上", "右", "下")
MAX_PRINT_DPI = 300  # 写真をこれより細かく読み込まない（メモリ節約。写真の印刷には十分）


@dataclass(frozen=True)
class Arrangement:
    """並べ方。grid（縦向きの用紙での 列×行）か、cell_mm（写真 1 枚の大きさ）のどちらか。"""

    key: str
    label: str
    grid: Optional[Tuple[int, int]] = None
    cell_mm: Optional[Tuple[float, float]] = None


ARRANGEMENTS = [
    Arrangement("1", "1枚（大きく）", grid=(1, 1)),
    Arrangement("2", "2枚", grid=(1, 2)),
    Arrangement("4", "4枚", grid=(2, 2)),
    Arrangement("6", "6枚", grid=(2, 3)),
    Arrangement("8", "8枚", grid=(2, 4)),
    Arrangement("9", "9枚", grid=(3, 3)),
    Arrangement("12", "12枚", grid=(3, 4)),
    Arrangement("16", "16枚", grid=(4, 4)),
    Arrangement("20", "20枚", grid=(4, 5)),
    Arrangement("L", "L判の大きさ（89×127mm）", cell_mm=(89.0, 127.0)),
    Arrangement("2L", "2L判の大きさ（127×178mm）", cell_mm=(127.0, 178.0)),
    Arrangement("card", "名刺の大きさ（55×91mm）", cell_mm=(55.0, 91.0)),
]
ARRANGEMENT_BY_KEY = {a.key: a for a in ARRANGEMENTS}


@dataclass(frozen=True)
class Rect:
    x: float
    y: float
    w: float
    h: float

    @property
    def right(self) -> float:
        return self.x + self.w

    @property
    def bottom(self) -> float:
        return self.y + self.h

    def inset(self, d: float) -> "Rect":
        return Rect(self.x + d, self.y + d, max(0.0, self.w - 2 * d), max(0.0, self.h - 2 * d))


@dataclass
class PrintSettings:
    orientation: str = PORTRAIT
    arrangement: str = "4"
    fit: str = FIT_WHOLE
    auto_rotate: bool = False  # 写真の向き（縦長・横長）を枠に合わせて回す（横向きに印刷されることがある）
    caption: str = CAPTION_NONE
    title: str = ""  # 各ページの上に入れる文字（空なら入れない）
    page_numbers: bool = True
    margin_mm: float = DEFAULT_MARGIN_MM  # 用紙の端からの余白（どの辺も）
    gap_mm: float = 4.0
    paper_mm: Tuple[float, float] = A4_MM  # 縦向きの幅・高さ
    enhance: str = "none"  # 文字をくっきりさせる加工（core.imaging.enhance の MODES）
    enhance_level: int = 3  # 加工の強さ 1〜5（3 がふつう）
    # プリンターが物理的に印刷できない縁（ミリ。左・上・右・下。この用紙の向きで）。分からなければ 0
    printer_edges_mm: Tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)

    def page_size(self) -> Tuple[float, float]:
        w, h = self.paper_mm
        return (h, w) if self.orientation == LANDSCAPE else (w, h)


@dataclass
class Slot:
    """写真 1 枚の置き場所。"""

    cell: Rect  # 写真と文字を合わせた枠
    photo: Rect  # 写真を入れる枠
    caption: Optional[Rect] = None


@dataclass
class PageFrame:
    """1 ページの枠組み（どのページも同じ）。"""

    size: Tuple[float, float]
    slots: List[Slot] = field(default_factory=list)
    title: Optional[Rect] = None
    footer: Optional[Rect] = None

    @property
    def per_page(self) -> int:
        return len(self.slots)


def margins(settings: PrintSettings) -> Tuple[float, float, float, float]:
    """実際に使う余白（左・上・右・下）。プリンターの印刷できない縁が余白より広い辺だけ広げる。"""
    margin = max(0.0, settings.margin_mm)
    return tuple(max(margin, edge + EDGE_SAFETY_MM) if edge > 0 else margin  # type: ignore[return-value]
                 for edge in settings.printer_edges_mm)


def widened_sides(settings: PrintSettings) -> List[Tuple[str, float, float]]:
    """余白を広げた辺の (辺の名前, 印刷できない縁, 使う余白)。"""
    used = margins(settings)
    return [(SIDE_NAMES[i], edge, used[i]) for i, edge in enumerate(settings.printer_edges_mm)
            if used[i] > max(0.0, settings.margin_mm) + 1e-9]


def inner_area(settings: PrintSettings) -> Rect:
    """余白の内側（描くものはすべて、この中に収める）。"""
    width, height = settings.page_size()
    left, top, right, bottom = margins(settings)
    return Rect(left, top, width - left - right, height - top - bottom)


def _grid(arrangement: Arrangement, orientation: str) -> Tuple[int, int]:
    cols, rows = arrangement.grid or (1, 1)
    return (rows, cols) if orientation == LANDSCAPE else (cols, rows)


def page_frame(settings: PrintSettings) -> PageFrame:
    """設定から、1 ページの中の写真・文字の置き場所を決める。"""
    arrangement = ARRANGEMENT_BY_KEY.get(settings.arrangement, ARRANGEMENTS[0])
    width, height = settings.page_size()
    inner = inner_area(settings)
    gap = max(0.0, settings.gap_mm)
    frame = PageFrame((width, height))
    if inner.w <= 10 or inner.h <= 10:
        raise ValueError("余白が大きすぎて、写真を置く場所がありません")
    top, bottom = inner.y, inner.bottom
    if settings.title.strip():
        frame.title = Rect(inner.x, top, inner.w, TITLE_MM)
        top += TITLE_MM
    if settings.page_numbers:
        frame.footer = Rect(inner.x, bottom - FOOTER_MM, inner.w, FOOTER_MM)
        bottom -= FOOTER_MM
    area = Rect(inner.x, top, inner.w, bottom - top)
    if area.w <= 10 or area.h <= 10:
        raise ValueError("余白が大きすぎて、写真を置く場所がありません")
    caption_h = CAPTION_MM if settings.caption != CAPTION_NONE else 0.0

    if arrangement.cell_mm is not None:
        # 決まった大きさの写真を、入るだけ並べる（用紙の向きに合わせて写真の枠も回す）
        cw, ch = arrangement.cell_mm
        candidates = [(cw, ch), (ch, cw)]

        def fits(size):
            w, h = size
            return (max(0, math.floor((area.w + gap) / (w + gap))),
                    max(0, math.floor((area.h + gap) / (h + caption_h + gap))))
        best = max(candidates, key=lambda s: (fits(s)[0] * fits(s)[1], s[0] <= s[1]))
        cols, rows = fits(best)
        if cols * rows == 0:
            raise ValueError(f"{arrangement.label} の写真は、この用紙・余白では入りません")
        cell_w, cell_h = best[0], best[1] + caption_h
        used_w = cols * cell_w + (cols - 1) * gap
        used_h = rows * cell_h + (rows - 1) * gap
        left = area.x + (area.w - used_w) / 2
        start = area.y + (area.h - used_h) / 2
    else:
        cols, rows = _grid(arrangement, settings.orientation)
        cell_w = (area.w - gap * (cols - 1)) / cols
        cell_h = (area.h - gap * (rows - 1)) / rows
        if cell_w <= 5 or cell_h - caption_h <= 5:
            raise ValueError("写真の枠が小さすぎます（余白や枚数を減らしてください）")
        left, start = area.x, area.y
    for r in range(rows):
        for c in range(cols):
            cell = Rect(left + c * (cell_w + gap), start + r * (cell_h + gap), cell_w, cell_h)
            photo = Rect(cell.x, cell.y, cell.w, cell.h - caption_h)
            caption = Rect(cell.x, photo.bottom, cell.w, caption_h) if caption_h else None
            frame.slots.append(Slot(cell, photo, caption))
    return frame


def page_count(photo_count: int, frame: PageFrame) -> int:
    return max(1, math.ceil(photo_count / frame.per_page)) if photo_count else 0


def paginate(items: Sequence, frame: PageFrame) -> List[List]:
    n = frame.per_page
    return [list(items[i:i + n]) for i in range(0, len(items), n)]


def should_rotate(source: Tuple[int, int], box: Rect, auto_rotate: bool) -> bool:
    """写真と枠の向き（縦長・横長）が違えば、90 度回したほうが大きく入る。"""
    if not auto_rotate:
        return False
    sw, sh = source
    if sw == sh or abs(box.w - box.h) < 1e-6:
        return False
    return (sw > sh) != (box.w > box.h)


def place(source: Tuple[int, int], box: Rect, fit: str, rotate: bool) -> Rect:
    """写真を枠に入れたときに、写真が実際に描かれる範囲（ミリ）。"""
    sw, sh = (source[1], source[0]) if rotate else source
    if fit == FIT_FILL or sw <= 0 or sh <= 0:
        return box
    scale = min(box.w / sw, box.h / sh)
    w, h = sw * scale, sh * scale
    return Rect(box.x + (box.w - w) / 2, box.y + (box.h - h) / 2, w, h)


def decode_size(source: Tuple[int, int], dest_px: Tuple[int, int], dest_mm: Tuple[float, float], fit: str,
                rotate: bool, max_dpi: int = MAX_PRINT_DPI, upscale: bool = False) -> Tuple[int, int]:
    """写真を読み込む大きさ（ピクセル）。描く範囲と同じ比率で、

    - 元の写真より大きくしない（拡大はプリンターに任せる）。ただし upscale=True のときは、
      印刷の細かさまでこちらで高画質に拡大する（拡大してから文字をくっきりさせる加工をするため）
    - max_dpi より細かくしない（大きな写真で memory を使いすぎない）
    """
    dw, dh = max(1, dest_px[0]), max(1, dest_px[1])
    sw, sh = (source[1], source[0]) if rotate else source
    factor = 1.0
    cap_w = dest_mm[0] / 25.4 * max_dpi
    cap_h = dest_mm[1] / 25.4 * max_dpi
    factor = min(factor, cap_w / dw, cap_h / dh)
    if sw > 0 and sh > 0 and not upscale:
        # 描く範囲に対して、元の写真が何倍に引き伸ばされるか
        stretch = max(dw / sw, dh / sh) if fit == FIT_FILL else min(dw / sw, dh / sh)
        if stretch > 1:
            factor = min(factor, 1 / stretch)
    return max(1, round(dw * factor)), max(1, round(dh * factor))


def _inward(mm: float, dpi: float, low: bool) -> int:
    """ミリを点にする。範囲の始まり（low）は切り上げ、終わりは切り捨て（範囲の外へ出さない）。"""
    dots = mm / 25.4 * dpi
    return math.ceil(dots - 1e-6) if low else math.floor(dots + 1e-6)


def to_device(rect: Rect, dpi: Tuple[float, float], offset: Tuple[int, int] = (0, 0)) -> Tuple[int, int, int, int]:
    """ミリの範囲を、プリンターの点 (x, y, 幅, 高さ) にする。offset は印刷できない縁の大きさ（点）。

    丸めは内側へ寄せるので、点にした範囲が元のミリの範囲からはみ出すことはない。
    """
    x0 = _inward(rect.x, dpi[0], True) - offset[0]
    y0 = _inward(rect.y, dpi[1], True) - offset[1]
    x1 = _inward(rect.right, dpi[0], False) - offset[0]
    y1 = _inward(rect.bottom, dpi[1], False) - offset[1]
    return x0, y0, max(1, x1 - x0), max(1, y1 - y0)


def caption_text(kind: str, name: str, taken: Optional[str]) -> str:
    """写真の下に入れる文字。撮影日が分からないときはファイル名だけにする。"""
    date = format_taken(taken)
    if kind == CAPTION_NAME:
        return name
    if kind == CAPTION_DATE:
        return date
    if kind == CAPTION_NAME_DATE:
        return f"{name}　{date}" if date else name
    return ""


def format_taken(taken: Optional[str]) -> str:
    """EXIF の「2024:07:01 09:30:00」を「2024/07/01 09:30」にする。"""
    if not taken or len(taken) < 10:
        return ""
    date = taken[:10].replace(":", "/")
    clock = taken[11:16] if len(taken) >= 16 else ""
    return f"{date} {clock}".strip()


def describe(settings: PrintSettings, frame: PageFrame, photo_count: int) -> str:
    arrangement = ARRANGEMENT_BY_KEY.get(settings.arrangement, ARRANGEMENTS[0])
    direction = "縦" if settings.orientation == PORTRAIT else "横"
    pages = page_count(photo_count, frame)
    how = f"{frame.per_page}枚ずつ" if arrangement.grid else f"{arrangement.label}で{frame.per_page}枚ずつ"
    return f"{photo_count:,}枚 → {pages:,}ページ（A4 {direction}・{how}）"
