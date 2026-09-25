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
from typing import List, Optional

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


def _wipe_ifd(t: _Tiff, ifd_off: int) -> None:
    """IFD 本体と、IFD 外に置かれた値データをゼロで塗りつぶす。"""
    try:
        entries = t.entries(ifd_off)
    except CorruptImageError:
        return  # 位置が壊れている GPS IFD は、ポインタ削除だけ行う
    for entry in entries:
        size = t.value_size(entry)
        if size is not None and size > 4:
            data_off = t.u32(entry.value_field)
            if data_off >= 8 and data_off + size <= len(t.buf):
                t.zero(data_off, size)
    end = t.ifd_end(ifd_off)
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
    for ifd in t.ifd_chain():
        while True:
            entries = t.entries(ifd)
            hit = next((i for i, e in enumerate(entries) if e.tag == TAG_GPS_IFD), None)
            if hit is None:
                break
            gps_off = t.u32(entries[hit].value_field)
            if gps_off >= 8:
                _wipe_ifd(t, gps_off)
            _delete_entry(t, ifd, hit)
            changed = True
    return changed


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
