"""画像の比べ合わせの、指示づくりと Python 側の答え（imaging_golden.py・imaging_compare.py が使う）。"""
import hashlib, json, os, random, struct, sys, zlib
from pathlib import Path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.imaging import batch, converter, enhance as en, geometry, gif_codec, png_codec, raster as rs, webp_codec
from gui import thumbnail
from tests import builders as b

sha = lambda d: hashlib.sha256(d).hexdigest()
show = lambda r: f"{r.width}x{r.height} {sha(r.data)}"
js = lambda v: json.dumps(v, ensure_ascii=False, separators=(",", ":"))


class Skip(BaseException):
    """大きすぎて、Python では時間がかかりすぎる（壊した大きさの欄）"""


def _guard(module, limit=1_500_000):
    real = module.check_size
    def check(w, h):
        real(w, h)
        if w * h > limit: raise Skip
    module.check_size = check
_guard(png_codec); _guard(gif_codec)
_real_lzw = gif_codec._lzw_decode
def _lzw(data, size, count):
    if count > 3_000_000 and size <= 8: raise Skip
    return _real_lzw(data, size, count)
gif_codec._lzw_decode = _lzw


# ---------------------------------------------------------------- 画素づくり
def pixels(rng, w, h, kind=None, alpha=None):
    kind = kind or rng.choice(["noise", "few", "flat", "ramp", "edge", "soft", "photo", "paper"])
    n = w * h
    R = rng.randrange
    if kind == "noise": rgb = [(R(256), R(256), R(256)) for _ in range(n)]
    elif kind == "few":
        pal = [(R(256), R(256), R(256)) for _ in range(rng.choice([1, 2, 3, 4, 5, 16, 17, 200, 256, 257]))]
        rgb = [rng.choice(pal) for _ in range(n)]
    elif kind == "flat": rgb = [(R(256), R(256), R(256))] * n
    elif kind == "ramp": rgb = [((x * 7 + y) % 256, (x + y * 3) % 256, (255 * x) // max(1, w - 1)) for y in range(h) for x in range(w)]
    elif kind == "edge": rgb = [((0, 0, 0) if (x // 3 + y // 5) % 2 else (255, 255, 255)) for y in range(h) for x in range(w)]
    elif kind == "soft":
        lo, hi = sorted((R(256), R(256)))
        rgb = [(lo + (hi - lo) * min(12, max(0, x % 24 - 6)) // 12,) * 3 for y in range(h) for x in range(w)]
    elif kind == "photo":
        s = rng.choice([1, 2, 5, 12]); c = [R(256) for _ in range(3)]
        rgb = [tuple(min(255, max(0, v + x // 3 - y // 4 + round(rng.gauss(0, s)))) for v in c) for y in range(h) for x in range(w)]
    else:  # 黄ばんだ紙に薄い文字
        s = rng.choice([0, 1, 3])
        rgb = [tuple(min(255, max(0, v + (round(rng.gauss(0, s)) if s else 0))) for v in ((60, 75, 85) if (x // 2 + y // 4) % 5 == 0 else (185, 200, 210))) for y in range(h) for x in range(w)]
    alpha = alpha or rng.choice(["opaque"] * 4 + ["zero", "mix", "random", "const"])
    k = R(256)
    a = {"opaque": lambda: 255, "zero": lambda: 0, "mix": lambda: rng.choice((0, 255, 255, 128)), "random": lambda: R(256), "const": lambda: k}[alpha]
    return b"".join(bytes((*p, a())) for p in rgb)


def side(rng, top=60): return rng.choice([1, 2, 3, 4, 5, 7, 8, 9, rng.randint(1, top), rng.randint(1, top), rng.randint(1, top)])


def chunk(kind, data): return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)


def make_png(rng):
    """いろいろな色の形式・フィルタの PNG（仕様に無い組み合わせも）。"""
    w, h, color = side(rng, 30), side(rng, 30), rng.choice([0, 2, 3, 4, 6, 6, 2, 3, 0, 5])
    depth = rng.choice([1, 2, 4, 8, 16]) if color in (0, 3) or rng.random() < .15 else rng.choice([8, 8, 16])
    bits = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color, 1) * depth
    stride = (w * bits + 7) // 8
    rows = b"".join(bytes([rng.randrange(5) if rng.random() < .999 else 7]) + bytes(rng.randrange(256) if rng.random() < .8 else 0 for _ in range(stride)) for _ in range(h))
    if rng.random() < .08: rows = rows[:rng.randrange(len(rows))]
    if rng.random() < .05: rows += b"extra"
    z = zlib.compress(rows, rng.choice([0, 1, 6, 9]))
    out = png_codec.SIGNATURE + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, depth, color, 0, 0, int(rng.random() < .03)))
    if color == 3 and rng.random() < .97: out += chunk(b"PLTE", bytes(rng.randrange(256) for _ in range(3 * rng.choice([1, 2, 16, 200, 256]) + rng.choice([0, 0, 1]))))
    if rng.random() < .4: out += chunk(b"tRNS", bytes(rng.randrange(256) for _ in range(rng.choice([1, 2, 6, 8, 256]))) if rng.random() < .6 else bytes((0, rows[1] if len(rows) > 3 else 0, 0, rows[2] if len(rows) > 3 else 0, 0, rows[3] if len(rows) > 3 else 0)))
    if rng.random() < .3: out += chunk(b"tEXt", b"a\0b")
    cut = rng.randrange(len(z) + 1)
    out += chunk(b"IDAT", z[:cut]) + chunk(b"IDAT", z[cut:]) if rng.random() < .5 else chunk(b"IDAT", z)
    return out + chunk(b"IEND", b"") + (b"tail" if rng.random() < .1 else b"")


def make_gif(rng):
    """はみ出す枠・インターレース・透明・枠ごとの色表のある GIF。"""
    W, H, w, h = side(rng, 40), side(rng, 40), side(rng, 40), side(rng, 40)
    left, top = rng.choice([0, 0, 1, rng.randrange(45)]), rng.choice([0, 0, 1, rng.randrange(45)])
    bits = rng.randint(1, 8)
    code = rng.choice([max(2, bits)] * 12 + [bits, 1, 0, 9, 12])
    index = bytes(rng.randrange(1 << bits) if rng.random() < .6 else 0 for _ in range(w * h))
    data = gif_codec._lzw_encode(index, max(2, bits))
    if rng.random() < .1: data = data[:rng.randrange(len(data) + 1)]
    table = lambda: bytes(rng.randrange(256) for _ in range(3 << bits))
    out = rng.choice([b"GIF87a", b"GIF89a"]) + struct.pack("<HHBBB", W, H, (0x80 if rng.random() < .9 else 0) | (bits - 1), 0, 0)
    if out[10] & 0x80: out += table()
    for _ in range(rng.randrange(3)):
        out += rng.choice([b"\x21\xf9\x04" + bytes([rng.randrange(2), 0, 0, rng.randrange(1 << bits), 0]), b"\x21\xfe\x03abc\x02de\x00", b"\x21\xff\x00"])
    flags = (0x80 | (bits - 1) if rng.random() < .3 else 0) | (0x40 if rng.random() < .4 else 0)
    out += b"," + struct.pack("<HHHHB", left, top, w, h, flags) + (table() if flags & 0x80 else b"")
    return out + bytes([code]) + b"".join(bytes([len(data[i:i + 255])]) + data[i:i + 255] for i in range(0, len(data), 255)) + b"\0;"


def damage(rng, data):
    d = bytearray(data)
    for _ in range(rng.choice([1, 1, 2, 5])):
        if not d: break
        i = rng.randrange(min(len(d), 60)) if rng.random() < .5 else rng.randrange(len(d))
        what = rng.randrange(6)
        if what == 0: d[i] = rng.randrange(256)
        elif what == 1: d[i] ^= 1 << rng.randrange(8)
        elif what == 2: del d[i:i + rng.choice([1, 2, 10])]
        elif what == 3: d[i:i] = bytes(rng.randrange(256) for _ in range(rng.choice([1, 3])))
        elif what == 4: del d[i:]
        else: d[i] = rng.choice([0, 255])
    return bytes(d)


# ---------------------------------------------------------------- 指示
class Cases:
    def __init__(self): self.items, self.blob = [], bytearray()
    def add(self, op, data=None, w=0, h=0, args=None):
        c = {"op": op}
        if data is not None:
            c["data"] = [len(self.blob), len(data)]; self.blob += data
        if w: c["w"], c["h"] = w, h
        if args is not None: c["args"] = args
        try: c["answer"] = answer(c, self.blob)
        except Skip: return False
        self.items.append(c)
        return True


def answer(c, blob):
    try: return run(c, blob)
    except (Skip, AssertionError): raise
    except Exception as e: return f"{type(e).__name__}: {e}"


def _size(f, d):
    try: v = f(d)
    except Exception as e: return f"Err({e})"
    return "Ok(None)" if v is None else f"Ok(Some({v}))"


def run(c, blob):
    data = bytes(blob[c["data"][0]:sum(c["data"])]) if "data" in c else b""
    image = lambda: rs.Raster(c["w"], c["h"], data)
    op, a = c["op"], c.get("args")
    if op == "png_dec": return show(png_codec.decode_png(data))
    if op == "gif_dec": return show(gif_codec.decode_gif(data))
    if op == "sizes":
        w, f = webp_codec.read_size(data), converter.detect(data)
        return f"{_size(png_codec.read_size, data)} {_size(gif_codec.read_size, data)} {'None' if w is None else f'Some({w})'} " + ("None" if f is None else f'Some("{f}")')
    if op == "png_enc": return sha(png_codec.encode_png(image(), *a))
    if op == "gif_enc": return sha(gif_codec.encode_gif(image()))
    if op == "webp_enc":
        steps = []
        return sha(webp_codec.encode_webp(image(), lambda *s: steps.append(s))) + " " + js(steps)
    if op == "lengths": return js(webp_codec.code_lengths(dict(enumerate(a[0])), len(a[0]), a[1]))
    if op == "orient": return show(rs.apply_orientation(image(), a[0]))
    if op == "step": return show(rs.OPERATIONS[a[0]](image()))
    if op == "crop": return show(rs.crop(image(), *a))
    if op == "pad": return show(rs.pad(image(), *a))
    if op == "flatten": return show(rs.flatten(image()))
    if op == "resize": return show(rs.resize(image(), *a))
    if op == "ppm": return sha(thumbnail.bgra_to_ppm(data, c["w"], c["h"]))
    if op == "shrink": return str(thumbnail.shrink_factor(*a))
    if op == "enhance":
        steps = []
        out = en.enhance(image(), a[0], strength=a[1], scale=a[2], threshold=a[3], band_rows=a[4],
                         levels=tuple(map(tuple, a[5])) if a[5] else None, progress=lambda *s: steps.append(s))
        return show(out) + " " + js(steps)
    if op == "measure":
        r = image()
        return js([en.estimate_grain(r), [en.auto_threshold(r, m) for m, _ in en.MODES], en.measure_levels(r, max_gain=a[0])])
    if op == "box": return str(en.smooth_box(a[0]))
    if op == "ratio": return js(geometry.parse_ratio(a[0]))
    if op == "other": return js(geometry.size_from_ratio(a[0] and tuple(a[0]), tuple(a[1]), width=a[2], height=a[3]))
    if op == "plan":
        p = geometry.plan(tuple(a[0]), a[1] and tuple(a[1]), a[2])
        return js([p.crop, p.scaled, p.canvas, p.offset, p.source, p.needs_crop, p.needs_scale, p.needs_pad])
    raise AssertionError(op)


def memory_cases(cases, rng, k=1.0, top=60):
    """k … 件数の倍率、top … 画像の一辺の上限"""
    times = lambda n: range(max(1, round(n * k)))
    def raster(alpha=None, kind=None, limit=None):
        w, h = side(rng, limit or top), side(rng, limit or top)
        return dict(data=pixels(rng, w, h, kind, alpha), w=w, h=h)
    seeds = []
    for _ in times(500):
        r = raster()
        cases.add("png_enc", **r, args=[rng.choice([6, 6, 6, 1, 9])])
        cases.add("gif_enc", **r); cases.add("webp_enc", **r); cases.add("flatten", **r); cases.add("ppm", **r)
        image = rs.Raster(r["w"], r["h"], r["data"])
        if rng.random() < .3: seeds += [("png_dec", png_codec.encode_png(image)), ("gif_dec", gif_codec.encode_gif(image)), (None, webp_codec.encode_webp(image))]
    for _ in times(1500): seeds.append(("png_dec", make_png(rng)))
    for _ in times(1500): seeds.append(("gif_dec", make_gif(rng)))
    for op, d in seeds:
        if op: cases.add(op, d)
    for _ in times(6000):
        op, d = rng.choice(seeds); d = damage(rng, d)
        if op and rng.random() < .9: cases.add(op, d)
        else: cases.add("sizes", d[:rng.choice([64, 64, 30, 29, 23, 9, 7])])
    for _ in times(300):
        cases.add("orient", **raster(), args=[rng.choice([0, 1, 2, 3, 4, 5, 6, 7, 8, 9])])
        cases.add("step", **raster(), args=[rng.choice(list(rs.OPERATIONS))])
    for _ in times(400):
        r = raster()
        x, y = rng.randrange(r["w"]), rng.randrange(r["h"])
        cases.add("crop", **r, args=[x, y, rng.randint(0, r["w"] - x + (rng.random() < .2)), rng.randint(1, r["h"] - y)])
        x, y = rng.randrange(5), rng.randrange(5)
        cases.add("pad", **r, args=[max(1, r["w"] + x + rng.randrange(-1, 6)), r["h"] + y + rng.randrange(4), x, y])
    for _ in times(1500):
        r = raster(limit=min(top, 40))
        cases.add("resize", **r, args=[side(rng, 70), side(rng, 70)])
    for mode in (en.SHARP, en.CLEAR, en.STRONG, en.SMOOTH):
        for level in (1, 2, 3, 4, 5):
            for _ in times(90):
                levels = [sorted((rng.randrange(256), rng.randrange(256))) for _ in range(3)] if rng.random() < .2 else None
                cases.add("enhance", **raster(), args=[mode, level, rng.choice([1.0, 1.5, 2.0, 3.0, 3.01, 5.9, 6.0, 9.0, 12.0, 20.0, rng.uniform(.3, 20)]),
                          rng.choice([None, None, None, 0, 1, 7, 40]), rng.choice([256, 256, 1, 3, 10, 16]), levels])
    cases.add("enhance", **raster(), args=["none", 3, 1.0, None, 256, None])
    cases.add("enhance", **raster(), args=["sharp", 99, 1.0, None, 256, None])
    for _ in times(600): cases.add("measure", **raster(), args=[rng.choice([2.0, 2.5, 3.0, 3.5, 4.0])])
    for _ in times(200):
        cases.add("box", args=[rng.uniform(0, 25)])
        cases.add("shrink", args=[rng.randint(1, 9000), rng.randint(1, 9000), rng.choice([320, 100, 1])])
        n = rng.choice([2, 5, 19, 40, 256, 280])
        cases.add("lengths", args=[[rng.choice([0, 1, 1, 3, rng.randrange(1000), 1 << rng.randrange(32)]) for _ in range(n)], rng.choice([7, 15]) if n <= 19 else 15])
    for t in ["4:3", "16：9", "1.91:1", "abc", "", "1:2:3", " 4 : 3 ", "4x3", "4×3", "４:３", "0:1", "-1:2", "nan:1", "inf:1", "1:inf", "1e3:1", "1_0:3", "1__0:3", "_1:3",
              "0.0001:1", "1.23456:1", ".5:1", "5.:1", "+4:3", "4:", ":", "a'b:1", "1.0005:1", "2.5:1", "1e-9:1"]: cases.add("ratio", args=[t])
    for _ in times(500):
        s = [rng.randint(1, 9000), rng.randint(1, 9000)] if rng.random() < .7 else [rng.randint(1, 20), rng.randint(1, 20)]
        r = rng.choice([None, [1, 1], [4, 3], [16, 9], [9, 16], [191, 100], [rng.randint(1, 50), rng.randint(1, 50)]])
        v = rng.randint(1, 5000)
        cases.add("other", args=[r, s, *rng.choice([(v, None), (None, v), (v, v), (None, None)])])
        t = rng.choice([None, s, [rng.randint(1, 5000), rng.randint(1, 5000)], [rng.randint(-1, 3), rng.randint(0, 17000)], [rng.randint(1, 30), rng.randint(1, 30)]])
        cases.add("plan", args=[s, t, rng.choice(["crop", "pad"])])


# ---------------------------------------------------------------- ファイルの変換
def photo(rng):
    """（拡張子, 中身）。読めるもの・この環境では読めないもの・壊れたもの"""
    kind = rng.choice(["png"] * 8 + ["exif"] * 4 + ["gif"] * 4 + ["webp", "jpg", "heic", "bmp", "tif", "text", "empty", "bad", "bad", "short"])
    w, h = side(rng, 40), side(rng, 40)
    image = lambda: rs.Raster(w, h, pixels(rng, w, h))
    if kind == "png": return ".png", png_codec.encode_png(image())
    if kind == "exif": return ".png", b.make_png(width=w, height=h, tiff=b.make_tiff(rng.choice("<>"), [b.short_entry(0x0112, rng.randint(0, 9))])) if rng.random() < .5 else b.make_png(width=w, height=h, tiff=b.iphone_tiff(orientation=rng.randint(1, 8)))
    if kind == "gif": return ".gif", rng.choice([gif_codec.encode_gif(image()), make_gif(rng)])
    if kind == "webp": return ".webp", webp_codec.encode_webp(image())
    if kind == "jpg": return rng.choice([".jpg", ".JPEG"]), b.make_jpeg(b.iphone_tiff(orientation=rng.randint(1, 8)), width=w, height=h)
    if kind == "heic": return ".HEIC", b.make_heic(b.iphone_tiff(), width=w, height=h, rotation=rng.randrange(4))
    if kind == "bmp": return ".bmp", b"BM" + bytes(16) + struct.pack("<ii", w, -h) + bytes(rng.choice([0, 30]))
    if kind == "tif": return ".tif", b"II*\0" + bytes(40)
    if kind == "text": return ".jpg", b"this is text"
    if kind == "empty": return ".png", b""
    if kind == "short": return rng.choice([(".gif", b"GIF89a\1"), (".png", png_codec.SIGNATURE), (".bmp", b"BM12"), (".jpg", b"\xff\xd8\xff")])
    e, d = rng.choice([(".png", png_codec.encode_png(image())), (".gif", gif_codec.encode_gif(image()))])
    return e, damage(rng, d)


def py_result(root, r):
    short = lambda p: str(p).replace(str(root) + "/", "")
    return [short(r.source), short(r.output), r.width, r.height, r.size_bytes, r.engine, r.notes]


def py_convert(root, c):
    steps = []
    req = converter.ConvertRequest(root / c["source"], c["target"], root / c["out"] if c["out"] else None, 90,
                                   converter.ResizeSpec(*c["size"], c["fit"]) if c["size"] else None)
    try: r = py_result(root, converter.convert(req, lambda *s: steps.append(s)))
    except Exception as e: r = f"{type(e).__name__}: {e}".replace(str(root), "")
    return [r, steps]


def py_fitted(root, c):
    try:
        i = converter.probe(root / c["source"])
        r = converter.load_fitted(i, tuple(c["box"]), c["fit"], c["rotate"])
        return [i.format, i.width, i.height, i.orientation, i.stored_size, i.rotation, i.file_size, i.taken, i.format_name, show(r)]
    except Exception as e: return f"{type(e).__name__}: {e}"


def py_batch(root, c):
    short = lambda p: str(p).replace(str(root), "")
    issues = lambda v: [[short(i.path), i.stage, short(i.message), i.level, i.code, [short(w) for w in i.whys], i.remedy, short(i.exception), i.symptom] for i in v]
    try: found = batch.collect_images([root / s for s in c["sources"]], recursive=c["recursive"])
    except Exception as e: return f"{type(e).__name__}: {e}"
    rule = c["rule"] and batch.SizeRule(c["rule"]["ratio"] and tuple(c["rule"]["ratio"]), c["rule"]["width"], c["rule"]["height"], c["rule"]["fit"])
    steps = []
    r = batch.convert_many(found.items, c["target"], 80, rule, root / c["out"] if c["out"] else None, None, lambda *s: steps.append(s), root / "logs", "run-1")
    folder = lambda i: "" if str(i.relative_folder()) == "." else str(i.relative_folder())
    return [[[short(i.path), short(i.root), i.format, folder(i)] for i in found.items], issues(found.issues), found.folders, found.skipped,
            [py_result(root, x) for x in r.results], issues(r.issues), r.total, r.cancelled, r.report_path is not None, r.why_sheet_path is not None,
            [[s, float(a), n, t] for s, a, n, t in steps]]


NAMES = ["IMG_1", "IMG_2", "IMG_10", "写真 1", "a.b", "カメラ", "x,y", 'z"q', "._mac", "大文字", "IMG_010"]


def file_case(rng):
    """（元のファイル {名前: 中身}, 指示）"""
    files = {}
    target = rng.choice(["png", "png", "webp", "gif", "gif", "webp", "jpg"] + (["bmp"] if rng.random() < .2 else []))
    fit = rng.choice(["crop", "pad"])
    kind = rng.choice(["convert", "convert", "fitted", "batch"])
    if kind != "batch":
        ext, data = photo(rng)
        name = rng.choice([n for n in NAMES if not n.startswith("._")]) + ext
        files[name] = data
        if rng.random() < .3: files[Path(name).stem + "." + target] = b"x" if Path(name).stem + "." + target != name else data
        size = rng.choice([None, [side(rng, 50), side(rng, 50)], [side(rng, 50), side(rng, 50)], [rng.choice([0, 20000]), 3]])
        return files, {"op": kind, "source": name if rng.random() < .97 else "無い.png", "target": target, "fit": fit,
                       "size": size, "out": rng.choice([None, "out", "out/深い 所"]), "box": [side(rng, 50), side(rng, 50)], "rotate": rng.random() < .5}
    for _ in range(rng.randint(1, 7)):
        ext, data = photo(rng)
        folder = rng.choice(["", "", "sub/", "sub 2/夏/", "sub10/", "重複/", "PhotoCleaner_変換_1/", "logs2/"])
        files["写真/" + folder + rng.choice(NAMES) + rng.choice([ext] * 6 + [".txt", ".mov", ".jpg"])] = data
    names = list(files)
    rule = rng.choice([None, {"ratio": rng.choice([None, [1, 1], [16, 9]]), "width": rng.choice([5, 20, 33]), "height": None, "fit": fit},
                       {"ratio": rng.choice([None, [3, 4]]), "width": None, "height": rng.choice([1, 20, 41, 90000]), "fit": fit}])
    return files, {"op": "batch", "sources": rng.choice([["写真"], ["写真", names[0]], names, ["写真/無い.png", "写真"]]), "recursive": rng.random() < .85,
                   "target": target, "out": rng.choice([None, "写真/PhotoCleaner_変換_20270101_000000", "out"]), "rule": rule}
