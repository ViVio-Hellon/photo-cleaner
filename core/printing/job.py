"""印刷する写真の下調べと、ページごとの置き場所（プレビューと印刷で同じ計算を使う）。"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple

from core.diagnostics import record_failure
from core.imaging import converter
from core.models import FileIssue
from core.printing import layout as lay
from utils.file_utils import check_cancel

logger = logging.getLogger(__name__)


@dataclass
class PrintPhoto:
    path: Path
    info: Optional[converter.SourceInfo] = None  # 読めなかった写真は None
    issue: Optional[FileIssue] = None

    @property
    def ok(self) -> bool:
        return self.info is not None

    @property
    def size(self):
        return (self.info.width, self.info.height) if self.info else (0, 0)


@dataclass
class Placed:
    """ページの上の 1 枚。"""

    photo: PrintPhoto
    slot: lay.Slot
    rotate: bool  # 90 度回して入れるか
    drawn: lay.Rect  # 写真が実際に描かれる範囲（ミリ）
    caption: str = ""


@dataclass
class PagePlan:
    number: int  # 1 から
    total: int
    placed: List[Placed] = field(default_factory=list)
    title: str = ""

    def footer_text(self) -> str:
        return f"{self.number} / {self.total}"


def inspect_photos(paths: Sequence[Path], cancel: Optional[threading.Event] = None,
                   progress: Optional[Callable[[int, int, str], None]] = None) -> List[PrintPhoto]:
    """写真の大きさ・向き・撮影日を調べる（中身は読まない）。読めない写真もエラーとして一覧に残す。"""
    photos = []
    for i, path in enumerate(paths):
        check_cancel(cancel)
        if progress:
            progress(i, len(paths), Path(path).name)
        try:
            photos.append(PrintPhoto(Path(path), converter.probe(Path(path))))
        except Exception as exc:
            photos.append(PrintPhoto(Path(path), issue=record_failure(logger, path, "印刷（写真を調べる）", exc)))
    return photos


def plan_pages(photos: Sequence[PrintPhoto], settings: lay.PrintSettings,
               frame: Optional[lay.PageFrame] = None) -> List[PagePlan]:
    """写真を順にページへ割り付ける。読めない写真も場所を取り、印刷では「読めません」と描く。"""
    frame = frame or lay.page_frame(settings)
    groups = lay.paginate(list(photos), frame)
    pages = []
    for index, group in enumerate(groups, start=1):
        page = PagePlan(index, len(groups), title=settings.title.strip())
        for photo, slot in zip(group, frame.slots):
            rotate = photo.ok and lay.should_rotate(photo.size, slot.photo, settings.auto_rotate)
            drawn = lay.place(photo.size, slot.photo, settings.fit, rotate) if photo.ok else slot.photo
            caption = lay.caption_text(settings.caption, photo.path.name, photo.info.taken if photo.info else None)
            page.placed.append(Placed(photo, slot, rotate, drawn, caption))
        pages.append(page)
    return pages


def fit_problems(pages: Sequence[PagePlan], frame: lay.PageFrame, settings: lay.PrintSettings,
                 dpi: Optional[Tuple[int, int]] = None, offset: Tuple[int, int] = (0, 0),
                 printable_px: Optional[Tuple[int, int]] = None) -> List[str]:
    """描くものすべてが余白の内側に収まるかを確かめる。はみ出すものの説明を返す（空なら全部収まる）。

    確かめること:
      ・タイトル・ページ番号・写真の枠・写真の下の文字・各写真の描く範囲が、余白の内側にある（ミリ）
      ・写真は自分の枠の中にある。文字は 1 行の高さが枠に入る
      ・dpi を渡したときは、点（ドット）に直した範囲でも余白の内側にある
      ・printable_px（プリンターが印刷できる範囲の幅・高さ。点）を渡したときは、その中にある
    """
    inner = lay.inner_area(settings)
    eps = 1e-6
    problems: List[str] = []

    def inside(outer: lay.Rect, r: lay.Rect) -> bool:
        return (r.x >= outer.x - eps and r.y >= outer.y - eps and r.right <= outer.right + eps
                and r.bottom <= outer.bottom + eps and r.w > 0 and r.h > 0)

    def check(name: str, r: lay.Rect, text_mm: Optional[float] = None) -> None:
        if not inside(inner, r):
            problems.append(f"{name}が余白の内側に収まりません（{r.x:.2f}, {r.y:.2f} 〜 {r.right:.2f}, "
                            f"{r.bottom:.2f} mm・余白の内側は {inner.x:.2f}, {inner.y:.2f} 〜 {inner.right:.2f}, "
                            f"{inner.bottom:.2f} mm）")
            return
        if text_mm is not None and text_mm * lay.TEXT_LINE > r.h + eps:
            problems.append(f"{name}の文字（{text_mm:.1f}mm）が枠の高さ（{r.h:.1f}mm）に入りません")
        if dpi is None:
            return
        x, y, w, h = lay.to_device(r, dpi, offset)
        # 点にした範囲を用紙の上のミリに戻して、余白の内側か確かめる
        left, top = (x + offset[0]) * 25.4 / dpi[0], (y + offset[1]) * 25.4 / dpi[1]
        right, bottom = (x + offset[0] + w) * 25.4 / dpi[0], (y + offset[1] + h) * 25.4 / dpi[1]
        if not inside(inner, lay.Rect(left, top, right - left, bottom - top)):
            problems.append(f"{name}が、点（{dpi[0]}dpi）に直すと余白からはみ出します")
        elif printable_px is not None and (x < 0 or y < 0 or x + w > printable_px[0] or y + h > printable_px[1]):
            problems.append(f"{name}が、プリンターの印刷できる範囲からはみ出します（点 {x}, {y} 〜 {x + w}, {y + h}・"
                            f"印刷できる範囲 {printable_px[0]}×{printable_px[1]}）")

    if frame.title is not None:
        check("タイトル", frame.title, lay.TITLE_TEXT_MM)
    if frame.footer is not None:
        check("ページ番号", frame.footer, lay.FOOTER_TEXT_MM)
    for i, slot in enumerate(frame.slots, start=1):
        check(f"{i}番目の写真の枠", slot.photo, lay.PLACEHOLDER_TEXT_MM)
        if slot.caption is not None:
            check(f"{i}番目の写真の下の文字", slot.caption, lay.CAPTION_TEXT_MM)
    for page in pages:
        for placed in page.placed:
            name = f"{page.number}ページ目の「{placed.photo.path.name}」"
            if not inside(placed.slot.photo, placed.drawn):
                problems.append(f"{name}が自分の枠からはみ出します")
            check(name, placed.drawn)
    return problems
