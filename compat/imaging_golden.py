"""画像の見本：いまの Python の答えを固める（crates/imaging/tests/golden/）。
cases.jsonl … 指示と答え、blob.bin … 画素・ファイルの中身、files.json … ファイルの変換、samples.json … 試験で使うファイル"""
import json, logging, os, random, shutil, sys, tempfile
from pathlib import Path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
logging.disable(logging.CRITICAL)
import imaging_cases as ic
from tests import builders as b

out = Path("crates/imaging/tests/golden"); out.mkdir(parents=True, exist_ok=True)
rng = random.Random(20261231)
cases = ic.Cases()
ic.memory_cases(cases, rng, 0.09, 22)
for mode in ("sharp", "clear", "strong", "smooth"):  # 帯（256 行）をまたぐ
    cases.add("enhance", ic.pixels(rng, 12, 300, "photo"), 12, 300, [mode, 5, 4.0, None, 256, None])
with open(out / "cases.jsonl", "w", encoding="utf-8", newline="\n") as f:
    for c in cases.items: f.write(json.dumps(c, ensure_ascii=False, separators=(",", ":")) + "\n")
(out / "blob.bin").write_bytes(cases.blob)

ic.NAMES = [n for n in ic.NAMES if '"' not in n]  # Windows のファイル名に使えない
files, work = [], Path(tempfile.mkdtemp())
while len(files) < 130:
    content, c = ic.file_case(rng)
    if "無い" in str(c): continue
    root = work / str(len(files))
    for j, (name, data) in enumerate(sorted(content.items())):
        p = root / name; p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(data); os.utime(p, (1.6e9 + j, 1.5e9 + j + .5))
    try: got = {"convert": ic.py_convert, "fitted": ic.py_fitted, "batch": ic.py_batch}[c["op"]](root, c)
    except ic.Skip: shutil.rmtree(root); continue
    made = [[p.relative_to(root).as_posix(), ic.sha(p.read_bytes()), p.stat().st_mtime] for p in root.rglob("*") if p.is_file() and p.relative_to(root).parts[0] != "logs"]
    files.append({"files": {k: v.hex() for k, v in sorted(content.items())}, "case": c, "answer": got, "made": sorted(made)})
shutil.rmtree(work)
(out / "files.json").write_text("[\n" + ",\n".join(json.dumps(f, ensure_ascii=False, separators=(",", ":")) for f in files) + "\n]\n", encoding="utf-8", newline="\n")
samples = {"orient6.png": b.make_png(width=40, height=30, tiff=b.make_tiff(">", [b.short_entry(0x0112, 6)])), "plain.png": b.make_png(width=40, height=30),
           "rot3.HEIC": b.make_heic(b.iphone_tiff(), width=4032, height=3024, rotation=3), "small.jpg": b.make_jpeg(width=10, height=10),
           "tiff.png": b.make_png(width=8, height=6, tiff=b.iphone_tiff())}
(out / "samples.json").write_text(json.dumps({k: v.hex() for k, v in samples.items()}, indent=0), encoding="utf-8", newline="\n")
print(len(cases.items), len(files), sum(p.stat().st_size for p in out.iterdir()))
