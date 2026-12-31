"""画像：Python 版と Rust 版を、同じ入力で直に大量に比べる（終わったら消す前提）。
使い方: python3.12 compat/imaging_compare.py [件数の倍率] [種] [Rust の道具]
Windows では、画素とファイル形式の計算だけを比べる（ファイルの変換は wic_compare.py）。"""
import json, os, random, re, shutil, subprocess, sys, tempfile, time
from collections import Counter
from pathlib import Path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import logging; logging.disable(logging.CRITICAL)
sys.stdout.reconfigure(encoding="utf-8")
import imaging_cases as ic

k = float(sys.argv[1]) if len(sys.argv) > 1 else 1.0
seed = int(sys.argv[2]) if len(sys.argv) > 2 else 1
tool = os.path.abspath(sys.argv[3] if len(sys.argv) > 3 else "target/debug/examples/imaging_run" + (".exe" if os.name == "nt" else ""))
work = Path(tempfile.mkdtemp(prefix="pc-imaging-"))
rng = random.Random(seed)
cases = ic.Cases()
t = time.time(); ic.memory_cases(cases, rng, k)
rng2 = random.Random(seed + 1000)  # 帯（256 行）をまたぐ大きさ
for mode in ("sharp", "clear", "strong", "smooth"):
    for level in (1, 3, 5):
        w, h = rng2.choice([(40, 700), (90, 257), (33, 256), (60, 530)])
        for scale in ((1.0, 4.0, 16.0) if mode == "smooth" else (1.0,)):
            cases.add("enhance", ic.pixels(rng2, w, h), w, h, [mode, level, scale, None, 256, None])
    w, h = 300, 280
    r = ic.pixels(rng2, w, h); [cases.add(op, r, w, h, a) for op, a in (("webp_enc", None), ("gif_enc", None), ("png_enc", [6]), ("measure", [3.0]), ("resize", [97, 311]))]

files = [ic.file_case(rng) for _ in range(0 if os.name == "nt" else round(1500 * k))]
def build(i, content):
    root = work / "run" / str(i); root.mkdir(parents=True)
    for j, (name, data) in enumerate(sorted(content.items())):
        p = root / name; p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(data); os.utime(p, (1.6e9 + j, 1.5e9 + j + .5))
    return root
mask = lambda s: re.sub(r"E\d{4}-\d{6}-\w+|E\d{4}-\d{4}-\w+|\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d", "#", s)
def snapshot(root):
    out = []
    for p in sorted(root.rglob("*")):
        if not p.is_file(): out.append(str(p.relative_to(root))); continue
        d = p.read_bytes(); name = str(p.relative_to(root))
        if name.startswith("logs/"): out.append([re.sub(r"\d{8}_\d{6}", "#", name), mask(d.decode("utf-8-sig")), d[:3] == b"\xef\xbb\xbf"])
        else: out.append([name, ic.sha(d), p.stat().st_mtime])
    return out
expected, kept = [], []
for content, c in files:
    root = build(len(kept), content)
    try: got = {"convert": ic.py_convert, "fitted": ic.py_fitted, "batch": ic.py_batch}[c["op"]](root, c)
    except ic.Skip: shutil.rmtree(root); continue
    kept.append((content, c))
    expected.append((json.loads(json.dumps(got)), snapshot(root)))
files = kept
shutil.rmtree(work / "run", ignore_errors=True)
for i, (content, _) in enumerate(files): build(i, content)
took = time.time() - t
with open(work / "in.jsonl", "w", encoding="utf-8") as f:
    for c in cases.items: f.write(json.dumps({x: v for x, v in c.items() if x != "answer"}, ensure_ascii=False) + "\n")
    for i, (_, c) in enumerate(files): f.write(json.dumps({**c, "root": str(work / "run" / str(i))}, ensure_ascii=False) + "\n")
(work / "blob.bin").write_bytes(cases.blob)
t = time.time(); subprocess.run([tool, str(work / "in.jsonl"), str(work / "blob.bin"), str(work / "out.txt")], check=True)
rust = time.time() - t
lines = (work / "out.txt").read_text(encoding="utf-8").split("\n")[:-1]
assert len(lines) == len(cases.items) + len(files), (len(lines), len(cases.items), len(files))
total, bad, errors, shown = Counter(), Counter(), Counter(), 0
def differ(op, c, want, got):
    global shown
    bad[op] += 1
    if shown < 12: shown += 1; print("違い", op, str({x: v for x, v in c.items() if x != "answer"})[:300], "\n  Python", str(want)[:900], "\n  Rust  ", str(got)[:900])
for c, got in zip(cases.items, lines):
    total[c["op"]] += 1
    m = re.match(r"(\w+): ", c["answer"]); errors[c["op"]] += bool(m)
    if c["answer"].replace("\n", "\\n") != got: differ(c["op"], c, c["answer"], got)
for i, ((_, c), (want, files_want)) in enumerate(zip(files, expected)):
    total[c["op"]] += 1; errors[c["op"]] += isinstance(want, str) or isinstance(want[0], str) and c["op"] == "convert"
    got = json.loads(lines[len(cases.items) + i]); files_got = snapshot(work / "run" / str(i))
    if want != got: differ(c["op"], c, want, got)
    elif files_want != files_got: differ(c["op"] + "（ファイル）", c, [x for x in files_want if x not in files_got], [x for x in files_got if x not in files_want])
shutil.rmtree(work)
for op in total: print(f"{op:10} {total[op]:6} 件  うち エラーになるもの {errors[op]:5}  違い {bad[op] + bad[op + '（ファイル）']}")
print(f"合計 {sum(total.values())} 件  違い {sum(bad.values())}   Python {took:.0f} 秒（入力づくりを含む）・Rust {rust:.1f} 秒")
sys.exit(1 if bad else 0)
