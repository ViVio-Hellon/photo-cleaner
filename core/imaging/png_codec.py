"""PNG の読み込み・書き出し（標準ライブラリの zlib だけで行う）。

Windows では Windows の機能で読み書きするため、ここは主に Windows 以外の環境
（開発・テスト）と、Windows の機能が使えないときのために使う。
"""

from __future__ import annotations

import struct
import zlib
from typing import List

from core.imaging.errors import CodecUnavailableError, DecodeError
from core.imaging.raster import Raster, add_bytes, check_size, from_rgb, from_rgba, sub_bytes, to_rgb, to_rgba

SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)


def encode_png(raster: Raster, level: int = 6) -> bytes:
    """透明度が無ければ RGB、あれば RGBA で書き出す。行ごとに「上の行との差」で圧縮する。"""
    opaque = raster.is_opaque()
    pixels = to_rgb(raster) if opaque else to_rgba(raster)
    channels = 3 if opaque else 4
    stride = raster.width * channels
    residual = sub_bytes(pixels, bytes(stride) + pixels[:-stride])  # 「上」フィルタ（1 行目は上が 0）
    rows = bytearray((stride + 1) * raster.height)
    for y in range(raster.height):
        p = y * (stride + 1)
        rows[p] = 2
        rows[p + 1:p + 1 + stride] = residual[y * stride:(y + 1) * stride]
    header = struct.pack(">IIBBBBB", raster.width, raster.height, 8, 2 if opaque else 6, 0, 0, 0)
    return (SIGNATURE + _chunk(b"IHDR", header) + _chunk(b"sRGB", b"\x00")
            + _chunk(b"IDAT", zlib.compress(bytes(rows), level)) + _chunk(b"IEND", b""))


def read_size(data: bytes):
    if data[:8] != SIGNATURE or data[12:16] != b"IHDR":
        return None
    return struct.unpack(">II", data[16:24])


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def _unfilter(raw: bytes, height: int, stride: int, bpp: int) -> bytes:
    out = bytearray(stride * height)
    previous = bytes(stride)
    pos = 0
    for y in range(height):
        kind = raw[pos]
        line = bytearray(raw[pos + 1:pos + 1 + stride])
        pos += stride + 1
        if len(line) != stride:
            raise DecodeError("PNG の画像データが途中で終わっています")
        if kind == 1:  # 左
            for i in range(bpp, stride):
                line[i] = (line[i] + line[i - bpp]) & 0xFF
        elif kind == 2:  # 上
            line = bytearray(add_bytes(bytes(line), previous))
        elif kind == 3:  # 平均
            for i in range(stride):
                left = line[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + ((left + previous[i]) >> 1)) & 0xFF
        elif kind == 4:  # Paeth
            for i in range(stride):
                left = line[i - bpp] if i >= bpp else 0
                upper_left = previous[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + _paeth(left, previous[i], upper_left)) & 0xFF
        elif kind != 0:
            raise DecodeError("PNG のフィルタの種類が不正です")
        out[y * stride:(y + 1) * stride] = line
        previous = bytes(line)
    return bytes(out)


def _unpack_bits(data: bytes, width: int, height: int, depth: int, stride: int) -> List[int]:
    """1・2・4 ビットの値を、1 画素 1 つの値の並びにする。"""
    values: List[int] = []
    per_byte = 8 // depth
    mask = (1 << depth) - 1
    table = [[(b >> (8 - depth * (k + 1))) & mask for k in range(per_byte)] for b in range(256)]
    for y in range(height):
        row: List[int] = []
        for b in data[y * stride:(y + 1) * stride]:
            row.extend(table[b])
        values.extend(row[:width])
    return values


def decode_png(data: bytes) -> Raster:
    if data[:8] != SIGNATURE:
        raise DecodeError("PNG ではありません")
    pos = 8
    idat = []
    palette = b""
    trns = b""
    header = None
    while pos + 8 <= len(data):
        length, kind = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + length]
        if len(body) != length:
            raise DecodeError("PNG が途中で終わっています")
        if kind == b"IHDR":
            header = struct.unpack(">IIBBBBB", body[:13])
        elif kind == b"PLTE":
            palette = body
        elif kind == b"tRNS":
            trns = body
        elif kind == b"IDAT":
            idat.append(body)
        elif kind == b"IEND":
            break
        pos += 12 + length
    if header is None:
        raise DecodeError("PNG の IHDR がありません")
    width, height, depth, color, _, _, interlace = header
    check_size(width, height)
    if interlace:
        raise CodecUnavailableError("インターレース PNG は、この環境では読み込めません（Windows では読み込めます）")
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color)
    if channels is None or depth not in (1, 2, 4, 8, 16):
        raise DecodeError("PNG の色の形式が不正です")
    try:
        raw = zlib.decompress(b"".join(idat))
    except zlib.error:
        raise DecodeError("PNG の画像データを展開できません")
    bits = channels * depth
    stride = (width * bits + 7) // 8
    pixels = _unfilter(raw, height, stride, max(1, bits // 8))
    if depth == 16:
        pixels = pixels[0::2]  # 上位 8 ビットだけを使う
        depth = 8
    n = width * height
    if color == 6:
        return from_rgba(width, height, pixels)
    if color == 2:
        r = from_rgb(width, height, pixels)
        if len(trns) >= 6 and depth == 8:  # 透明にする 1 色
            key = bytes((trns[1], trns[3], trns[5]))
            rgba = bytearray(to_rgba(r))
            for i in range(n):
                if pixels[i * 3:i * 3 + 3] == key:
                    rgba[i * 4 + 3] = 0
            return from_rgba(width, height, bytes(rgba))
        return r
    if color == 4:
        rgba = bytearray(n * 4)
        rgba[0::4] = rgba[1::4] = rgba[2::4] = pixels[0::2]
        rgba[3::4] = pixels[1::2]
        return from_rgba(width, height, bytes(rgba))
    values = list(pixels) if depth == 8 else _unpack_bits(pixels, width, height, depth, stride)
    if color == 0:
        scale = 255 // ((1 << depth) - 1)
        gray = bytes(v * scale for v in values)
        rgba = bytearray(b"\xff" * (n * 4))
        rgba[0::4] = rgba[1::4] = rgba[2::4] = gray
        return from_rgba(width, height, bytes(rgba))
    # 色番号（パレット）
    colors = [palette[i * 3:i * 3 + 3] + bytes([trns[i] if i < len(trns) else 255])
              for i in range(len(palette) // 3)]
    if not colors:
        raise DecodeError("PNG のパレットがありません")
    lut = [colors[i] if i < len(colors) else b"\x00\x00\x00\xff" for i in range(256)]
    return from_rgba(width, height, b"".join(lut[v] for v in values))
