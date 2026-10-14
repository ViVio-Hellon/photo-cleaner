"""文字をくっきりさせる加工のテスト。

まとめて計算する速い方法（大きな整数のレーン演算）が、画素を 1 つずつ計算する
素直な方法と 1 画素も違わないことを確かめる。
"""

import random
import unittest

from core.imaging import enhance as en
from core.imaging.raster import Raster


def make(width, height, seed=1, alpha=255):
    rng = random.Random(seed)
    data = bytearray()
    for _ in range(width * height):
        data += bytes((rng.randrange(256), rng.randrange(256), rng.randrange(256), alpha))
    return Raster(width, height, bytes(data))


# ---------------------------------------------------------------- 素直な計算（見本）

def planes(r):
    return [[[r.data[(y * r.width + x) * 4 + c] for x in range(r.width)] for y in range(r.height)] for c in range(4)]


def at(p, x, y):
    return p[min(len(p) - 1, max(0, y))][min(len(p[0]) - 1, max(0, x))]


def blur(p, taps, shift):
    half = len(taps) // 2
    rounding = 1 << (shift - 1)
    h = [[(sum(t * at(p, x + i - half, y) for i, t in enumerate(taps)) + rounding) >> shift
          for x in range(len(p[0]))] for y in range(len(p))]
    return [[(sum(t * at(h, x, y + i - half) for i, t in enumerate(taps)) + rounding) >> shift
             for x in range(len(p[0]))] for y in range(len(p))]


def unsharp(c, b, amount):
    return [[min(255, max(0, ((cv * (16 + amount) + 256 * amount - bv * amount + 8) >> 4) - 16 * amount))
             for cv, bv in zip(cr, br)] for cr, br in zip(c, b)]


def padded(p, n=en._PAD):
    """端の画素を繰り返して、周りに n 画素ずつ付け足す（速い方法と同じ端の扱い）。"""
    return [[at(p, x, y) for x in range(-n, len(p[0]) + n)] for y in range(-n, len(p) + n)]


def crop(p, n=en._PAD):
    return [row[n:-n] for row in p[n:-n]]


def reference(r, mode, level=3):
    out = []
    for index, p in enumerate(planes(r)):
        if index == 3:
            out.append(p)
            continue
        p = padded(p)
        amount = en.amount_for(mode, level)
        if mode == en.SHARP:
            result = unsharp(p, blur(p, (1, 2, 1), 2), amount)
        elif mode in (en.STRONG, en.CLEAR):
            s = blur(p, (1, 2, 1), 2)
            result = unsharp(s, blur(blur(s, (1, 4, 6, 4, 1), 4), (1, 4, 6, 4, 1), 4), amount)
        else:
            s = blur(p, (1, 2, 1), 2)
            if level >= 4:
                s = blur(s, (1, 2, 1), 2)
            if level >= 5:
                s = blur(s, (1, 4, 6, 4, 1), 4)
            result = unsharp(s, blur(s, (1, 2, 1), 2), amount)
        out.append(crop(result))
    data = bytearray()
    for y in range(r.height):
        for x in range(r.width):
            data += bytes(out[c][y][x] for c in range(4))
    return bytes(data)


class EnhanceTest(unittest.TestCase):
    def test_matches_simple_calculation(self):
        image = make(23, 17)
        for mode in (en.SHARP, en.STRONG, en.SMOOTH):
            with self.subTest(mode=mode):
                self.assertEqual(en.enhance(image, mode).data, reference(image, mode))

    def test_every_strength_matches(self):
        image = make(15, 11, seed=7)
        for mode in (en.SHARP, en.STRONG, en.SMOOTH):
            for level in en.LEVELS:
                with self.subTest(mode=mode, level=level):
                    self.assertEqual(en.enhance(image, mode, strength=level).data, reference(image, mode, level))

    def test_stronger_means_more(self):
        # ぼやけた輪郭：強さを上げるほど、暗い側はより暗く・明るい側はより明るくなる
        row = [60] * 10 + [90, 130, 170] + [200] * 10
        image = Raster(len(row), 6, b"".join(bytes((v, v, v, 255)) for _ in range(6) for v in row))
        for mode in (en.SHARP, en.STRONG):
            dark = [en.enhance(image, mode, strength=lv).data[(2 * len(row) + 10) * 4] for lv in en.LEVELS]
            with self.subTest(mode=mode):
                self.assertEqual(dark, sorted(dark, reverse=True))
                self.assertGreater(dark[0], dark[-1])
        # 滑らかには、強さを上げるほど細かなでこぼこ（ギザギザ・ざらつき）がならされる
        noisy = make(24, 24, seed=3)

        def roughness(r):
            return sum(abs(r.data[i] - r.data[i + 4]) for i in range(0, len(r.data) - 4, 4))
        rough = [roughness(en.enhance(noisy, en.SMOOTH, strength=lv)) for lv in en.LEVELS]
        self.assertEqual(rough, sorted(rough, reverse=True))
        self.assertLess(rough[-1], rough[0] / 2)

    def test_levels_follow_strength(self):
        self.assertEqual([en.max_gain_for(lv) for lv in en.LEVELS], sorted(en.max_gain_for(lv) for lv in en.LEVELS))
        self.assertEqual(en.clamp_level(0), 1)
        self.assertEqual(en.clamp_level(9), 5)
        nearly_flat = Raster(10, 1, b"".join(bytes((v, v, v, 255)) for v in range(120, 130)))
        weak = en.measure_levels(nearly_flat, max_gain=en.max_gain_for(1))[0]
        strong = en.measure_levels(nearly_flat, max_gain=en.max_gain_for(5))[0]
        self.assertGreater(weak[1] - weak[0], strong[1] - strong[0])  # 強いほど幅を大きく広げる

    def test_clear_is_levels_then_sharpen(self):
        image = make(19, 13, seed=4)
        levels = ((40, 200), (40, 190), (40, 210))
        stretched = en.apply_levels(image, levels)
        self.assertEqual(en.enhance(image, en.CLEAR, levels=levels).data, reference(stretched, en.CLEAR))

    def test_bands_give_same_result(self):
        image = make(31, 29, seed=2)
        for mode in (en.SHARP, en.CLEAR, en.SMOOTH):
            with self.subTest(mode=mode):
                self.assertEqual(en.enhance(image, mode, band_rows=3).data, en.enhance(image, mode).data)

    def test_none_and_flat_images(self):
        image = make(5, 4)
        self.assertIs(en.enhance(image, en.NONE), image)
        flat = Raster(9, 7, bytes((10, 120, 250, 255)) * 63)
        for mode in (en.SHARP, en.STRONG, en.SMOOTH):
            with self.subTest(mode=mode):
                self.assertEqual(en.enhance(flat, mode).data, flat.data)  # 平らな所は変わらない

    def test_edges_get_crisper(self):
        # 左が暗い灰色、右が明るい灰色で、境目がぼやけている（ぼやけた文字の輪郭）
        row = [60] * 10 + [90, 130, 170] + [200] * 10
        image = Raster(len(row), 6, b"".join(bytes((v, v, v, 255)) for _ in range(6) for v in row))
        sharp = en.enhance(image, en.STRONG)
        values = [sharp.data[(2 * len(row) + x) * 4] for x in range(len(row))]
        self.assertLess(values[10], 90)  # 暗い側はより暗く
        self.assertGreater(values[12], 170)  # 明るい側はより明るく
        self.assertEqual(values[0], 60)  # 離れた所は変わらない
        self.assertEqual(sharp.data[3::4], image.data[3::4])

    def test_smooth_reduces_jaggies(self):
        # 白黒の市松模様（ピクセル化したギザギザ）
        data = b"".join(bytes((0, 0, 0, 255)) if (x + y) % 2 else bytes((255, 255, 255, 255))
                        for y in range(10) for x in range(10))
        image = Raster(10, 10, data)
        smooth = en.enhance(image, en.SMOOTH)

        def roughness(r):
            return sum(abs(r.data[i] - r.data[i + 4]) for i in range(0, len(r.data) - 4, 4))
        self.assertLess(roughness(smooth), roughness(image) / 4)

    def test_progress_by_band(self):
        rows = []
        en.enhance(make(9, 20), en.SHARP, band_rows=6, progress=lambda done, total: rows.append((done, total)))
        self.assertEqual(rows, [(6, 20), (12, 20), (18, 20), (20, 20)])

    def test_alpha_is_kept(self):
        image = make(8, 8, alpha=128)
        self.assertEqual(en.enhance(image, en.SHARP).data[3::4], image.data[3::4])

    def test_levels(self):
        dull = Raster(12, 10, b"".join(bytes((v, v, v, 255)) for v in range(70, 190)))
        levels = en.measure_levels(dull)
        for low, high in levels:
            self.assertLessEqual(abs(low - 70), 1)
            self.assertLessEqual(abs(high - 190), 1)
        stretched = en.apply_levels(dull, levels)
        self.assertEqual(min(stretched.data[0::4]), 0)
        self.assertEqual(max(stretched.data[0::4]), 255)
        self.assertEqual(stretched.data[3::4], dull.data[3::4])
        full = Raster(256, 1, b"".join(bytes((v, v, v, 255)) for v in range(256)))
        self.assertIsNone(en.measure_levels(full))  # もう十分に幅がある
        nearly_flat = Raster(10, 1, b"".join(bytes((v, v, v, 255)) for v in range(120, 130)))
        low, high = en.measure_levels(nearly_flat)[0]
        self.assertLessEqual(255 / (high - low), 3.01)  # 極端に強めない

    def test_paper_becomes_white(self):
        # 少し黄ばんだ紙（青が少ない）に灰色の文字
        pixels = [(60, 75, 85)] * 30 + [(185, 200, 210)] * 70  # (青, 緑, 赤)
        paper = Raster(10, 10, b"".join(bytes((b, g, r, 255)) for b, g, r in pixels))
        out = en.apply_levels(paper, en.measure_levels(paper))
        self.assertEqual(tuple(out.data[-4:-1]), (255, 255, 255))  # 紙は白に
        self.assertEqual(len(set(out.data[0:3])), 1)  # 文字は色付かない（灰色・黒のまま）
        # 白の無い写真（夕焼け）は、色ごとに合わせず色味を保つ
        sunset = Raster(10, 10, b"".join(bytes((40, 90, 200, 255)) for _ in range(50))
                        + b"".join(bytes((20, 60, 160, 255)) for _ in range(50)))
        levels = en.measure_levels(sunset)
        self.assertEqual(len({high for _, high in levels}), 1)

    def test_upscale_flag(self):
        self.assertFalse(en.needs_upscale(en.NONE))
        self.assertEqual([m for m, _ in en.MODES if en.needs_upscale(m)], [en.SMOOTH])
        self.assertEqual([name for _, name in en.MODES], ["なし", "シャープ", "鮮明", "強く", "滑らかに"])


if __name__ == "__main__":
    unittest.main()
