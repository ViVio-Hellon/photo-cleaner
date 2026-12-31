"""Windows の画像機能（WIC）とサムネイル：Python 版と Rust 版の出力を突き合わせる（Windows の Actions で流す）。

使い方: python compat/wic_compare.py [Rust の道具]
    先に cargo build -p pc-imaging --example wic_run。省略時は target/debug/examples/wic_run.exe
合成した画像だけを使う。1 件でも違えば終了コード 1。画像の機能が動いていない（全部が失敗）ときも 1。
"""
import hashlib, json, os, random, shutil, struct, subprocess, sys, tempfile
from collections import OrderedDict
from pathlib import Path
sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import logging; logging.disable(logging.CRITICAL)
from core.imaging import converter, geometry, png_codec, raster as rs, webp_codec, wic
from gui import thumbnail
from tests import builders as b

if not wic.is_available(): sys.exit("Windows で動かしてください")
tool = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else "target/debug/examples/wic_run.exe")
sha = lambda d: hashlib.sha256(d).hexdigest()
show = lambda r: f"{r.width}x{r.height} {sha(r.data)}"
work = Path(tempfile.mkdtemp(prefix="pc-wic-"))
rng = random.Random(5)
cases = []
def case(group, op, path, **k): cases.append({"group": group, "op": op, "path": str(path), "steps": [], "crop": None, "scaled": None, **k})


def picture(w, h, alpha=False):
    """ぼかしと模様と文字のような縁のある、写真に似た画素"""
    out = bytearray()
    for y in range(h):
        for x in range(w):
            v = 40 if (x // 7 + y // 11) % 4 == 0 else 0
            out += bytes((min(255, x * 255 // w + v), min(255, y * 255 // h + v), (x * y // 97 + rng.randrange(9)) % 256,
                          (x * 9 + y * 5) % 256 if alpha else 255))
    return rs.Raster(w, h, bytes(out))


def with_exif(jpeg, orientation):
    body = b"Exif\0\0" + b.make_tiff(">", [b.short_entry(0x0112, orientation)])
    return jpeg[:2] + b"\xff\xe1" + struct.pack(">H", len(body) + 2) + body + jpeg[2:]


def bmp(r):
    rows = b"".join(r.data[y * r.width * 4:(y + 1) * r.width * 4] for y in range(r.height - 1, -1, -1))
    return b"BM" + struct.pack("<IHHI", 54 + len(rows), 0, 0, 54) + struct.pack("<IiiHHIIiiII", 40, r.width, r.height, 1, 32, 0, len(rows), 2835, 2835, 0, 0) + rows


def tiff(r):
    rgb = rs.to_rgb(r); n = 10
    tags = [(256, 4, 1, r.width), (257, 4, 1, r.height), (258, 3, 3, 8 + 2 + n * 12 + 4), (259, 3, 1, 1), (262, 3, 1, 2), (273, 4, 1, 200), (277, 3, 1, 3), (278, 4, 1, r.height), (279, 4, 1, len(rgb)), (284, 3, 1, 1)]
    head = b"II*\0" + struct.pack("<IH", 8, n) + b"".join(struct.pack("<HHII", *t) for t in tags) + struct.pack("<I", 0) + struct.pack("<HHH", 8, 8, 8)
    return head.ljust(200, b"\0") + rgb


images = OrderedDict((n, picture(w, h, a)) for n, w, h, a in [("写真", 640, 427, False), ("透明", 301, 223, True), ("小", 7, 5, False), ("点", 1, 1, False), ("細長", 900, 3, True)])
files = OrderedDict()
def put(name, data): files[name] = work / name; files[name].write_bytes(data)
for name, r in images.items():
    (work / f"{name}.raw").write_bytes(r.data)
    for fmt, qualities in (("jpeg", (1, 50, 90, 100)), ("png", (90,)), ("gif", (90,))):
        for q in qualities: case(f"書き出し {fmt}", "encode", work / f"{name}.raw", w=r.width, h=r.height, format=fmt, quality=q)
    put(f"{name}.png", png_codec.encode_png(r)); put(f"{name}.jpg", wic.encode(rs.flatten(r), "jpeg", 92)); put(f"{name}.gif", wic.encode(rs.flatten(r), "gif"))
    put(f"{name}.webp", webp_codec.encode_webp(r)); put(f"{name}.bmp", bmp(r)); put(f"{name}.tif", tiff(r))
photo = files["写真.jpg"].read_bytes()
turned = []
for o in range(1, 9): put(f"向き{o}.jpg", with_exif(photo, o)); turned.append(f"向き{o}.jpg")
bad = {"途中.jpg": photo[:len(photo) // 2], "頭だけ.jpg": photo[:300], "文字.jpg": b"this is text", "壊れ.png": files["写真.png"].read_bytes()[:900],
       "空.png": b"", "偽.heic": b.make_heic(b.iphone_tiff(), width=40, height=30), "偽.tif": b"II*\0" + bytes(60)}
for name, d in bad.items(): put(name, d)

for name, p in files.items():
    group = "壊れた・読めない" if name in bad else f"読み込み {p.suffix[1:]}"
    case(group, "size", p); case(group, "decode", p)
    r = images.get(p.stem)
    if r and p.suffix in (".jpg", ".png", ".gif"):
        for w, h in ((r.width // 2 + 1, r.height // 2 + 1), (r.width * 2, r.height + 3), (33, 47)): case("縮小・拡大", "decode", p, scaled=[w, h])
        if r.width > 6: case("切り抜き", "decode", p, crop=[2, 1, r.width - 5, r.height - 2]); case("切り抜き", "decode", p, crop=[2, 1, r.width - 5, r.height - 2], scaled=[50, 40])
        for s in rs.OPERATIONS: case("回転・反転", "decode", p, steps=[s]); case("回転・反転", "decode", p, steps=[s, "rot90"], scaled=[60, 45])
    for target in ("jpg", "gif", "png", "webp"): case("変換（全体）", "convert", p, target=target, quality=90, fit="crop")
    for fit in ("crop", "pad"):
        case("変換（大きさ）", "convert", p, target=rng.choice(["jpg", "gif", "png"]), quality=80, fit=fit, scaled=[160, 160])
        for rotate in (False, True): case("枠に合わせる", "fitted", p, fit=fit, rotate=rotate, scaled=[200, 120])
    for size in (320, 96): case("サムネイル", "thumb", p, size=size)
for name in turned:
    for target in ("jpg", "png"): case("向き 1〜8", "convert", files[name], target=target, quality=90, fit="crop")
    case("向き 1〜8", "convert", files[name], target="jpg", quality=90, fit="pad", scaled=[100, 200])
case("壊れた・読めない", "decode", work / "無い.jpg"); case("壊れた・読めない", "size", work / "無い.jpg"); case("サムネイル", "thumb", work / "無い.jpg", size=320)
for i, c in enumerate(cases): c["out"] = str(work / "out" / str(i))


def chain(e):
    out = []
    while e is not None and len(out) < 8: out.append(f"{type(e).__name__}: {e}"); e = e.__cause__ or e.__context__
    return " ← ".join(out)


def python(c):
    pair = c["scaled"] and tuple(c["scaled"])
    path = Path(c["path"])
    try:
        if c["op"] == "size": return list(wic.decode_size(str(path)))
        if c["op"] == "decode": return show(wic.decode(str(path), tuple(c["steps"]), c["crop"] and tuple(c["crop"]), pair))
        if c["op"] == "encode":
            d = wic.encode(rs.Raster(c["w"], c["h"], path.read_bytes()), c["format"], c["quality"]); return f"{len(d)} {sha(d)}"
        if c["op"] == "convert":
            r = converter.convert(converter.ConvertRequest(path, c["target"], Path(c["out"]) / "python", c["quality"], converter.ResizeSpec(*pair, c["fit"]) if pair else None))
            return [r.output.name, r.width, r.height, r.size_bytes, r.engine, r.notes, sha(r.output.read_bytes())]
        if c["op"] == "fitted":
            i = converter.probe(path)
            return [i.format, i.width, i.height, i.orientation, list(i.stored_size), i.rotation, show(converter.load_fitted(i, pair, c["fit"], c["rotate"]))]
        if c["op"] == "thumb":
            image, message = thumbnail.load_preview(path, c["size"])
            return message if image is None else f"{image.data.split(chr(10).encode())[0].decode()} {sha(image.data)}"
    except Exception as e: return chain(e)


want = [python(c) for c in cases]
# エクスプローラーは縮小画像を（JPEG にして）取っておくので、2 回目は画素が変わる。両方とも初めてのファイルを渡す
fresh = work / "fresh"; fresh.mkdir()
def first_time(c):
    p = Path(c["path"])
    if c["op"] != "thumb" or not p.exists(): return c
    if not (fresh / p.name).exists(): shutil.copy2(p, fresh / p.name)
    return {**c, "path": str(fresh / p.name)}
(work / "in.jsonl").write_text("".join(json.dumps(first_time(c), ensure_ascii=False) + "\n" for c in cases), encoding="utf-8")
subprocess.run([tool, str(work / "in.jsonl"), str(work / "out.jsonl")], check=True)
got = [json.loads(x) for x in (work / "out.jsonl").read_text(encoding="utf-8").splitlines()]
assert len(got) == len(want)
failed = lambda v: isinstance(v, str) and ("Error: " in v or "プレビューできません" in v)
table = OrderedDict()
for c, w, g in zip(cases, want, got):
    t = table.setdefault(c["group"], [0, 0, 0]); t[0] += 1; t[1] += failed(w); t[2] += w != g
    if w != g: print("違い", c["group"], c["op"], Path(c["path"]).name, {k: c[k] for k in c if k not in ("group", "op", "path", "out")}, "\n  Python", w, "\n  Rust  ", g)
print("| 種類 | 件数 | うち失敗（両方とも同じ文か） | 違い |\n|---|---|---|---|")
for k, (n, f, d) in table.items(): print(f"| {k} | {n} | {f} | {d} |")
print("失敗の文:"); [print("  ", x) for x in sorted({str(w)[:200] for w in want if failed(w)})]
wrong = sum(t[2] for t in table.values()); ok = sum(t[0] - t[1] for t in table.values())
print(f"合計 {len(cases)} 件（読み書きできたもの {ok}）  違い {wrong}")
shutil.rmtree(work, ignore_errors=True)
sys.exit(1 if wrong or not ok else 0)
