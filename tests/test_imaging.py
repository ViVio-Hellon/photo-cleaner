"""画像の変換・サイズ変更のテスト（標準ライブラリだけで確かめられる部分）。

Pillow で出力を開いて画素を比べる確認は tests/test_integration.py（Pillow がある場合だけ）。
"""

import random
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core.imaging import converter, geometry, gif_codec, png_codec, raster as rs, webp_codec
from core.imaging.errors import CodecUnavailableError, ImageTooLargeError
from tests import builders as b


def sample(width=7, height=5, alpha=False, seed=1) -> rs.Raster:
    rng = random.Random(seed)
    data = bytearray()
    for _ in range(width * height):
        data += bytes((rng.randrange(256), rng.randrange(256), rng.randrange(256),
                       rng.randrange(256) if alpha else 255))
    return rs.Raster(width, height, bytes(data))


def pixel(r: rs.Raster, x: int, y: int) -> bytes:
    p = (y * r.width + x) * 4
    return r.data[p:p + 4]


class BytesMathTest(unittest.TestCase):
    def test_swar_matches_simple_math(self):
        rng = random.Random(7)
        for n in (1, 3, 8, 257):
            a = bytes(rng.randrange(256) for _ in range(n))
            c = bytes(rng.randrange(256) for _ in range(n))
            self.assertEqual(rs.sub_bytes(a, c), bytes((x - y) % 256 for x, y in zip(a, c)))
            self.assertEqual(rs.add_bytes(a, c), bytes((x + y) % 256 for x, y in zip(a, c)))


class RasterTest(unittest.TestCase):
    def test_rotations(self):
        r = sample(3, 2)
        r90 = rs.rotate_90(r)
        self.assertEqual((r90.width, r90.height), (2, 3))
        self.assertEqual(pixel(r90, 1, 0), pixel(r, 0, 0))  # 左上は、時計回りで右上へ
        self.assertEqual(pixel(rs.rotate_270(r), 0, 2), pixel(r, 0, 0))
        self.assertEqual(pixel(rs.rotate_180(r), 2, 1), pixel(r, 0, 0))
        self.assertEqual(pixel(rs.flip_horizontal(r), 2, 0), pixel(r, 0, 0))
        self.assertEqual(pixel(rs.flip_vertical(r), 0, 1), pixel(r, 0, 0))

    def test_orientation_round_trip(self):
        # 向き 6 の写真（横長に記録・縦長に表示）は、時計回りに 90 度で正しくなる
        r = sample(4, 3)
        self.assertEqual(rs.apply_orientation(r, 6).data, rs.rotate_90(r).data)
        self.assertEqual(rs.apply_orientation(r, 1).data, r.data)
        for o in range(1, 9):
            out = rs.apply_orientation(r, o)
            self.assertEqual((out.width, out.height), rs.oriented_size(4, 3, o))

    def test_crop_pad_flatten(self):
        r = sample(5, 4, alpha=True)
        c = rs.crop(r, 1, 1, 3, 2)
        self.assertEqual(pixel(c, 0, 0), pixel(r, 1, 1))
        p = rs.pad(c, 7, 6, 2, 2)
        self.assertEqual(pixel(p, 0, 0), b"\xff\xff\xff\xff")
        self.assertEqual(pixel(p, 2, 2), pixel(c, 0, 0))
        self.assertTrue(rs.flatten(r).is_opaque())
        with self.assertRaises(ValueError):
            rs.crop(r, 4, 0, 3, 1)

    def test_resize(self):
        solid = rs.Raster(10, 6, b"\x10\x20\x30\xff" * 60)
        small = rs.resize(solid, 3, 2)
        self.assertEqual(small.data, b"\x10\x20\x30\xff" * 6)  # 単色は単色のまま
        big = rs.resize(sample(3, 3), 8, 8)
        self.assertEqual((big.width, big.height), (8, 8))

    def test_size_limit(self):
        with self.assertRaises(ImageTooLargeError):
            rs.check_size(70_000, 10)


class GeometryTest(unittest.TestCase):
    def test_size_from_ratio(self):
        self.assertEqual(geometry.size_from_ratio((16, 9), (4032, 3024), width=1920), (1920, 1080))
        self.assertEqual(geometry.size_from_ratio((3, 4), (4032, 3024), height=1600), (1200, 1600))
        self.assertEqual(geometry.size_from_ratio(None, (4032, 3024), width=1000), (1000, 750))  # 元の比率

    def test_parse_ratio(self):
        self.assertEqual(geometry.parse_ratio("4:3"), (4, 3))
        self.assertEqual(geometry.parse_ratio("16：9"), (16, 9))
        self.assertEqual(geometry.parse_ratio("1.91:1"), (191, 100))
        with self.assertRaises(ValueError):
            geometry.parse_ratio("abc")

    def test_crop_plan_keeps_center(self):
        plan = geometry.plan((4032, 3024), (1920, 1080), geometry.FIT_CROP)
        self.assertEqual(plan.crop, (0, 378, 4032, 2268))  # 上下を同じだけ切る
        self.assertEqual(plan.scaled, (1920, 1080))
        self.assertFalse(plan.needs_pad)

    def test_pad_plan_centers_image(self):
        plan = geometry.plan((3024, 4032), (1080, 1080), geometry.FIT_PAD)
        self.assertEqual(plan.scaled, (810, 1080))
        self.assertEqual(plan.offset, (135, 0))
        self.assertTrue(plan.needs_pad)

    def test_same_size_is_untouched(self):
        plan = geometry.plan((100, 50), (100, 50))
        self.assertFalse(plan.needs_crop or plan.needs_scale or plan.needs_pad)

    def test_validate(self):
        with self.assertRaises(ValueError):
            geometry.validate_size(0, 10)
        with self.assertRaises(ValueError):
            geometry.validate_size(20_000, 10)


class CodecTest(unittest.TestCase):
    def test_png_round_trip(self):
        for alpha in (False, True):
            r = sample(13, 9, alpha=alpha)
            data = png_codec.encode_png(r)
            self.assertEqual(png_codec.read_size(data), (13, 9))
            self.assertEqual(png_codec.decode_png(data).data, r.data)

    def test_png_decode_builder_file(self):
        image = png_codec.decode_png(b.make_png(width=8, height=6, tiff=b.iphone_tiff()))
        self.assertEqual((image.width, image.height), (8, 6))

    def test_gif_round_trip_exact_colors(self):
        rng = random.Random(3)
        colors = [bytes((rng.randrange(256), rng.randrange(256), rng.randrange(256), 255)) for _ in range(40)]
        r = rs.Raster(64, 48, b"".join(rng.choice(colors) for _ in range(64 * 48)))
        data = gif_codec.encode_gif(r)
        self.assertEqual(gif_codec.read_size(data), (64, 48))
        self.assertEqual(gif_codec.decode_gif(data).data, r.data)

    def test_gif_many_colors(self):
        data = gif_codec.encode_gif(sample(50, 40))  # 256 色を超える → 決まった 252 色
        self.assertEqual(gif_codec.decode_gif(data).width, 50)

    def test_webp_structure(self):
        data = webp_codec.encode_webp(sample(17, 11, alpha=True))
        self.assertEqual(data[:4], b"RIFF")
        self.assertEqual(struct.unpack("<I", data[4:8])[0] + 8, len(data))
        self.assertEqual(webp_codec.read_size(data), (17, 11))

    def test_webp_too_large(self):
        with self.assertRaises(ImageTooLargeError):
            webp_codec.encode_webp(rs.Raster(16_385, 1, bytes(16_385 * 4)))

    def test_huffman_lengths_limited(self):
        counts = {i: 2 ** i for i in range(30)}  # 偏りが大きいと長くなりがち
        lengths = webp_codec.code_lengths(counts, 30, 15)
        self.assertLessEqual(max(lengths), 15)
        self.assertAlmostEqual(sum(2.0 ** -n for n in lengths if n), 1.0)  # 符号として完全


class ConverterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.wic = mock.patch.object(converter.wic, "is_available", return_value=False)
        self.wic.start()

    def tearDown(self):
        self.wic.stop()
        self.tmp.cleanup()

    def write_png(self, name="photo.png", width=40, height=30, orientation=None) -> Path:
        tiff = None
        if orientation:
            tiff = b.make_tiff(">", [b.short_entry(0x0112, orientation)])
        path = self.dir / name
        path.write_bytes(b.make_png(width=width, height=height, tiff=tiff))
        return path

    def test_probe_applies_orientation(self):
        info = converter.probe(self.write_png(orientation=6))
        self.assertEqual((info.width, info.height), (30, 40))
        self.assertEqual(info.stored_size, (40, 30))

    def test_convert_formats_and_never_overwrite(self):
        src = self.write_png()
        original = src.read_bytes()
        outputs = []
        for target in ("png", "webp", "gif"):
            result = converter.convert(converter.ConvertRequest(src, target))
            self.assertEqual((result.width, result.height), (40, 30))
            outputs.append(result.output)
        self.assertEqual(src.read_bytes(), original)  # 元の画像はそのまま
        self.assertEqual([p.name for p in outputs], ["photo_変換.png", "photo.webp", "photo.gif"])
        again = converter.convert(converter.ConvertRequest(src, "webp"))
        self.assertEqual(again.output.name, "photo_1.webp")  # 既存の photo.webp は上書きしない

    def test_resize_with_ratio(self):
        src = self.write_png(width=40, height=30)
        size = geometry.size_from_ratio((1, 1), (40, 30), width=20)
        for fit in (geometry.FIT_CROP, geometry.FIT_PAD):
            result = converter.convert(converter.ConvertRequest(
                src, "png", resize=converter.ResizeSpec(size[0], size[1], fit)))
            image = png_codec.decode_png(result.output.read_bytes())
            self.assertEqual((image.width, image.height), (20, 20))
            self.assertIn("_20x20", result.output.name)
            if fit == geometry.FIT_PAD:
                self.assertEqual(pixel(image, 0, 0), b"\xff\xff\xff\xff")  # 上下に白い余白

    def test_orientation_is_applied_to_pixels(self):
        src = self.write_png(orientation=6)
        result = converter.convert(converter.ConvertRequest(src, "png"))
        image = png_codec.decode_png(result.output.read_bytes())
        self.assertEqual((image.width, image.height), (30, 40))

    def test_heic_rotation_is_read(self):
        path = self.dir / "IMG_0001.HEIC"
        path.write_bytes(b.make_heic(b.iphone_tiff(), width=4032, height=3024, rotation=3))
        info = converter.probe(path)
        self.assertEqual(info.rotation, 3)  # 反時計回りに 270 度 = 時計回りに 90 度
        self.assertEqual(info.orientation, 6)
        self.assertEqual((info.width, info.height), (3024, 4032))

    def test_jpeg_needs_windows(self):
        with self.assertRaises(CodecUnavailableError):
            converter.convert(converter.ConvertRequest(self.write_png(), "jpg"))
        with self.assertRaises(CodecUnavailableError):
            jpeg_path = self.dir / "a.jpg"
            jpeg_path.write_bytes(b.make_jpeg(width=10, height=10))
            converter.convert(converter.ConvertRequest(jpeg_path, "png"))
        self.assertEqual([p.name for p in self.dir.iterdir() if p.suffix == ".jpg"], ["a.jpg"])


if __name__ == "__main__":
    unittest.main()
