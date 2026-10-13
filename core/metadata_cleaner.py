"""GPS 位置情報・EXIF 情報の確認と削除（形式ごとの処理の窓口）。

安全のための方針:
- 元ファイルは読むだけで、書き込まない（書き換えはメモリ上のコピーに対して行う）。
- JPEG / HEIC はファイル長を変えず、メタデータ領域の中だけを書き換える。
- 書き換え後に必ず検証する。
    1. メタデータ領域以外のバイトが 1 バイトも変わっていないこと（画像データは不変）
    2. もう一度解析して、GPS が残っていないこと
  検証に失敗した場合は例外を出し、「成功」として数えない。
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, List, Optional, Tuple, Union

from core.errors import (CorruptImageError, MetadataWriteError, UnsupportedFormatError,
                         VerificationError)
from core.formats import exif as exif_mod
from core.formats import heif, iptc, jpeg, png
from core.formats import xmp as xmp_mod
from core.formats.base import ByteSource, BytesSource, FileSource, Layout

FORMAT_NAMES = {"jpeg": "JPEG", "heif": "HEIC/HEIF", "png": "PNG"}
EXTENSION_FORMATS = {".jpg": "jpeg", ".jpeg": "jpeg", ".heic": "heif", ".heif": "heif", ".png": "png"}


@dataclass
class MetadataInfo:
    """1 枚の写真のメタデータの状態。"""

    format: str
    width: Optional[int] = None
    height: Optional[int] = None
    has_gps: bool = False
    gps_places: List[str] = field(default_factory=list)  # GPS が見つかった場所（EXIF / XMP など）
    gps_pointer: bool = False  # 空でも GPS 領域への参照が残っているか（検証用）
    has_exif: bool = False  # 向き以外の EXIF / XMP / テキスト情報があるか
    orientation: Optional[int] = None
    rotation: int = 0  # HEIF の irot（反時計回りに 90 度 × この数）
    taken: Optional[str] = None  # 撮影日時（EXIF の「2024:07:01 09:30:00」の形）
    other_tag_count: int = 0
    exif_fingerprints: List[tuple] = field(default_factory=list)  # GPS 以外の EXIF の中身（検証用）
    warnings: List[str] = field(default_factory=list)

    @property
    def pixels(self) -> int:
        return (self.width or 0) * (self.height or 0)

    @property
    def format_name(self) -> str:
        return FORMAT_NAMES.get(self.format, self.format)


@dataclass
class CleanResult:
    data: bytes
    changed: bool
    gps_removed: bool
    exif_removed: bool
    before: MetadataInfo
    after: MetadataInfo


def detect_format(head: bytes) -> Optional[str]:
    if jpeg.is_jpeg(head):
        return "jpeg"
    if png.is_png(head):
        return "png"
    if heif.is_heif(head):
        return "heif"
    return None


def _require_format(head: bytes) -> str:
    fmt = detect_format(head)
    if fmt is None:
        raise UnsupportedFormatError("対応していない形式です（中身が JPEG / HEIC / PNG ではありません）")
    return fmt


# --- 解析 ---

def _apply_exif(info: MetadataInfo, tiff: bytes, label: str, first_exif: bool) -> None:
    summary = exif_mod.summarize(tiff)
    info.exif_fingerprints.append(exif_mod.fingerprint(tiff))
    info.warnings.extend(summary.warnings)
    if summary.gps_pointer:
        info.gps_pointer = True
    if summary.has_gps:
        info.has_gps = True
        info.gps_places.append(label)
    if summary.other_tag_count or summary.has_gps:
        info.has_exif = True
    info.other_tag_count += summary.other_tag_count
    if first_exif and summary.orientation is not None:
        info.orientation = summary.orientation
    if info.taken is None:
        info.taken = exif_mod.read_datetime(tiff)


def _apply_xmp(info: MetadataInfo, body: bytes, label: str) -> None:
    if xmp_mod.has_gps(body):
        info.has_gps = True
        info.gps_places.append(label)
    if xmp_mod.has_personal(body):
        info.has_exif = True


def _collect(info: MetadataInfo, items: Iterable[Tuple[str, bytes, str]]) -> None:
    first_exif = True
    for kind, body, label in items:
        if kind == "exif":
            try:
                _apply_exif(info, body, label, first_exif)
            except CorruptImageError as exc:
                info.warnings.append(f"{label} を読み取れませんでした: {exc}")
            first_exif = False
        elif kind == "xmp":
            _apply_xmp(info, body, label)
        elif kind == "text":
            info.has_exif = True
        elif kind == "comment":
            if body[4:].strip(b" \x00\r\n\t"):
                info.has_exif = True
            if body[1:2] == b"\xed" and iptc.has_location(body):
                info.has_gps = True
                info.gps_places.append("IPTC（地名）")


def _parse_layout(fmt: str, src: ByteSource) -> Layout:
    return jpeg.parse(src) if fmt == "jpeg" else heif.parse(src)


def _region_items(layout: Layout, src: ByteSource):
    for region in layout.regions:
        if region.skip is None:
            yield "unreadable", b"", region.label
            continue
        yield region.kind, region.read_from(src)[region.skip:], region.label


_PARSE_ERRORS = (struct.error, IndexError, ValueError, OverflowError, zlib.error, UnicodeError)


def inspect_source(src: ByteSource) -> MetadataInfo:
    try:
        return _inspect_source(src)
    except _PARSE_ERRORS as exc:  # 想定外の壊れ方も「壊れた画像」として扱う
        raise CorruptImageError(f"構造を読み取れません（{exc.__class__.__name__}）")


def _inspect_source(src: ByteSource) -> MetadataInfo:
    fmt = _require_format(src.read(0, min(64, src.size)))
    info = MetadataInfo(fmt)
    if fmt == "png":
        chunks = png.parse_chunks(src)
        info.width, info.height = png.dimensions(src, chunks)
        _collect(info, png.iter_metadata(src, chunks))
        return info
    layout = _parse_layout(fmt, src)
    info.width, info.height = layout.width, layout.height
    info.rotation = layout.rotation
    info.warnings.extend(layout.warnings)
    items = list(_region_items(layout, src))
    for kind, _, label in items:
        if kind == "unreadable":
            info.warnings.append(f"{label} の位置を特定できませんでした")
    _collect(info, items)
    return info


def inspect_bytes(data: bytes) -> MetadataInfo:
    return inspect_source(BytesSource(data))


def inspect_file(path: Union[str, Path]) -> MetadataInfo:
    """写真ファイルの必要な部分だけを読んで、GPS の有無などを調べる。"""
    with open(path, "rb") as f:
        size = f.seek(0, 2)
        return inspect_source(FileSource(f, size))


# --- 削除 ---

def _clean_in_place(fmt: str, data: bytes, remove_gps: bool, remove_exif: bool) -> Tuple[bytes, list]:
    src = BytesSource(data)
    layout = _parse_layout(fmt, src)
    if layout.unchecked:
        raise MetadataWriteError("確認できないメタデータがあるため、安全に処理できません（"
                                 + layout.unchecked[0] + "）")
    buf = bytearray(data)
    extents = []
    for region in layout.regions:
        extents.extend(region.extents)
        if region.skip is None:
            raise MetadataWriteError(f"{region.label} の位置を特定できないため、安全に書き換えられません")
        raw = region.read_bytes(buf)
        head, body = raw[:region.skip], bytearray(raw[region.skip:])
        if region.kind == "exif":
            if remove_exif:
                exif_mod.minimize(body)
            elif remove_gps:
                exif_mod.remove_gps(body)
        elif region.kind == "xmp":
            if remove_exif:
                xmp_mod.remove_personal(body)
            elif remove_gps:
                xmp_mod.remove_gps(body)
        elif region.kind == "comment":
            if remove_exif:
                # マーカーを COM に変え、長さはそのままで中身を空白にする
                body = bytearray(b"\xff\xfe" + bytes(body[2:4]) + b" " * (len(body) - 4))
            elif remove_gps and body[1:2] == b"\xed":
                iptc.remove_location(body)
        region.write_bytes(buf, head + bytes(body))
    return bytes(buf), extents


def _verify_outside_unchanged(before: bytes, after: bytes, extents) -> None:
    """メタデータ領域以外のバイトが完全に一致することを確かめる。"""
    if len(before) != len(after):
        raise VerificationError("ファイル長が変わりました（画像データ保護のため中止）")
    pos = 0
    for off, length in sorted(extents):
        if off > pos and before[pos:off] != after[pos:off]:
            raise VerificationError("画像データ部分が変化しました（中止）")
        pos = max(pos, off + length)
    if before[pos:] != after[pos:]:
        raise VerificationError("画像データ部分が変化しました（中止）")


def _verify_png(before: bytes, after: bytes) -> None:
    if png.image_chunks(before) != png.image_chunks(after):
        raise VerificationError("PNG の画像データ部分が変化しました（中止）")


def clean_bytes(data: bytes, remove_gps: bool = True, remove_exif: bool = False) -> CleanResult:
    """GPS（と必要なら EXIF）を削除した新しいバイト列を作り、検証して返す。

    元の data は変更しない。検証に失敗した場合は VerificationError を出す。
    """
    before = inspect_bytes(data)
    if not remove_gps and not remove_exif:
        return CleanResult(data, False, False, False, before, before)

    try:
        if before.format == "png":
            new_data = png.rebuild(data, remove_gps, remove_exif)
            _verify_png(data, new_data)
        else:
            new_data, extents = _clean_in_place(before.format, data, remove_gps, remove_exif)
            _verify_outside_unchanged(data, new_data, extents)
    except _PARSE_ERRORS as exc:
        raise CorruptImageError(f"構造を読み取れません（{exc.__class__.__name__}）")

    try:
        after = inspect_bytes(new_data)
    except Exception as exc:  # 書き換え後に読めなくなった場合も失敗扱い
        raise VerificationError(f"書き換え後のファイルを読み取れません: {exc}")

    if after.has_gps or after.gps_pointer:
        raise VerificationError("GPS 情報を削除できませんでした（検証で GPS が残っていることを確認）")
    if remove_exif and after.has_exif:
        raise VerificationError("EXIF 情報を削除できませんでした（検証で情報が残っていることを確認）")
    if (before.orientation or 1) != (after.orientation or 1):
        raise VerificationError("写真の向きの情報が変わってしまいました（中止）")
    if not remove_exif and (after.other_tag_count != before.other_tag_count
                            or after.exif_fingerprints != before.exif_fingerprints):
        raise VerificationError("GPS 以外の EXIF 情報が変化しました（中止）")

    changed = new_data != data
    return CleanResult(
        data=new_data,
        changed=changed,
        gps_removed=before.has_gps and changed,
        exif_removed=remove_exif and before.has_exif and changed,
        before=before,
        after=after,
    )
