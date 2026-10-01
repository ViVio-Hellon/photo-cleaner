"""テスト用の画像ファイルを標準ライブラリだけで組み立てる。

実際の画素データの代わりにダミーのバイト列を使うが、
ファイル構造（JPEG セグメント・HEIF ボックス・PNG チャンク・TIFF）は本物と同じ。
PNG だけは画素データも正しく作る（標準ライブラリで作れるため）。
"""

from __future__ import annotations

import struct
import zlib
from typing import List, Optional, Sequence, Tuple

Entry = Tuple[int, int, int, Optional[bytes]]  # (tag, type, count, 値のバイト列)

# ---------------------------------------------------------------- TIFF / EXIF


def ascii_entry(tag: int, text: str, bo: str = ">") -> Entry:
    raw = text.encode("ascii") + b"\x00"
    return (tag, 2, len(raw), raw)


def short_entry(tag: int, value: int, bo: str = ">") -> Entry:
    return (tag, 3, 1, struct.pack(bo + "H", value))


def byte_entry(tag: int, values: Sequence[int]) -> Entry:
    return (tag, 1, len(values), bytes(values))


def rational_entry(tag: int, values: Sequence[Tuple[int, int]], bo: str = ">") -> Entry:
    raw = b"".join(struct.pack(bo + "II", n, d) for n, d in values)
    return (tag, 5, len(values), raw)


def undefined_entry(tag: int, raw: bytes) -> Entry:
    return (tag, 7, len(raw), raw)


def make_tiff(bo: str = ">", ifd0: Optional[List[Entry]] = None, exif: Optional[List[Entry]] = None,
              gps: Optional[List[Entry]] = None, ifd1: Optional[List[Entry]] = None) -> bytes:
    ifd0 = list(ifd0 or [])
    if exif is not None:
        ifd0.append((0x8769, 4, 1, None))
    if gps is not None:
        ifd0.append((0x8825, 4, 1, None))
    ifd0.sort(key=lambda e: e[0])
    order = [("ifd0", ifd0)]
    if exif is not None:
        order.append(("exif", sorted(exif, key=lambda e: e[0])))
    if gps is not None:
        order.append(("gps", sorted(gps, key=lambda e: e[0])))
    if ifd1 is not None:
        order.append(("ifd1", sorted(ifd1, key=lambda e: e[0])))
    offsets = {}
    pos = 8
    for name, entries in order:
        offsets[name] = pos
        pos += 2 + 12 * len(entries) + 4
    data_start = pos
    data = bytearray()
    body = bytearray()
    for name, entries in order:
        body += struct.pack(bo + "H", len(entries))
        for tag, typ, count, raw in entries:
            if tag == 0x8769:
                raw = struct.pack(bo + "I", offsets["exif"])
            elif tag == 0x8825:
                raw = struct.pack(bo + "I", offsets["gps"])
            assert raw is not None
            if len(raw) <= 4:
                value = raw.ljust(4, b"\x00")
            else:
                value = struct.pack(bo + "I", data_start + len(data))
                data += raw
                if len(data) % 2:
                    data += b"\x00"
            body += struct.pack(bo + "HHI", tag, typ, count) + value
        next_ifd = offsets["ifd1"] if name == "ifd0" and "ifd1" in offsets else 0
        body += struct.pack(bo + "I", next_ifd)
    header = (b"MM\x00\x2a" if bo == ">" else b"II\x2a\x00") + struct.pack(bo + "I", 8)
    return header + bytes(body) + bytes(data)


def iphone_tiff(bo: str = ">", orientation: int = 6, with_gps: bool = True,
                empty_gps: bool = False, thumbnail: bool = False) -> bytes:
    """iPhone の写真に近い EXIF（機種・日時・向き・GPS など）。"""
    ifd0 = [
        ascii_entry(0x010F, "Apple", bo),
        ascii_entry(0x0110, "iPhone 15 Pro", bo),
        short_entry(0x0112, orientation, bo),
        ascii_entry(0x0131, "17.4", bo),
        ascii_entry(0x0132, "2024:05:01 12:34:56", bo),
    ]
    exif = [
        ascii_entry(0x9003, "2024:05:01 12:34:56", bo),
        ascii_entry(0xA434, "iPhone 15 Pro back triple camera 6.765mm f/1.78", bo),
        undefined_entry(0x927C, b"Apple iOS\x00" + bytes(40)),  # MakerNote（ダミー）
    ]
    gps = None
    if with_gps:
        gps = [] if empty_gps else [
            byte_entry(0x0000, [2, 2, 0, 0]),
            ascii_entry(0x0001, "N", bo),
            rational_entry(0x0002, [(35, 1), (40, 1), (5160, 100)], bo),
            ascii_entry(0x0003, "E", bo),
            rational_entry(0x0004, [(139, 1), (46, 1), (120, 100)], bo),
            byte_entry(0x0005, [0]),
            rational_entry(0x0006, [(4000, 100)], bo),
            rational_entry(0x0007, [(12, 1), (34, 1), (56, 1)], bo),
            ascii_entry(0x001D, "2024:05:01", bo),
        ]
    ifd1 = None
    if thumbnail:
        ifd1 = [short_entry(0x0103, 6, bo), short_entry(0x0128, 2, bo)]
    return make_tiff(bo, ifd0, exif, gps, ifd1)


XMP_WITH_GPS = (
    b'<?xpacket begin="\xef\xbb\xbf" id="W5M0MpCehiHzreSzNTczkc9d"?>\n'
    b'<x:xmpmeta xmlns:x="adobe:ns:meta/">\n'
    b' <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">\n'
    b'  <rdf:Description rdf:about=""\n'
    b'    xmlns:exif="http://ns.adobe.com/exif/1.0/"\n'
    b'    xmlns:photoshop="http://ns.adobe.com/photoshop/1.0/"\n'
    b'    xmlns:xmp="http://ns.adobe.com/xap/1.0/"\n'
    b'    xmlns:tiff="http://ns.adobe.com/tiff/1.0/"\n'
    b'    xmlns:dc="http://purl.org/dc/elements/1.1/"\n'
    b'    xmlns:hdrgm="http://ns.adobe.com/hdr-gain-map/1.0/"\n'
    b'    exif:GPSLatitude="35,40.86N"\n'
    b'    photoshop:City="Tokyo"\n'
    b'    xmp:CreateDate="2024-05-01T12:34:56"\n'
    b'    tiff:Orientation="6"\n'
    b'    hdrgm:Version="1.0">\n'
    b'   <exif:GPSLongitude>139,46.02E</exif:GPSLongitude>\n'
    b'   <exif:GPSAltitude>40/1</exif:GPSAltitude>\n'
    b'   <dc:creator><rdf:Seq><rdf:li>Taro</rdf:li></rdf:Seq></dc:creator>\n'
    b'  </rdf:Description>\n'
    b' </rdf:RDF>\n'
    b'</x:xmpmeta>\n'
    + b" " * 200 + b'\n<?xpacket end="w"?>'
)

XMP_WITHOUT_GPS = (
    b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
    b'<rdf:Description rdf:about="" xmlns:hdrgm="http://ns.adobe.com/hdr-gain-map/1.0/" hdrgm:Version="1.0"/>'
    b'</rdf:RDF></x:xmpmeta>'
)

# ---------------------------------------------------------------- JPEG


def _segment(marker: int, payload: bytes) -> bytes:
    return b"\xff" + bytes([marker]) + struct.pack(">H", len(payload) + 2) + payload


def iptc_app13(city: str = "Tokyo") -> bytes:
    value = city.encode("utf-8")
    iptc = b"\x1c\x02\x00\x00\x02\x00\x04" + b"\x1c\x02\x5a" + struct.pack(">H", len(value)) + value
    resource = b"8BIM" + struct.pack(">H", 0x0404) + b"\x00\x00" + struct.pack(">I", len(iptc)) + iptc
    if len(iptc) % 2:
        resource += b"\x00"
    return _segment(0xED, b"Photoshop 3.0\x00" + resource)


def _jpeg_core(width: int, height: int, seed: int) -> bytes:
    sof = _segment(0xC0, bytes([8]) + struct.pack(">HH", height, width) + b"\x03\x01\x22\x00\x02\x11\x01\x03\x11\x01")
    sos = _segment(0xDA, b"\x03\x01\x00\x02\x11\x03\x11\x00\x3f\x00")
    entropy = bytes((seed * 31 + i * 7) % 255 for i in range(200)).replace(b"\xff", b"\xfe")
    return sof + sos + entropy + b"\xff\xd9"


def make_jpeg(tiff: Optional[bytes] = None, xmp: Optional[bytes] = None, width: int = 4032, height: int = 3024,
              comment: Optional[bytes] = None, iptc_city: Optional[str] = None,
              secondary: Optional[bytes] = None, seed: int = 1) -> bytes:
    """JPEG を作る。secondary を渡すと MPF で 2 枚目の画像として後ろに埋め込む。"""
    head = bytearray(b"\xff\xd8")
    head += _segment(0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00")
    if tiff is not None:
        head += _segment(0xE1, b"Exif\x00\x00" + tiff)
    if xmp is not None:
        head += _segment(0xE1, b"http://ns.adobe.com/xap/1.0/\x00" + xmp)
    head += _segment(0xE2, b"ICC_PROFILE\x00\x01\x01" + bytes(range(64)))
    if iptc_city is not None:
        head += iptc_app13(iptc_city)
    if comment is not None:
        head += _segment(0xFE, comment)
    core = _jpeg_core(width, height, seed)
    if secondary is None:
        return bytes(head) + core

    # MPF: 1 枚目（この画像）と 2 枚目（後ろに付ける画像）の一覧
    def mpf_payload(primary_size: int, second_offset: int) -> bytes:
        bo = ">"
        entries = struct.pack(bo + "IIIHH", 0x20030000, primary_size, 0, 0, 0)
        entries += struct.pack(bo + "IIIHH", 0x00000000, len(secondary), second_offset, 0, 0)
        ifd_entries = [
            struct.pack(bo + "HHI", 0xB000, 7, 4) + b"0100",
            struct.pack(bo + "HHI", 0xB001, 4, 1) + struct.pack(bo + "I", 2),
            struct.pack(bo + "HHI", 0xB002, 7, 32) + struct.pack(bo + "I", 8 + 2 + 12 * 3 + 4),
        ]
        tiff_part = b"MM\x00\x2a" + struct.pack(bo + "I", 8) + struct.pack(bo + "H", 3) + b"".join(ifd_entries) \
            + struct.pack(bo + "I", 0) + entries
        return b"MPF\x00" + tiff_part

    placeholder = _segment(0xE2, mpf_payload(0, 0))
    mp_header_pos = len(head) + 4 + 4  # マーカー(2) + 長さ(2) + "MPF\0"(4)
    primary_size = len(head) + len(placeholder) + len(core)
    second_offset = primary_size - mp_header_pos
    mpf = _segment(0xE2, mpf_payload(primary_size, second_offset))
    assert len(mpf) == len(placeholder)
    return bytes(head) + mpf + core + secondary


# ---------------------------------------------------------------- HEIF


def _box(box_type: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload) + 8) + box_type + payload


def _full_box(box_type: bytes, version: int, flags: int, payload: bytes) -> bytes:
    return _box(box_type, bytes([version]) + flags.to_bytes(3, "big") + payload)


def _infe(item_id: int, item_type: bytes, name: bytes = b"", content_type: Optional[bytes] = None) -> bytes:
    payload = struct.pack(">HH", item_id, 0) + item_type + name + b"\x00"
    if content_type is not None:
        payload += content_type + b"\x00"
    return _full_box(b"infe", 2, 0, payload)


def make_heic(tiff: Optional[bytes] = None, xmp: Optional[bytes] = None, width: int = 4032, height: int = 3024,
              exif_in_idat: bool = False, split_exif: bool = False, iphone_header: bool = True,
              seed: int = 1, rotation: int = 0) -> bytes:
    """HEIC を作る（主画像はダミーの HEVC データ）。"""
    exif_block = None
    if tiff is not None:
        exif_block = (struct.pack(">I", 6) + b"Exif\x00\x00" + tiff) if iphone_header else tiff
    image_data = bytes((seed * 13 + i * 5) % 256 for i in range(300))

    def build(offsets) -> Tuple[bytes, bytes]:
        items = [_infe(1, b"hvc1")]
        loc_entries = []
        idat_payload = b""
        # 1: 主画像
        loc_entries.append((1, 0, [(offsets["image"], len(image_data))]))
        if exif_block is not None:
            items.append(_infe(2, b"Exif"))
            if exif_in_idat:
                loc_entries.append((2, 1, [(0, len(exif_block))]))
                idat_payload = exif_block
            elif split_exif:
                half = len(exif_block) // 2
                loc_entries.append((2, 0, [(offsets["exif_a"], half), (offsets["exif_b"], len(exif_block) - half)]))
            else:
                loc_entries.append((2, 0, [(offsets["exif"], len(exif_block))]))
        if xmp is not None:
            items.append(_infe(3, b"mime", b"XMP", b"application/rdf+xml"))
            loc_entries.append((3, 0, [(offsets["xmp"], len(xmp))]))
        iloc_payload = bytes([0x44, 0x00]) + struct.pack(">H", len(loc_entries))
        for item_id, method, extents in loc_entries:
            iloc_payload += struct.pack(">HHH", item_id, method, 0) + struct.pack(">H", len(extents))
            for off, length in extents:
                iloc_payload += struct.pack(">II", off, length)
        iloc = _full_box(b"iloc", 1, 0, iloc_payload)
        hdlr = _full_box(b"hdlr", 0, 0, b"\x00\x00\x00\x00pict" + bytes(12) + b"\x00")
        pitm = _full_box(b"pitm", 0, 0, struct.pack(">H", 1))
        iinf = _full_box(b"iinf", 0, 0, struct.pack(">H", len(items)) + b"".join(items))
        ispe = _full_box(b"ispe", 0, 0, struct.pack(">II", width, height))
        irot = _box(b"irot", bytes([rotation])) if rotation else b""
        ipco = _box(b"ipco", _box(b"hvcC", bytes(23)) + ispe + irot)
        assoc = bytes([0x81, 0x02]) + (bytes([0x83]) if rotation else b"")
        ipma = _full_box(b"ipma", 0, 0, struct.pack(">IHB", 1, 1, len(assoc)) + assoc)
        iprp = _box(b"iprp", ipco + ipma)
        meta_payload = hdlr + pitm + iloc + iinf + iprp
        if idat_payload:
            meta_payload += _box(b"idat", idat_payload)
        meta = _full_box(b"meta", 0, 0, meta_payload)

        mdat_payload = bytearray()
        layout = {}
        if exif_block is not None and not exif_in_idat:
            if split_exif:
                half = len(exif_block) // 2
                layout["exif_a"] = len(mdat_payload)
                mdat_payload += exif_block[:half]
                mdat_payload += b"GAPGAPGAP"  # 2 つの断片の間に別のデータを挟む
                layout["exif_b"] = len(mdat_payload)
                mdat_payload += exif_block[half:]
            else:
                layout["exif"] = len(mdat_payload)
                mdat_payload += exif_block
        if xmp is not None:
            layout["xmp"] = len(mdat_payload)
            mdat_payload += xmp
        layout["image"] = len(mdat_payload)
        mdat_payload += image_data
        return meta, bytes(mdat_payload), layout

    ftyp = _box(b"ftyp", b"heic" + struct.pack(">I", 0) + b"mif1heic")
    zero = {"image": 0, "exif": 0, "exif_a": 0, "exif_b": 0, "xmp": 0}
    meta, mdat_payload, layout = build(zero)
    mdat_start = len(ftyp) + len(meta) + 8
    real = {key: mdat_start + value for key, value in layout.items()}
    meta, mdat_payload, _ = build({**zero, **real})
    return ftyp + meta + _box(b"mdat", mdat_payload)


# ---------------------------------------------------------------- PNG


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", zlib.crc32(chunk_type + data) & 0xFFFFFFFF)


def raw_profile(name: bytes, payload: bytes) -> bytes:
    hexed = payload.hex().encode()
    lines = [hexed[i:i + 72] for i in range(0, len(hexed), 72)]
    return b"\n" + name + b"\n" + b"%8d" % len(payload) + b"\n" + b"\n".join(lines) + b"\n"


def make_png(width: int = 8, height: int = 6, tiff: Optional[bytes] = None, xmp: Optional[bytes] = None,
             xmp_compressed: bool = False, raw_exif: Optional[bytes] = None,
             texts: Sequence[Tuple[bytes, bytes]] = (), with_time: bool = False, seed: int = 1) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    rows = b"".join(b"\x00" + bytes(((x * 40 + y * 20 + seed) % 256) for x in range(width) for _ in range(3))
                    for y in range(height))
    chunks = [_png_chunk(b"IHDR", ihdr), _png_chunk(b"sRGB", b"\x00")]
    if tiff is not None:
        chunks.append(_png_chunk(b"eXIf", tiff))
    if xmp is not None:
        body = zlib.compress(xmp) if xmp_compressed else xmp
        chunks.append(_png_chunk(b"iTXt", b"XML:com.adobe.xmp\x00" + bytes([1 if xmp_compressed else 0, 0])
                                 + b"\x00\x00" + body))
    if raw_exif is not None:
        chunks.append(_png_chunk(b"zTXt", b"Raw profile type exif\x00\x00"
                                 + zlib.compress(raw_profile(b"exif", b"Exif\x00\x00" + raw_exif))))
    for keyword, text in texts:
        chunks.append(_png_chunk(b"tEXt", keyword + b"\x00" + text))
    if with_time:
        chunks.append(_png_chunk(b"tIME", struct.pack(">HBBBBB", 2024, 5, 1, 12, 34, 56)))
    chunks.append(_png_chunk(b"IDAT", zlib.compress(rows)))
    chunks.append(_png_chunk(b"IEND", b""))
    return b"\x89PNG\r\n\x1a\n" + b"".join(chunks)
