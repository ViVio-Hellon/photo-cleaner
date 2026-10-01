"""GIF の読み込み（1 枚目）・書き出し（標準ライブラリだけで行う）。

GIF は 256 色までの形式のため、写真では色の段差（バンディング）が出る。
Windows では Windows の機能で色を選び、ディザ（点の混ぜ合わせ）をかけて書き出す。
ここは Windows 以外の環境や、Windows の機能が使えないときのための実装で、
256 色以下の画像はそのままの色、それ以上は決まった 252 色に置き換える。
"""

from __future__ import annotations

import struct
from typing import Dict, List, Tuple

from core.imaging.errors import DecodeError
from core.imaging.raster import Raster, check_size, flatten, from_rgba

# ---------------------------------------------------------------- 書き出し

_R_LEVELS, _G_LEVELS, _B_LEVELS = 6, 7, 6  # 6 × 7 × 6 = 252 色


def _fixed_palette() -> Tuple[bytes, bytes, bytes, bytes]:
    """決まった 252 色のパレットと、赤・緑・青の値 → 番号の部分の変換表。"""
    palette = bytearray()
    for r in range(_R_LEVELS):
        for g in range(_G_LEVELS):
            for b in range(_B_LEVELS):
                palette += bytes((round(r * 255 / (_R_LEVELS - 1)), round(g * 255 / (_G_LEVELS - 1)),
                                  round(b * 255 / (_B_LEVELS - 1))))
    r_table = bytes(round(v * (_R_LEVELS - 1) / 255) * _G_LEVELS * _B_LEVELS for v in range(256))
    g_table = bytes(round(v * (_G_LEVELS - 1) / 255) * _B_LEVELS for v in range(256))
    b_table = bytes(round(v * (_B_LEVELS - 1) / 255) for v in range(256))
    return bytes(palette), r_table, g_table, b_table


def quantize(raster: Raster) -> Tuple[bytes, bytes]:
    """（パレット RGB, 画素ごとの色番号）を返す。"""
    raster = flatten(raster)
    arr = raster.pixels()
    colors = set()
    for value in arr:
        colors.add(value)
        if len(colors) > 256:
            break
    if len(colors) <= 256:
        ordered = sorted(colors)
        index: Dict[int, int] = {v: i for i, v in enumerate(ordered)}
        palette = b"".join(bytes(((v >> 16) & 0xFF, (v >> 8) & 0xFF, v & 0xFF)) for v in ordered)
        return palette, bytes(index[v] for v in arr)
    palette, r_table, g_table, b_table = _fixed_palette()
    # 各色の番号の部分を表で引き、足し合わせる（合計は 251 以下なので桁あふれしない）
    data = raster.data
    total = (int.from_bytes(data[2::4].translate(r_table), "little")
             + int.from_bytes(data[1::4].translate(g_table), "little")
             + int.from_bytes(data[0::4].translate(b_table), "little"))
    return palette, total.to_bytes(raster.pixel_count, "little")


def _lzw_encode(indices: bytes, min_code_size: int) -> bytes:
    clear = 1 << min_code_size
    end = clear + 1
    out = bytearray()
    acc = 0
    acc_bits = 0
    code_size = min_code_size + 1

    def emit(code: int) -> None:
        nonlocal acc, acc_bits
        acc |= code << acc_bits
        acc_bits += code_size
        while acc_bits >= 8:
            out.append(acc & 0xFF)
            acc >>= 8
            acc_bits -= 8

    table: Dict[Tuple[int, int], int] = {}
    next_code = end + 1
    emit(clear)
    if not indices:
        emit(end)
        if acc_bits:
            out.append(acc & 0xFF)
        return bytes(out)
    prefix = indices[0]
    for value in indices[1:]:
        key = (prefix, value)
        code = table.get(key)
        if code is not None:
            prefix = code
            continue
        emit(prefix)
        if next_code < 4096:
            table[key] = next_code
            next_code += 1
            if next_code > (1 << code_size) and code_size < 12:
                code_size += 1
        else:
            emit(clear)
            table.clear()
            next_code = end + 1
            code_size = min_code_size + 1
        prefix = value
    emit(prefix)
    emit(end)
    if acc_bits:
        out.append(acc & 0xFF)
    return bytes(out)


def encode_indexed(width: int, height: int, palette: bytes, indices: bytes) -> bytes:
    count = max(2, len(palette) // 3)
    bits = max(1, (count - 1).bit_length())
    table_size = 1 << bits
    palette = palette + bytes(3 * table_size - len(palette))
    min_code_size = max(2, bits)
    data = _lzw_encode(indices, min_code_size)
    blocks = b"".join(bytes((len(data[i:i + 255]),)) + data[i:i + 255] for i in range(0, len(data), 255))
    screen = struct.pack("<HHBBB", width, height, 0x80 | 0x70 | (bits - 1), 0, 0)
    image = b"," + struct.pack("<HHHHB", 0, 0, width, height, 0)
    return b"GIF89a" + screen + palette + image + bytes((min_code_size,)) + blocks + b"\x00;"


def encode_gif(raster: Raster) -> bytes:
    palette, indices = quantize(raster)
    return encode_indexed(raster.width, raster.height, palette, indices)


def read_size(data: bytes):
    if data[:6] not in (b"GIF87a", b"GIF89a"):
        return None
    return struct.unpack("<HH", data[6:10])


# ---------------------------------------------------------------- 読み込み（1 枚目だけ）

def _lzw_decode(data: bytes, min_code_size: int, count: int) -> bytes:
    clear = 1 << min_code_size
    end = clear + 1
    code_size = min_code_size + 1
    table: List[bytes] = [bytes((i,)) for i in range(clear)] + [b"", b""]
    out = bytearray()
    previous = None
    acc = 0
    acc_bits = 0
    pos = 0
    while len(out) < count:
        while acc_bits < code_size:
            if pos >= len(data):
                return bytes(out[:count]) + bytes(max(0, count - len(out)))
            acc |= data[pos] << acc_bits
            acc_bits += 8
            pos += 1
        code = acc & ((1 << code_size) - 1)
        acc >>= code_size
        acc_bits -= code_size
        if code == clear:
            table = table[:clear + 2]
            code_size = min_code_size + 1
            previous = None
            continue
        if code == end:
            break
        if code < len(table):
            entry = table[code]
            if previous is not None:
                table.append(previous + entry[:1])
        elif code == len(table) and previous is not None:
            entry = previous + previous[:1]
            table.append(entry)
        else:
            raise DecodeError("GIF の画像データが壊れています")
        out += entry
        previous = entry
        if len(table) == (1 << code_size) and code_size < 12:
            code_size += 1
    return bytes(out[:count]) + bytes(max(0, count - len(out)))


def decode_gif(data: bytes) -> Raster:
    if data[:6] not in (b"GIF87a", b"GIF89a"):
        raise DecodeError("GIF ではありません")
    try:
        width, height, flags, _bg, _ = struct.unpack("<HHBBB", data[6:13])
        check_size(width, height)
        pos = 13
        global_palette = b""
        if flags & 0x80:
            size = 3 * (1 << ((flags & 7) + 1))
            global_palette = data[pos:pos + size]
            pos += size
        transparent = None
        while pos < len(data):
            marker = data[pos]
            if marker == 0x21:  # 拡張
                label = data[pos + 1]
                pos += 2
                if label == 0xF9 and data[pos] >= 4 and data[pos + 1] & 1:
                    transparent = data[pos + 4]
                while data[pos]:
                    pos += data[pos] + 1
                pos += 1
            elif marker == 0x2C:  # 画像
                left, top, w, h, iflags = struct.unpack("<HHHHB", data[pos + 1:pos + 10])
                pos += 10
                palette = global_palette
                if iflags & 0x80:
                    size = 3 * (1 << ((iflags & 7) + 1))
                    palette = data[pos:pos + size]
                    pos += size
                min_code_size = data[pos]
                pos += 1
                chunks = bytearray()
                while data[pos]:
                    chunks += data[pos + 1:pos + 1 + data[pos]]
                    pos += data[pos] + 1
                indices = _lzw_decode(bytes(chunks), min_code_size, w * h)
                if iflags & 0x40:
                    indices = _deinterlace(indices, w, h)
                return _compose(width, height, left, top, w, h, indices, palette, transparent)
            elif marker == 0x3B:
                break
            else:
                raise DecodeError("GIF の構造が不正です")
    except (IndexError, struct.error):
        raise DecodeError("GIF が途中で終わっています")
    raise DecodeError("GIF に画像がありません")


def _deinterlace(indices: bytes, w: int, h: int) -> bytes:
    rows = [indices[i * w:(i + 1) * w] for i in range(h)]
    order = list(range(0, h, 8)) + list(range(4, h, 8)) + list(range(2, h, 4)) + list(range(1, h, 2))
    out = [b""] * h
    for src, dst in enumerate(order):
        out[dst] = rows[src]
    return b"".join(out)


def _compose(width, height, left, top, w, h, indices, palette, transparent) -> Raster:
    lut = []
    for i in range(256):
        rgb = palette[i * 3:i * 3 + 3] if i * 3 + 3 <= len(palette) else b"\x00\x00\x00"
        lut.append(rgb + (b"\x00" if i == transparent else b"\xff"))
    canvas = bytearray(width * height * 4)  # 画像の外は透明
    for y in range(h):
        if top + y >= height:
            break
        row = b"".join(lut[v] for v in indices[y * w:(y + 1) * w])
        visible = max(0, min(w, width - left))
        start = ((top + y) * width + left) * 4
        canvas[start:start + visible * 4] = row[:visible * 4]
    return from_rgba(width, height, bytes(canvas))
