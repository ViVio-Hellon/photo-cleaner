"""JPEG のセグメント解析。

画像データ（SOS 以降）には触れず、APP1（EXIF / XMP）の位置だけを調べる。
iPhone の HDR 写真のように MPF（複数画像）で後ろに埋め込まれた画像
（ゲインマップなど）も、同じようにメタデータの位置を調べる。
"""

from __future__ import annotations

import struct
from typing import List, Optional, Tuple

from core.errors import CorruptImageError
from core.formats import exif as exif_mod
from core.formats.base import ByteSource, Layout, Region

EXIF_ID = b"Exif\x00"  # 6 バイト目は通常 0x00（まれに 0xFF）
XMP_ID = b"http://ns.adobe.com/xap/1.0/\x00"
MPF_ID = b"MPF\x00"
PHOTOSHOP_ID = b"Photoshop 3.0\x00"

SOF_MARKERS = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
TAG_MP_ENTRY = 0xB002


def is_jpeg(head: bytes) -> bool:
    return head[:3] == b"\xff\xd8\xff"


def parse(src: ByteSource) -> Layout:
    layout, mpf = _parse_one(src, 0, src.size, label="")
    if mpf is not None:
        try:
            embedded = _mpf_images(src, *mpf)
        except CorruptImageError as exc:
            layout.warnings.append(f"埋め込み画像の一覧（MPF）を読み取れませんでした: {exc}")
            embedded = []
        for number, (offset, size) in enumerate(embedded, start=2):
            try:
                sub, _ = _parse_one(src, offset, offset + size, label=f"埋め込み画像{number}の")
            except CorruptImageError as exc:
                layout.warnings.append(f"埋め込み画像{number}を解析できませんでした: {exc}")
                continue
            layout.regions.extend(sub.regions)
    return layout


def _parse_one(src: ByteSource, start: int, end: int, label: str) -> Tuple[Layout, Optional[Tuple[int, int]]]:
    if src.read(start, 2) != b"\xff\xd8":
        raise CorruptImageError("JPEG の先頭が不正です")
    layout = Layout("jpeg")
    mpf: Optional[Tuple[int, int]] = None
    pos = start + 2
    while True:
        if pos + 2 > end:
            raise CorruptImageError("JPEG が途中で終わっています")
        if src.read(pos, 1) != b"\xff":
            raise CorruptImageError("JPEG のマーカーが不正です")
        while src.read(pos + 1, 1) == b"\xff":  # 埋め草の 0xFF を読み飛ばす
            pos += 1
            if pos + 2 > end:
                raise CorruptImageError("JPEG が途中で終わっています")
        marker = src.read(pos + 1, 1)[0]
        if marker in (0xDA, 0xD9):  # SOS（画像データ開始）/ EOI
            break
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:
            pos += 2
            continue
        if marker in (0x00, 0xD8):
            raise CorruptImageError("JPEG のマーカーが不正です")
        seg_len = struct.unpack(">H", src.read(pos + 2, 2))[0]
        if seg_len < 2 or pos + 2 + seg_len > end:
            raise CorruptImageError("JPEG のセグメント長が不正です")
        p_start, p_end = pos + 4, pos + 2 + seg_len
        p_len = p_end - p_start
        if marker == 0xE1:
            head = src.read(p_start, min(len(XMP_ID), p_len))
            if head.startswith(EXIF_ID) and p_len >= 6 + 8:
                layout.regions.append(Region("exif", [(p_start + 6, p_len - 6)], label=f"{label}EXIF"))
            elif head == XMP_ID:
                layout.regions.append(
                    Region("xmp", [(p_start + len(XMP_ID), p_len - len(XMP_ID))], label=f"{label}XMP"))
        elif marker == 0xFE or (marker == 0xED and src.read(p_start, min(14, p_len)) == PHOTOSHOP_ID):
            # コメント（COM）と Photoshop / IPTC 情報（APP13）。EXIF 全削除のときに空白化する
            layout.regions.append(Region("comment", [(pos, 2 + seg_len)], label=f"{label}コメント・IPTC"))
        elif marker == 0xE2 and not label and mpf is None and p_len > 4 + 8:
            if src.read(p_start, 4) == MPF_ID:
                mpf = (p_start + 4, p_len - 4)
        elif marker in SOF_MARKERS and layout.width is None and p_len >= 5:
            sof = src.read(p_start, 5)
            layout.height, layout.width = struct.unpack(">HH", sof[1:5])
        pos = p_end
    return layout, mpf


def _mpf_images(src: ByteSource, mp_start: int, mp_len: int) -> List[Tuple[int, int]]:
    """MPF の一覧から、2 枚目以降の画像の（ファイル内位置, 長さ）を返す。"""
    data = src.read(mp_start, mp_len)
    if not exif_mod.is_tiff_header(data):
        return []
    e = ">" if data[:2] == b"MM" else "<"
    try:
        ifd = struct.unpack_from(e + "I", data, 4)[0]
        count = struct.unpack_from(e + "H", data, ifd)[0]
        images: List[Tuple[int, int]] = []
        for i in range(count):
            pos = ifd + 2 + 12 * i
            tag, typ, n = struct.unpack_from(e + "HHI", data, pos)
            if tag != TAG_MP_ENTRY or n < 16:
                continue
            value_off = struct.unpack_from(e + "I", data, pos + 8)[0]
            for k in range(n // 16):
                _attr, size, offset = struct.unpack_from(e + "III", data, value_off + 16 * k)
                if offset == 0:
                    continue  # 1 枚目（この JPEG 自身）
                absolute = mp_start + offset
                if size > 0 and absolute + size <= src.size:
                    images.append((absolute, size))
        return images
    except struct.error:
        raise CorruptImageError("MPF の構造が壊れています")
