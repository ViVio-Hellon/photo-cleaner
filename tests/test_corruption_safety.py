"""「写真を壊さない」ための安全策のテスト。

実在のファイルで見つかった壊れ方や、壊れたファイルで起こり得る危険な状況を再現し、
写真のデータを傷つけずに処理するか、処理せずにエラーにすることを確かめる。
"""

import struct
import unittest
from unittest import mock

from core import metadata_cleaner as mc
from core.errors import CorruptImageError, MetadataWriteError, PhotoCleanerError, VerificationError
from core.formats import exif
from tests import builders as b


def point_gps_to_exif_ifd(tiff: bytes) -> bytes:
    """GPS のポインタが Exif IFD と同じ場所を指す TIFF（実在のカメラ写真で見つかった形）。"""
    buf = bytearray(tiff)
    t = exif._Tiff(buf)
    entries = {e.tag: e for e in t.entries(t.u32(4))}
    exif_ifd = t.u32(entries[exif.TAG_EXIF_IFD].value_field)
    struct.pack_into(">I", buf, entries[exif.TAG_GPS_IFD].value_field, exif_ifd)
    return bytes(buf)


class SharedExifDataTest(unittest.TestCase):
    def test_gps_pointer_shared_with_exif_ifd(self):
        tiff = point_gps_to_exif_ifd(b.iphone_tiff())
        data = b.make_jpeg(tiff)
        before = mc.inspect_bytes(data)
        result = mc.clean_bytes(data)  # 失敗せず、ポインタだけを消す
        self.assertFalse(result.after.gps_pointer)
        self.assertEqual(result.after.exif_fingerprints, before.exif_fingerprints)
        self.assertIn(b"iPhone 15 Pro back triple camera", result.data)  # Exif IFD の中身は無傷

    def test_gps_value_shared_with_thumbnail(self):
        tiff = bytearray(b.iphone_tiff(thumbnail=True))
        t = exif._Tiff(tiff)
        ifd0 = {e.tag: e for e in t.entries(t.u32(4))}
        gps = {e.tag: e for e in t.entries(t.u32(ifd0[exif.TAG_GPS_IFD].value_field))}
        lat_off = t.u32(gps[0x0002].value_field)
        # サムネイルの位置を、GPS の緯度の値と同じ場所にする
        ifd1 = t.next_ifd(t.u32(4))
        thumb = [struct.pack(">HHI", 0x0201, 4, 1) + struct.pack(">I", lat_off),
                 struct.pack(">HHI", 0x0202, 4, 1) + struct.pack(">I", 24)]
        struct.pack_into(">H", tiff, ifd1, 2)
        tiff[ifd1 + 2:ifd1 + 26] = b"".join(thumb)
        data = b.make_jpeg(bytes(tiff))
        before = mc.inspect_bytes(data)
        result = mc.clean_bytes(data)
        self.assertEqual(result.after.exif_fingerprints, before.exif_fingerprints)

    def test_collateral_damage_is_detected(self):
        data = b.make_jpeg(b.iphone_tiff())
        real = exif.remove_gps

        def careless(buf):
            real(buf)
            pos = bytes(buf).find(b"Apple")
            buf[pos] = ord("X")  # GPS 以外を傷つけてしまった場合
            return True

        with mock.patch.object(exif, "remove_gps", careless):
            with self.assertRaises(VerificationError):
                mc.clean_bytes(data)


class EmbeddedImageSafetyTest(unittest.TestCase):
    def test_mpf_pointing_into_primary_image_is_refused(self):
        fake = b.make_jpeg(b.iphone_tiff())
        data = bytearray(b.make_jpeg(b.iphone_tiff(with_gps=False), secondary=b"X" * 10))
        # MPF の直後に、JPEG らしきバイト列を含むコメントを入れる（1 枚目の一部）
        mp = data.index(b"MPF\x00") + 4
        mpf_end = mp - 8 + 2 + struct.unpack(">H", data[mp - 6:mp - 4])[0]
        data[mpf_end:mpf_end] = b"\xff\xfe" + struct.pack(">H", len(fake) + 2) + fake
        # MPF の 2 枚目を、1 枚目の中の偽 JPEG に向ける
        entries = mp + 8 + 2 + 12 * 3 + 4
        struct.pack_into(">II", data, entries + 16 + 4, len(fake), data.index(fake) - mp)
        data = bytes(data)
        info = mc.inspect_bytes(data)
        self.assertTrue(any("重なっています" in w for w in info.warnings))
        with self.assertRaises(MetadataWriteError):
            mc.clean_bytes(data)

    def test_invalid_image_data_marker_is_refused(self):
        fake = b.make_jpeg(b.iphone_tiff())[:400]
        data = bytearray(b.make_jpeg(b.iphone_tiff(with_gps=False), secondary=b.make_jpeg(seed=2)))
        sos = data.index(b"\xff\xda")
        entropy = sos + 2 + struct.unpack(">H", data[sos + 2:sos + 4])[0]
        data[entropy:entropy + len(fake)] = fake  # 画像データの中に、あり得ないマーカー（SOI）
        with self.assertRaises(MetadataWriteError):
            mc.clean_bytes(bytes(data))

    def test_broken_mpf_is_not_reported_as_success(self):
        secondary = b.make_jpeg(b.iphone_tiff(), seed=5)
        data = bytearray(b.make_jpeg(b.iphone_tiff(with_gps=False), secondary=secondary))
        del data[-len(secondary) // 2:]  # 2 枚目が途中で切れている
        with self.assertRaises(PhotoCleanerError):
            mc.clean_bytes(bytes(data))


class HeifPlacementTest(unittest.TestCase):
    def iloc_extent_pos(self, data: bytes, item_id: int) -> int:
        iloc = data.index(b"iloc") + 4 + 4 + 2 + 2
        for _ in range(3):
            iid, _method, _dri, count = struct.unpack_from(">HHHH", data, iloc)
            if iid == item_id:
                return iloc + 8
            iloc += 8 + 8 * count
        raise AssertionError

    def test_exif_overlapping_image_data_is_refused(self):
        data = bytearray(b.make_heic(b.iphone_tiff()))
        image_off, _ = struct.unpack_from(">II", data, self.iloc_extent_pos(data, 1))
        pos = self.iloc_extent_pos(data, 2)
        _, length = struct.unpack_from(">II", data, pos)
        struct.pack_into(">I", data, pos, image_off - 20)  # Exif が画像データにはみ出す
        with self.assertRaises(CorruptImageError):
            mc.clean_bytes(bytes(data))

    def test_exif_pointing_into_meta_box_is_refused(self):
        data = bytearray(b.make_heic(b.iphone_tiff()))
        pos = self.iloc_extent_pos(data, 2)
        struct.pack_into(">I", data, pos, data.index(b"iloc"))  # 構造部分を指す
        with self.assertRaises(CorruptImageError):
            mc.clean_bytes(bytes(data))


class PngTrailerTest(unittest.TestCase):
    def test_data_after_iend_is_kept(self):
        data = b.make_png(tiff=b.iphone_tiff()) + b"TRAILING-DATA"
        result = mc.clean_bytes(data)
        self.assertTrue(result.data.endswith(b"TRAILING-DATA"))


class UnexpectedStructureTest(unittest.TestCase):
    def test_parse_errors_become_corrupt_image_errors(self):
        data = bytearray(b.make_heic(b.iphone_tiff()))
        pos = data.index(b"iinf")
        data[pos + 4:pos + 12] = b"\xff" * 8  # 項目数を壊す
        with self.assertRaises(PhotoCleanerError):
            mc.clean_bytes(bytes(data))


if __name__ == "__main__":
    unittest.main()
