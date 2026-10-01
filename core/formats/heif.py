"""HEIC / HEIF（ISOBMFF ボックス構造）の解析。

meta ボックスの中の
  iinf（アイテム一覧）… Exif アイテム・XMP アイテムを探す
  iloc（アイテムの位置）… それらがファイルのどこにあるかを調べる
  iprp（プロパティ）… 主画像の解像度（ispe）を調べる
を読み取る。書き換えは Exif / XMP アイテムの中身だけを同じ長さで行うため、
ボックス構造やオフセットは一切変わらない。
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Dict, Iterator, List, Optional, Tuple

from core.errors import CorruptImageError, UnsupportedFormatError
from core.formats import exif as exif_mod
from core.formats.base import ByteSource, Layout, Region, check_extents

HEIF_BRANDS = {
    b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"mif1", b"msf1",
    b"mif2", b"miaf", b"avif", b"avis",
}
MAX_META_SIZE = 64 * 1024 * 1024
MAX_ITEM_SIZE = 16 * 1024 * 1024


def is_heif(head: bytes) -> bool:
    if len(head) < 12 or head[4:8] != b"ftyp":
        return False
    size = struct.unpack(">I", head[:4])[0]
    brands = [head[8:12]]
    end = min(size, len(head))
    brands += [head[i:i + 4] for i in range(16, end - 3, 4)]
    return any(b in HEIF_BRANDS for b in brands)


@dataclass
class _Item:
    item_type: bytes = b""
    content_type: str = ""


@dataclass
class _Location:
    method: int
    base: int
    extents: List[Tuple[int, int]] = field(default_factory=list)


def _iter_boxes(data: bytes, start: int, end: int) -> Iterator[Tuple[bytes, int, int]]:
    """メモリ上のボックス列を (種類, 中身の開始位置, 終了位置) で返す。"""
    pos = start
    while pos + 8 <= end:
        size, box_type = struct.unpack_from(">I4s", data, pos)
        header = 8
        if size == 1:
            if pos + 16 > end:
                raise CorruptImageError("HEIF のボックス構造が壊れています")
            size = struct.unpack_from(">Q", data, pos + 8)[0]
            header = 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            raise CorruptImageError("HEIF のボックス長が不正です")
        yield box_type, pos + header, pos + size
        pos += size


def _top_level_boxes(src: ByteSource) -> Iterator[Tuple[bytes, int, int]]:
    pos = 0
    while pos + 8 <= src.size:
        size, box_type = struct.unpack(">I4s", src.read(pos, 8))
        header = 8
        if size == 1:
            size = struct.unpack(">Q", src.read(pos + 8, 8))[0]
            header = 16
        elif size == 0:
            size = src.size - pos
        if size < header or pos + size > src.size:
            raise CorruptImageError("HEIF のボックス長が不正です")
        yield box_type, pos + header, pos + size
        pos += size


def _read_uint(data: bytes, pos: int, size: int) -> Tuple[int, int]:
    if size == 0:
        return 0, pos
    if size not in (1, 2, 4, 8) or pos + size > len(data):
        raise CorruptImageError("HEIF の iloc が不正です")
    return int.from_bytes(data[pos:pos + size], "big"), pos + size


def _cstring(data: bytes, pos: int, end: int) -> Tuple[bytes, int]:
    zero = data.find(b"\x00", pos, end)
    if zero < 0:
        return data[pos:end], end
    return data[pos:zero], zero + 1


def _parse_iloc(data: bytes, start: int, end: int) -> Dict[int, _Location]:
    b = data[start:end]
    try:
        version = b[0]
        p = 4
        offset_size, length_size = b[p] >> 4, b[p] & 15
        base_offset_size = b[p + 1] >> 4
        index_size = (b[p + 1] & 15) if version in (1, 2) else 0
        p += 2
        if version < 2:
            count = struct.unpack_from(">H", b, p)[0]
            p += 2
        else:
            count = struct.unpack_from(">I", b, p)[0]
            p += 4
        result: Dict[int, _Location] = {}
        for _ in range(count):
            if version < 2:
                item_id = struct.unpack_from(">H", b, p)[0]
                p += 2
            else:
                item_id = struct.unpack_from(">I", b, p)[0]
                p += 4
            method = 0
            if version in (1, 2):
                method = struct.unpack_from(">H", b, p)[0] & 0x0F
                p += 2
            p += 2  # data_reference_index
            base, p = _read_uint(b, p, base_offset_size)
            extent_count = struct.unpack_from(">H", b, p)[0]
            p += 2
            loc = _Location(method, base)
            for _ in range(extent_count):
                if index_size:
                    _, p = _read_uint(b, p, index_size)
                off, p = _read_uint(b, p, offset_size)
                length, p = _read_uint(b, p, length_size)
                loc.extents.append((off, length))
            result[item_id] = loc
        return result
    except (IndexError, struct.error):
        raise CorruptImageError("HEIF の iloc が壊れています")


def _parse_iinf(data: bytes, start: int, end: int) -> Dict[int, _Item]:
    try:
        version = data[start]
        p = start + 4 + (2 if version == 0 else 4)
        items: Dict[int, _Item] = {}
        for box_type, c_start, c_end in _iter_boxes(data, p, end):
            if box_type != b"infe":
                continue
            v = data[c_start]
            q = c_start + 4
            if v < 2:
                continue  # 古い形式（Exif では使われない）
            if v == 2:
                item_id = struct.unpack_from(">H", data, q)[0]
                q += 2
            else:
                item_id = struct.unpack_from(">I", data, q)[0]
                q += 4
            q += 2  # item_protection_index
            item = _Item(item_type=data[q:q + 4])
            q += 4
            _name, q = _cstring(data, q, c_end)
            if item.item_type == b"mime":
                content_type, q = _cstring(data, q, c_end)
                item.content_type = content_type.decode("ascii", "replace").strip().lower()
            items[item_id] = item
        return items
    except (IndexError, struct.error):
        raise CorruptImageError("HEIF の iinf が壊れています")


def _parse_dimensions(data: bytes, start: int, end: int,
                      primary: Optional[int]) -> Tuple[Optional[int], Optional[int], int]:
    properties: List[Tuple[bytes, int, int]] = []
    associations: Dict[int, List[int]] = {}
    for box_type, c_start, c_end in _iter_boxes(data, start, end):
        if box_type == b"ipco":
            properties = list(_iter_boxes(data, c_start, c_end))
        elif box_type == b"ipma":
            version, flags = data[c_start], int.from_bytes(data[c_start + 1:c_start + 4], "big")
            p = c_start + 4
            count = struct.unpack_from(">I", data, p)[0]
            p += 4
            for _ in range(count):
                if version < 1:
                    item_id = struct.unpack_from(">H", data, p)[0]
                    p += 2
                else:
                    item_id = struct.unpack_from(">I", data, p)[0]
                    p += 4
                n = data[p]
                p += 1
                indexes = []
                for _ in range(n):
                    if flags & 1:
                        indexes.append(struct.unpack_from(">H", data, p)[0] & 0x7FFF)
                        p += 2
                    else:
                        indexes.append(data[p] & 0x7F)
                        p += 1
                associations[item_id] = indexes
    if primary is None:
        return None, None, 0
    size = (None, None)
    rotation = 0
    for index in associations.get(primary, []):
        if 1 <= index <= len(properties):
            box_type, c_start, c_end = properties[index - 1]
            if box_type == b"ispe" and c_end - c_start >= 12 and size == (None, None):
                size = struct.unpack_from(">II", data, c_start + 4)
            elif box_type == b"irot" and c_end > c_start:
                rotation = data[c_start] & 0x03  # 反時計回りに 90 度 × この数
    return size[0], size[1], rotation


def _exif_skip(data: bytes) -> Optional[int]:
    """Exif アイテムの中で TIFF ヘッダーが始まる位置を返す。"""
    if len(data) >= 4:
        candidate = 4 + struct.unpack(">I", data[:4])[0]
        if exif_mod.is_tiff_header(data[candidate:candidate + 4]):
            return candidate
    # 規格外の書き方をするソフトへの配慮（ヘッダー無しなど）
    for pos in range(0, min(len(data) - 3, 64)):
        if exif_mod.is_tiff_header(data[pos:pos + 4]):
            return pos
    return None


def parse(src: ByteSource) -> Layout:
    layout = Layout("heif")
    boxes = list(_top_level_boxes(src))
    if not boxes or boxes[0][0] != b"ftyp":
        raise CorruptImageError("HEIF の先頭（ftyp）がありません")
    meta = next((b for b in boxes if b[0] == b"meta"), None)
    if meta is None:
        if any(b[0] == b"moov" for b in boxes):
            raise UnsupportedFormatError("HEIF の連続画像（動画に近い形式）には対応していません")
        raise CorruptImageError("HEIF の meta ボックスがありません")
    _, m_start, m_end = meta
    if m_end - m_start > MAX_META_SIZE:
        raise UnsupportedFormatError("HEIF の meta ボックスが大きすぎます")
    data = src.read(m_start, m_end - m_start)
    child_start = 4  # meta は FullBox（version / flags の 4 バイト）
    if data[4:8] == b"hdlr":
        child_start = 0  # QuickTime 形式の meta（FullBox でない）

    items: Dict[int, _Item] = {}
    locations: Dict[int, _Location] = {}
    primary: Optional[int] = None
    idat: Optional[Tuple[int, int]] = None
    iprp: Optional[Tuple[int, int]] = None
    for box_type, c_start, c_end in _iter_boxes(data, child_start, len(data)):
        if box_type == b"iinf":
            items = _parse_iinf(data, c_start, c_end)
        elif box_type == b"iloc":
            locations = _parse_iloc(data, c_start, c_end)
        elif box_type == b"pitm":
            primary = (struct.unpack_from(">H", data, c_start + 4)[0] if data[c_start] == 0
                       else struct.unpack_from(">I", data, c_start + 4)[0])
        elif box_type == b"idat":
            idat = (m_start + c_start, c_end - c_start)
        elif box_type == b"iprp":
            iprp = (c_start, c_end)

    if iprp is not None:
        try:
            layout.width, layout.height, layout.rotation = _parse_dimensions(data, iprp[0], iprp[1], primary)
        except (IndexError, struct.error, CorruptImageError):
            layout.warnings.append("解像度を読み取れませんでした")

    for item_id in sorted(items):
        item = items[item_id]
        if item.item_type == b"Exif":
            kind = "exif"
        elif item.item_type == b"mime" and item.content_type.startswith("application/rdf+xml"):
            kind = "xmp"
        else:
            continue
        loc = locations.get(item_id)
        if loc is None:
            message = f"メタデータ（アイテム {item_id}）の位置が見つかりません"
            layout.warnings.append(message)
            layout.unchecked.append(message)
            continue
        extents = _absolute_extents(loc, idat, src.size)
        check_extents(extents, src.size)
        _check_placement(item_id, extents, boxes, idat, items, locations, src.size)
        region = Region(kind, extents, label=("EXIF" if kind == "exif" else "XMP"))
        if region.total_length > MAX_ITEM_SIZE:
            raise UnsupportedFormatError("HEIF のメタデータが大きすぎます")
        if kind == "exif":
            region.skip = _exif_skip(region.read_from(src))
        layout.regions.append(region)
    return layout


def _check_placement(item_id, extents, boxes, idat, items, locations, file_size) -> None:
    """メタデータの位置が、画像データやファイルの構造と重なっていないことを確かめる。

    壊れたファイルで位置情報がおかしいと、メタデータのつもりで画像データを
    書き換えてしまう。重なっていれば、そのファイルは処理しない。
    """
    containers = [(start, end) for box_type, start, end in boxes if box_type == b"mdat"]
    if idat is not None:
        containers.append((idat[0], idat[0] + idat[1]))
    for off, length in extents:
        if not any(c_start <= off and off + length <= c_end for c_start, c_end in containers):
            raise CorruptImageError("メタデータの位置が、データ格納領域の外（ファイルの構造部分）を指しています")
    for other_id, loc in locations.items():
        if other_id == item_id:
            continue
        try:
            others = _absolute_extents(loc, idat, file_size)
        except (CorruptImageError, UnsupportedFormatError):
            continue
        for off, length in extents:
            for o_off, o_len in others:
                if off < o_off + o_len and o_off < off + length:
                    raise CorruptImageError(f"メタデータの位置が、別のデータ（アイテム {other_id}）と重なっています")


def _absolute_extents(loc: _Location, idat: Optional[Tuple[int, int]], file_size: int) -> List[Tuple[int, int]]:
    if loc.method == 0:
        return [(loc.base + off, length if length else file_size - (loc.base + off))
                for off, length in loc.extents]
    if loc.method == 1:
        if idat is None:
            raise CorruptImageError("HEIF の idat ボックスがありません")
        idat_start, idat_len = idat
        return [(idat_start + loc.base + off, length if length else idat_len - (loc.base + off))
                for off, length in loc.extents]
    raise UnsupportedFormatError("この HEIF のメタデータ格納方式には対応していません")
