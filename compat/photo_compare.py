"""写真の解析・GPS/EXIF 削除を、Python と Rust で直に大量に比べる。
使い方: python3.12 compat/photo_compare.py [件数] [種]   （先に cargo build -p pc-photo --example photo_compare）"""
import hashlib, io, json, os, random, struct, subprocess, sys, tempfile, zlib
from multiprocessing import Pool
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); sys.path.insert(0, ROOT)
from core import metadata_cleaner as mc, diagnostics as dg
from core.errors import CorruptImageError
from core.formats import exif, iptc, jpeg, xmp
from core.photo_scanner import natural_key
from tests import builders as b
EXE = os.path.join(os.environ.get("CARGO_TARGET_DIR", ROOT + "/target"), "debug/examples/photo_compare")

# 前の版は、最後の 1 バイトが 0xFF だと _next_marker が終わらない。そこだけ Rust と同じ「終わりが無い」にして比べる
_real = jpeg._next_marker
def _next_marker(src, pos, end, block=1 << 20):
    if end > pos and src.read(end - 1, 1) == b"\xff":
        class Cut:  # 0xFF の手前までを探し、見つからなければ終わりが無い
            size = end
            def read(self, o, n):
                d = src.read(o, n)
                if n == 1 and o == end - 1: raise CorruptImageError("画像データの終わり（EOI）が見つかりません")
                return d
        return _real(Cut(), pos, end, block)
    return _real(src, pos, end, block)
jpeg._next_marker = _next_marker

sha = lambda x: hashlib.sha256(bytes(x)).hexdigest()
def err(e): return {"error": type(e).__name__, "text": str(e), "chain": [f"{type(x).__name__}: {x}" for x in dg._chain(e)]}
def tri(f):
    try: return f()
    except Exception as e: return err(e)
def marks(items):
    s = ""
    for m in items:
        if m[1] == "broken": s += f"{m[0]}|broken\n"
        elif m[1] == "thumbnail": s += f"{m[0]}|thumbnail|{sha(m[2])}\n"
        elif len(m) == 3: s += f"{m[0]}|{m[1]}|broken\n"
        else: s += f"{m[0]}|{m[1]}|{m[2]}|{m[3]}|{sha(m[4])}\n"
    return sha(s.encode())
def info(i): return {"format": i.format, "width": i.width, "height": i.height, "has_gps": i.has_gps, "places": i.gps_places, "pointer": i.gps_pointer, "has_exif": i.has_exif,
    "orientation": i.orientation, "rotation": i.rotation, "taken": i.taken, "tags": i.other_tag_count, "warnings": i.warnings, "marks": [marks(m) for m in i.exif_fingerprints]}
def answer(n, kind, d, tmp):
    if kind == 0:
        def clean(g, x):
            r = mc.clean_bytes(d, g, x)
            return {"sha": sha(r.data), "len": len(r.data), "flags": [r.changed, r.gps_removed, r.exif_removed], "before": info(r.before), "after": info(r.after)}
        a = [tri(lambda: info(mc.inspect_bytes(d)))] + [tri(lambda: clean(g, x)) for g, x in ((True, False), (True, True), (False, True))]
        if n % 4 == 0:
            open(tmp, "wb").write(d); a.append(tri(lambda: info(mc.inspect_file(tmp))))
        return a
    if kind == 1:
        def summ():
            s = exif.summarize(d); return [s.byte_order == ">", s.orientation, s.gps_pointer, s.gps_tags, s.other_tag_count, s.ifd_count, s.warnings]
        x, y = bytearray(d), bytearray(d)
        g = tri(lambda: exif.remove_gps(x)); m = tri(lambda: exif.minimize(y) or True)
        return [tri(summ), g, sha(x) if isinstance(g, bool) else "", m, sha(y), tri(lambda: marks(exif.fingerprint(d))), exif.read_datetime(d)]
    if kind == 2:
        x, y = bytearray(d), bytearray(d)
        g = tri(lambda: xmp.remove_gps(x)); p = tri(lambda: xmp.remove_personal(y))
        return [xmp.has_gps(d), xmp.has_personal(d), xmp.looks_like_xmp(d), sha(x) if isinstance(g, int) else "", g, sha(y) if isinstance(p, int) else "", p]
    if kind == 3:
        x = bytearray(d); return [iptc.has_location(d), iptc.remove_location(x), sha(x)]
    return tri(lambda: sorted(d.decode().split("\n"), key=natural_key))

INTERESTING = [0, 1, 2, 3, 4, 7, 8, 9, 12, 16, 26, 64, 127, 128, 255, 256, 2000, 2001, 32767, 32768, 65535, 65536, 0x7fffffff, 0x80000000, 0xffffffff, 0xfffffff0]
def mutate(r, d):
    d = bytearray(d)
    for _ in range(r.choice([1, 1, 1, 2, 3, 8])):
        if not d: break
        # 構造は前のほうに多いので、前を多めに壊す
        i = r.randrange(len(d)) if r.random() < .5 else r.randrange(min(len(d), r.choice([40, 200, 700, 1500])))
        k = r.randrange(9)
        if k == 0: d[i] = r.randrange(256)
        elif k == 1: d[i] ^= 1 << r.randrange(8)
        elif k == 2: del d[i:]
        elif k == 3: d[i:i] = bytes(r.randrange(256) for _ in range(r.randint(1, 20)))
        elif k == 4: del d[i:i + r.randint(1, 20)]
        elif k == 5: n = r.choice([2, 4]); d[i:i + n] = (r.choice(INTERESTING) & (256 ** n - 1)).to_bytes(n, r.choice(["big", "little"]))
        elif k == 6: n = r.choice([2, 4]); d[i:i + n] = r.randrange(len(d)).to_bytes(4, "big")[-n:]
        elif k == 7: j = r.randrange(len(d)); n = r.randint(1, 60); d[i:i + n] = d[j:j + n]
        else: d[i] = r.choice([0, 0xff, 0x20, 0x3c, 0x3e, 0x2f, 0x22, 0x27, 0x3a])
    return bytes(d)
def deep(r):
    """箱（HEIF）・埋め込み画像の一覧（JPEG の MPF）・画像データの終わりを、長さを変えずに狙って壊す"""
    s = r.random()
    if s < .08:  # meta の最後の箱が短すぎる（範囲の外を読むときの種類と文）
        last = b._box(r.choice([b"iinf", b"pitm", b"iloc", b"iprp", b"idat"]), bytes([r.randrange(4), 0, 0, 0, 0, 1, 0, 0])[:r.randrange(9)])
        if r.random() < .5: last = b._box(b"iinf", bytes(r.choice([6, 4])) + b._box(b"infe", (bytes([r.randrange(4)]) + bytes(20))[:r.randrange(14)]))
        return b._box(b"ftyp", b"heic" + bytes(4) + b"mif1heic") + b._full_box(b"meta", 0, 0, b._full_box(b"hdlr", 0, 0, bytes(21)) + last)
    if s < .5:
        d = bytearray(b.make_heic(b.iphone_tiff(), r.choice([None, b.XMP_WITH_GPS]), exif_in_idat=r.random() < .4, split_exif=r.random() < .4, rotation=r.randrange(4)))
        tags = [b"iinf", b"infe", b"iloc", b"iloc", b"iloc", b"pitm", b"ispe", b"ipma", b"irot", b"ipco", b"idat", b"iprp", b"mdat"]
    else:
        d = bytearray(b.make_jpeg(b.iphone_tiff(with_gps=r.random() < .5), secondary=b.make_jpeg(b.iphone_tiff(), seed=2)))
        tags = [b"MPF\0", b"MPF\0", b"\xff\xda", b"\xff\xd9"]
    if s < .02: d = d.replace(b"meta", b"moov")
    elif .5 < s < .56: d = d[:d.index(b"\xff\xd9") + r.randrange(2)] + r.choice([b"", b"\xff", b"\xff\x00", b"\xff\xd0\xff", bytes(3000)])
    elif s > .97:  # 複数のスキャン・埋め草
        i = d.index(b"\xff\xd9"); d[i:i] = r.choice([b"\xff\xda\0\4ab12\xff\0", b"\xff\xff\xff\x01ab", b"\xff\xc4\0\2", b"\xff\xc4\xff\xff", b"\xff\xc4\0\0"])
    for _ in range(r.randint(0, 3)):
        t = r.choice(tags); at = [i for i in range(len(d)) if d.startswith(t, i)]
        if not at: continue
        p = r.choice(at) + 4 + r.randrange(r.choice([1, 4, 12, 60]))
        if t == b"\xff\xd9": p = at[0] + r.randrange(2)
        n = r.choice([1, 1, 2, 4])
        v = bytes(r.randrange(256) for _ in range(n)) if r.random() < .4 else (r.choice(INTERESTING + [0x44, 0x88, 0x80, 0x08, 0x48, 0x11, r.randrange(len(d)), r.randrange(len(d))]) & (256 ** n - 1)).to_bytes(n, "big")
        if p + n <= len(d): d[p:p + n] = v
    return bytes(d)
def field(r, d):
    """Exif の項目（12 バイト）の並びを狙って壊す"""
    d = bytearray(d)
    be = d[:2] == b"MM"; o = "big" if be else "little"
    n = int.from_bytes(d[8:10], o)
    for _ in range(r.randint(1, 4)):
        p = r.choice([8, 10 + 12 * n + 4]) + 2 + 12 * r.randrange(max(n, 1))
        w = r.randrange(4)
        if w == 0: v, q, s = r.choice([0x8825, 0x8769, 0xA005, 0x112, 0x201, 0x202, 0x111, 0x117, 0x132, 0x9003, r.randrange(65536)]), p, 2
        elif w == 1: v, q, s = r.randrange(15), p + 2, 2
        elif w == 2: v, q, s = r.choice(INTERESTING + [5, 20, 50]), p + 4, 4
        else: v, q, s = r.randrange(len(d) + 10), p + 8, 4
        if q + s <= len(d): d[q:q + s] = v.to_bytes(4, "big")[-s:] if be else v.to_bytes(4, "little")[:s]
    return bytes(d)
NAMES = ["exif:GPSLatitude", "drone-dji:GpsLatitude", "exif:DateTimeOriginal", "tiff:Orientation", "tiff:Orientation-x", "tiff:Orientationx", "tiff:Orientation.a", "photoshop:City", "photoshop:Citys", "Iptc4xmpCore:Location",
         "Iptc4xmpExt:LocationShown", "hdrgm:Version", "xmp:", "a:gps", ":gps", "1a:gps", "_:GPS", "mwg-rs:Regions", "MP:x", "x.y-z:gPs-a", "dc:creator", "rdf:li", "xmpMM:History", "apple-fi:a", "é:GPSx"]
def xmp_text(r):
    s, stack = "", []
    ws = lambda: r.choice([" ", "\n", "\t ", "\r\n", "\x0b", "  ", ""])
    for _ in range(r.randint(1, 25)):
        k = r.randrange(6)
        if k <= 1:
            n = r.choice(NAMES); s += "<" + n
            for _ in range(r.randrange(3)): s += (ws() or " ") + r.choice(NAMES) + ws() + r.choice(["=", "=", "=", ""]) + ws() + r.choice(['"a\'b"', "'x\"y'", '"', '"<>"', '"2024/"'])
            if r.random() < .3: s += ws() + "/" + ws() + ">"
            else: s += ws() + ">"; stack.append(n)
        elif k == 2 and stack: s += "</" + stack.pop(r.choice([-1, -1, 0])) + ws() + ">"
        elif k == 3: s += r.choice(["text", " gps ", "<", ">", "</", "<!-- c -->", "<x:xmpmeta ", "<rdf:RDF>", '"', "\x00"])
        elif k == 4: s += (ws() or " ") + r.choice(NAMES) + '="v"'
        elif stack: s += "</" + stack.pop() + ">"
    while stack and r.random() < .9: s += "</" + stack.pop() + ">"
    return s.encode("utf-8", "replace")
def tiff(r):
    e = r.choice("<>"); t = b.iphone_tiff(bo=e, orientation=r.choice([0, 1, 3, 6, 8, 9, 300]), with_gps=r.random() < .8, empty_gps=r.random() < .15, thumbnail=r.random() < .4)
    if r.random() < .15:  # LONG の向き・壊れた日時・GPS だけ
        s = lambda v: struct.pack(e + "I", v)
        t = b.make_tiff(e, [(0x112, 4, 1, s(r.choice([1, 6, 9, 70000]))), b.ascii_entry(0x132, r.choice(["0000:00:00", " 2024:05:01 ", "202", "\x1f2023:01", "x"]), e)],
                        [b.ascii_entry(0x9003, r.choice(["0000:00", "\x1c2024:07:01 09:30:00 ", "", "ab"]), e), (0xA005, 4, 1, s(8))], [b.ascii_entry(1, "N", e)] if r.random() < .5 else None)
    return field(r, t) if r.random() < .35 else mutate(r, t) if r.random() < .15 else t
def photo(r):
    t = tiff(r) if r.random() < .9 else None
    x = r.choice([None, b.XMP_WITH_GPS, b.XMP_WITHOUT_GPS, xmp_text(r)])
    k = r.randrange(3)
    w, h, seed = r.randrange(70000) % 65536, r.randrange(65536), r.randrange(99)
    if k == 0:
        second = None
        if r.random() < .5:
            second = b.make_jpeg(tiff(r), xmp=r.choice([None, b.XMP_WITH_GPS]), seed=3)
            if r.random() < .2: second = b"X" * 10
        return b.make_jpeg(t, x, w, h, r.choice([None, b"hello", b"  \n"]), r.choice([None, None, "Osaka", "  ", ""]), second, seed)
    if k == 1: return b.make_heic(t, x, w, h, r.random() < .3, r.random() < .3, r.random() < .7, seed, r.randrange(4))
    raw = tiff(r) if r.random() < .4 else None
    d = b.make_png(r.randint(1, 20), r.randint(1, 9), (r.choice([b"", b"Exif\0\0", b"Exif\0\xff"]) + t) if t and r.random() < .7 else None, x, r.random() < .5, raw,
                   r.choice([(), ((b"Author", b"Taro"),), ((b"Raw profile type APP1", b.raw_profile(b"app1", b"Exif\0\0" + tiff(r))),), ((b"Raw profile type xmp", b.raw_profile(b"xmp", b.XMP_WITH_GPS)),),
                             ((b"Raw profile type exif", r.choice([b"", b"\n", b"\nexif\n 5\nabc", b"\nexif\n 5\nzz", b"\nexif\n 5\n\xe3a", b"\nexif\n 5\n 4d 4 d", b"\nexif\n 5"])),), ((b"Raw Profile Type iptc", b"x"),)]), r.random() < .3, seed)
    if r.random() < .1: d += b"TAIL"
    return d
def png_text(r):
    """テキストチャンクの中身を壊す"""
    z = r.choice([zlib.compress(b.raw_profile(b"exif", b"Exif\0\0" + tiff(r))), mutate(r, zlib.compress(b"abc" * 50)), b"", b"\x78\xbb\0\0\0\1", zlib.compress(b.XMP_WITH_GPS, r.randrange(10))])
    typ, body = r.choice([(b"zTXt", b"Raw profile type exif\0" + r.choice([b"\0", b"\1", b""]) + z), (b"iTXt", b"XML:com.adobe.xmp\0" + r.choice([b"", b"\1", b"\1\0", b"\1\0\0", b"\1\0\0\0", b"\0\0en\0x\0", b"\1\0ja\0y\0"]) + z), (b"tEXt", r.choice([b"abc", b"\0", b"k\0v"]))])
    base = b.make_png(tiff=tiff(r) if r.random() < .3 else None)
    return base[:33] + b._png_chunk(typ, body) + base[33:]
def names(r):
    parts = ["IMG_", "img_", "1", "01", "001", "10", "９", "１０", "٣", "ß", "SS", "ς", "Σ", "İ", "ﬁ", "写真", " (", ")", ".jpg", ".JPG", "Ꭰ", "ꭰ", "Å", "a", "", "0"] + (["②", "²"] if r.random() < .1 else [])
    return "\n".join("".join(r.choice(parts) for _ in range(r.randint(0, 5))) for _ in range(r.randint(2, 12))).encode()

def case(r):
    k = r.random()
    if k < .15: return 0, deep(r)
    if k < .55: d = photo(r); return 0, mutate(r, d) if r.random() < .75 else d
    if k < .65: d = png_text(r); return 0, mutate(r, d) if r.random() < .3 else d
    if k < .78: t = tiff(r); return 1, mutate(r, t) if r.random() < .5 else field(r, t)
    if k < .88: x = r.choice([b.XMP_WITH_GPS, xmp_text(r), xmp_text(r)]); return 2, mutate(r, x) if r.random() < .4 else x
    if k < .93: x = b.iptc_app13(r.choice(["Osaka", "x", "", " "])) + r.choice([b"", b.iptc_app13()]); return 3, mutate(r, x)
    return 4, names(r)

def limits():
    """大きさの上限（32MB の PNG、16MB・64MB の HEIF）の前後"""
    M = 1 << 20; p = b.make_png(); t = b.iphone_tiff()
    for n in (32 * M, 32 * M + 1): yield 0, p[:33] + b._png_chunk(b"tEXt", b"k\0" + bytes(n - 2)) + p[33:]
    for n in (16 * M - 10, 16 * M - 9): yield 0, b.make_heic(t + bytes(n - len(t)))
    for n in (64 * M - 4, 64 * M - 3): yield 0, b._box(b"ftyp", b"heic" + bytes(4) + b"mif1heic") + b._full_box(b"meta", 0, 0, b._box(b"free", bytes(n - 8)))
def run(a):
    seed, n = a
    r = random.Random(seed); cases = [case(r) for _ in range(n)] if n else list(limits()); n = len(cases)
    with tempfile.TemporaryDirectory() as t:
        out = subprocess.run([EXE, t + "/r"], input=b"".join(bytes([k]) + struct.pack("<I", len(d)) + d for k, d in cases), stdout=subprocess.PIPE, check=True).stdout.decode().split("\n")[:-1]
        assert len(out) == n
        bad, stat = [], {}
        for i, ((k, d), line) in enumerate(zip(cases, out), 1):
            want = json.loads(json.dumps(answer(i, k, d, t + "/p"))); got = json.loads(line)
            if k == 0:
                for name, x in zip(("inspect", "gps", "exif"), want): 
                    key = f"{name}:" + (x.get("text", "")[:14] if "error" in x else "ok"); stat[key] = stat.get(key, 0) + 1
            else: stat[f"kind{k}"] = stat.get(f"kind{k}", 0) + 1
            if want != got: bad.append((seed, i, k, d, want, got))
    return bad, stat
if __name__ == "__main__":
    total = int(sys.argv[1]) if len(sys.argv) > 1 else 20000; seed = int(sys.argv[2]) if len(sys.argv) > 2 else 1
    step = 500; bad, stat = [], {}
    with Pool() as p:
        for x, s in p.imap_unordered(run, [(0, 0)] + [(seed * 1000003 + i, step) for i in range(total // step)]):
            bad += x
            for k, v in s.items(): stat[k] = stat.get(k, 0) + v
    for s, i, k, d, w, g in bad[:6]:
        print("違い", s, i, "種類", k, d[:60]); 
        if isinstance(w, list) and isinstance(g, list):
            for x, y in zip(w, g):
                if x != y: print("  Python", json.dumps(x, ensure_ascii=False)[:700]); print("  Rust  ", json.dumps(y, ensure_ascii=False)[:700])
        else: print(" ", w, g)
    for k in sorted(stat, key=stat.get, reverse=True)[:45]: print(f"{stat[k]:7} {k}")
    print(f"比べた件数 {total}、違い {len(bad)}")
