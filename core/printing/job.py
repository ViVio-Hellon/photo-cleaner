"""印刷する写真の下調べと、ページごとの置き場所（プレビューと印刷で同じ計算を使う）。"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Sequence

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
