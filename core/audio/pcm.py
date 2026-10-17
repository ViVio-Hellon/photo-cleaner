"""16 ビットの音（PCM）の計算。標準ライブラリだけで、長い録音でも速く計算する。

音の値（サンプル）を 1 つずつ Python で掛け算すると、1 時間の録音（約 1 億 7 千万個）で数分かかる。
そこで、値を 48 ビットずつ区切って 1 つの大きな整数に詰め（レーン）、掛け算 1 回で全部の値に
同じ倍率を掛ける（画像の加工 core/imaging/enhance.py と同じ考え方）。詰める・取り出すのも、
bytes の飛び飛びの切り出し（data[0::2] など）と translate だけで行う。
"""

from __future__ import annotations

import sys
from array import array
from operator import mul
from typing import Dict, Tuple

GAIN_SHIFT = 12
GAIN_ONE = 1 << GAIN_SHIFT  # 倍率 1.0（倍率は 1/4096 単位の整数）
LANE = 6  # レーン 1 つのバイト数（48 ビット。値 × 倍率が入る大きさ）
FULL_SCALE = 32768
_FLIP = bytes(b ^ 0x80 for b in range(256))  # 上位バイトの符号を反転（符号付き ⇔ 0〜65535 の値）
_ONES: Dict[int, int] = {}


def to_array(data: bytes) -> array:
    values = array("h")
    values.frombytes(bytes(data))
    if sys.byteorder == "big":
        values.byteswap()
    return values


def block_stats(data: bytes) -> Tuple[int, float]:
    """(いちばん大きい値の絶対値, 2 乗の平均)。"""
    values = to_array(data)
    if not values:
        return 0, 0.0
    peak = max(max(values), -min(values))
    return peak, sum(map(mul, values, values)) / len(values)


def _ones(n: int) -> int:
    ones = _ONES.get(n)
    if ones is None:
        ones = int.from_bytes(b"\x01" + b"\x00" * (LANE - 1), "little") if n == 1 else \
            int.from_bytes((b"\x01" + b"\x00" * (LANE - 1)) * n, "little")
        if len(_ONES) < 64:
            _ONES[n] = ones
    return ones


def safe_gain(gain_q: int, peak: int) -> int:
    """割れない（16 ビットの範囲を超えない）倍率に抑える。"""
    if peak <= 0:
        return max(0, gain_q)
    return max(0, min(gain_q, (FULL_SCALE * GAIN_ONE - GAIN_ONE // 2 - 1) // peak))


def apply_gain(data: bytes, gain_q: int, peak: int) -> bytes:
    """16 ビットの音（交互に並んだチャンネル）に、倍率 gain_q / 4096 を掛ける（四捨五入）。

    peak はこのかたまりのいちばん大きい値。結果が割れないよう、倍率はここでも抑える。
    """
    n = len(data) // 2
    if n == 0:
        return b""
    gain_q = safe_gain(gain_q, peak)
    if gain_q == GAIN_ONE:
        return bytes(data[:2 * n])
    buf = bytearray(LANE * n)
    buf[0::LANE] = data[0:2 * n:2]
    buf[1::LANE] = bytes(data[1:2 * n:2]).translate(_FLIP)  # 0〜65535（-32768 → 0）
    value = int.from_bytes(buf, "little")
    # 1 レーン：(x + 32768) × g + 32768 × (4096 − g) + 2048 = (x × g + 2048) + 32768 × 4096 （0 以上・2^28 未満）
    value = (value * gain_q + (FULL_SCALE * (GAIN_ONE - gain_q) + GAIN_ONE // 2) * _ones(n)) >> GAIN_SHIFT
    raw = value.to_bytes(LANE * n, "little")
    out = bytearray(2 * n)
    out[0::2] = raw[0::LANE]
    out[1::2] = raw[1::LANE].translate(_FLIP)
    return bytes(out)


# ---------------------------------------------------------------- いろいろな形の音を 16 ビットに

def from_u8(data: bytes) -> bytes:
    out = bytearray(2 * len(data))
    out[1::2] = bytes(data).translate(_FLIP)
    return bytes(out)


def from_s24(data: bytes) -> bytes:
    n = len(data) // 3
    out = bytearray(2 * n)
    out[0::2] = data[1:3 * n:3]
    out[1::2] = data[2:3 * n:3]
    return bytes(out)


def from_s32(data: bytes) -> bytes:
    n = len(data) // 4
    out = bytearray(2 * n)
    out[0::2] = data[2:4 * n:4]
    out[1::2] = data[3:4 * n:4]
    return bytes(out)


def from_float(data: bytes, width: int) -> bytes:
    values = array("f" if width == 4 else "d")
    usable = len(data) - len(data) % width
    values.frombytes(bytes(data[:usable]))
    if sys.byteorder == "big":
        values.byteswap()
    # NaN（壊れた値）は無音として読む（v != v は NaN のときだけ真）
    out = array("h", [32767 if v >= 1.0 else -32768 if v <= -1.0 else 0 if v != v else int(round(v * 32767))
                      for v in values])
    if sys.byteorder == "big":
        out.byteswap()
    return out.tobytes()


# ---------------------------------------------------------------- 左右（チャンネル）の変換

def channel(data: bytes, channels: int, index: int) -> bytes:
    """index 番目のチャンネルだけを取り出す（モノラルになる）。"""
    if channels == 1:
        return bytes(data)
    step = 2 * channels
    n = len(data) // step
    out = bytearray(2 * n)
    out[0::2] = data[2 * index:n * step:step]
    out[1::2] = data[2 * index + 1:n * step:step]
    return bytes(out)


def mix_mono(data: bytes, channels: int) -> bytes:
    """左右（はじめの 2 チャンネル）を混ぜてモノラルにする（平均。大きな整数に詰めてまとめて計算する）。"""
    if channels == 1:
        return bytes(data)
    step = 2 * channels
    n = len(data) // step
    if n == 0:
        return b""
    left, right = bytearray(4 * n), bytearray(4 * n)
    left[0::4] = data[0:n * step:step]
    left[1::4] = bytes(data[1:n * step:step]).translate(_FLIP)
    right[0::4] = data[2:n * step:step]
    right[1::4] = bytes(data[3:n * step:step]).translate(_FLIP)
    # 1 レーン：(L + 32768) + (R + 32768) を 2 で割る → (L + R) / 2 + 32768（切り捨て）
    raw = ((int.from_bytes(left, "little") + int.from_bytes(right, "little")) >> 1).to_bytes(4 * n, "little")
    out = bytearray(2 * n)
    out[0::2] = raw[0::4]
    out[1::2] = raw[1::4].translate(_FLIP)
    return bytes(out)


def to_stereo(mono: bytes) -> bytes:
    """モノラルを、左右に同じ音のステレオにする。"""
    n = len(mono) // 2
    out = bytearray(4 * n)
    for offset in (0, 2):
        out[offset::4] = mono[0:2 * n:2]
        out[offset + 1::4] = mono[1:2 * n:2]
    return bytes(out)


def first_two(data: bytes, channels: int, swap: bool = False) -> bytes:
    """はじめの 2 チャンネルをステレオにする（swap なら左右を入れ替える）。"""
    step = 2 * channels
    n = len(data) // step
    out = bytearray(4 * n)
    a, b = (2, 0) if swap else (0, 2)
    out[0::4] = data[a:n * step:step]
    out[1::4] = data[a + 1:n * step:step]
    out[2::4] = data[b:n * step:step]
    out[3::4] = data[b + 1:n * step:step]
    return bytes(out)
