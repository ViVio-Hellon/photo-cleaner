"""進み具合の計算（画面の部品から独立させ、テストできるようにしている）。

読み込みも処理も複数の手順に分かれるため、手順ごとにバーを 0% に戻すと
「戻った」ように見える。手順ごとに全体の中の持ち分を決め、1 本のバーで
全体の何 % まで進んだかを表示する。あわせて残り時間の目安も計算する。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, List, Optional, Sequence, Tuple


@dataclass
class Stage:
    key: str
    label: str
    start: float  # 全体の中での開始位置（0.0〜1.0）
    end: float


def make_stages(items: Sequence[Tuple[str, str, float]]) -> List[Stage]:
    """(キー, 表示名, 重み) の並びから、重みに応じて持ち分を割り振る。"""
    items = [item for item in items if item[2] > 0] or list(items[:1])
    total = sum(max(w, 0.0) for _, _, w in items) or 1.0
    stages: List[Stage] = []
    pos = 0.0
    for key, label, weight in items:
        share = max(weight, 0.0) / total
        stages.append(Stage(key, label, pos, pos + share))
        pos += share
    if stages:
        stages[-1].end = 1.0
    return stages


# 読み込みの 3 手順（重さはおおよその処理時間の比）
ANALYSIS_STAGES = make_stages([
    ("scan", "写真を探す", 1),
    ("inspect", "GPS・形式の確認", 6),
    ("hash", "重複チェック", 3),
])


def processing_stages(move_count: int, clean_count: int) -> List[Stage]:
    """処理の手順。退避は照合のために 2 回読むので、1 枚あたりの重さを 2 とする。"""
    return make_stages([
        ("move", "重複の退避", move_count * 2),
        ("clean", "GPS・EXIF の削除", clean_count * 3),
    ])


def format_duration(seconds: float) -> str:
    seconds = int(round(max(seconds, 0)))
    if seconds < 60:
        return f"{seconds}秒"
    minutes, sec = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}分{sec:02d}秒"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}時間{minutes:02d}分"


class ProgressTracker:
    def __init__(self, stages: List[Stage], clock: Callable[[], float] = time.monotonic):
        self.stages = stages
        self.clock = clock
        self.started = clock()
        self.fraction = 0.0

    def stage(self, key: str) -> Optional[Stage]:
        return next((s for s in self.stages if s.key == key), None)

    def step_label(self, key: str) -> str:
        """「手順 2/3 GPS・形式の確認」のような表示。"""
        for number, stage in enumerate(self.stages, start=1):
            if stage.key == key:
                return f"手順 {number}/{len(self.stages)} {stage.label}"
        return ""

    def update(self, key: str, current: int, total: int) -> float:
        """全体の進み具合（0.0〜1.0）を返す。後戻りはしない。"""
        stage = self.stage(key)
        if stage is not None:
            ratio = min(max(current / total, 0.0), 1.0) if total > 0 else 0.0
            self.fraction = max(self.fraction, stage.start + (stage.end - stage.start) * ratio)
        return self.fraction

    def elapsed(self) -> float:
        return self.clock() - self.started

    def remaining(self) -> Optional[float]:
        """残り時間の目安（秒）。まだ見積もれないときは None。"""
        elapsed = self.elapsed()
        if self.fraction < 0.03 or elapsed < 2.0:
            return None
        return elapsed * (1.0 - self.fraction) / self.fraction

    def time_text(self) -> str:
        text = f"経過 {format_duration(self.elapsed())}"
        remaining = self.remaining()
        if remaining is not None:
            text += f" ／ 残り 約{format_duration(remaining)}"
        return text
