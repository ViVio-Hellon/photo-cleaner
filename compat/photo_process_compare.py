"""読み込み → 処理 → 結果 CSV の全体を、同じフォルダを 2 回作って Python と Rust で比べる（日時・番号・実行 ID を除いて一致）。
使い方: python3.12 compat/photo_process_compare.py [場面の数] [種]   （先に cargo build -p pc-photo --example photo_process）"""
import hashlib, json, os, random, re, shutil, subprocess, sys, tempfile, threading
from multiprocessing import Pool
from pathlib import Path
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); sys.path[:0] = [ROOT, ROOT + "/compat"]
import photo_compare as pc
from config import Settings
from core import photo_processor as pp
from utils import logging_utils as lu
from tests import builders as b
EXE = os.path.join(os.environ.get("CARGO_TARGET_DIR", ROOT + "/target"), "debug/examples/photo_process")

def tree(r, root):
    """(パス, 中身 | リンク先, 更新日時) の一覧"""
    pool = [pc.photo(r) if r.random() < .7 else pc.mutate(r, pc.photo(r)) for _ in range(r.randint(1, 6))] + [b"", b"text", b.make_heic(b.iphone_tiff(), b.XMP_WITH_GPS)]
    if r.random() < .3:  # 先頭 64KB が同じで後ろが違うもの
        big = b.make_jpeg(b.iphone_tiff()) + bytes(70000); pool += [big + b"1", big + b"2"]
    dirs = ["", "", "2024", "2024/05", "重複", "写真 A", "PhotoCleaner_出力_x", "②" if r.random() < .03 else "b"]
    names = ["IMG_1", "IMG_2", "IMG_10", "IMG_0001", "IMG_0001 (1)", "IMG_1 - コピー", "img_1 Copy", "a（2）", "._IMG_1", "x'y", 'q"z', "a,b", ".jpg", "a.b"]
    out, used = [], set()
    for _ in range(r.randint(1, 25)):
        p = "/".join(x for x in (r.choice(dirs), r.choice(names) + r.choice([".jpg", ".JPG", ".heic", ".HEIF", ".png", ".jpeg", ".txt", ""])) if x)
        if os.name == "nt" and '"' in p: continue  # Windows では作れない名前
        if p not in used: used.add(p); out.append((p, r.choice(pool), 1_600_000_000 + r.randrange(10**8) + r.choice([0, .5, r.random()])))
    if r.random() < .15: out += [("link.jpg", "->" + r.choice(["a.b.jpg", "missing.jpg", "2024", "link.jpg"]), 0), ("d", "->2024", 0)]
    return out
def build(base, items):
    shutil.rmtree(base, ignore_errors=True); (base / "photos").mkdir(parents=True)
    (base / "file").write_text("x"); os.utime(base / "file", (1, 1)); os.environ.setdefault("USER", "root")
    for p, d, t in items:
        f = base / "photos" / p; f.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(d, str): os.symlink(d[2:], f)
        else: f.write_bytes(d); os.utime(f, (t, t))
def scene(r, base):
    items = tree(r, base); files = [str(base / "photos" / p) for p, d, _ in items]; ph = str(base / "photos")
    src = r.choice([[ph]] * 4 + [[ph + "/2024", ph], [ph + "/", ph + "/./2024//"], [r.choice(files), ph], [r.choice(files), ph + "/無い", r.choice(files)], [ph + "/無い"], []])
    out = r.choice([str(base / "out")] * 4 + [str(base / "out/深い/所"), ph + "/PhotoCleaner_出力_1", str(base / "file"), str(base / "file/x"), str(base / "file/x/y"), None])
    acts = [[r.choice(["write", "touch", "delete"]), r.choice(files)] for _ in range(r.randint(1, 3))] if r.random() < .3 else []
    if r.random() < .3 and out and "file" not in out: items = items + [("../" + os.path.relpath(out, base) + "/" + r.choice(items)[0], b"existing", 1e9)] if out.startswith(str(base / "out")) else items
    return items, {"base": str(base), "dup": r.choice(["重複"] * 4 + ["dup"]), "chunk": r.choice([1024, 1, 64]), "sources": src, "recursive": r.random() < .7,
        "stop": r.randint(1, 60) if r.random() < .15 else 0, "actions": acts, "options": [r.random() < .8, r.random() < .8, r.random() < .3], "output": out,
        "report": r.choice([str(base / "rep")] * 5 + [str(base / "file"), str(base / "file/r"), None])}
def issue(i): return [i.path, i.stage, i.message, i.level, i.code, i.whys, i.remedy, i.exception, i.run_id, i.symptom, i.event_id]
def photo(p): return [str(p.path), p.size, p.mtime, str(p.source_root), p.index, str(p.relative_path())]
def python(c):
    base = Path(c["base"]); lu.setup_logging(base / "log", "詳細", 90, base / "local", "t")
    s = Settings(); s.duplicate_folder_name = c["dup"]; s.hash_chunk_size_kb = c["chunk"]
    p = pp.PhotoProcessor(s); cancel = threading.Event(); calls = []
    def progress(*a):
        calls.append(list(a))
        if len(calls) == c["stop"]: cancel.set()
    try: a = p.analyze([Path(x) for x in c["sources"]], c["recursive"], cancel, progress)
    except Exception as e: lu.shutdown_logging(); return {"error": [type(e).__name__, str(e)], "calls": calls}
    for k, f in c["actions"]:
        try: (Path(f).write_text("changed"), os.utime(f, (99, 99))) if k == "write" else os.utime(f, (0, 0)) if k == "touch" else os.unlink(f)
        except OSError: pass
    o = pp.ProcessOptions(*c["options"], Path(c["output"]) if c["output"] else None); space = pp.required_space(a, o)
    try:
        r = p.process(a, o, cancel, progress, Path(c["report"]) if c["report"] else None)
        q = lambda x: str(x) if x else None
        res = {"n": [r.loaded, r.duplicates_found, r.duplicates_moved, r.kept, r.gps_found, r.gps_removed, r.exif_removed, r.saved, r.error_count, int(r.cancelled)], "issues": [issue(i) for i in r.issues],
               "records": [[x.action, x.result, x.source, x.destination, x.sha256, x.detail, x.code] for x in r.records], "paths": [q(r.output_dir), q(r.report_path), q(r.why_sheet_path)]}
    except ValueError as e: res = {"error": [type(e).__name__, str(e)]}
    lu.shutdown_logging()
    return {"calls": calls, "space": space, "files": [photo(p) for p in a.files], "a_issues": [issue(i) for i in a.issues],
            "groups": [[g.sha256, g.size, photo(g.representative), [photo(p) for p in g.duplicates]] for g in a.groups],
            "a": [a.loaded, a.duplicate_count, a.gps_count, a.exif_count, a.error_count, int(a.cancelled)], "r": res}
def norm(t):
    for p, q in ((r"\d{8}-\d{6}-(analyze|process)-[0-9a-f]{4}", r"RUN-\1"), (r"\b[A-Z]\d{4}-\d{4}-[0-9A-Z]{3}", "EVENT"), (r"2\d{3}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(?=[\",])", "TIME"),
                 (r"[\d.]+ 秒", "N 秒"), (r"(photocleaner_\w+?)_\d{8}_\d{6}_", r"\1_DATE_")): t = re.sub(p, q, t)
    return t
def snapshot(base):
    out = {}
    for p in sorted(base.rglob("*")):
        rel = norm(str(p.relative_to(base)))
        if rel.split("/")[0] in ("log", "local"):
            if p.suffix == ".jsonl" and p.is_file():
                rows = []
                for line in p.read_text("utf-8").splitlines():
                    x = json.loads(line)
                    for k in ("traceback", "thread", "time", "at", "trace", "where", "id"): x.pop(k, None)
                    if isinstance(x.get("technical"), dict): x["technical"].pop("traceback", None)
                    rows.append(norm(json.dumps(x, ensure_ascii=False, sort_keys=True)))
                out[re.sub(r"\d{8}|\d{4}-\d\d-\d\d", "DATE", rel)] = rows
        elif p.is_symlink(): out[rel] = "->" + os.readlink(p)
        elif p.is_dir(): out[rel] = "dir"
        elif p.suffix == ".csv": out[rel] = norm(p.read_bytes().decode("utf-8"))
        else: out[rel] = [hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns]
    return out
def run(a):
    seed, n = a; r = random.Random(seed); bad = []; same = [0, 0, 0, 0]
    with tempfile.TemporaryDirectory() as t:
        t = Path(t); scenes = [scene(r, t / str(i)) for i in range(n)]; py = []
        for items, c in scenes:
            build(Path(c["base"]), items); ans = json.loads(norm(json.dumps(python(c), ensure_ascii=False))); py.append((ans, snapshot(Path(c["base"])))); build(Path(c["base"]), items)
        (t / "list.json").write_text(json.dumps([c for _, c in scenes]))
        out = subprocess.run([EXE, str(t / "list.json")], stdout=subprocess.PIPE, check=True).stdout.decode().split("\n")[:-1]
        for (items, c), (ans, snap), line in zip(scenes, py, out):
            got, now = json.loads(norm(json.dumps(json.loads(line), ensure_ascii=False))), snapshot(Path(c["base"]))
            for k, v in now.items():  # 更新日時：1 ナノ秒の差（base の set_times の丸め）は数だけ数える
                w = snap.get(k)
                if isinstance(v, list) and isinstance(w, list) and len(v) == 2 == len(w) and v[0] == w[0] and isinstance(v[1], int) and abs(v[1] - w[1]) == 1:
                    v[1] = w[1]; same[3] += 1
            d = [(k, ans.get(k), got.get(k)) for k in {**ans, **got} if ans.get(k) != got.get(k)] + [(k, snap.get(k), now.get(k)) for k in {**snap, **now} if snap.get(k) != now.get(k)]
            if d: bad.append((seed, c, d))
            same[0] += len(ans.get("files", [])); same[1] += len(ans.get("r", {}).get("records", [])); same[2] += len(snap)
    return bad, same
if __name__ == "__main__":
    total = int(sys.argv[1]) if len(sys.argv) > 1 else 400; seed = int(sys.argv[2]) if len(sys.argv) > 2 else 1; bad, count = [], [0, 0, 0, 0]
    with Pool() as p:
        for x, s in p.imap_unordered(run, [(seed * 1000003 + i, 20) for i in range(total // 20)]): bad += x; count = [a + b for a, b in zip(count, s)]
    for s, c, d in bad[:5]:
        print("違い", s, {k: c[k] for k in ("sources", "output", "report", "options", "stop", "actions")})
        for k, x, y in d[:4]:
            if isinstance(x, list) and isinstance(y, list):
                x, y = next(((i, j) for i, j in zip(x, y) if i != j), (x[len(y):], y[len(x):]))
            print("  ", k, "\n     Python", str(x)[:900], "\n     Rust  ", str(y)[:900])
    print(f"比べた場面 {total}（写真 {count[0]}、結果の行 {count[1]}、ファイル {count[2]}、更新日時が 1 ナノ秒違う {count[3]}）、違い {len(bad)}")
