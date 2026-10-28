"""A4 に並べて印刷する機能のテスト（並べ方の計算と、ページを描く手順）。

プリンターへの出力（Windows の GDI）はここでは動かせないため、同じ描く手順を
確認用の画像に描いて、写真の位置・大きさ・文字を確かめる。
"""

import struct
import tempfile
import unittest
from pathlib import Path

from core.formats import exif
from core.imaging import converter, png_codec, raster as rs
from core.printing import job, layout as lay, render, win_printer
from tests import builders as b


def solid_png(width: int, height: int, rgb) -> bytes:
    pixel = bytes((rgb[2], rgb[1], rgb[0], 255))
    return png_codec.encode_png(rs.Raster(width, height, pixel * (width * height)))


def pixel_at(page: rs.Raster, x: int, y: int):
    p = (y * page.width + x) * 4
    blue, green, red = page.data[p:p + 3]
    return red, green, blue


class LayoutTest(unittest.TestCase):
    def test_four_on_a4_portrait(self):
        frame = lay.page_frame(lay.PrintSettings(arrangement="4", page_numbers=False, margin_mm=10))
        self.assertEqual(frame.per_page, 4)
        first, last = frame.slots[0].photo, frame.slots[-1].photo
        self.assertAlmostEqual(first.x, 10)
        self.assertAlmostEqual(first.y, 10)
        self.assertAlmostEqual(last.right, 200)
        self.assertAlmostEqual(last.bottom, 287)
        self.assertAlmostEqual(first.w, (190 - 4) / 2)

    def test_landscape_swaps_grid(self):
        portrait = lay.page_frame(lay.PrintSettings(arrangement="6"))
        landscape = lay.page_frame(lay.PrintSettings(arrangement="6", orientation=lay.LANDSCAPE))
        self.assertEqual(portrait.size, (210, 297))
        self.assertEqual(landscape.size, (297, 210))
        self.assertEqual(len({s.cell.x for s in portrait.slots}), 2)  # 縦は 2 列 × 3 行
        self.assertEqual(len({s.cell.x for s in landscape.slots}), 3)  # 横は 3 列 × 2 行

    def test_title_caption_footer(self):
        frame = lay.page_frame(lay.PrintSettings(arrangement="1", title="記録", caption=lay.CAPTION_NAME,
                                                   margin_mm=10))
        self.assertIsNotNone(frame.title)
        self.assertIsNotNone(frame.footer)
        slot = frame.slots[0]
        self.assertAlmostEqual(slot.photo.y, 10 + lay.TITLE_MM)
        self.assertAlmostEqual(slot.caption.h, lay.CAPTION_MM)
        self.assertAlmostEqual(slot.caption.bottom, 297 - 10 - lay.FOOTER_MM)

    def test_fixed_size_photos(self):
        frame = lay.page_frame(lay.PrintSettings(arrangement="L"))
        self.assertEqual(frame.per_page, 4)  # A4 縦に L 判は 2 × 2
        for slot in frame.slots:
            self.assertAlmostEqual(slot.photo.w, 89)
            self.assertAlmostEqual(slot.photo.h, 127)
            self.assertGreaterEqual(slot.photo.x, 10)
        two_l = lay.page_frame(lay.PrintSettings(arrangement="2L"))
        self.assertEqual(two_l.per_page, 2)  # 横向きの枠にすれば 2 枚入る
        self.assertAlmostEqual(two_l.slots[0].photo.w, 178)
        with self.assertRaises(ValueError):
            lay.page_frame(lay.PrintSettings(arrangement="2L", margin_mm=60))

    def test_paginate(self):
        frame = lay.page_frame(lay.PrintSettings(arrangement="4"))
        self.assertEqual([len(p) for p in lay.paginate(list(range(9)), frame)], [4, 4, 1])
        self.assertEqual(lay.page_count(9, frame), 3)
        self.assertEqual(lay.page_count(0, frame), 0)

    def test_place_and_rotate(self):
        box = lay.Rect(0, 0, 100, 50)
        self.assertTrue(lay.should_rotate((3000, 4000), box, True))
        self.assertFalse(lay.should_rotate((3000, 4000), box, False))
        self.assertFalse(lay.should_rotate((4000, 3000), box, True))
        whole = lay.place((4000, 3000), box, lay.FIT_WHOLE, False)
        self.assertAlmostEqual(whole.h, 50)
        self.assertAlmostEqual(whole.w, 50 * 4 / 3)
        self.assertAlmostEqual(whole.x, (100 - whole.w) / 2)  # 真ん中に置く
        self.assertEqual(lay.place((4000, 3000), box, lay.FIT_FILL, False), box)

    def test_decode_size(self):
        # A4 いっぱい（190mm）に 600dpi で描く → 300dpi 相当で読み込む
        dest_mm = (190.0, 142.5)
        dest_px = (round(190 / 25.4 * 600), round(142.5 / 25.4 * 600))
        w, h = lay.decode_size((4000, 3000), dest_px, dest_mm, lay.FIT_WHOLE, False)
        self.assertAlmostEqual(w, 190 / 25.4 * 300, delta=2)
        # 小さな写真は拡大しない（プリンターに任せる）
        self.assertEqual(lay.decode_size((400, 300), dest_px, dest_mm, lay.FIT_WHOLE, False), (400, 300))
        # 加工するときは、印刷の細かさまで拡大して読み込む（300dpi まで）
        w, h = lay.decode_size((400, 300), dest_px, dest_mm, lay.FIT_WHOLE, False, upscale=True)
        self.assertAlmostEqual(w, 190 / 25.4 * 300, delta=2)
        # 回すときは、元の写真の縦横を入れ替えて考える
        self.assertEqual(lay.decode_size((300, 400), dest_px, dest_mm, lay.FIT_WHOLE, True), (400, 300))

    def test_to_device(self):
        rect = lay.Rect(25.4, 50.8, 25.4, 12.7)
        self.assertEqual(lay.to_device(rect, (600, 600)), (600, 1200, 600, 300))
        self.assertEqual(lay.to_device(rect, (600, 600), (100, 50)), (500, 1150, 600, 300))

    def test_captions(self):
        self.assertEqual(lay.format_taken("2024:07:01 09:30:15"), "2024/07/01 09:30")
        self.assertEqual(lay.format_taken(None), "")
        self.assertEqual(lay.caption_text(lay.CAPTION_NAME_DATE, "a.jpg", "2024:07:01 09:30:15"),
                         "a.jpg　2024/07/01 09:30")
        self.assertEqual(lay.caption_text(lay.CAPTION_NAME_DATE, "a.jpg", None), "a.jpg")
        self.assertEqual(lay.caption_text(lay.CAPTION_DATE, "a.jpg", None), "")
        self.assertEqual(lay.caption_text(lay.CAPTION_NONE, "a.jpg", "2024:07:01 09:30:15"), "")


class TakenDateTest(unittest.TestCase):
    def test_read_datetime(self):
        self.assertEqual(exif.read_datetime(b.iphone_tiff()), "2024:05:01 12:34:56")
        self.assertEqual(exif.read_datetime(b.iphone_tiff("<")), "2024:05:01 12:34:56")
        only_ifd0 = b.make_tiff(">", [b.ascii_entry(0x0132, "2023:01:02 03:04:05")])
        self.assertEqual(exif.read_datetime(only_ifd0), "2023:01:02 03:04:05")
        self.assertIsNone(exif.read_datetime(b.make_tiff(">", [b.short_entry(0x0112, 1)])))
        self.assertIsNone(exif.read_datetime(b"broken"))

    def test_probe_has_taken(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.png"
            path.write_bytes(b.make_png(tiff=b.iphone_tiff(orientation=1)))
            self.assertEqual(converter.probe(path).taken, "2024:05:01 12:34:56")


class PageDrawingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name: str, data: bytes) -> Path:
        path = self.dir / name
        path.write_bytes(data)
        return path

    def test_draws_photos_in_place(self):
        red = self.write("red.png", solid_png(400, 300, (220, 20, 20)))
        blue = self.write("blue.png", solid_png(300, 400, (20, 20, 220)))
        broken = self.write("broken.jpg", b"\xff\xd8\xff" + b"broken")
        photos = job.inspect_photos([red, blue, broken])
        self.assertEqual([p.ok for p in photos], [True, True, False])
        settings = lay.PrintSettings(arrangement="4", caption=lay.CAPTION_NAME, title="第2ライン")
        frame = lay.page_frame(settings)
        pages = job.plan_pages(photos, settings, frame)
        self.assertEqual(len(pages), 1)
        painter = render.RasterPainter(frame.size, dpi=50)
        drawn, issues = render.draw_page(painter, pages[0], frame, settings)
        self.assertEqual(drawn, 2)
        self.assertEqual(len(issues), 1)
        self.assertEqual(painter.placeholders, ["読み込めません：broken.jpg"])
        page = painter.raster()
        for placed, color in zip(pages[0].placed[:2], ((220, 20, 20), (20, 20, 220))):
            x, y, w, h = lay.to_device(placed.drawn, painter.dpi)
            self.assertEqual(pixel_at(page, x + w // 2, y + h // 2), color)
            self.assertEqual(pixel_at(page, x + 2, y + 2), color)
        # 写真全体を入れる：横長の写真は枠の上下に紙の白が残る
        slot = pages[0].placed[0].slot.photo
        sx, sy, sw, sh = lay.to_device(slot, painter.dpi)
        self.assertEqual(pixel_at(page, sx + sw // 2, sy + 1), (255, 255, 255))
        texts = [t for t, _ in painter.texts]
        self.assertEqual(texts, ["第2ライン", "red.png", "blue.png", "broken.jpg", "1 / 1"])

    def test_fill_and_rotate(self):
        wide = self.write("wide.png", solid_png(400, 100, (30, 160, 60)))
        photos = job.inspect_photos([wide])
        settings = lay.PrintSettings(arrangement="2", fit=lay.FIT_FILL, auto_rotate=True, page_numbers=False)
        frame = lay.page_frame(settings)
        placed = job.plan_pages(photos, settings, frame)[0].placed[0]
        self.assertFalse(placed.rotate)  # 2 枚並べの枠は横長なので回さない
        settings = lay.PrintSettings(arrangement="1", fit=lay.FIT_FILL, auto_rotate=True, page_numbers=False)
        frame = lay.page_frame(settings)
        placed = job.plan_pages(photos, settings, frame)[0].placed[0]
        self.assertTrue(placed.rotate)  # 1 枚の枠は縦長なので、横長の写真を回す
        painter = render.RasterPainter(frame.size, dpi=30)
        render.draw_page(painter, job.plan_pages(photos, settings, frame)[0], frame, settings)
        (x, y, w, h), decoded = painter.images[0]
        self.assertEqual((x, y, w, h), lay.to_device(frame.slots[0].photo, painter.dpi))  # 枠いっぱい
        self.assertGreater(decoded[1], decoded[0])  # 回した結果、縦長で読み込んでいる
        self.assertEqual(pixel_at(painter.raster(), x + 1, y + 1), (30, 160, 60))

    def test_enhance_upscales_then_sharpens(self):
        small = self.write("small.png", solid_png(40, 30, (90, 90, 90)))
        photos = job.inspect_photos([small])
        for mode, expect_upscale in (("none", False), ("sharp", False), ("strong", False), ("smooth", True)):
            with self.subTest(mode=mode):
                settings = lay.PrintSettings(arrangement="1", page_numbers=False, enhance=mode)
                frame = lay.page_frame(settings)
                painter = render.RasterPainter(frame.size, dpi=40)
                drawn, _ = render.draw_page(painter, job.plan_pages(photos, settings, frame)[0], frame, settings)
                self.assertEqual(drawn, 1)
                (x, y, w, h), decoded = painter.images[0]
                if expect_upscale:
                    # 滑らかに：印刷の細かさまで拡大してからならす（縦横比を保つための 1 点の違いは許す）
                    self.assertLessEqual(abs(decoded[0] - w), 1)
                    self.assertLessEqual(abs(decoded[1] - h), 1)
                else:
                    self.assertEqual(decoded, (40, 30))  # 元の細かさで加工し、拡大はプリンターに任せる
                self.assertEqual(pixel_at(painter.raster(), x + w // 2, y + h // 2), (90, 90, 90))

    def test_steps_within_one_photo(self):
        photo = self.write("p.png", solid_png(60, 40, (10, 200, 10)))
        settings = lay.PrintSettings(arrangement="1", page_numbers=False, enhance="strong")
        frame = lay.page_frame(settings)
        page = job.plan_pages(job.inspect_photos([photo]), settings, frame)[0]
        steps = []
        render.draw_page(render.RasterPainter(frame.size, dpi=30), page, frame, settings,
                         on_step=lambda placed, part, text: steps.append((part, text)))
        parts = [p for p, _ in steps]
        self.assertEqual(parts, sorted(parts))  # 戻らない
        self.assertEqual(parts[0], 0.0)
        self.assertEqual(parts[-1], 0.9)
        self.assertTrue(any("強く" in t for _, t in steps))  # 加工中であることを知らせる
        self.assertTrue(any("強さ3" in t for _, t in steps))

    def test_strength_reaches_print(self):
        # ぼやけた縦の境目：強さを上げるほど、境目の暗い側が暗く印刷される
        row = [60] * 30 + [90, 130, 170] + [200] * 30
        width = len(row)
        data = b"".join(bytes((v, v, v, 255)) for _ in range(40) for v in row)
        photo = self.write("edge.png", png_codec.encode_png(rs.Raster(width, 40, data)))
        values = []
        for level in (1, 5):
            settings = lay.PrintSettings(arrangement="1", page_numbers=False, enhance="strong", enhance_level=level)
            frame = lay.page_frame(settings)
            page = job.plan_pages(job.inspect_photos([photo]), settings, frame)[0]
            image = render.load_for_print(page.placed[0], settings, (50, 50))
            values.append(image.data[(20 * image.width + 30) * 4])
        self.assertGreater(values[0], values[1])

    def test_cancel_during_photo_is_not_an_error(self):
        from utils.file_utils import Cancelled

        photo = self.write("p.png", solid_png(60, 40, (10, 200, 10)))
        settings = lay.PrintSettings(arrangement="1", page_numbers=False, enhance="sharp")
        frame = lay.page_frame(settings)
        page = job.plan_pages(job.inspect_photos([photo]), settings, frame)[0]

        def stop(placed, part, text):
            if part > 0:
                raise Cancelled()
        with self.assertRaises(Cancelled):  # 「読み込めません」として記録しない
            render.draw_page(render.RasterPainter(frame.size, dpi=30), page, frame, settings, on_step=stop)

    def test_page_numbers_across_pages(self):
        paths = [self.write(f"{i}.png", solid_png(40, 30, (i * 20, 0, 0))) for i in range(5)]
        settings = lay.PrintSettings(arrangement="2")
        pages = job.plan_pages(job.inspect_photos(paths), settings)
        self.assertEqual([p.footer_text() for p in pages], ["1 / 3", "2 / 3", "3 / 3"])
        self.assertEqual([len(p.placed) for p in pages], [2, 2, 1])


class PrinterHelpersTest(unittest.TestCase):
    def test_read_devmode(self):
        data = bytearray(120)
        struct.pack_into("<hh", data, 76, 2, 9)
        struct.pack_into("<h", data, 86, 3)
        self.assertEqual(win_printer.read_devmode(bytes(data)), (9, lay.LANDSCAPE, 3))
        self.assertEqual(win_printer.read_devmode(b""), (0, lay.PORTRAIT, 1))

    def test_patch_devmode(self):
        data = bytearray(220)
        struct.pack_into("<I", data, 72, 0x4 | 0x8)  # 用紙の長さ・幅の指定が入っている
        patched = win_printer.patch_devmode(bytes(data), lay.LANDSCAPE, a4=True, copies=3)
        self.assertEqual(win_printer.read_devmode(patched), (9, lay.LANDSCAPE, 3))
        fields = struct.unpack_from("<I", patched, 72)[0]
        self.assertTrue(fields & win_printer.DM_ORIENTATION and fields & win_printer.DM_PAPERSIZE)
        self.assertTrue(fields & win_printer.DM_COPIES and fields & win_printer.DM_COLLATE)
        self.assertFalse(fields & 0xC)  # A4 を優先させる（長さ・幅の指定は外す）
        self.assertEqual(struct.unpack_from("<h", patched, 100)[0], 1)  # 1 部ずつまとめて
        self.assertEqual(len(patched), len(data))  # プリンター固有の部分はそのまま
        portrait = win_printer.patch_devmode(patched, lay.PORTRAIT)
        self.assertEqual(win_printer.read_devmode(portrait), (9, lay.PORTRAIT, 3))
        self.assertEqual(win_printer.patch_devmode(b"short", lay.PORTRAIT), b"short")

    def test_parse_pages(self):
        self.assertEqual(win_printer.parse_pages("2", 5), (2, 2))
        self.assertEqual(win_printer.parse_pages("2-4", 5), (2, 4))
        self.assertEqual(win_printer.parse_pages("２〜５", 5), (2, 5))
        self.assertEqual(win_printer.parse_pages(" 1 - 3 ", 5), (1, 3))
        for bad in ("", "0", "3-2", "6", "a", "1-2-3"):
            with self.subTest(text=bad), self.assertRaises(ValueError):
                win_printer.parse_pages(bad, 5)

    def test_printer_names(self):
        self.assertTrue(win_printer.PrinterInfo("Microsoft Print to PDF").is_pdf)
        self.assertFalse(win_printer.PrinterInfo("EPSON LP-S180DN").is_pdf)
        self.assertIn("いつも使う", win_printer.PrinterInfo("EPSON LP-S180DN", True).label())

    def test_available_only_on_windows(self):
        import sys

        self.assertEqual(win_printer.is_available(), sys.platform.startswith("win"))


if __name__ == "__main__":
    unittest.main()
