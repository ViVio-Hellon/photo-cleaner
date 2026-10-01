"""縦横比からの大きさの計算と、切り抜き・余白の位置決め（画面から独立した計算だけ）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Tuple

# 画面に出す縦横比（横:縦）。None は「元の比率」
ASPECT_RATIOS = [
    ("元の比率", None),
    ("1:1（正方形）", (1, 1)),
    ("4:3（横長）", (4, 3)),
    ("3:2（横長）", (3, 2)),
    ("16:9（横長・ワイド）", (16, 9)),
    ("3:4（縦長）", (3, 4)),
    ("2:3（縦長）", (2, 3)),
    ("9:16（縦長・ワイド）", (9, 16)),
]

FIT_CROP = "crop"  # 比率が違う分は、中央を残して切り抜く
FIT_PAD = "pad"  # 比率が違う分は、白い余白を付ける

MAX_OUTPUT_SIDE = 16_383  # WebP の上限（JPEG・PNG・GIF もこれ以下で十分）


def parse_ratio(text: str) -> Tuple[int, int]:
    """「4:3」「16：9」「1.91:1」のような文字列を、整数の比にする。"""
    cleaned = text.replace("：", ":").replace("x", ":").replace("×", ":").strip()
    parts = cleaned.split(":")
    if len(parts) != 2:
        raise ValueError("縦横比は「横:縦」の形で入力してください（例 4:3）")
    a, b = float(parts[0]), float(parts[1])
    if a <= 0 or b <= 0:
        raise ValueError("縦横比は 0 より大きい数で入力してください")
    scale = 1
    while (abs(a * scale - round(a * scale)) > 1e-6 or abs(b * scale - round(b * scale)) > 1e-6) and scale < 1000:
        scale *= 10
    return int(round(a * scale)), int(round(b * scale))


def size_from_ratio(ratio: Optional[Tuple[int, int]], source: Tuple[int, int],
                    width: Optional[int] = None, height: Optional[int] = None) -> Tuple[int, int]:
    """幅か高さの片方と縦横比から、もう片方を求める。ratio が None なら元の比率。"""
    rw, rh = ratio or source
    if width is not None:
        return width, max(1, round(width * rh / rw))
    if height is not None:
        return max(1, round(height * rw / rh)), height
    raise ValueError("幅か高さを指定してください")


def validate_size(width: int, height: int) -> None:
    if width < 1 or height < 1:
        raise ValueError("幅と高さは 1 以上にしてください")
    if width > MAX_OUTPUT_SIDE or height > MAX_OUTPUT_SIDE:
        raise ValueError(f"幅と高さは {MAX_OUTPUT_SIDE:,} 以下にしてください")


@dataclass
class Plan:
    """元の画像（向きを直した後）から、指定の大きさの画像を作る手順。"""

    crop: Tuple[int, int, int, int]  # 元の画像から使う範囲 (x, y, 幅, 高さ)
    scaled: Tuple[int, int]  # 使う範囲を、この大きさに拡大縮小する
    canvas: Tuple[int, int]  # 出来上がりの大きさ
    offset: Tuple[int, int]  # 拡大縮小した画像を置く位置（余白を付ける場合）
    source: Tuple[int, int] = (0, 0)  # 元の画像の大きさ

    @property
    def needs_crop(self) -> bool:
        return tuple(self.crop[2:]) != tuple(self.source)

    @property
    def needs_scale(self) -> bool:
        return tuple(self.crop[2:]) != tuple(self.scaled)

    @property
    def needs_pad(self) -> bool:
        return tuple(self.scaled) != tuple(self.canvas)


def plan(source: Tuple[int, int], target: Optional[Tuple[int, int]], fit: str = FIT_CROP) -> Plan:
    sw, sh = source
    if target is None or tuple(target) == (sw, sh):
        return Plan((0, 0, sw, sh), (sw, sh), (sw, sh), (0, 0), (sw, sh))
    tw, th = target
    validate_size(tw, th)
    if fit == FIT_PAD:
        scale = min(tw / sw, th / sh)
        w, h = max(1, min(tw, round(sw * scale))), max(1, min(th, round(sh * scale)))
        return Plan((0, 0, sw, sh), (w, h), (tw, th), ((tw - w) // 2, (th - h) // 2), (sw, sh))
    # 切り抜き：指定の比率になる、いちばん大きい範囲を中央から取る
    if sw * th > tw * sh:  # 元のほうが横長 → 左右を切る
        cw, ch = max(1, round(sh * tw / th)), sh
    else:  # 元のほうが縦長（または同じ） → 上下を切る
        cw, ch = sw, max(1, round(sw * th / tw))
    cw, ch = min(cw, sw), min(ch, sh)
    return Plan(((sw - cw) // 2, (sh - ch) // 2, cw, ch), (tw, th), (tw, th), (0, 0), (sw, sh))
