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


def box(p, n):
    """n × n の平均（速い方法と同じ、真ん中のそろえ方・丸め方）。"""
    bits = n.bit_length() - 1
    h = [[(sum(at(p, x + n // 2 - k, y) for k in range(n)) + n // 2) >> bits
          for x in range(len(p[0]))] for y in range(len(p))]
    return [[(sum(at(h, x, y + n // 2 - k) for k in range(n)) + n // 2) >> bits
             for x in range(len(p[0]))] for y in range(len(p))]


def unsharp(c, terms, threshold):
    """c + Σ amount/16 × (c − ぼかし)。差が threshold 以下の分は強めない。"""
    total = sum(a for _, a in terms)
    out = []
    for y, row in enumerate(c):
        line = []
        for x, cv in enumerate(row):
            t, minus = 16 * cv + 256 * total, 0
            for b, a in terms:
                t += a * max(cv - b[y][x] - threshold, 0)
                minus += a * max(b[y][x] - cv - threshold, 0)
            line.append(min(255, max(0, ((t - minus + 8) >> 4) - 16 * total)))
        out.append(line)
    return out


def padded(p, n):
    """端の画素を繰り返して、周りに n 画素ずつ付け足す（速い方法と同じ端の扱い）。"""
    return [[at(p, x, y) for x in range(-n, len(p[0]) + n)] for y in range(-n, len(p) + n)]


def crop(p, n):
    return [row[n:-n] for row in p[n:-n]]


B3, B5 = ((1, 2, 1), 2), ((1, 4, 6, 4, 1), 4)


def reference(r, mode, level=3, scale=1.0, threshold=None):
    i = level - 1
    _, pad = en._pipeline(mode, level, scale)
    threshold = en.auto_threshold(r, mode) if threshold is None else threshold
    out = []
    for index, p in enumerate(planes(r)):
        if index == 3:
            out.append(p)
            continue
        p = padded(p, pad)
        if mode == en.SHARP:
            wide = blur(p, *B5)
            terms = [(blur(p, *B3), en._SHARP_FINE[i]), (wide, en._SHARP_WIDE[i]),
                     (blur(wide, *B5), en._SHARP_WIDER[i])]
        elif mode == en.STRONG:
            p = blur(p, *B3)
            terms = [(blur(blur(p, *B5), *B5), en._STRONG_WIDE[i]), (box(p, 8), en._STRONG_WIDER[i]),
                     (box(p, 16), en._STRONG_LOCAL[i])]
        elif mode == en.CLEAR:
            p = blur(p, *B3)
            terms = [(blur(blur(p, *B5), *B5), en._CLEAR_WIDE[i]), (box(p, 16), en._CLEAR_LOCAL[i])]
        else:
            for _ in range(en._SMOOTH_PASSES[i]):
                p = blur(p, *B3)
            n = en.smooth_box(scale)
            terms = [(box(p, n), en._SMOOTH_TIGHTEN[i]), (box(p, n // 2), en._SMOOTH_TIGHTEN_HALF[i])]
        out.append(crop(unsharp(p, terms, threshold), pad))
    data = bytearray()
    for y in range(r.height):
        for x in range(r.width):
            data += bytes(out[c][y][x] for c in range(4))
    if mode == en.CLEAR:  # 白に近い所を白にする
        white = en._WHITE[i]
        for k in range(len(data)):
            if k % 4 != 3:
                data[k] = min(255, round(data[k] * 255 / white))
    return bytes(data)


class EnhanceTest(unittest.TestCase):
    def test_matches_simple_calculation(self):
        image = make(23, 17)
        for mode in (en.SHARP, en.STRONG, en.SMOOTH):
            with self.subTest(mode=mode):
                self.assertEqual(en.enhance(image, mode).data, reference(image, mode))

    def test_every_strength_matches(self):
        image = make(15, 11, seed=7)
        levels = ((30, 220), (35, 225), (40, 230))
        for mode in (en.SHARP, en.STRONG, en.CLEAR, en.SMOOTH):
            for level in en.LEVELS:
                with self.subTest(mode=mode, level=level):
                    source = en.apply_levels(image, levels, en.gamma_for(level)) if mode == en.CLEAR else image
                    self.assertEqual(en.enhance(image, mode, levels=levels, strength=level).data,
                                     reference(source, mode, level))
        for scale in (1.0, 3.0, 9.0):  # 滑らかには、拡大の倍率でならす広さが変わる
            with self.subTest(scale=scale):
                self.assertEqual(en.enhance(image, en.SMOOTH, scale=scale).data,
                                 reference(image, en.SMOOTH, 3, scale))

    def test_stronger_means_more(self):
        # ぼやけた輪郭：強さを上げるほど、暗い側はより暗く・明るい側はより明るくなる
        row = [60] * 10 + [90, 130, 170] + [200] * 10
        image = Raster(len(row), 6, b"".join(bytes((v, v, v, 255)) for _ in range(6) for v in row))
        for mode in (en.SHARP, en.STRONG):
            dark = [en.enhance(image, mode, strength=lv).data[(2 * len(row) + 10) * 4] for lv in en.LEVELS]
            with self.subTest(mode=mode):
                self.assertEqual(dark, sorted(dark, reverse=True))
                self.assertGreater(dark[0], dark[-1])
        # 滑らかには、強さを上げるほど、拡大でぼやけた輪郭（ゆるい坂）が締まって急になる
        ramp = [20] * 16 + [20 + 235 * k // 12 for k in range(13)] + [255] * 16
        soft = Raster(len(ramp), 4, b"".join(bytes((v, v, v, 255)) for _ in range(4) for v in ramp))
        steep = []
        for lv in en.LEVELS:
            out = en.enhance(soft, en.SMOOTH, strength=lv, scale=4.0)
            line = [out.data[(len(ramp) + x) * 4] for x in range(len(ramp))]
            steep.append(max(abs(a - b) for a, b in zip(line, line[1:])))
        self.assertEqual(steep, sorted(steep))
        self.assertGreater(steep[-1], steep[0] * 2)

    def test_steps_are_clearly_different(self):
        # ぼやけた薄い輪郭で、強さ 1 と 5 の効き方が 3 倍以上ちがう（－／＋の違いが目に見える）
        # （濃い輪郭だと強いほうが 0・255 で頭打ちになり、倍率を比べられない）
        row = [100] * 12 + [115, 130, 145] + [160] * 12
        image = Raster(len(row), 6, b"".join(bytes((v, v, v, 255)) for _ in range(6) for v in row))
        for mode in (en.SHARP, en.STRONG):
            change = []
            for lv in en.LEVELS:
                out = en.enhance(image, mode, strength=lv)
                line = [out.data[(2 * len(row) + x) * 4] for x in range(len(row))]
                change.append(sum(abs(a - b) for a, b in zip(line, row)))
            with self.subTest(mode=mode):
                self.assertEqual(change, sorted(change))
                self.assertGreater(change[-1], change[0] * 3)

    def test_grain_is_not_amplified(self):
        # ±2 の細かなざらつきは強めない（強めるのは本当の輪郭だけ）
        rng = random.Random(9)
        values = [128 + rng.choice((-2, -1, 0, 1, 2)) for _ in range(40 * 40)]
        grainy = Raster(40, 40, b"".join(bytes((v, v, v, 255)) for v in values))
        out = en.enhance(grainy, en.STRONG, strength=5)

        def spread(r):
            return max(r.data[0::4]) - min(r.data[0::4])
        self.assertLessEqual(spread(out), spread(grainy) + 2)

    def test_grain_is_measured(self):
        # ざらつきの大きさを測り、それに合わせて「強めない差」を決める
        rng = random.Random(3)

        def noisy(sigma):
            values = [max(0, min(255, round(rng.gauss(128, sigma)))) for _ in range(80 * 60)]
            return Raster(80, 60, b"".join(bytes((v, v, v, 255)) for v in values))
        flat = Raster(80, 60, bytes((128, 128, 128, 255)) * 4800)
        self.assertEqual(en.estimate_grain(flat), 0.0)
        self.assertAlmostEqual(en.estimate_grain(noisy(6)), 6, delta=1.5)
        self.assertGreater(en.estimate_grain(noisy(12)), en.estimate_grain(noisy(4)))
        self.assertEqual(en.auto_threshold(flat, en.CLEAR), 4)  # ざらつきがなくても下限は残す
        self.assertGreater(en.auto_threshold(noisy(10), en.STRONG), en.auto_threshold(noisy(3), en.STRONG))
        self.assertLessEqual(en.auto_threshold(noisy(60), en.STRONG), 40)  # 上限で、輪郭まで消さない
        self.assertEqual(en.estimate_grain(Raster(2, 2, bytes(16))), 0.0)  # 小さすぎる写真

    def test_smooth_box_follows_scale(self):
        self.assertEqual([en.smooth_box(s) for s in (1, 2, 4, 8, 16, 40)], [4, 4, 8, 16, 32, 32])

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
        stretched = en.apply_levels(image, levels, en.gamma_for(3))
        self.assertEqual(en.enhance(image, en.CLEAR, levels=levels).data, reference(stretched, en.CLEAR))

    def test_gamma_darkens_middle_only(self):
        gray = Raster(3, 1, bytes((0, 0, 0, 255, 128, 128, 128, 255, 255, 255, 255, 255)))
        out = en.apply_levels(gray, ((0, 255),) * 3, 1.5)
        self.assertEqual(out.data[0], 0)
        self.assertLess(out.data[4], 128)  # 中間は暗く（文字が濃く・太く見える）
        self.assertEqual(out.data[8], 255)  # 紙の白はそのまま
        self.assertEqual([en.gamma_for(lv) for lv in en.LEVELS], sorted(en.gamma_for(lv) for lv in en.LEVELS))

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
