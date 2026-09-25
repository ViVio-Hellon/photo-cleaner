"""GPS / EXIF の確認・削除のテスト（JPEG・HEIC・PNG）。"""

import struct
import unittest
import zlib
from unittest import mock
from xml.dom import minidom

from core import metadata_cleaner as mc
from core.errors import CorruptImageError, UnsupportedFormatError, VerificationError
from core.formats import exif, png, xmp
from core.formats.base import BytesSource
from tests import builders as b


def xmp_is_well_formed(packet: bytes) -> bool:
    start = packet.find(b"<x:xmpmeta")
    end = packet.find(b"</x:xmpmeta>") + len(b"</x:xmpmeta>")
    minidom.parseString(packet[start:end])
    return True


class ExifTest(unittest.TestCase):
    def test_remove_gps_keeps_other_tags(self):
        for bo in (">", "<"):
            with self.subTest(byte_order=bo):
                tiff = bytearray(b.iphone_tiff(bo=bo, thumbnail=True))
                before = exif.summarize(tiff)
                self.assertTrue(before.has_gps)
                self.assertTrue(exif.remove_gps(tiff))
                after = exif.summarize(tiff)
                self.assertFalse(after.gps_pointer)
                self.assertEqual(after.other_tag_count, before.other_tag_count)
                self.assertEqual(after.orientation, 6)
                self.assertEqual(after.ifd_count, 2)  # IFD1（サムネイル）も残る
                # GPS の値（緯度 35 度など）がバイト列から消えている
                self.assertNotIn(b"2024:05:01\x00", bytes(tiff).replace(b"2024:05:01 12", b""))

    def test_minimize_keeps_only_orientation(self):
        tiff = bytearray(b.iphone_tiff(orientation=8))
        length = len(tiff)
        exif.minimize(tiff)
        self.assertEqual(len(tiff), length)
        summary = exif.summarize(tiff)
        self.assertEqual(summary.orientation, 8)
        self.assertEqual(summary.other_tag_count, 0)
        self.assertFalse(summary.gps_pointer)
        self.assertNotIn(b"Apple", tiff)

    def test_invalid_gps_pointer_is_removed(self):
        tiff = bytearray(b.iphone_tiff())
        t = exif._Tiff(tiff)
        for entry in t.entries(t.u32(4)):
            if entry.tag == exif.TAG_GPS_IFD:
                struct.pack_into(">I", tiff, entry.value_field, 0xFFFFFF)
        self.assertTrue(exif.summarize(tiff).gps_pointer)
        exif.remove_gps(tiff)
        self.assertFalse(exif.summarize(tiff).gps_pointer)

    def test_corrupt_tiff(self):
        with self.assertRaises(CorruptImageError):
            exif.summarize(b"XX\x00\x2a\x00\x00\x00\x08")
        with self.assertRaises(CorruptImageError):
            exif.summarize(b"MM\x00\x2a\x00\x00\xff\xff")


class XmpTest(unittest.TestCase):
    def test_remove_gps_blanks_attributes_and_elements(self):
        buf = bytearray(b.XMP_WITH_GPS)
        self.assertTrue(xmp.has_gps(buf))
        self.assertGreaterEqual(xmp.remove_gps(buf), 4)
        self.assertEqual(len(buf), len(b.XMP_WITH_GPS))
        self.assertFalse(xmp.has_gps(buf))
        self.assertNotIn(b"Tokyo", buf)
        self.assertNotIn(b"139,46", buf)
        self.assertIn(b"CreateDate", buf)  # GPS モードでは日時は残す
        self.assertTrue(xmp_is_well_formed(bytes(buf)))

    def test_remove_personal_keeps_hdr_and_orientation(self):
        buf = bytearray(b.XMP_WITH_GPS)
        xmp.remove_personal(buf)
        self.assertFalse(xmp.has_gps(buf))
        self.assertFalse(xmp.has_personal(buf))
        self.assertNotIn(b"Taro", buf)
        self.assertNotIn(b"CreateDate", buf)
        self.assertIn(b'hdrgm:Version="1.0"', buf)
        self.assertIn(b'tiff:Orientation="6"', buf)
        self.assertTrue(xmp_is_well_formed(bytes(buf)))


class JpegTest(unittest.TestCase):
    def test_inspect(self):
        data = b.make_jpeg(b.iphone_tiff(), b.XMP_WITH_GPS)
        info = mc.inspect_bytes(data)
        self.assertEqual(info.format, "jpeg")
        self.assertEqual((info.width, info.height), (4032, 3024))
        self.assertTrue(info.has_gps)
        self.assertEqual(info.gps_places, ["EXIF", "XMP"])
        self.assertEqual(info.orientation, 6)

    def test_remove_gps_same_length_and_image_untouched(self):
        data = b.make_jpeg(b.iphone_tiff(thumbnail=True), b.XMP_WITH_GPS, comment=b"hello")
        result = mc.clean_bytes(data, remove_gps=True)
        self.assertTrue(result.gps_removed)
        self.assertEqual(len(result.data), len(data))
        self.assertFalse(result.after.has_gps)
        self.assertTrue(result.after.has_exif)  # 機種などは残る
        self.assertIn(b"iPhone 15 Pro", result.data)
        self.assertIn(b"hello", result.data)
        sos = data.index(b"\xff\xda")
        self.assertEqual(result.data[sos:], data[sos:])  # 画像データは完全に同じ

    def test_remove_exif(self):
        data = b.make_jpeg(b.iphone_tiff(), b.XMP_WITH_GPS, comment=b"secret comment", iptc_city="Osaka")
        result = mc.clean_bytes(data, remove_gps=True, remove_exif=True)
        self.assertTrue(result.exif_removed)
        self.assertEqual(len(result.data), len(data))
        for word in (b"Apple", b"iPhone", b"2024:05:01", b"secret", b"Osaka", b"Taro", b"Tokyo"):
            self.assertNotIn(word, result.data)
        self.assertEqual(result.after.orientation, 6)
        self.assertIn(b"ICC_PROFILE", result.data)  # 色の情報は残す

    def test_iptc_city_removed_in_gps_mode(self):
        data = b.make_jpeg(b.iphone_tiff(with_gps=False), iptc_city="Osaka")
        info = mc.inspect_bytes(data)
        self.assertTrue(info.has_gps)
        self.assertIn("IPTC（地名）", info.gps_places)
        result = mc.clean_bytes(data)
        self.assertNotIn(b"Osaka", result.data)
        self.assertIn(b"Photoshop 3.0", result.data)

    def test_little_endian(self):
        data = b.make_jpeg(b.iphone_tiff(bo="<"))
        result = mc.clean_bytes(data)
        self.assertTrue(result.gps_removed)
        self.assertEqual(result.after.orientation, 6)

    def test_embedded_image_gps(self):
        secondary = b.make_jpeg(b.iphone_tiff(), width=1008, height=756, seed=9)
        data = b.make_jpeg(b.iphone_tiff(with_gps=False), secondary=secondary)
        info = mc.inspect_bytes(data)
        self.assertTrue(info.has_gps)
        self.assertEqual(info.gps_places, ["埋め込み画像2のEXIF"])
        result = mc.clean_bytes(data)
        self.assertFalse(result.after.has_gps)
        self.assertEqual(len(result.data), len(data))

    def test_no_metadata_is_copied_unchanged(self):
        data = b.make_jpeg()
        result = mc.clean_bytes(data, remove_gps=True, remove_exif=True)
        self.assertFalse(result.changed)
        self.assertEqual(result.data, data)

    def test_empty_gps_ifd(self):
        data = b.make_jpeg(b.iphone_tiff(empty_gps=True))
        info = mc.inspect_bytes(data)
        self.assertFalse(info.has_gps)
        self.assertTrue(info.gps_pointer)
        result = mc.clean_bytes(data)
        self.assertFalse(result.after.gps_pointer)
        self.assertFalse(result.gps_removed)  # 位置情報は元々なかった

    def test_truncated(self):
        data = b.make_jpeg(b.iphone_tiff())
        with self.assertRaises(CorruptImageError):
            mc.inspect_bytes(data[:40])

    def test_failed_removal_is_not_success(self):
        data = b.make_jpeg(b.iphone_tiff())
        with mock.patch.object(exif, "remove_gps", lambda buf: False):
            with self.assertRaises(VerificationError):
                mc.clean_bytes(data)

    def test_image_bytes_change_is_detected(self):
        data = b.make_jpeg(b.iphone_tiff())

        def broken(fmt, data, remove_gps, remove_exif):
            new, extents = original(fmt, data, remove_gps, remove_exif)
            return new[:-3] + b"\x00" + new[-2:], extents

        original = mc._clean_in_place
        with mock.patch.object(mc, "_clean_in_place", broken):
            with self.assertRaises(VerificationError):
                mc.clean_bytes(data)


class HeifTest(unittest.TestCase):
    def check_clean(self, data):
        info = mc.inspect_bytes(data)
        self.assertEqual(info.format, "heif")
        self.assertTrue(info.has_gps)
        result = mc.clean_bytes(data)
        self.assertTrue(result.gps_removed)
        self.assertEqual(len(result.data), len(data))
        self.assertFalse(result.after.has_gps)
        self.assertEqual(result.after.orientation, 6)
        self.assertIn(b"iPhone 15 Pro", result.data)
        return info, result

    def test_iphone_style(self):
        info, result = self.check_clean(b.make_heic(b.iphone_tiff(), b.XMP_WITH_GPS))
        self.assertEqual((info.width, info.height), (4032, 3024))
        self.assertEqual(info.gps_places, ["EXIF", "XMP"])
        self.assertNotIn(b"Tokyo", result.data)

    def test_exif_in_idat(self):
        self.check_clean(b.make_heic(b.iphone_tiff(), exif_in_idat=True))

    def test_split_exif_extents(self):
        _, result = self.check_clean(b.make_heic(b.iphone_tiff(), split_exif=True))
        self.assertIn(b"GAPGAPGAP", result.data)

    def test_exif_without_header(self):
        self.check_clean(b.make_heic(b.iphone_tiff(), iphone_header=False))

    def test_remove_exif(self):
        data = b.make_heic(b.iphone_tiff(), b.XMP_WITH_GPS)
        result = mc.clean_bytes(data, remove_gps=True, remove_exif=True)
        self.assertEqual(len(result.data), len(data))
        for word in (b"Apple", b"iPhone", b"2024:05:01", b"Taro", b"Tokyo"):
            self.assertNotIn(word, result.data)
        self.assertEqual(result.after.orientation, 6)

    def test_image_data_untouched(self):
        data = b.make_heic(b.iphone_tiff(), b.XMP_WITH_GPS)
        result = mc.clean_bytes(data, remove_gps=True, remove_exif=True)
        self.assertEqual(result.data[-300:], data[-300:])  # 主画像（mdat の末尾）

    def test_no_exif(self):
        data = b.make_heic()
        info = mc.inspect_bytes(data)
        self.assertFalse(info.has_gps)
        self.assertFalse(mc.clean_bytes(data).changed)

    def test_not_heif(self):
        with self.assertRaises(UnsupportedFormatError):
            mc.inspect_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom")


class PngTest(unittest.TestCase):
    def test_remove_gps(self):
        data = b.make_png(tiff=b.iphone_tiff(), xmp=b.XMP_WITH_GPS, xmp_compressed=True,
                          texts=[(b"Author", b"Taro")], with_time=True)
        info = mc.inspect_bytes(data)
        self.assertTrue(info.has_gps)
        self.assertEqual((info.width, info.height), (8, 6))
        result = mc.clean_bytes(data)
        self.assertTrue(result.gps_removed)
        self.assertFalse(result.after.has_gps)
        self.assertEqual(png.image_chunks(result.data), png.image_chunks(data))
        self.assertIn(b"Author", result.data)  # GPS モードでは他の情報は残す
        self.assertEqual(result.after.orientation, 6)

    def test_raw_profile_exif(self):
        data = b.make_png(raw_exif=b.iphone_tiff())
        info = mc.inspect_bytes(data)
        self.assertEqual(info.gps_places, ["EXIF（埋め込みプロファイル）"])
        result = mc.clean_bytes(data)
        self.assertFalse(result.after.has_gps)

    def test_remove_exif(self):
        data = b.make_png(tiff=b.iphone_tiff(), xmp=b.XMP_WITH_GPS, raw_exif=b.iphone_tiff(),
                          texts=[(b"Author", b"Taro"), (b"Comment", b"hi")], with_time=True)
        result = mc.clean_bytes(data, remove_gps=True, remove_exif=True)
        self.assertTrue(result.exif_removed)
        self.assertFalse(result.after.has_exif)
        for word in (b"Author", b"Taro", b"tIME", b"Apple", b"Tokyo"):
            self.assertNotIn(word, result.data)
        self.assertEqual(result.after.orientation, 6)
        self.assertEqual(png.image_chunks(result.data), png.image_chunks(data))

    def test_crc_is_valid(self):
        data = b.make_png(tiff=b.iphone_tiff(), xmp=b.XMP_WITH_GPS)
        out = mc.clean_bytes(data).data
        src = BytesSource(out)
        for chunk in png.parse_chunks(src):
            body = out[chunk.offset + 4:chunk.offset + 8 + chunk.length]
            crc = struct.unpack(">I", out[chunk.offset + 8 + chunk.length:chunk.offset + 12 + chunk.length])[0]
            self.assertEqual(zlib.crc32(body) & 0xFFFFFFFF, crc)


class FormatDetectionTest(unittest.TestCase):
    def test_unknown(self):
        with self.assertRaises(UnsupportedFormatError):
            mc.inspect_bytes(b"GIF89a" + bytes(100))

    def test_detect(self):
        self.assertEqual(mc.detect_format(b.make_jpeg()[:32]), "jpeg")
        self.assertEqual(mc.detect_format(b.make_png()[:32]), "png")
        self.assertEqual(mc.detect_format(b.make_heic()[:32]), "heif")


if __name__ == "__main__":
    unittest.main()
