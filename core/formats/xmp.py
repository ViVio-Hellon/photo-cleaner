"""XMP（XML 形式のメタデータ）から位置情報などを取り除く。

削除したい項目（要素・属性）を同じ長さの空白で塗りつぶす。
XML として正しい形のまま、ファイル長を変えずに情報だけを消せる。
"""

from __future__ import annotations

import re

from core.errors import CorruptImageError

_NAME_CHARS = rb"[\w.\-]"

# GPS 関連（exif:GPSLatitude、exif:GPSLongitude、drone-dji:GpsLatitude など）と、地名
_GPS_NAMES = (
    rb"(?:[A-Za-z_]" + _NAME_CHARS + rb"*:[Gg][Pp][Ss]" + _NAME_CHARS + rb"*"
    rb"|photoshop:(?:City|State|Country)"
    rb"|Iptc4xmpCore:(?:Location|CountryCode)"
    rb"|Iptc4xmpExt:(?:LocationCreated|LocationShown))"
)

# 「EXIF 情報をすべて削除」で消す名前空間（撮影日時・機種・作成者・顔情報など）。
# HDR 表示用の情報（hdrgm: / HDRGainMap: など）は画像の見え方に関わるため残す。
_PERSONAL_PREFIXES = [
    b"exif", b"exifEX", b"tiff", b"aux", b"photoshop", b"xmp", b"xmpMM", b"xmpRights",
    b"dc", b"Iptc4xmpCore", b"Iptc4xmpExt", b"mwg-rs", b"MP", b"MPRI", b"MPReg",
    b"MicrosoftPhoto", b"lr", b"apple-fi", b"plus", b"photomechanic",
]
_PERSONAL_NAMES = (
    rb"(?!tiff:Orientation\b)(?:"
    + b"|".join(re.escape(p) for p in _PERSONAL_PREFIXES)
    + rb"):" + _NAME_CHARS + rb"+"
)


def _compile(names: bytes):
    open_tag = re.compile(rb"<(" + names + rb")(?=[\s/>])([^<>]*)>")
    attribute = re.compile(rb"(?<=\s)(" + names + rb")\s*=\s*(?:\"[^\"]*\"|'[^']*')")
    return open_tag, attribute


_GPS = _compile(_GPS_NAMES)
_PERSONAL = _compile(_PERSONAL_NAMES)


def _find_close(buf: bytearray, name: bytes, pos: int) -> int:
    tag = re.compile(rb"<(/?)" + re.escape(name) + rb"(?=[\s/>])([^<>]*)>")
    depth = 1
    for m in tag.finditer(buf, pos):
        if m.group(1):
            depth -= 1
            if depth == 0:
                return m.end()
        elif not m.group(2).rstrip().endswith(b"/"):
            depth += 1
    raise CorruptImageError("XMP の構造が壊れています（閉じタグがありません）")


def _blank(buf: bytearray, patterns) -> int:
    open_tag, attribute = patterns
    count = 0
    pos = 0
    while True:
        m = open_tag.search(buf, pos)
        if not m:
            break
        if m.group(2).rstrip().endswith(b"/"):
            end = m.end()
        else:
            end = _find_close(buf, m.group(1), m.end())
        buf[m.start():end] = b" " * (end - m.start())
        count += 1
        pos = end
    for m in list(attribute.finditer(buf)):
        buf[m.start():m.end()] = b" " * (m.end() - m.start())
        count += 1
    return count


def _contains(buf, patterns) -> bool:
    open_tag, attribute = patterns
    return bool(open_tag.search(buf) or attribute.search(buf))


def has_gps(buf) -> bool:
    return _contains(buf, _GPS)


def has_personal(buf) -> bool:
    return _contains(buf, _PERSONAL)


def remove_gps(buf: bytearray) -> int:
    """GPS・地名の項目を空白で塗りつぶす。塗りつぶした項目数を返す。"""
    return _blank(buf, _GPS)


def remove_personal(buf: bytearray) -> int:
    """GPS に加えて、撮影日時・機種などの項目も塗りつぶす。"""
    return _blank(buf, _GPS) + _blank(buf, _PERSONAL)


def looks_like_xmp(buf) -> bool:
    return b"<x:xmpmeta" in buf or b"<rdf:RDF" in buf

