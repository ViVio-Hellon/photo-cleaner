"""PNG のチャンク解析と、メタデータチャンクの書き換え。

PNG はチャンク（区切られたデータの塊）の並びで、位置を指すオフセットを持たない。
そのため、メタデータのチャンクだけを作り直し、画像データのチャンク（IDAT など）は
元のバイト列をそのまま使ってファイルを組み立て直す。
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from typing import List, Optional, Tuple

from core.errors import CorruptImageError
from core.formats import exif as exif_mod
from core.formats import xmp as xmp_mod
from core.formats.base import ByteSource, BytesSource

SIGNATURE = b"\x89PNG\r\n\x1a\n"
TEXT_TYPES = (b"tEXt", b"zTXt", b"iTXt")
META_TYPES = (b"eXIf", b"tIME") + TEXT_TYPES
XMP_KEYWORD = b"XML:com.adobe.xmp"
MAX_META_CHUNK = 32 * 1024 * 1024


def is_png(head: bytes) -> bool:
    return head[:8] == SIGNATURE


@dataclass
class Chunk:
    type: bytes
    offset: int  # 長さ欄の位置
    length: int  # データ部の長さ

    @property
    def data_start(self) -> int:
        return self.offset + 8

    @property
    def total(self) -> int:
        return self.length + 12


def parse_chunks(src: ByteSource) -> List[Chunk]:
    if src.read(0, 8) != SIGNATURE:
        raise CorruptImageError("PNG の先頭が不正です")
    chunks: List[Chunk] = []
    pos = 8
    while True:
        if pos + 12 > src.size:
            raise CorruptImageError("PNG が途中で終わっています（IEND がありません）")
        length, chunk_type = struct.unpack(">I4s", src.read(pos, 8))
        if pos + 12 + length > src.size:
            raise CorruptImageError("PNG のチャンク長が不正です")
        chunks.append(Chunk(chunk_type, pos, length))
        pos += 12 + length
        if chunk_type == b"IEND":
            break
    if not chunks or chunks[0].type != b"IHDR" or chunks[0].length < 8:
        raise CorruptImageError("PNG の IHDR がありません")
    return chunks


def dimensions(src: ByteSource, chunks: List[Chunk]) -> Tuple[int, int]:
    return struct.unpack(">II", src.read(chunks[0].data_start, 8))


def chunk_data(src: ByteSource, chunk: Chunk) -> bytes:
    if chunk.length > MAX_META_CHUNK:
        raise CorruptImageError("PNG のメタデータが大きすぎます")
    return src.read(chunk.data_start, chunk.length)


def make_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


# --- eXIf ---

def split_exif(data: bytes) -> Tuple[bytes, bytes]:
    """eXIf の中身を（前置き, TIFF 本体）に分ける。"Exif\\0\\0" 付きのファイルもあるため。"""
    if data[:6] in (b"Exif\x00\x00", b"Exif\x00\xff"):
        return data[:6], data[6:]
    return b"", data


# --- テキストチャンク ---

@dataclass
class TextChunk:
    keyword: bytes
    text: bytes
    compressed: bool
    header: bytes  # iTXt の場合、キーワード以降・本文より前の部分


def parse_text(chunk_type: bytes, data: bytes) -> TextChunk:
    zero = data.find(b"\x00")
    if zero < 0:
        raise CorruptImageError("PNG のテキストチャンクが不正です")
    keyword = data[:zero]
    rest = data[zero + 1:]
    try:
        if chunk_type == b"tEXt":
            return TextChunk(keyword, rest, False, b"")
        if chunk_type == b"zTXt":
            return TextChunk(keyword, zlib.decompress(rest[1:]), True, rest[:1])
        # iTXt: 圧縮フラグ(1) 圧縮方式(1) 言語タグ\0 翻訳キーワード\0 本文
        flag = rest[0]
        lang_end = rest.index(b"\x00", 2)
        trans_end = rest.index(b"\x00", lang_end + 1)
        header = rest[:trans_end + 1]
        body = rest[trans_end + 1:]
        return TextChunk(keyword, zlib.decompress(body) if flag else body, bool(flag), header)
    except (IndexError, ValueError, zlib.error):
        raise CorruptImageError("PNG のテキストチャンクを読み取れません")


def build_text(chunk_type: bytes, chunk: TextChunk) -> bytes:
    body = zlib.compress(chunk.text) if chunk.compressed else chunk.text
    return make_chunk(chunk_type, chunk.keyword + b"\x00" + chunk.header + body)


def raw_profile_kind(keyword: bytes) -> Optional[str]:
    """ImageMagick 形式（"Raw profile type exif" など）のプロファイル種別を返す。"""
    lower = keyword.lower()
    if not lower.startswith(b"raw profile type "):
        return None
    name = lower[len(b"raw profile type "):]
    if name in (b"exif", b"app1"):
        return "exif"
    if name == b"xmp":
        return "xmp"
    return "other"


def decode_raw_profile(text: bytes) -> bytes:
    lines = text.strip(b"\n").split(b"\n")
    if len(lines) < 2:
        raise CorruptImageError("PNG の埋め込みプロファイルが不正です")
    try:
        return bytes.fromhex(b"".join(line.strip() for line in lines[2:]).decode("ascii"))
    except ValueError:
        raise CorruptImageError("PNG の埋め込みプロファイルが不正です")


def encode_raw_profile(name: bytes, payload: bytes) -> bytes:
    hexed = payload.hex().encode("ascii")
    lines = [hexed[i:i + 72] for i in range(0, len(hexed), 72)]
    return b"\n" + name + b"\n" + b"%8d" % len(payload) + b"\n" + b"\n".join(lines) + b"\n"


def raw_profile_name(text: bytes) -> bytes:
    lines = text.strip(b"\n").split(b"\n")
    return lines[0] if lines else b"exif"


# --- 解析・書き換え（metadata_cleaner から呼ばれる） ---

def iter_metadata(src: ByteSource, chunks: List[Chunk]):
    """(種類, 中身, 表示名) を順に返す。種類は "exif" / "xmp" / "text"。"""
    for chunk in chunks:
        if chunk.type == b"eXIf":
            yield "exif", split_exif(chunk_data(src, chunk))[1], "EXIF（eXIf）"
        elif chunk.type in TEXT_TYPES:
            text = parse_text(chunk.type, chunk_data(src, chunk))
            profile = raw_profile_kind(text.keyword)
            if text.keyword == XMP_KEYWORD:
                yield "xmp", text.text, "XMP"
            elif profile == "exif":
                yield "exif", split_exif(decode_raw_profile(text.text))[1], "EXIF（埋め込みプロファイル）"
            elif profile == "xmp":
                yield "xmp", decode_raw_profile(text.text), "XMP（埋め込みプロファイル）"
            else:
                yield "text", text.keyword, text.keyword.decode("latin-1")
        elif chunk.type == b"tIME":
            yield "text", b"tIME", "更新日時（tIME）"


def rebuild(data: bytes, remove_gps: bool, remove_exif: bool) -> bytes:
    """メタデータチャンクだけを作り直した PNG を返す。"""
    src = BytesSource(data)
    chunks = parse_chunks(src)
    out = bytearray(SIGNATURE)
    for chunk in chunks:
        raw = data[chunk.offset:chunk.offset + chunk.total]
        if chunk.type == b"eXIf":
            prefix, tiff = split_exif(chunk_data(src, chunk))
            tiff = bytearray(tiff)
            if remove_exif:
                orientation = exif_mod.read_orientation(tiff)
                if orientation is None or orientation == 1:
                    continue  # 向きの情報が不要ならチャンクごと削除
                byte_order = ">" if tiff[:2] == b"MM" else "<"
                out += make_chunk(b"eXIf", exif_mod.build_minimal(byte_order, orientation))
                continue
            if remove_gps and exif_mod.remove_gps(tiff):
                out += make_chunk(b"eXIf", prefix + bytes(tiff))
                continue
        elif chunk.type in TEXT_TYPES:
            text = parse_text(chunk.type, chunk_data(src, chunk))
            profile = raw_profile_kind(text.keyword)
            if text.keyword == XMP_KEYWORD or profile == "xmp":
                body = bytearray(decode_raw_profile(text.text) if profile else text.text)
                removed = xmp_mod.remove_personal(body) if remove_exif else (
                    xmp_mod.remove_gps(body) if remove_gps else 0)
                if removed:
                    if profile:
                        text.text = encode_raw_profile(raw_profile_name(text.text), bytes(body))
                    else:
                        text.text = bytes(body)
                    out += build_text(chunk.type, text)
                    continue
            elif profile == "exif":
                if remove_exif:
                    continue
                if remove_gps:
                    prefix, tiff = split_exif(decode_raw_profile(text.text))
                    tiff = bytearray(tiff)
                    if exif_mod.remove_gps(tiff):
                        text.text = encode_raw_profile(raw_profile_name(text.text), prefix + bytes(tiff))
                        out += build_text(chunk.type, text)
                        continue
            elif remove_exif:
                continue  # 作成者・コメント・作成日時などのテキストも削除
        elif chunk.type == b"tIME" and remove_exif:
            continue
        out += raw
    end = chunks[-1].offset + chunks[-1].total
    out += data[end:]  # IEND の後ろに付いたデータも、そのまま残す
    return bytes(out)


def image_chunks(data: bytes) -> List[bytes]:
    """メタデータ以外のチャンク（画像の見た目に関わる部分）を元のバイト列のまま返す。"""
    src = BytesSource(data)
    chunks = parse_chunks(src)
    tail = data[chunks[-1].offset + chunks[-1].total:]
    return [data[c.offset:c.offset + c.total] for c in chunks if c.type not in META_TYPES] + [tail]
