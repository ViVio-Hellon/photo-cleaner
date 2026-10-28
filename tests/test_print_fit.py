"""印刷が余白（既定 5mm）の内側に確実に収まるかを、全部の組み合わせで確かめるテスト。

プリンター（Windows の GDI）はここでは動かせないため、印刷と同じ描く手順（render.draw_page）を
「描いた範囲を点（ドット）で記録するだけの描く先」に描き、次を確かめる。

  ・どの写真・文字・ページ番号・「読み込めません」の枠も、用紙の端から余白（5mm 以上）の内側にある
  ・プリンターが物理的に印刷できない縁があれば、その外（印刷できる範囲）にも出ない
  ・文字は 1 行の高さが枠に入る（DrawText は枠で切るので、枠が低いと文字が欠ける）

組み合わせ：並べ方 12 種 × 向き × 文字 × タイトル × ページ番号 × 合わせ方 × 回す × 余白 4 種
× プリンターの縁 6 種 × 細かさ（dpi）4 種。写真は縦長・横長・正方形・極端に細長いものを混ぜる。
"""

import itertools
import math
import unittest
from pathlib import Path
from unittest import mock

from core.imaging import converter, raster as rs
from core.printing import job, layout as lay, render, win_printer


# プリンターの印刷できない縁（ミリ。左・上・右・下）
EDGES = [
    (0.0, 0.0, 0.0, 0.0),  # Microsoft Print to PDF など（縁なし）
    (4.23, 4.23, 4.23, 4.23),  # よくあるレーザープリンター（1/6 インチ）
    (3.0, 3.0, 3.0, 5.0),  # インクジェット（下が 5mm ちょうど）
    (3.4, 3.0, 3.4, 12.7),  # 下が広いインクジェット（1/2 インチ）
    (6.35, 6.35, 6.35, 6.35),  # 縁が 5mm より広いプリンター
    (5.0, 4.99, 5.01, 0.0),  # 境目ちょうどの値
]
DPIS = [(600, 600), (300, 300), (360, 360), (1200, 600)]
MARGINS = [5.0, 10.0, 15.0, 20.0]
PHOTO_SIZES = [(4032, 3024), (3024, 4032), (1000, 1000), (6000, 400), (400, 6000), (640, 480), (17, 23)]


def photo(i: int, size) -> job.PrintPhoto:
    name = f"IMG_{i:04d}_とても長いファイル名の写真_第2ライン段替え作業の記録.jpg"
    info = converter.SourceInfo(Path(name), "jpeg", size[0], size[1], taken="2024:07:01 09:30:15")
    return job.PrintPhoto(Path(name), info)


def simulated_printer(paper_mm, edges_mm, dpi):
    """用紙と縁から、プリンターが返す GetDeviceCaps の値を作る。"""
    paper_px = (round(paper_mm[0] / 25.4 * dpi[0]), round(paper_mm[1] / 25.4 * dpi[1]))
    left, top, right, bottom = (math.ceil(e / 25.4 * d) for e, d in zip(edges_mm, (dpi[0], dpi[1]) * 2))
    caps = {win_printer.LOGPIXELSX: dpi[0], win_printer.LOGPIXELSY: dpi[1],
            win_printer.PHYSICALWIDTH: paper_px[0], win_printer.PHYSICALHEIGHT: paper_px[1],
            win_printer.PHYSICALOFFSETX: left, win_printer.PHYSICALOFFSETY: top,
            win_printer.HORZRES: paper_px[0] - left - right, win_printer.VERTRES: paper_px[1] - top - bottom}
    return win_printer.page_metrics(caps.__getitem__)


class DotPainter:
    """描いた範囲を、プリンターの点で記録するだけの描く先（win_printer._Painter と同じ呼ばれ方）。"""

    def __init__(self, dpi, offset):
        self.dpi, self.offset = dpi, offset
        self.drawn = []  # (何を, (x, y, 幅, 高さ))
        self.short_text = []  # 1 行の高さが枠に入らない文字

    def image(self, raster, rect):
        self.drawn.append(("写真", lay.to_device(rect, self.dpi, self.offset)))

    def text(self, text, rect, height_mm, align="center", bold=False):
        if not text:
            return
        self.drawn.append((f"文字「{text[:10]}」", lay.to_device(rect, self.dpi, self.offset)))
        if height_mm * lay.TEXT_LINE > rect.h + 1e-9:
            self.short_text.append(text)

    def placeholder(self, rect, message):  # win_printer._Painter と同じく、枠を塗ってから文字を書く
        self.drawn.append(("読み込めません", lay.to_device(rect, self.dpi, self.offset)))
        self.text(message, rect, lay.PLACEHOLDER_TEXT_MM)


class PrintFitTest(unittest.TestCase):
    def setUp(self):
        dummy = rs.Raster(2, 2, b"\x80\x80\x80\xff" * 4)
        # 写真の中身は読まない（呼ばれた記録を残す mock は遅いので、ただの関数に差し替える）
        patcher = mock.patch.object(render, "load_for_print", lambda *args, **kwargs: dummy)
        patcher.start()
        self.addCleanup(patcher.stop)
        photos = [photo(i, size) for i, size in enumerate(PHOTO_SIZES)]
        photos.insert(3, job.PrintPhoto(Path("壊れた写真.jpg")))  # 読めない写真（灰色の枠と文字）
        self.photos = photos

    def check_page_dots(self, painter, metrics, settings, where):
        """記録した点の範囲が、余白の内側・印刷できる範囲の内側にあるか。"""
        width, height = settings.page_size()
        left, top, right, bottom = lay.margins(settings)
        (dx, dy), (ox, oy) = metrics.dpi, metrics.offset
        pw, ph = metrics.printable_px
        for what, (x, y, w, h) in painter.drawn:
            msg = f"{where}・{what}・点 {(x, y, w, h)}"
            # プリンターが印刷できる範囲の内側
            self.assertGreaterEqual(x, 0, msg)
            self.assertGreaterEqual(y, 0, msg)
            self.assertLessEqual(x + w, pw, msg)
            self.assertLessEqual(y + h, ph, msg)
            # 用紙の端からの余白の内側（点を用紙の上のミリに戻して比べる）
            self.assertGreaterEqual((x + ox) * 25.4 / dx, left - 1e-9, msg)
            self.assertGreaterEqual((y + oy) * 25.4 / dy, top - 1e-9, msg)
            self.assertLessEqual((x + ox + w) * 25.4 / dx, width - right + 1e-9, msg)
            self.assertLessEqual((y + oy + h) * 25.4 / dy, height - bottom + 1e-9, msg)
            # どの辺も、指定した余白（5mm など）より内側
            self.assertGreaterEqual((x + ox) * 25.4 / dx, settings.margin_mm - 1e-9, msg)
            self.assertLessEqual((y + oy + h) * 25.4 / dy, height - settings.margin_mm + 1e-9, msg)
        self.assertEqual(painter.short_text, [], where)

    def test_every_combination_fits_inside_margin(self):
        checked = pages_drawn = skipped = 0
        options = itertools.product(lay.ARRANGEMENTS, (lay.PORTRAIT, lay.LANDSCAPE), (lay.CAPTION_NONE, lay.CAPTION_NAME_DATE),
                                    ("", "第2ライン 段替え作業の記録" * 3), (True, False), (lay.FIT_WHOLE, lay.FIT_FILL),
                                    (False, True), MARGINS)
        for arrangement, orientation, caption, title, numbers, fit, rotate, margin in options:
            base = lay.PrintSettings(orientation=orientation, arrangement=arrangement.key, fit=fit, auto_rotate=rotate,
                                     caption=caption, title=title, page_numbers=numbers, margin_mm=margin)
            for edges, dpi in itertools.product(EDGES, DPIS):
                paper = base.page_size()
                metrics = simulated_printer(paper, edges, dpi)
                settings = lay.PrintSettings(**{**base.__dict__, "printer_edges_mm": metrics.edges_mm})
                where = (f"{arrangement.label}・{'横' if orientation == lay.LANDSCAPE else '縦'}・余白 {margin:g}mm・"
                         f"縁 {edges}・{dpi[0]}×{dpi[1]}dpi・文字 {caption}・タイトル {bool(title)}・"
                         f"番号 {numbers}・{fit}・回す {rotate}")
                try:
                    frame = lay.page_frame(settings)
                except ValueError:
                    skipped += 1  # 大きな余白で L 判などが入らない：並べる前に断る（画面に理由を出す）
                    self.assertTrue(arrangement.cell_mm or margin >= 15, where)
                    continue
                pages = job.plan_pages(self.photos, settings, frame)
                # 印刷の前の確かめ（印刷で使うものと同じ）が「全部収まる」と言う
                self.assertEqual(job.fit_problems(pages, frame, settings, metrics.dpi, metrics.offset,
                                                  metrics.printable_px), [], where)
                # 実際に描く手順で描き、点の範囲を確かめる（最初と最後のページ）
                for page in {pages[0].number: pages[0], pages[-1].number: pages[-1]}.values():
                    painter = DotPainter(metrics.dpi, metrics.offset)
                    render.draw_page(painter, page, frame, settings)
                    self.check_page_dots(painter, metrics, settings, where)
                    pages_drawn += 1
                checked += 1
        self.assertGreater(checked, 20000)
        self.assertGreater(pages_drawn, checked)
        self.assertLess(skipped, checked // 10)

    def test_default_margin_is_5mm(self):
        self.assertEqual(lay.PrintSettings().margin_mm, 5.0)
        frame = lay.page_frame(lay.PrintSettings(arrangement="1", page_numbers=False))
        self.assertAlmostEqual(frame.slots[0].photo.x, 5.0)
        self.assertAlmostEqual(frame.slots[0].photo.bottom, 297 - 5.0)

    def test_wide_printer_edge_widens_only_that_side(self):
        settings = lay.PrintSettings(arrangement="1", page_numbers=False, printer_edges_mm=(4.23, 4.23, 4.23, 12.7))
        self.assertEqual(lay.margins(settings), (5.0, 5.0, 5.0, 12.7 + lay.EDGE_SAFETY_MM))
        self.assertEqual(lay.widened_sides(settings), [("下", 12.7, 12.7 + lay.EDGE_SAFETY_MM)])
        slot = lay.page_frame(settings).slots[0].photo
        self.assertAlmostEqual(slot.x, 5.0)
        self.assertAlmostEqual(slot.bottom, 297 - 13.2)

    def test_edges_read_from_printer(self):
        metrics = simulated_printer((210, 297), (4.23, 4.23, 4.23, 12.7), (600, 600))
        left, top, right, bottom = metrics.edges_mm
        self.assertGreaterEqual(left, 4.23)  # 切り上げ（小さく見積もらない）
        self.assertGreaterEqual(bottom, 12.7)
        self.assertLess(bottom, 12.8)
        self.assertEqual(metrics.orientation, lay.PORTRAIT)
        self.assertEqual(simulated_printer((297, 210), (0, 0, 0, 0), (300, 300)).orientation, lay.LANDSCAPE)
        with self.assertRaises(win_printer.PrintError):
            win_printer.page_metrics(lambda index: 0)

    def test_rounding_never_goes_outside(self):
        for dpi in (72, 96, 203, 300, 360, 600, 720, 1200, 2400):
            for mm in (5.0, 5.01, 4.99, 12.345, 100.0, 292.0):
                x, y, w, h = lay.to_device(lay.Rect(mm, mm, 3.3, 7.7), (dpi, dpi))
                self.assertGreaterEqual(x / dpi * 25.4, mm - 1e-9)
                self.assertLessEqual((x + w) / dpi * 25.4, mm + 3.3 + 1e-9)
                self.assertLessEqual((y + h) / dpi * 25.4, mm + 7.7 + 1e-9)

    def test_check_catches_layout_that_ignores_printer_edges(self):
        # 縁を見ずに 5mm で並べたものを、下 12.7mm が印刷できないプリンターに出そうとすると、止める
        settings = lay.PrintSettings(arrangement="4")
        frame = lay.page_frame(settings)
        pages = job.plan_pages(self.photos, settings, frame)
        metrics = simulated_printer((210, 297), (4.23, 4.23, 4.23, 12.7), (600, 600))
        problems = job.fit_problems(pages, frame, settings, metrics.dpi, metrics.offset, metrics.printable_px)
        self.assertTrue(any("印刷できる範囲からはみ出します" in p for p in problems), problems)
        # 余白を小さくしたつもりのずれ（枠が余白の外）も見つける
        bad = lay.PageFrame(frame.size, list(frame.slots), footer=lay.Rect(3, 288, 204, 6))
        self.assertTrue(any("ページ番号" in p for p in job.fit_problems([], bad, settings)))


if __name__ == "__main__":
    unittest.main()
