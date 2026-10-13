"""画素データ（ラスター）と、その基本操作（向き・切り抜き・余白・サイズ変更）。

画素は Windows と同じ「青・緑・赤・透明度」の順の 8 ビット × 4（BGRA）で持つ。
リトルエンディアンの 32 ビット整数として見ると ARGB になるため、WebP（ARGB で扱う）
への変換もそのまま行える。

標準ライブラリだけで速く処理するため、1 画素ずつのループを避け、
array のスライスや大きな整数の演算（SWAR：1 つの整数で多数のバイトを同時に計算する方法）
を使っている。
"""

from __future__ import annotations

import sys
from array import array
from dataclasses import dataclass
from typing import List, Tuple

from core.imaging.errors import ImageTooLargeError

MAX_PIXELS = 120_000_000  # これを超える画像は扱わない（メモリ保護）
MAX_SIDE = 65_535


def check_size(width: int, height: int) -> None:
    if width <= 0 or height <= 0:
        raise ImageTooLargeError("画像の大きさが不正です")
    if width > MAX_SIDE or height > MAX_SIDE or width * height > MAX_PIXELS:
        raise ImageTooLargeError(f"画像が大きすぎます（{width:,} × {height:,}）")


@dataclass
class Raster:
    width: int
    height: int
    data: bytes  # BGRA、上の行から順、1 行 = width * 4 バイト

    def __post_init__(self) -> None:
        if len(self.data) != self.width * self.height * 4:
            raise ValueError("画素データの長さが大きさと合いません")

    @property
    def pixel_count(self) -> int:
        return self.width * self.height

    def is_opaque(self) -> bool:
        return self.data[3::4].count(255) == self.pixel_count

    def pixels(self) -> array:
        """1 画素 = 1 つの 32 ビット整数（ARGB）の配列。"""
        arr = array("I")
        if arr.itemsize != 4:  # pragma: no cover - 'I' が 4 バイトでない環境
            raise RuntimeError("この環境では画素の配列を作れません")
        arr.frombytes(self.data)
        if sys.byteorder != "little":  # pragma: no cover
            arr.byteswap()
        return arr

    @classmethod
    def from_pixels(cls, width: int, height: int, arr: array) -> "Raster":
        if sys.byteorder != "little":  # pragma: no cover
            arr = array("I", arr)
            arr.byteswap()
        return cls(width, height, arr.tobytes())


# ---------------------------------------------------------------- バイト列の同時演算（SWAR）

def sub_bytes(a: bytes, b: bytes) -> bytes:
    """バイトごとの (a - b) mod 256 を、大きな整数 1 回の計算で求める。"""
    n = len(a)
    if n == 0:
        return b""
    x = int.from_bytes(a, "little")
    y = int.from_bytes(b, "little")
    mask = (1 << (8 * n)) - 1
    high = int.from_bytes(b"\x80" * n, "little")
    r = ((x | high) - (y & ~high & mask)) ^ ((x ^ y ^ mask) & high)
    return (r & mask).to_bytes(n, "little")


def add_bytes(a: bytes, b: bytes) -> bytes:
    """バイトごとの (a + b) mod 256。"""
    n = len(a)
    if n == 0:
        return b""
    x = int.from_bytes(a, "little")
    y = int.from_bytes(b, "little")
    mask = (1 << (8 * n)) - 1
    high = int.from_bytes(b"\x80" * n, "little")
    low = mask ^ high
    r = ((x & low) + (y & low)) ^ ((x ^ y) & high)
    return (r & mask).to_bytes(n, "little")


# ---------------------------------------------------------------- 色の並びの変換

def from_rgba(width: int, height: int, rgba: bytes) -> Raster:
    out = bytearray(len(rgba))
    out[0::4] = rgba[2::4]
    out[1::4] = rgba[1::4]
    out[2::4] = rgba[0::4]
    out[3::4] = rgba[3::4]
    return Raster(width, height, bytes(out))


def from_rgb(width: int, height: int, rgb: bytes) -> Raster:
    n = width * height
    out = bytearray(b"\xff" * (n * 4))
    out[0::4] = rgb[2::3]
    out[1::4] = rgb[1::3]
    out[2::4] = rgb[0::3]
    return Raster(width, height, bytes(out))


def to_rgba(r: Raster) -> bytes:
    out = bytearray(len(r.data))
    out[0::4] = r.data[2::4]
    out[1::4] = r.data[1::4]
    out[2::4] = r.data[0::4]
    out[3::4] = r.data[3::4]
    return bytes(out)


def to_rgb(r: Raster) -> bytes:
    out = bytearray(r.pixel_count * 3)
    out[0::3] = r.data[2::4]
    out[1::3] = r.data[1::4]
    out[2::3] = r.data[0::4]
    return bytes(out)


def to_bgr(r: Raster) -> bytes:
    out = bytearray(r.pixel_count * 3)
    out[0::3] = r.data[0::4]
    out[1::3] = r.data[1::4]
    out[2::3] = r.data[2::4]
    return bytes(out)


def flatten(r: Raster, background: Tuple[int, int, int] = (255, 255, 255)) -> Raster:
    """透明な部分を背景色（既定は白）に重ね、不透明な画像にする（JPEG・GIF 用）。"""
    if r.is_opaque():
        return r
    data = bytearray(r.data)
    alpha = r.data[3::4]
    bg_b, bg_g, bg_r = background[2], background[1], background[0]
    for i, a in enumerate(alpha):
        if a == 255:
            continue
        p = i * 4
        if a == 0:
            data[p], data[p + 1], data[p + 2] = bg_b, bg_g, bg_r
        else:
            inv = 255 - a
            data[p] = (data[p] * a + bg_b * inv + 127) // 255
            data[p + 1] = (data[p + 1] * a + bg_g * inv + 127) // 255
            data[p + 2] = (data[p + 2] * a + bg_r * inv + 127) // 255
        data[p + 3] = 255
    return Raster(r.width, r.height, bytes(data))


# ---------------------------------------------------------------- 向き

def flip_horizontal(r: Raster) -> Raster:
    src = r.pixels()
    out = array("I")
    w = r.width
    for y in range(r.height):
        row = src[y * w:(y + 1) * w]
        row.reverse()
        out.extend(row)
    return Raster.from_pixels(r.width, r.height, out)


def flip_vertical(r: Raster) -> Raster:
    stride = r.width * 4
    rows = [r.data[y * stride:(y + 1) * stride] for y in range(r.height - 1, -1, -1)]
    return Raster(r.width, r.height, b"".join(rows))


def rotate_180(r: Raster) -> Raster:
    arr = r.pixels()
    arr.reverse()
    return Raster.from_pixels(r.width, r.height, arr)


def rotate_90(r: Raster) -> Raster:
    """時計回りに 90 度。"""
    src = r.pixels()
    w = r.width
    out = array("I")
    for x in range(w):
        column = src[x::w]  # 上から下
        column.reverse()  # 下から上が、新しい行（左から右）になる
        out.extend(column)
    return Raster.from_pixels(r.height, r.width, out)


def rotate_270(r: Raster) -> Raster:
    """時計回りに 270 度（反時計回りに 90 度）。"""
    src = r.pixels()
    w = r.width
    out = array("I")
    for x in range(w - 1, -1, -1):
        out.extend(src[x::w])
    return Raster.from_pixels(r.height, r.width, out)


# EXIF の向き（1〜8）を、正しく表示するための操作の並びにする
ORIENTATION_STEPS = {
    1: (),
    2: ("flip_h",),
    3: ("rot180",),
    4: ("flip_v",),
    5: ("flip_h", "rot270"),
    6: ("rot90",),
    7: ("flip_h", "rot90"),
    8: ("rot270",),
}
_OPS = {"flip_h": flip_horizontal, "flip_v": flip_vertical, "rot90": rotate_90, "rot180": rotate_180,
        "rot270": rotate_270}
OPERATIONS = _OPS


def apply_orientation(r: Raster, orientation: int) -> Raster:
    for step in ORIENTATION_STEPS.get(orientation or 1, ()):
        r = _OPS[step](r)
    return r


def oriented_size(width: int, height: int, orientation: int) -> Tuple[int, int]:
    return (height, width) if (orientation or 1) in (5, 6, 7, 8) else (width, height)


# ---------------------------------------------------------------- 切り抜き・余白

def crop(r: Raster, x: int, y: int, w: int, h: int) -> Raster:
    if x < 0 or y < 0 or w <= 0 or h <= 0 or x + w > r.width or y + h > r.height:
        raise ValueError("切り抜く範囲が画像の外にはみ出しています")
    stride = r.width * 4
    rows = [r.data[(y + i) * stride + x * 4:(y + i) * stride + (x + w) * 4] for i in range(h)]
    return Raster(w, h, b"".join(rows))


def pad(r: Raster, width: int, height: int, x: int, y: int,
        color: Tuple[int, int, int, int] = (255, 255, 255, 255)) -> Raster:
    """width × height の背景（既定は白）の (x, y) に画像を置く。"""
    if x < 0 or y < 0 or x + r.width > width or y + r.height > height:
        raise ValueError("余白を付けた画像の中に収まりません")
    red, green, blue, alpha = color
    out = bytearray(bytes((blue, green, red, alpha)) * (width * height))
    stride = width * 4
    src_stride = r.width * 4
    for i in range(r.height):
        start = (y + i) * stride + x * 4
        out[start:start + src_stride] = r.data[i * src_stride:(i + 1) * src_stride]
    return Raster(width, height, bytes(out))


# ---------------------------------------------------------------- サイズ変更（Windows 以外での代わり）

def _weights(src: int, dst: int) -> List[List[Tuple[int, float]]]:
    """出力の各位置について、元の画素と重みの組。縮小は面積平均、拡大は線形補間。"""
    result = []
    scale = src / dst
    for i in range(dst):
        if scale >= 1.0:
            start, end = i * scale, (i + 1) * scale
            taps = []
            j = int(start)
            while j < end and j < src:
                cover = min(end, j + 1) - max(start, j)
                if cover > 0:
                    taps.append((j, cover / scale))
                j += 1
        else:
            center = (i + 0.5) * scale - 0.5
            j = int(center // 1)
            frac = center - j
            j0, j1 = max(0, min(src - 1, j)), max(0, min(src - 1, j + 1))
            taps = [(j0, 1.0 - frac), (j1, frac)] if j0 != j1 else [(j0, 1.0)]
        result.append(taps)
    return result


def resize(r: Raster, width: int, height: int) -> Raster:
    """標準ライブラリだけのサイズ変更（Windows では Windows の高画質な拡大縮小を使う）。

    透明度のある画像は、色が黒ずまないよう透明度を掛けてから計算する。
    """
    check_size(width, height)
    if (width, height) == (r.width, r.height):
        return r
    opaque = r.is_opaque()
    src = r.data
    channels = [list(src[c::4]) for c in range(4)]
    if not opaque:
        alpha = channels[3]
        for c in range(3):
            channels[c] = [v * a for v, a in zip(channels[c], alpha)]
    wx, wy = _weights(r.width, width), _weights(r.height, height)
    out_channels = []
    for values in channels:
        horizontal = []
        for y in range(r.height):
            row = values[y * r.width:(y + 1) * r.width]
            horizontal.append([sum(row[j] * k for j, k in taps) for taps in wx])
        column_out = []
        for taps in wy:
            rows = [(horizontal[j], k) for j, k in taps]
            column_out.append([sum(row[x] * k for row, k in rows) for x in range(width)])
        out_channels.append([v for row in column_out for v in row])
    alpha = out_channels[3]
    data = bytearray(width * height * 4)
    for c in range(4):
        values = out_channels[c]
        if not opaque and c < 3:
            values = [v / a if a > 0 else 0 for v, a in zip(values, alpha)]
        data[c::4] = bytes(min(255, max(0, int(v + 0.5))) for v in values)
    return Raster(width, height, bytes(data))
