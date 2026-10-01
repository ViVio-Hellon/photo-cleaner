"""形式共通の小さな部品（ランダムアクセス読み込み・メタデータ領域）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import BinaryIO, List, Optional, Tuple, Union

from core.errors import CorruptImageError

Extent = Tuple[int, int]  # (ファイル先頭からの位置, 長さ)


class ByteSource:
    """ファイルまたはメモリ上のバイト列を、位置指定で読み込むための共通窓口。"""

    size: int = 0

    def read(self, offset: int, length: int) -> bytes:
        raise NotImplementedError

    def _check(self, offset: int, length: int) -> None:
        if offset < 0 or length < 0 or offset + length > self.size:
            raise CorruptImageError("ファイルが途中で終わっています（構造が壊れている可能性があります）")


class BytesSource(ByteSource):
    def __init__(self, data: Union[bytes, bytearray, memoryview]):
        self._data = data
        self.size = len(data)

    def read(self, offset: int, length: int) -> bytes:
        self._check(offset, length)
        return bytes(self._data[offset:offset + length])


class FileSource(ByteSource):
    """必要な部分だけをシークして読む（大量の写真を速く解析するため）。"""

    def __init__(self, fileobj: BinaryIO, size: int):
        self._f = fileobj
        self.size = size

    def read(self, offset: int, length: int) -> bytes:
        self._check(offset, length)
        self._f.seek(offset)
        data = self._f.read(length)
        if len(data) != length:
            raise CorruptImageError("ファイルを最後まで読み込めませんでした")
        return data


@dataclass
class Region:
    """ファイル内のメタデータ領域（EXIF または XMP）。

    extents を連結したデータのうち、先頭 skip バイトを除いた部分が本体。
    （HEIC の Exif アイテムは先頭に 4 バイトのヘッダーがあるため）
    skip が None の場合は、本体の位置を特定できなかったことを表す。
    """

    kind: str  # "exif" | "xmp"
    extents: List[Extent]
    label: str = ""
    skip: Optional[int] = 0

    @property
    def total_length(self) -> int:
        return sum(length for _, length in self.extents)

    def read_from(self, src: ByteSource) -> bytes:
        return b"".join(src.read(off, length) for off, length in self.extents)

    def read_bytes(self, data: Union[bytes, bytearray]) -> bytes:
        return b"".join(bytes(data[off:off + length]) for off, length in self.extents)

    def write_bytes(self, buf: bytearray, new_data: bytes) -> None:
        """同じ長さのデータを extents に書き戻す（長さが違えば例外）。"""
        if len(new_data) != self.total_length:
            raise AssertionError("メタデータ領域の長さが変わっています（内部エラー）")
        pos = 0
        for off, length in self.extents:
            buf[off:off + length] = new_data[pos:pos + length]
            pos += length


@dataclass
class Layout:
    """1 ファイル分の構造解析結果。"""

    format: str
    width: Optional[int] = None
    height: Optional[int] = None
    rotation: int = 0  # HEIF の irot（反時計回りに 90 度 × この数。画像の向きの補正に使う）
    regions: List[Region] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    # 中身を確認できなかったメタデータ（あれば「GPS を消した」と言い切れないので処理しない）
    unchecked: List[str] = field(default_factory=list)


def check_extents(extents: List[Extent], size: int) -> None:
    for off, length in extents:
        if off < 0 or length < 0 or off + length > size:
            raise CorruptImageError("メタデータの位置情報がファイルの範囲外を指しています")
