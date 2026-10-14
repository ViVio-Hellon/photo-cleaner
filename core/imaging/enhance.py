"""文字や細部をくっきりさせる加工（印刷用）。標準ライブラリだけで動く。

    なし     … 加工しない
    シャープ … 輪郭を少し強める（アンシャープマスク、半径小）
    鮮明     … 明るさの幅を広げ（薄い文字を濃く・紙を白く）、ざらつきを軽くならしてから輪郭を強める
    強く     … ざらつきを軽くならしてから、広い範囲で輪郭を大きく強める（ぼやけた写真・遠くの文字）
    滑らかに … ギザギザ（ピクセル化した文字）をならしてから、輪郭を軽く整える

しくみ:
    画素を 1 つずつ Python で計算すると、A4 1 枚分（約 900 万画素）で数分かかる。
    そこで画素の値を 16 ビットずつ区切って 1 つの大きな整数に詰め（レーン）、
    「隣の画素」はビットのずらし、「足し算・定数倍」は大きな整数の計算 1 回で、
    全部の画素をまとめて計算する。画像の端は端の画素を繰り返して扱う。
    メモリを使いすぎないよう、横長の帯（既定 256 行）ごとに処理する。

元の写真ファイルは変えない（印刷のために読み込んだ画素だけを加工する）。
"""

from __future__ import annotations

from collections import Counter
from typing import Callable, Dict, Optional, Tuple

from core.imaging.raster import Raster

NONE = "none"
SHARP = "sharp"
CLEAR = "clear"
STRONG = "strong"
SMOOTH = "smooth"

MODES = [
    (NONE, "なし"),
    (SHARP, "シャープ"),
    (CLEAR, "鮮明"),
    (STRONG, "強く"),
    (SMOOTH, "滑らかに"),
]
MODE_NAMES = dict(MODES)
DESCRIPTIONS = {
    NONE: "加工しません。",
    SHARP: "輪郭を少し強めます。少しぼやけた写真・文字に。",
    CLEAR: "薄い文字を濃く・紙を白くしてから輪郭を強めます。かすれた書類・ホワイトボードに。",
    STRONG: "輪郭を大きく強めます。ぼやけた写真・遠くの文字に（色や明るさは変えません）。",
    SMOOTH: "ギザギザ（ピクセル化した文字）をならしてから、輪郭を軽く整えます。",
}

# 強さ（1〜5。3 がふつう）
LEVELS = (1, 2, 3, 4, 5)
DEFAULT_LEVEL = 3
LEVEL_NAMES = {1: "とても弱く", 2: "弱く", 3: "ふつう", 4: "強めに", 5: "とても強く"}

# アンシャープマスクの強さ（1/16 単位。16 = 1.0 倍）。強さ 1〜5 の順
_AMOUNTS = {
    SHARP: (5, 8, 12, 17, 23),
    CLEAR: (10, 17, 24, 34, 46),
    STRONG: (18, 31, 44, 62, 84),
    SMOOTH: (14, 11, 8, 8, 6),  # 滑らかには、強いほど輪郭の戻しを弱くして、よりならす
}
_AMOUNT = {mode: amounts[DEFAULT_LEVEL - 1] for mode, amounts in _AMOUNTS.items()}
# 鮮明で明るさの幅を広げる上限（倍）。強さ 1〜5 の順
_MAX_GAIN = (1.8, 2.4, 3.0, 3.5, 4.0)
_PAD = 6  # 画像の端に付け足す画素（ぼかしが端の外を参照するため）
_W = 16  # レーン 1 つのビット数
BAND_ROWS = 256


def needs_upscale(mode: str) -> bool:
    """「滑らかに」だけは、印刷の細かさまで先に拡大してからギザギザをならす。

    輪郭を強める加工（シャープ・鮮明・強く）は、元の細かさで行う。ぼやけ・ざらつきの
    大きさは元の画素が基準なので、拡大した後では小さなぼかしでは効かないため。
    """
    return mode == SMOOTH


# ---------------------------------------------------------------- レーン演算

class _Lanes:
    """n 個の 16 ビットのレーンを持つ大きな整数の計算道具（帯 1 つ分）。"""

    def __init__(self, n: int, row_lanes: int):
        self.n = n
        self.full = (1 << (n * _W)) - 1
        self.px = 4 * _W  # 横に 1 画素ずらすビット数（BGRA の 4 レーン）
        self.row = row_lanes * _W  # 縦に 1 行ずらすビット数
        self._consts: Dict[int, int] = {}
        self._masks: Dict[int, int] = {}

    def const(self, value: int) -> int:
        """全部のレーンが value の整数（1 が並んだ整数の value 倍で作る）。"""
        if value not in self._consts:
            if 1 not in self._consts:
                self._consts[1] = int.from_bytes(b"\x01\x00" * self.n, "little")
            self._consts[value] = self._consts[1] * value
        return self._consts[value]

    def shr(self, x: int, bits: int) -> int:
        """レーンごとの右シフト（隣のレーンから入り込んだビットを消す）。"""
        if bits not in self._masks:
            self._masks[bits] = self.const(0xFFFF >> bits)
        return (x >> bits) & self._masks[bits]

    def left(self, x: int, bits: int) -> int:
        return (x << bits) & self.full

    def blur3(self, x: int) -> int:
        """[1 2 1] × [1 2 1] / 16 のぼかし。"""
        h = self.left(x, self.px) + (x << 1) + (x >> self.px)
        h = self.shr(h + self.const(2), 2)
        v = self.left(h, self.row) + (h << 1) + (h >> self.row)
        return self.shr(v + self.const(2), 2)

    def blur5(self, x: int) -> int:
        """[1 4 6 4 1] × [1 4 6 4 1] / 256 のぼかし（少し広い範囲）。"""
        p, r = self.px, self.row
        h = self.left(x, 2 * p) + 4 * self.left(x, p) + 6 * x + 4 * (x >> p) + (x >> 2 * p)
        h = self.shr(h + self.const(8), 4)
        v = self.left(h, 2 * r) + 4 * self.left(h, r) + 6 * h + 4 * (h >> r) + (h >> 2 * r)
        return self.shr(v + self.const(8), 4)

    def clamp(self, x: int, offset: int) -> int:
        """レーンごとに (値 − offset) を 0〜255 に収める（比べる計算も、まとめて行う）。

        値は 0〜2 万程度。32768 を足すと、値 ≧ offset のレーンだけ最上位ビットが立つ。
        """
        ones = self.const(1)
        y = x + self.const(0x8000 - offset)
        keep = ((y >> 15) & ones) * 0xFFFF  # 値 ≧ offset のレーンは 0xFFFF、それ以外は 0
        pos = (y & keep) - (self.const(0x8000) & keep)  # max(値 − offset, 0)
        over = (((pos + self.const(0x8000 - 256)) >> 15) & ones) * 0xFFFF  # 256 以上のレーン
        return (pos & (self.full ^ over)) | (self.const(255) & over)

    def unsharp(self, c: int, blurred: int, amount: int) -> int:
        """c + amount/16 × (c − ぼかし)。マイナスにならないよう 16×amount を足した値を返す。"""
        t = c * (16 + amount) + self.const(256 * amount) - blurred * amount
        return self.shr(t + self.const(8), 4)


def _spread(data: bytes) -> int:
    lanes = bytearray(len(data) * 2)
    lanes[0::2] = data
    return int.from_bytes(lanes, "little")


def _gather(lanes: _Lanes, x: int, offset: int) -> bytes:
    """レーンの値から offset を引き、0〜255 に収めたバイト列にする。"""
    return lanes.clamp(x, offset).to_bytes(lanes.n * 2, "little")[0::2]


def clamp_level(level: int) -> int:
    return min(max(int(level), LEVELS[0]), LEVELS[-1])


def amount_for(mode: str, level: int = DEFAULT_LEVEL) -> int:
    return _AMOUNTS[mode][clamp_level(level) - 1]


def max_gain_for(level: int = DEFAULT_LEVEL) -> float:
    return _MAX_GAIN[clamp_level(level) - 1]


def _pipeline(mode: str, level: int = DEFAULT_LEVEL) -> Callable[[_Lanes, int], Tuple[int, int]]:
    amount = amount_for(mode, level)
    level = clamp_level(level)
    if mode == SHARP:
        return lambda k, x: (k.unsharp(x, k.blur3(x), amount), 16 * amount)
    if mode in (CLEAR, STRONG):
        def wide(k: _Lanes, x: int):
            # ざらつきを先に軽くならしてから、広めのぼかし（5×5 を 2 回）との差で輪郭を強める。
            # ぼやけた文字の輪郭は数画素に広がっているので、狭いぼかしでは輪郭よりざらつきが強まる
            s = k.blur3(x)
            return k.unsharp(s, k.blur5(k.blur5(s)), amount), 16 * amount
        return wide

    def smooth(k: _Lanes, x: int):
        # 強さ 1〜3 はならし 1 回、4 は 2 回、5 は広めのならしを足す
        s = k.blur3(x)
        if level >= 4:
            s = k.blur3(s)
        if level >= 5:
            s = k.blur5(s)
        return k.unsharp(s, k.blur3(s), amount), 16 * amount
    return smooth


# ---------------------------------------------------------------- 明るさの幅（鮮明）

Levels = Tuple[Tuple[int, int], Tuple[int, int], Tuple[int, int]]  # 青・緑・赤ごとの (暗い側, 明るい側)
NEUTRAL_SPREAD = 40  # 明るい側が色ごとにこれ以内なら、紙の白が色付いているとみなして白にそろえる


def _percentiles(sample: bytes, clip: float) -> Tuple[int, int]:
    histogram = Counter(sample)
    total = len(sample)
    low_target, high_target = total * clip, total * (1 - clip)
    running, low, high = 0, 0, 255
    for value in range(256):
        running += histogram.get(value, 0)
        if running <= low_target:
            low = value + 1
        if running < high_target:
            high = value + 1
    low = min(low, 254)
    return low, max(min(high, 255), low + 1)


def measure_levels(r: Raster, clip: float = 0.005, max_gain: float = 3.0) -> Optional[Levels]:
    """「鮮明」で広げる明るさの範囲（青・緑・赤ごと）。広げる必要がなければ None。

    明るい側・暗い側それぞれ、色ごとの差が小さければ（紙が少し黄ばんでいる・文字が少し
    色付いている）色ごとに合わせて白・黒にそろえる。差が大きければ（夕焼けなど白や黒の
    無い写真）3 色共通にして、色味を変えない。
    """
    count = r.width * r.height
    step = max(1, count // 200_000)  # 大きな写真は間引いて調べる
    channels = [r.data[c::4 * step] for c in range(3)]
    low, high = _percentiles(b"".join(channels), clip)
    each = [_percentiles(ch, clip) for ch in channels]
    lows, highs = [lo for lo, _ in each], [hi for _, hi in each]
    if max(highs) - min(highs) > NEUTRAL_SPREAD:
        highs = [high] * 3
    if max(lows) - min(lows) > NEUTRAL_SPREAD:
        lows = [low] * 3
    if all(h - lo >= 235 for lo, h in zip(lows, highs)) and max(highs) - min(highs) <= 3:
        return None  # もう十分に幅がある
    # 3 色とも同じ幅で広げる（色ごとに違う倍率にすると、灰色の文字に色が付く）
    span = max(max(h - lo for lo, h in zip(lows, highs)), round(255 / max_gain))
    return tuple((max(0, h - span), max(h, 1)) for h in highs)


def apply_levels(r: Raster, levels: Levels) -> Raster:
    out = bytearray(r.data)
    for channel, (low, high) in enumerate(levels):
        span = max(1, high - low)
        table = bytes(min(255, max(0, round((v - low) * 255 / span))) for v in range(256))
        out[channel::4] = r.data[channel::4].translate(table)
    return Raster(r.width, r.height, bytes(out))


# ---------------------------------------------------------------- 入口

def enhance(r: Raster, mode: str, levels: Optional[Levels] = None,
            band_rows: int = BAND_ROWS, progress: Optional[Callable[[int, int], None]] = None,
            strength: int = DEFAULT_LEVEL) -> Raster:
    """画像を加工する。strength は強さ 1〜5（3 がふつう）。

    levels は「鮮明」の明るさの範囲（省略時はこの画像から、強さに合った上限で測る）。
    """
    if mode not in _AMOUNTS or r.width == 0 or r.height == 0:
        return r
    if mode == CLEAR:
        levels = levels if levels is not None else measure_levels(r, max_gain=max_gain_for(strength))
        if levels is not None:
            r = apply_levels(r, levels)
    run = _pipeline(mode, strength)
    w, h = r.width, r.height
    stride = w * 4
    rows = [r.data[y * stride:(y + 1) * stride] for y in range(h)]
    padded_w = w + 2 * _PAD
    pw = padded_w * 4
    out = []
    tools: Dict[int, _Lanes] = {}
    for y0 in range(0, h, max(1, band_rows)):
        y1 = min(h, y0 + max(1, band_rows))
        picks = [min(h - 1, max(0, y)) for y in range(y0 - _PAD, y1 + _PAD)]
        band = b"".join(rows[i][:4] * _PAD + rows[i] + rows[i][-4:] * _PAD for i in picks)
        if len(band) not in tools:  # 同じ大きさの帯では、定数を使い回す
            tools[len(band)] = _Lanes(len(band), pw)
        lanes = tools[len(band)]
        value, offset = run(lanes, _spread(band))
        result = _gather(lanes, value, offset)
        for i in range(_PAD, _PAD + (y1 - y0)):
            start = i * pw + _PAD * 4
            out.append(result[start:start + stride])
        if progress:
            progress(y1, h)  # 加工し終えた行数
    data = bytearray(b"".join(out))
    data[3::4] = r.data[3::4]  # 透明度はそのまま
    return Raster(w, h, bytes(data))
