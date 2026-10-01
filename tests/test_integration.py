"""実際の画像ライブラリで作った写真を使う追加検証（開発用 PC 向け）。

Pillow・pillow-heif・exiftool が入っている場合だけ実行し、無ければスキップする。
（Photo Cleaner 本体はこれらを一切使わない。検証のための「第三者の目」として使う）

確認すること:
- GPS / EXIF を削除した後も、画像として正しく開けること
- 画素が 1 つも変わっていないこと
- exiftool で見ても GPS が残っていないこと
"""

import importlib.util
import io
import shutil
import subprocess
import unittest

from core import metadata_cleaner as mc

HAS_PIL = importlib.util.find_spec("PIL") is not None
HAS_HEIF = importlib.util.find_spec("pillow_heif") is not None
HAS_EXIFTOOL = shutil.which("exiftool") is not None


def make_photo(fmt: str) -> bytes:
    from PIL import Image

    if fmt == "HEIF":
        import pillow_heif

        pillow_heif.register_heif_opener()
    img = Image.new("RGB", (96, 64))
    img.putdata([((x * 3) % 256, (y * 4) % 256, (x + y) % 256) for y in range(64) for x in range(96)])
    exif = Image.Exif()
    exif[0x010F] = "Apple"
    exif[0x0110] = "iPhone 15 Pro"
    exif[0x0112] = 6
    exif[0x8825] = {1: "N", 2: (35.0, 40.0, 51.6), 3: "E", 4: (139.0, 46.0, 1.2), 6: 40.0}
    buf = io.BytesIO()
    img.save(buf, format=fmt, exif=exif.tobytes(), **({"quality": 95} if fmt == "JPEG" else {}))
    return buf.getvalue()


def pixels(data: bytes):
    from PIL import Image

    if HAS_HEIF:
        import pillow_heif

        pillow_heif.register_heif_opener()
    with Image.open(io.BytesIO(data)) as img:
        return list(img.convert("RGB").getdata())


@unittest.skipUnless(HAS_PIL, "Pillow が無いためスキップ")
class PillowIntegrationTest(unittest.TestCase):
    def check(self, fmt: str):
        data = make_photo(fmt)
        self.assertTrue(mc.inspect_bytes(data).has_gps)
        for remove_exif in (False, True):
            with self.subTest(fmt=fmt, remove_exif=remove_exif):
                result = mc.clean_bytes(data, remove_gps=True, remove_exif=remove_exif)
                self.assertTrue(result.gps_removed)
                self.assertEqual(pixels(result.data), pixels(data))
                if HAS_EXIFTOOL:
                    out = subprocess.run(["exiftool", "-a", "-G1", "-s", "-"], input=result.data,
                                         capture_output=True, check=True).stdout.decode("utf-8", "replace")
                    self.assertNotIn("GPSLatitude", out)
                    self.assertIn("Orientation", out)
                    self.assertEqual("iPhone 15 Pro" in out, not remove_exif)

    def test_jpeg(self):
        self.check("JPEG")

    def test_png(self):
        self.check("PNG")

    @unittest.skipUnless(HAS_HEIF, "pillow-heif が無いためスキップ")
    def test_heic(self):
        self.check("HEIF")


@unittest.skipUnless(HAS_PIL, "Pillow が無いためスキップ")
class ConversionIntegrationTest(unittest.TestCase):
    """自前の書き出し（WebP・PNG・GIF）を、Pillow で開いて画素を比べる。"""

    def photo(self, alpha: bool = False):
        from PIL import Image

        img = Image.new("RGBA", (157, 103))
        img.putdata([((x * 5) % 256, (y * 7) % 256, (x * y) % 256, (x + y) % 256 if alpha else 255)
                     for y in range(103) for x in range(157)])
        return img

    def raster_of(self, img):
        from core.imaging import raster as rs

        return rs.from_rgba(img.width, img.height, img.tobytes())

    def test_webp_is_pixel_exact(self):
        from PIL import Image

        from core.imaging.webp_codec import encode_webp

        for alpha in (False, True):
            img = self.photo(alpha)
            out = Image.open(io.BytesIO(encode_webp(self.raster_of(img))))
            self.assertEqual(out.convert("RGBA").tobytes(), img.tobytes())

    def test_png_is_pixel_exact(self):
        from PIL import Image

        from core.imaging.png_codec import encode_png

        for alpha in (False, True):
            img = self.photo(alpha)
            out = Image.open(io.BytesIO(encode_png(self.raster_of(img))))
            self.assertEqual(out.convert("RGBA").tobytes(), img.tobytes())

    def test_gif_opens(self):
        from PIL import Image

        from core.imaging.gif_codec import encode_gif

        out = Image.open(io.BytesIO(encode_gif(self.raster_of(self.photo()))))
        out.load()
        self.assertEqual(out.size, (157, 103))


if __name__ == "__main__":
    unittest.main()
