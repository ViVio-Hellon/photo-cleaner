"""TIFF/EXIF 構造の解析と書き換え。

JPEG・HEIC・PNG の EXIF はどれも TIFF 形式で格納されている。
ここでは TIFF 部分だけを受け取り、長さを変えずに書き換える。

GPS の削除:
    IFD0 から GPS IFD へのポインタ（タグ 0x8825）を取り除き、
    GPS IFD 本体とその値データをゼロで塗りつぶす。
EXIF の全削除:
    向き（Orientation）だけを持つ最小の TIFF に置き換え、残りをゼロで埋める。
    向きを残すのは、写真が横倒しで表示されるのを防ぐため。
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from core.errors import CorruptImageError, MetadataWriteError

TAG_ORIENTATION = 0x0112
TAG_EXIF_IFD = 0x8769
TAG_GPS_IFD = 0x8825
TAG_INTEROP_IFD = 0xA005

# TIFF の型番号 → 1 要素あたりのバイト数
TYPE_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8, 13: 4}

MAX_ENTRIES = 2000
MAX_IFDS = 16

HEADER_BE = b"MM\x00\x2a"
HEADER_LE = b"II\x2a\x00"


def is_tiff_header(data: bytes) -> bool:
    return data[:4] in (HEADER_BE, HEADER_LE)


@dataclass
class Entry:
    tag: int
    type: int
    count: int
    pos: int  # このエントリ（12 バイト）の開始位置

    @property
    def value_field(self) -> int:
        return self.pos + 8


@dataclass
class ExifSummary:
    byte_order: str
    orientation: Optional[int] = None
    gps_pointer: bool = False
    gps_tags: List[int] = field(default_factory=list)
    other_tag_count: int = 0  # 向き・ポインタ以外のタグ数（EXIF 全削除の判定に使う）
    ifd_count: int = 0
    warnings: List[str] = field(default_factory=list)

    @property
    def has_gps(self) -> bool:
        return bool(self.gps_tags)


class _Tiff:
    def __init__(self, buf):
        if len(buf) < 8:
            raise CorruptImageError("EXIF 情報が短すぎます")
        head = bytes(buf[:4])
        if head == HEADER_BE:
            self.e = ">"
        elif head == HEADER_LE:
            self.e = "<"
        else:
            raise CorruptImageError("EXIF 情報の形式が不正です")
        self.buf = buf

    # --- 低レベル読み書き ---
    def _check(self, off: int, n: int) -> None:
        if off < 0 or off + n > len(self.buf):
            raise CorruptImageError("EXIF 情報が範囲外を参照しています")

    def u16(self, off: int) -> int:
        self._check(off, 2)
        return struct.unpack_from(self.e + "H", self.buf, off)[0]

    def u32(self, off: int) -> int:
        self._check(off, 4)
        return struct.unpack_from(self.e + "I", self.buf, off)[0]

    def put_u16(self, off: int, value: int) -> None:
        self._check(off, 2)
        struct.pack_into(self.e + "H", self.buf, off, value)

    def zero(self, off: int, n: int) -> None:
        self._check(off, n)
        self.buf[off:off + n] = bytes(n)

    # --- IFD ---
    def entries(self, ifd_off: int) -> List[Entry]:
        if ifd_off < 8:
            raise CorruptImageError("EXIF の IFD 位置が不正です")
        n = self.u16(ifd_off)
        if n > MAX_ENTRIES:
            raise CorruptImageError("EXIF の項目数が異常です")
        self._check(ifd_off + 2, 12 * n)
        result = []
        for i in range(n):
            pos = ifd_off + 2 + 12 * i
            tag, typ = struct.unpack_from(self.e + "HH", self.buf, pos)
            count = struct.unpack_from(self.e + "I", self.buf, pos + 4)[0]
            result.append(Entry(tag, typ, count, pos))
        return result

    def next_ifd(self, ifd_off: int) -> int:
        n = self.u16(ifd_off)
        pos = ifd_off + 2 + 12 * n
        if pos + 4 > len(self.buf):
            return 0  # 次 IFD 欄が省略されているファイルもある
        return self.u32(pos)

    def ifd_chain(self) -> List[int]:
        chain: List[int] = []
        off = self.u32(4)
        while off and len(chain) < MAX_IFDS:
            if off in chain:
                break
            self.entries(off)  # 構造チェック
            chain.append(off)
            off = self.next_ifd(off)
        if not chain:
            raise CorruptImageError("EXIF に IFD がありません")
        return chain

    def value_size(self, entry: Entry) -> Optional[int]:
        size = TYPE_SIZES.get(entry.type)
        return None if size is None else size * entry.count

    def ifd_end(self, ifd_off: int) -> int:
        n = self.u16(ifd_off)
        return min(ifd_off + 2 + 12 * n + 4, len(self.buf))


def summarize(buf) -> ExifSummary:
    """TIFF 部分を解析して、GPS の有無・向き・タグ数を返す。"""
    t = _Tiff(buf)
    summary = ExifSummary(byte_order=t.e)
    chain = t.ifd_chain()
    summary.ifd_count = len(chain)
    for index, ifd in enumerate(chain):
        for entry in t.entries(ifd):
            if entry.tag == TAG_GPS_IFD:
                summary.gps_pointer = True
                try:
                    gps_entries = t.entries(t.u32(entry.value_field))
                    summary.gps_tags.extend(e.tag for e in gps_entries)
                except CorruptImageError:
                    summary.warnings.append("GPS 情報の構造が壊れています")
                    summary.gps_tags.append(-1)  # 壊れていても「GPS あり」として扱う
            elif entry.tag == TAG_EXIF_IFD:
                try:
                    sub = t.entries(t.u32(entry.value_field))
                    summary.other_tag_count += sum(1 for e in sub if e.tag != TAG_INTEROP_IFD)
                except CorruptImageError:
                    summary.warnings.append("EXIF 詳細情報の構造が壊れています")
                    summary.other_tag_count += 1
            elif entry.tag == TAG_ORIENTATION and index == 0:
                if entry.type == 3 and entry.count == 1:
                    summary.orientation = t.u16(entry.value_field)
                elif entry.type == 4 and entry.count == 1:
                    summary.orientation = t.u32(entry.value_field)
            else:
                summary.other_tag_count += 1
    return summary


TAG_THUMB_OFFSET = 0x0201
TAG_THUMB_LENGTH = 0x0202
TAG_STRIP_OFFSETS = 0x0111
TAG_STRIP_COUNTS = 0x0117

Range = Tuple[int, int]  # (開始, 終了) ※終了は含まない


def _entry_data_range(t: _Tiff, entry: Entry) -> Optional[Range]:
    """IFD の外に置かれた値の範囲（4 バイト以下で IFD 内に収まる値なら None）。"""
    size = t.value_size(entry)
    if size is None or size <= 4:
        return None
    start = t.u32(entry.value_field)
    return (start, start + size)


def _values(t: _Tiff, entry: Entry) -> List[int]:
    """SHORT / LONG の値の並び（サムネイルの位置を調べるため）。"""
    size = {3: 2, 4: 4}.get(entry.type)
    if size is None or entry.count == 0 or entry.count > 4096:
        return []
    fmt = t.e + ("H" if size == 2 else "I") * entry.count
    pos = entry.value_field if size * entry.count <= 4 else t.u32(entry.value_field)
    t._check(pos, size * entry.count)
    return list(struct.unpack_from(fmt, t.buf, pos))


def _protected_ranges(t: _Tiff) -> List[Range]:
    """GPS 以外の EXIF が使っている範囲（IFD 本体・値・サムネイル）。

    GPS の値がこれらと重なっている（同じ場所を共有している）壊れ方のファイルでは、
    重なる部分を塗りつぶさない。そうしないと GPS 以外の情報まで壊してしまう。
    """
    ranges: List[Range] = [(0, 8)]
    pending = list(t.ifd_chain())
    visited = set()
    while pending:
        ifd = pending.pop()
        if ifd in visited:
            continue
        visited.add(ifd)
        try:
            entries = t.entries(ifd)
        except CorruptImageError:
            continue
        ranges.append((ifd, t.ifd_end(ifd)))
        thumb: dict = {}
        for entry in entries:
            if entry.tag == TAG_GPS_IFD:
                continue
            try:
                data = _entry_data_range(t, entry)
                if data is not None:
                    ranges.append(data)
                if entry.tag in (TAG_EXIF_IFD, TAG_INTEROP_IFD):
                    pending.append(t.u32(entry.value_field))
                elif entry.tag in (TAG_THUMB_OFFSET, TAG_THUMB_LENGTH, TAG_STRIP_OFFSETS, TAG_STRIP_COUNTS):
                    thumb[entry.tag] = _values(t, entry)
            except CorruptImageError:
                continue
        pairs = [(TAG_THUMB_OFFSET, TAG_THUMB_LENGTH), (TAG_STRIP_OFFSETS, TAG_STRIP_COUNTS)]
        for off_tag, len_tag in pairs:
            for start, length in zip(thumb.get(off_tag, []), thumb.get(len_tag, [])):
                ranges.append((start, start + length))
    return ranges


def _overlaps(start: int, end: int, ranges: List[Range]) -> bool:
    return any(start < r_end and r_start < end for r_start, r_end in ranges)


def _wipe_ifd(t: _Tiff, ifd_off: int, protected: List[Range]) -> None:
    """GPS IFD 本体と、IFD 外に置かれた GPS の値をゼロで塗りつぶす。

    GPS 以外の情報と場所を共有している部分は塗りつぶさない（ポインタ削除だけで GPS は読めなくなる）。
    """
    try:
        entries = t.entries(ifd_off)
    except CorruptImageError:
        return  # 位置が壊れている GPS IFD は、ポインタ削除だけ行う
    for entry in entries:
        data = _entry_data_range(t, entry)
        if data is not None and data[0] >= 8 and data[1] <= len(t.buf) and not _overlaps(*data, protected):
            t.zero(data[0], data[1] - data[0])
    end = t.ifd_end(ifd_off)
    if not _overlaps(ifd_off, end, protected):
        t.zero(ifd_off, end - ifd_off)


def _delete_entry(t: _Tiff, ifd_off: int, index: int) -> None:
    """IFD からエントリを 1 つ取り除き、後ろを詰める（IFD の長さは変えない）。"""
    n = t.u16(ifd_off)
    start = ifd_off + 2
    tail_end = min(start + 12 * n + 4, len(t.buf))  # 次 IFD 欄まで含めて詰める
    src = start + 12 * (index + 1)
    dst = start + 12 * index
    t.buf[dst:tail_end - 12] = t.buf[src:tail_end]
    t.zero(tail_end - 12, 12)
    t.put_u16(ifd_off, n - 1)


def remove_gps(buf: bytearray) -> bool:
    """GPS 情報を削除する（同じ長さのまま）。削除した場合 True。"""
    t = _Tiff(buf)
    changed = False
    protected = _protected_ranges(t)
    for ifd in t.ifd_chain():
        while True:
            entries = t.entries(ifd)
            hit = next((i for i, e in enumerate(entries) if e.tag == TAG_GPS_IFD), None)
            if hit is None:
                break
            gps_off = t.u32(entries[hit].value_field)
            if gps_off >= 8:
                _wipe_ifd(t, gps_off, protected)
            _delete_entry(t, ifd, hit)
            changed = True
    return changed


def fingerprint(buf) -> tuple:
    """GPS 以外の EXIF の中身を、値のバイト列まで含めて並べたもの（書き換え前後の比較用）。

    GPS 削除のあとでこれが変わっていれば、GPS 以外の情報を傷つけたことになる。
    """
    t = _Tiff(buf)
    items = []
    pending = [("IFD%d" % i, ifd) for i, ifd in enumerate(t.ifd_chain())]
    visited = set()
    while pending:
        name, ifd = pending.pop(0)
        if ifd in visited:
            continue
        visited.add(ifd)
        try:
            entries = t.entries(ifd)
        except CorruptImageError:
            items.append((name, "broken"))
            continue
        thumb: dict = {}
        for entry in entries:
            if entry.tag == TAG_GPS_IFD:
                continue
            try:
                data = _entry_data_range(t, entry)
                raw = bytes(t.buf[data[0]:data[1]]) if data else bytes(t.buf[entry.value_field:entry.value_field + 4])
                items.append((name, entry.tag, entry.type, entry.count, raw))
                if entry.tag == TAG_EXIF_IFD:
                    pending.append(("Exif", t.u32(entry.value_field)))
                elif entry.tag == TAG_INTEROP_IFD:
                    pending.append(("Interop", t.u32(entry.value_field)))
                elif entry.tag in (TAG_THUMB_OFFSET, TAG_THUMB_LENGTH):
                    thumb[entry.tag] = _values(t, entry)
            except CorruptImageError:
                items.append((name, entry.tag, "broken"))
        for start, length in zip(thumb.get(TAG_THUMB_OFFSET, []), thumb.get(TAG_THUMB_LENGTH, [])):
            items.append((name, "thumbnail", bytes(t.buf[start:start + length])))
    return tuple(items)


def build_minimal(byte_order: str, orientation: int = 1) -> bytes:
    """向き（Orientation）だけを持つ最小の TIFF を作る。"""
    e = byte_order
    header = (HEADER_BE if e == ">" else HEADER_LE) + struct.pack(e + "I", 8)
    ifd = (
        struct.pack(e + "H", 1)
        + struct.pack(e + "HHI", TAG_ORIENTATION, 3, 1)
        + struct.pack(e + "H", orientation)
        + b"\x00\x00"
        + struct.pack(e + "I", 0)
    )
    return header + ifd


TAG_DATETIME = 0x0132
TAG_DATETIME_ORIGINAL = 0x9003


def _ascii_value(t: _Tiff, entry: Entry) -> Optional[str]:
    if entry.type != 2 or not 0 < entry.count <= 64:
        return None
    pos = entry.value_field if entry.count <= 4 else t.u32(entry.value_field)
    t._check(pos, entry.count)
    return bytes(t.buf[pos:pos + entry.count]).split(b"\x00", 1)[0].decode("ascii", "replace").strip() or None


def read_datetime(buf) -> Optional[str]:
    """撮影日時（DateTimeOriginal、無ければ DateTime）。「2024:07:01 09:30:00」の形。読めなければ None。"""
    try:
        t = _Tiff(buf)
        ifd0 = t.entries(t.u32(4))
        fallback = None
        for entry in ifd0:
            if entry.tag == TAG_EXIF_IFD:
                for sub in t.entries(t.u32(entry.value_field)):
                    if sub.tag == TAG_DATETIME_ORIGINAL:
                        value = _ascii_value(t, sub)
                        if value and value[:4].isdigit() and not value.startswith("0000"):
                            return value
            elif entry.tag == TAG_DATETIME:
                fallback = _ascii_value(t, entry)
        if fallback and fallback[:4].isdigit() and not fallback.startswith("0000"):
            return fallback
    except (CorruptImageError, struct.error):
        return None
    return None


def keepable_orientation(value: Optional[int]) -> int:
    return value if value is not None and 1 <= value <= 8 else 1


def read_orientation(buf) -> Optional[int]:
    try:
        return summarize(buf).orientation
    except CorruptImageError:
        return None


def minimize(buf: bytearray) -> None:
    """EXIF を向きだけの最小構成に置き換え、残りをゼロで埋める（同じ長さのまま）。"""
    try:
        byte_order = _Tiff(buf).e
    except CorruptImageError:
        byte_order = ">"
    new = build_minimal(byte_order, keepable_orientation(read_orientation(buf)))
    if len(new) > len(buf):
        raise MetadataWriteError("EXIF の領域が小さすぎて書き換えられません")
    buf[:] = new + bytes(len(buf) - len(new))
