"""文字や細部をくっきりさせる加工（印刷用）。標準ライブラリだけで動く。

    なし     … 加工しない
    シャープ … 細かい輪郭を中心に強める（アンシャープマスク、3 つの広さ）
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
    SHARP: "細かい輪郭を強めます。少しぼやけた写真・文字に。",
    CLEAR: "薄い文字を濃く・紙を白くしてから輪郭を強めます。かすれた書類・ホワイトボードに。",
    STRONG: "輪郭を大きく強めます。ぼやけた写真・遠くの文字に（色や明るさは変えません）。",
    SMOOTH: "ギザギザ（ピクセル化した文字）をならしてから、輪郭を軽く整えます。",
}

# 強さ（1〜5。3 がふつう）
LEVELS = (1, 2, 3, 4, 5)
DEFAULT_LEVEL = 3
LEVEL_NAMES = {1: "とても弱く", 2: "弱く", 3: "ふつう", 4: "強めに", 5: "とても強く"}

# 強さ（1/16 単位。16 = 1.0 倍）。強さ 1〜5 の順。1 と 5 で 4〜5 倍ちがう
# シャープ：細かいぼかし（3×3）・少し広いぼかし（5×5）・広いぼかし（5×5 を 2 回）との差で輪郭を強める
_SHARP_FINE = (12, 18, 24, 30, 36)
_SHARP_WIDE = (8, 14, 20, 28, 36)
_SHARP_WIDER = (4, 10, 16, 24, 34)
# 強く：ざらつきを軽くならしてから、広いぼかし（5×5 を 2 回）・もっと広い平均（8×8・16×16）との差で、
# ぼやけた輪郭を大きく強める（広い平均との差は、ぼやけて薄くなった文字の濃さを戻す）
_STRONG_WIDE = (18, 26, 34, 42, 48)
_STRONG_WIDER = (12, 18, 24, 32, 38)
_STRONG_LOCAL = (6, 10, 16, 22, 30)
# 鮮明：明るさの幅を広げ、中間の明るさを暗くして（文字を太く濃く）から、輪郭と、背景のむら（16×16 の平均との差）を整え、
# 最後に白に近い所を白にする（紙を白く）
_CLEAR_WIDE = (10, 16, 22, 30, 40)
_CLEAR_LOCAL = (8, 12, 18, 26, 36)
_MAX_GAIN = (2.0, 2.5, 3.0, 3.5, 4.0)  # 明るさの幅を広げる上限（倍）
_GAMMA = (1.0, 1.15, 1.3, 1.5, 1.75)  # 中間の明るさを暗くする度合い（1.0 は変えない）
_WHITE = (250, 238, 226, 212, 198)  # これ以上の明るさは白にする
# 滑らかに：拡大でできたぼやけた階段をならし（回数）、拡大の倍率に合った広さの平均（と、その半分の広さの平均）
# との差で、輪郭を滑らかなまま締める
_SMOOTH_PASSES = (1, 1, 2, 2, 3)
_SMOOTH_TIGHTEN = (4, 16, 32, 48, 64)
_SMOOTH_TIGHTEN_HALF = (2, 10, 22, 34, 46)
# ざらつきとみなす差の下限（実際は写真ごとにざらつきの大きさを測って決める。auto_threshold）
_THRESHOLD = {SHARP: 2, STRONG: 3, CLEAR: 4, SMOOTH: 0}
# ざらつきの何倍までを強めないか。
# 強く・鮮明は先にざらつきを軽くならしているので、ざらつきは半分ほどになっている
_GRAIN_FACTOR = {SHARP: 2.0, STRONG: 1.5, CLEAR: 1.5, SMOOTH: 1.0}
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

    def box(self, x: int, n: int) -> int:
        """n × n の平均（n は 2 の累乗）。足し算を倍々に重ねて、少ない計算で広い範囲を平均する。"""
        bits = n.bit_length() - 1
        h, width = x, 1
        while width < n:  # h[i] = x[i−n+1] + … + x[i]
            h = h + self.left(h, width * self.px)
            width *= 2
        h = self.shr(h + self.const(n // 2), bits) >> (n // 2 * self.px)  # 平均して、真ん中にそろえる
        v, width = h, 1
        while width < n:
            v = v + self.left(v, width * self.row)
            width *= 2
        return self.shr(v + self.const(n // 2), bits) >> (n // 2 * self.row)

    def unsharp(self, c: int, terms, threshold: int = 0) -> int:
        """c + Σ amount/16 × (c − ぼかし)。ただし差が threshold 以下（ざらつき）の分は強めない。

        terms は (ぼかした画像, amount) の並び。マイナスにならないよう 16×Σamount を足した値を返す。
        """
        total = sum(amount for _, amount in terms)
        k = self.const(256)
        t = c * 16 + self.const(256 * total)
        minus = 0
        for blurred, amount in terms:
            up = self.clamp(c + k - blurred, 256 + threshold)  # max(c − ぼかし − threshold, 0)
            down = self.clamp(blurred + k - c, 256 + threshold)  # max(ぼかし − c − threshold, 0)
            t = t + up * amount
            minus = minus + down * amount
        return self.shr(t - minus + self.const(8), 4)


def _spread(data: bytes) -> int:
    lanes = bytearray(len(data) * 2)
    lanes[0::2] = data
    return int.from_bytes(lanes, "little")


def _gather(lanes: _Lanes, x: int, offset: int) -> bytes:
    """レーンの値から offset を引き、0〜255 に収めたバイト列にする。"""
    return lanes.clamp(x, offset).to_bytes(lanes.n * 2, "little")[0::2]


def clamp_level(level: int) -> int:
    return min(max(int(level), LEVELS[0]), LEVELS[-1])


def max_gain_for(level: int = DEFAULT_LEVEL) -> float:
    return _MAX_GAIN[clamp_level(level) - 1]


def gamma_for(level: int = DEFAULT_LEVEL) -> float:
    return _GAMMA[clamp_level(level) - 1]


def estimate_grain(r: Raster) -> float:
    """写真のざらつきの大きさ（明るさの標準偏差のおおよそ）。

    緑の値と、左右の平均との差を間引いて集め、その中央値から見積もる。文字や輪郭の
    ある所は全体の一部なので、中央値はざらつきだけの大きさに近くなる。
    """
    w, h = r.width, r.height
    if w < 3 or h < 1:
        return 0.0
    step = max(1, (w * h) // 40_000)
    diffs = []
    data = r.data
    for index in range(0, w * h, step):
        x = index % w
        if 0 < x < w - 1:
            p = index * 4 + 1
            diffs.append(abs(2 * data[p] - data[p - 4] - data[p + 4]))
    if not diffs:
        return 0.0
    diffs.sort()
    # |c − (左+右)/2| の中央値は、ざらつきの標準偏差の約 0.83 倍（2 倍した値で集めている）
    return diffs[len(diffs) // 2] / 2 / 0.83


def auto_threshold(r: Raster, mode: str) -> int:
    """この差より小さいものはざらつきとみなし、強めない（ざらつきの大きさに応じて。下限あり・上限 40）。"""
    return max(_THRESHOLD.get(mode, 0), min(40, round(_GRAIN_FACTOR.get(mode, 1.0) * estimate_grain(r))))


def smooth_box(scale: float) -> int:
    """滑らかにで使う平均の広さ（拡大の倍率の 2 倍ほど。2 の累乗で 4〜32）。"""
    target = max(4.0, min(32.0, 2.0 * max(1.0, scale)))
    return min((4, 8, 16, 32), key=lambda n: abs(n - target))


def _pipeline(mode: str, level: int = DEFAULT_LEVEL, scale: float = 1.0, threshold: Optional[int] = None):
    """(加工の手順, 端に付け足す画素数) を返す。手順は (レーン道具, 画像) → (結果, 引く値)。"""
    i = clamp_level(level) - 1
    threshold = _THRESHOLD[mode] if threshold is None else threshold

    def finish(k: _Lanes, c: int, terms):
        return k.unsharp(c, terms, threshold), 16 * sum(a for _, a in terms)

    if mode == SHARP:
        def sharp(k: _Lanes, x: int):
            wide = k.blur5(x)
            return finish(k, x, [(k.blur3(x), _SHARP_FINE[i]), (wide, _SHARP_WIDE[i]),
                                 (k.blur5(wide), _SHARP_WIDER[i])])
        return sharp, 6
    if mode == STRONG:
        def strong(k: _Lanes, x: int):
            s = k.blur3(x)  # ざらつきを軽くならす（輪郭は後で強めるので、ぼけは残らない）
            return finish(k, s, [(k.blur5(k.blur5(s)), _STRONG_WIDE[i]), (k.box(s, 8), _STRONG_WIDER[i]),
                                 (k.box(s, 16), _STRONG_LOCAL[i])])
        return strong, 14
    if mode == CLEAR:
        def clear(k: _Lanes, x: int):
            s = k.blur3(x)
            return finish(k, s, [(k.blur5(k.blur5(s)), _CLEAR_WIDE[i]), (k.box(s, 16), _CLEAR_LOCAL[i])])
        return clear, 14
    n = smooth_box(scale)

    def smooth(k: _Lanes, x: int):
        s = x
        for _ in range(_SMOOTH_PASSES[i]):
            s = k.blur3(s)
        return finish(k, s, [(k.box(s, n), _SMOOTH_TIGHTEN[i]), (k.box(s, n // 2), _SMOOTH_TIGHTEN_HALF[i])])
    return smooth, n // 2 + 6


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


def apply_levels(r: Raster, levels: Levels, gamma: float = 1.0) -> Raster:
    """明るさの幅を広げる。gamma が 1 より大きいと、中間の明るさを暗くする（白と黒はそのまま）。"""
    out = bytearray(r.data)
    for channel, (low, high) in enumerate(levels):
        span = max(1, high - low)
        table = bytes(round(min(1.0, max(0.0, (v - low) / span)) ** gamma * 255) for v in range(256))
        out[channel::4] = r.data[channel::4].translate(table)
    return Raster(r.width, r.height, bytes(out))


# ---------------------------------------------------------------- 入口

def enhance(r: Raster, mode: str, levels: Optional[Levels] = None,
            band_rows: int = BAND_ROWS, progress: Optional[Callable[[int, int], None]] = None,
            strength: int = DEFAULT_LEVEL, scale: float = 1.0, threshold: Optional[int] = None) -> Raster:
    """画像を加工する。strength は強さ 1〜5（3 がふつう）。

    levels    … 「鮮明」の明るさの範囲（省略時はこの画像から、強さに合った上限で測る）
    scale     … 「滑らかに」で、元の画像から何倍に拡大したか（ならす広さを合わせる）
    threshold … ざらつきとみなす差（省略時はこの画像のざらつきを測って決める）
    """
    if mode not in _THRESHOLD or r.width == 0 or r.height == 0:
        return r
    if mode == CLEAR:
        levels = levels if levels is not None else measure_levels(r, max_gain=max_gain_for(strength))
        if levels is not None or gamma_for(strength) != 1.0:
            r = apply_levels(r, levels or ((0, 255),) * 3, gamma_for(strength))
    if threshold is None:
        threshold = auto_threshold(r, mode)
    run, pad = _pipeline(mode, strength, scale, threshold)
    w, h = r.width, r.height
    stride = w * 4
    rows = [r.data[y * stride:(y + 1) * stride] for y in range(h)]
    padded_w = w + 2 * pad
    pw = padded_w * 4
    out = []
    tools: Dict[int, _Lanes] = {}
    for y0 in range(0, h, max(1, band_rows)):
        y1 = min(h, y0 + max(1, band_rows))
        picks = [min(h - 1, max(0, y)) for y in range(y0 - pad, y1 + pad)]
        band = b"".join(rows[i][:4] * pad + rows[i] + rows[i][-4:] * pad for i in picks)
        if len(band) not in tools:  # 同じ大きさの帯では、定数を使い回す
            tools[len(band)] = _Lanes(len(band), pw)
        lanes = tools[len(band)]
        value, offset = run(lanes, _spread(band))
        result = _gather(lanes, value, offset)
        for i in range(pad, pad + (y1 - y0)):
            start = i * pw + pad * 4
            out.append(result[start:start + stride])
        if progress:
            progress(y1, h)  # 加工し終えた行数
    data = bytearray(b"".join(out))
    if mode == CLEAR:  # 白に近い所を白にする（紙を白く）
        white = _WHITE[clamp_level(strength) - 1]
        data = bytearray(data.translate(bytes(min(255, round(v * 255 / white)) for v in range(256))))
    data[3::4] = r.data[3::4]  # 透明度はそのまま
    return Raster(w, h, bytes(data))
