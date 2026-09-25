"""JPEG の APP13（Photoshop 情報）に含まれる IPTC の地名を空白にする。

IPTC は編集ソフトが書き込む情報で、iPhone の写真には通常含まれないが、
都市名・国名などの位置情報が入ることがあるため GPS 削除の対象にする。
"""

from __future__ import annotations

import struct
from typing import Iterator, Tuple

PHOTOSHOP_ID = b"Photoshop 3.0\x00"
RESOURCE_IPTC = 0x0404

# IPTC のレコード 2 のうち位置に関わる項目
#  90: 都市 / 92: 地区 / 95: 都道府県 / 100: 国コード / 101: 国名
LOCATION_DATASETS = {90, 92, 95, 100, 101}


def _iptc_blocks(segment: bytes) -> Iterator[Tuple[int, int]]:
    """APP13 セグメント内の IPTC データの（開始位置, 長さ）を返す。"""
    pos = segment.find(PHOTOSHOP_ID)
    if pos < 0:
        return
    pos += len(PHOTOSHOP_ID)
    while pos + 12 <= len(segment) and segment[pos:pos + 4] == b"8BIM":
        resource_id = struct.unpack_from(">H", segment, pos + 4)[0]
        name_len = segment[pos + 6]
        name_total = name_len + 1
        name_total += name_total % 2
        size_pos = pos + 6 + name_total
        if size_pos + 4 > len(segment):
            return
        size = struct.unpack_from(">I", segment, size_pos)[0]
        data_start = size_pos + 4
        if data_start + size > len(segment):
            return
        if resource_id == RESOURCE_IPTC:
            yield data_start, size
        pos = data_start + size + (size % 2)


def _location_values(segment: bytes) -> Iterator[Tuple[int, int]]:
    for start, size in _iptc_blocks(segment):
        pos, end = start, start + size
        while pos + 5 <= end and segment[pos] == 0x1C:
            record, dataset = segment[pos + 1], segment[pos + 2]
            length = struct.unpack_from(">H", segment, pos + 3)[0]
            if length & 0x8000:
                return  # 拡張長形式（非常にまれ）は扱わない
            value_start = pos + 5
            if value_start + length > end:
                return
            if record == 2 and dataset in LOCATION_DATASETS and length:
                yield value_start, length
            pos = value_start + length


def has_location(segment: bytes) -> bool:
    return any(segment[s:s + n].strip(b" \x00") for s, n in _location_values(segment))


def remove_location(segment: bytearray) -> int:
    """地名の値を同じ長さの空白で塗りつぶす。塗りつぶした項目数を返す。"""
    count = 0
    for start, length in list(_location_values(bytes(segment))):
        segment[start:start + length] = b" " * length
        count += 1
    return count
