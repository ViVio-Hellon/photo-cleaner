"""写真（解析・GPS/EXIF 削除・処理全体）の見本：いまの Python の答えを crates/photo/tests/golden/ に固める。"""
import json, os, random, shutil, struct, sys, tempfile
from datetime import datetime
from pathlib import Path
from xml.dom import minidom
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); sys.path[:0] = [ROOT, ROOT + "/compat"]
import photo_compare as pc, photo_process_compare as pr
from core.formats import exif
from tests import builders as b
from tests.test_corruption_safety import point_gps_to_exif_ifd
OUT = Path(ROOT) / "crates/photo/tests/golden"; FIX = OUT / "fixtures"
FIX.mkdir(parents=True, exist_ok=True)
T, X = b.iphone_tiff, b.XMP_WITH_GPS

def shared_thumb():
    tiff = bytearray(T(thumbnail=True)); t = exif._Tiff(tiff); ifd0 = {e.tag: e for e in t.entries(t.u32(4))}
    gps = {e.tag: e for e in t.entries(t.u32(ifd0[exif.TAG_GPS_IFD].value_field))}; lat = t.u32(gps[2].value_field); ifd1 = t.next_ifd(t.u32(4))
    struct.pack_into(">H", tiff, ifd1, 2); tiff[ifd1 + 2:ifd1 + 26] = struct.pack(">HHII", 0x201, 4, 1, lat) + struct.pack(">HHII", 0x202, 4, 1, 24)
    return b.make_jpeg(bytes(tiff))
def bad_gps():
    tiff = bytearray(T()); t = exif._Tiff(tiff)
    for e in t.entries(t.u32(4)):
        if e.tag == exif.TAG_GPS_IFD: struct.pack_into(">I", tiff, e.value_field, 0xFFFFFF)
    return bytes(tiff)
def mpf_into_primary():
    fake = b.make_jpeg(T()); d = bytearray(b.make_jpeg(T(with_gps=False), secondary=b"X" * 10)); mp = d.index(b"MPF\0") + 4
    end = mp - 8 + 2 + struct.unpack(">H", d[mp - 6:mp - 4])[0]; d[end:end] = b"\xff\xfe" + struct.pack(">H", len(fake) + 2) + fake
    struct.pack_into(">II", d, mp + 8 + 2 + 36 + 4 + 16 + 4, len(fake), d.index(fake) - mp); return bytes(d)
def bad_marker():
    fake = b.make_jpeg(T())[:400]; d = bytearray(b.make_jpeg(T(with_gps=False), secondary=b.make_jpeg(seed=2))); s = d.index(b"\xff\xda")
    e = s + 2 + struct.unpack(">H", d[s + 2:s + 4])[0]; d[e:e + len(fake)] = fake; return bytes(d)
def mpf_cut():
    s = b.make_jpeg(T(), seed=5); d = bytearray(b.make_jpeg(T(with_gps=False), secondary=s)); del d[-len(s) // 2:]; return bytes(d)
def heic_exif_at(off):
    d = bytearray(b.make_heic(T())); p = d.index(b"iloc") + 12; pos = {}
    for _ in range(2): i, _, _, n = struct.unpack_from(">HHHH", d, p); pos[i] = p + 8; p += 8 + 8 * n
    struct.pack_into(">I", d, pos[2], off(d, struct.unpack_from(">I", d, pos[1])[0])); return bytes(d)
def bad_iinf(): d = bytearray(b.make_heic(T())); p = d.index(b"iinf"); d[p + 4:p + 12] = b"\xff" * 8; return bytes(d)

FIXTURES = {
    "tiff_be": T(thumbnail=True), "tiff_le": T(bo="<", thumbnail=True), "tiff_o8": T(orientation=8), "tiff_bad_gps": bad_gps(), "xmp": X,
    "jpeg_full": b.make_jpeg(T(thumbnail=True), X, comment=b"hello"), "jpeg_secret": b.make_jpeg(T(), X, comment=b"secret comment", iptc_city="Osaka"),
    "jpeg_iptc": b.make_jpeg(T(with_gps=False), iptc_city="Osaka"), "jpeg_le": b.make_jpeg(T(bo="<")), "jpeg_plain": b.make_jpeg(),
    "jpeg_embedded": b.make_jpeg(T(with_gps=False), secondary=b.make_jpeg(T(), width=1008, height=756, seed=9)), "jpeg_empty_gps": b.make_jpeg(T(empty_gps=True)),
    "jpeg_gps": b.make_jpeg(T(), seed=2), "jpeg_gps100": b.make_jpeg(T(), seed=100), "jpeg_seed2": b.make_jpeg(seed=2), "jpeg_no_eoi": b.make_jpeg(T(), secondary=b.make_jpeg())[:-2],
    "jpeg_shared_ifd": b.make_jpeg(point_gps_to_exif_ifd(T())), "jpeg_shared_thumb": shared_thumb(), "jpeg_mpf_inside": mpf_into_primary(), "jpeg_bad_marker": bad_marker(), "jpeg_mpf_cut": mpf_cut(),
    "heic_full": b.make_heic(T(), X, seed=1), "heic_idat": b.make_heic(T(), exif_in_idat=True), "heic_split": b.make_heic(T(), split_exif=True), "heic_no_header": b.make_heic(T(), iphone_header=False),
    "heic_plain": b.make_heic(), "heic_a": b.make_heic(T(), seed=1), "heic_b": b.make_heic(T(), seed=2), "heic_rotated": b.make_heic(T(), rotation=3),
    "heic_overlap": heic_exif_at(lambda d, image: image - 20), "heic_into_meta": heic_exif_at(lambda d, image: d.index(b"iloc")), "heic_bad_iinf": bad_iinf(),
    "png_full": b.make_png(tiff=T(), xmp=X, xmp_compressed=True, texts=[(b"Author", b"Taro")], with_time=True), "png_raw": b.make_png(raw_exif=T()), "png_plain": b.make_png(seed=3),
    "png_all": b.make_png(tiff=T(), xmp=X, raw_exif=T(), texts=[(b"Author", b"Taro"), (b"Comment", b"hi")], with_time=True), "png_tail": b.make_png(tiff=T(), xmp=X) + b"TRAILING-DATA",
}
SCENE = [("IMG_0001.HEIC", "heic_full"), ("IMG_0001_copy.HEIC", "heic_full"), ("IMG_0001_old.HEIC", "heic_full"), ("IMG_0002.JPG", "jpeg_gps"), ("IMG_10.PNG", "png_full"), ("IMG_3.PNG", "png_plain"),
         ("違う形式.jpg", "png_raw"), ("壊れ,た.jpg", "jpeg_no_eoi"), ("iptc.jpeg", "jpeg_iptc"), ("cut.jpg", "jpeg_mpf_cut"), ("iinf.heic", "heic_bad_iinf"), ("2024/05/IMG_0100.JPG", "jpeg_gps100"), ("2024/IMG_0002 (1).JPG", "jpeg_gps"),
         ("重複/x.jpg", "jpeg_gps"), ("memo.txt", None), ("空.jpg", None), ("._IMG_0001.HEIC", "xmp")]

def main():
    for old in FIX.glob("*"): old.unlink()
    for k, v in FIXTURES.items(): (FIX / k).write_bytes(v)
    for f in (pc.xmp.remove_gps, pc.xmp.remove_personal):  # XML として正しい形のまま消えること
        buf = bytearray(X); f(buf); s = bytes(buf); minidom.parseString(s[s.find(b"<x:xmpmeta"):s.find(b"</x:xmpmeta>") + 12])
    r = random.Random(20260101); cases = [(0, v) for k, v in FIXTURES.items() if not k.startswith(("tiff", "xmp"))] + [pc.case(r) for _ in range(420)]
    with tempfile.TemporaryDirectory() as t:
        (OUT / "cases.bin").write_bytes(b"".join(bytes([k]) + struct.pack("<I", len(d)) + d for k, d in cases))
        (OUT / "answers.jsonl").write_text("".join(json.dumps(pc.answer(i, k, d, t + "/p"), ensure_ascii=False) + "\n" for i, (k, d) in enumerate(cases, 1)), "utf-8")
        scenes = []
        for options in ([True, True, False], [True, True, True], [False, True, False], [True, False, False]):
            base = Path(t) / "scene"
            pr.build(base, [(p, FIXTURES[f] if f else b"memo" if p == "memo.txt" else b"", 1.7e9) for p, f in SCENE])
            c = {"base": str(base), "dup": "重複", "chunk": 1024, "sources": [str(base / "photos"), str(base / "無い.jpg")], "recursive": True, "stop": 0, "actions": [], "options": options, "output": str(base / "out"), "report": str(base / "rep")}
            ans = json.loads(pr.norm(json.dumps(pr.python(c), ensure_ascii=False)).replace(str(base), "BASE"))
            snap = {k: (v.replace(str(base), "BASE") if isinstance(v, str) else v[0]) for k, v in pr.snapshot(base).items() if not k.startswith(("log", "local", "file"))}
            csv = {k.split("_")[1]: v for k, v in snap.items() if k.endswith(".csv")}
            scenes.append({"options": options, "answer": ans, "tree": {k: v for k, v in snap.items() if not k.startswith("rep") and v != "dir"}, "csv": csv})
        (OUT / "process.json").write_text(json.dumps({"files": SCENE, "scenes": scenes}, ensure_ascii=False, indent=1), "utf-8")
if __name__ == "__main__": main()
