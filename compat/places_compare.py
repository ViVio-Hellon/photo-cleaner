"""写真を探す場所（ドライブ・フォルダ探し・ドライブの見張り）を、いまの Python と Rust で直に比べる。

    python3.12 compat/places_compare.py [種 [倍率]]     比べる（違えば終了コード 1）
    python3.12 compat/places_compare.py golden          見本 crates/places/tests/golden/places.json を作る

見張り（gui/photo_finder_window.py）は、画面の部品だけを見せかけに替えて、同じメソッドを動かす。
Rust の側は crates/places/tests/common/mod.rs。
"""
import json
import logging
import os
import random
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import drives, photo_finder as pf  # noqa: E402
from gui import photo_finder_window as pfw  # noqa: E402

KINDS = list(drives.KIND_NAMES)


# ---------------------------------------------------------------- いまの Python の答え

def place(v):
    return drives.Place(Path(v[0]), *v[1:])


def error(exc):
    return {"error": [type(exc).__name__, str(exc)]}


def build(root, files):
    root.mkdir(parents=True, exist_ok=True)
    for name, size, at in files:
        path = root / name
        if size is None:
            path.mkdir(parents=True, exist_ok=True)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "wb") as f:
            f.truncate(size)
        ns = at[0] * 10 ** 9 + at[1]
        os.utime(path, ns=(ns, ns))


def find_case(c, folder):
    root = Path(folder) / c["tree"]

    def rel(p):
        return None if p is None else "" if str(p) == str(root) else str(Path(p).relative_to(root)).replace("\\", "/")

    def item(f):
        return [rel(f.path), f.count, f.total_bytes, f.oldest, f.newest, f.raw_count, f.video_count, rel(f.first), f.is_camera,
                f.period() if c["period"] else None]
    cancel, found, reports, clock = threading.Event(), [], [], [0.0]

    def tick():
        clock[0] += 1.0  # 全部のフォルダで知らせを受け取る
        return clock[0]

    def report(dirs, photos, path, part):
        reports.append([dirs, photos, rel(path), part])
        if c["cancel_at"] == dirs:
            cancel.set()
    with mock.patch.object(pf.time, "monotonic", tick):
        try:
            r = pf.find_photo_folders(root, cancel, report, lambda f: found.append(item(f)))
            result = [[item(f) for f in r.folders], r.scanned_dirs, r.unreadable_dirs, r.cancelled, r.photo_count]
        except ValueError as exc:
            result = error(exc)
    listed = []
    for d in c["list"]:
        try:
            listed.append([rel(p) for p in pf.list_photos(root / d)])
        except Exception as exc:
            listed.append(type(exc).__name__)
    return {"result": result, "found": found, "reports": reports, "list": listed}


class Tree:
    """ttk.Treeview の、場所の一覧で使う分だけ。"""

    def __init__(self):
        self.rows, self.selected, self.rebuilt = [], (), 0

    def get_children(self):
        return []

    def delete(self, *_):
        self.rows, self.selected = [], ()
        self.rebuilt += 1

    def insert(self, parent, _index, text, open=False):
        self.rows.append((parent, text))
        return f"I{self.rebuilt}-{len(self.rows)}"

    def selection(self):
        return self.selected

    def selection_set(self, iid):
        self.selected = (iid,)
        self.pending = True

    def see(self, _iid):
        pass


class Text:
    value = None

    def set(self, value):
        self.value = value


def watch_case(c):
    state = {"drives": [], "mask": 0}
    w = object.__new__(pfw.PhotoFinderWindow)
    w.place_tree, w.places, w.place, w.drive_mask, w.pending_mask, w.reselecting = Tree(), {}, None, None, None, False
    w.var_scan, w.var_place_note, w.after = Text(), Text(), lambda *a: None
    events = []
    w.scan_panel = mock.Mock(reset=lambda text: events.append(("not_ready", text)))
    w._start_scan = lambda p: events.append(("scan", str(p.path)))
    out = []

    def chosen():
        tree = w.place_tree
        if getattr(tree, "pending", False):  # <<TreeviewSelect>> は、あとから届く
            tree.pending = False
            w._on_place_selected()
        path = str(w.places[tree.selected[0]].path) if tree.selected else None
        if events:
            kind, value = events.pop()
            return ["scan", value] if kind == "scan" else ["not_ready", path, value]
        return ["keep", path] if path else ["none"]
    with mock.patch.object(drives, "list_drives", lambda: list(state["drives"])), \
            mock.patch.object(drives, "drive_mask", lambda: state["mask"]), \
            mock.patch.object(drives, "common_folders", lambda: [place(p) for p in c["folders"]]):
        for s in c["steps"]:
            w._scanning = lambda s=s: s["scanning"]
            if s["drives"] is not None:
                state.update(drives=[place(p) for p in s["drives"]], mask=s["mask"])
            tree, w.var_scan.value = w.place_tree, None
            before = tree.rebuilt
            if s["do"] == "select":
                iid = next((i for i, p in w.places.items() if str(p.path) == s["path"]), None)
                if iid is None:
                    answer = ["none"]
                else:
                    tree.selection_set(iid)
                    answer = chosen()
            else:
                w._load_places(first=s["first"]) if s["do"] == "load" else w._watch_drives()
                select = chosen()
                index = {f"I{tree.rebuilt}-{n + 1}": row for n, row in enumerate(tree.rows)}
                groups = [[text, [t for p, t in tree.rows if p == iid]] for iid, (parent, text) in index.items() if parent == ""]
                answer = [groups, select, w.var_scan.value] if tree.rebuilt != before else None
            out.append([answer, str(w.place.path) if w.place else None])
    return out


def answer(c, folder):
    op = c["op"]
    if op == "place":
        p = place(c["place"])
        return [p.title(), p.short_title(), p.note(), p.kind_name, p.is_drive, drives.drive_name(p.path), p.note() or str(p.path)]
    if op == "bytes":
        return drives.format_bytes(c["size"])
    if op == "camera":
        return pf.PhotoFolder(Path(c["path"])).is_camera
    if op == "sort":
        try:
            return [str(f.path) for f in pf.sort_folders([pf.PhotoFolder(Path(p), newest=t) for p, t in c["folders"]])]
        except ValueError as exc:
            return error(exc)
    return find_case(c, folder) if op == "find" else watch_case(c)


# ---------------------------------------------------------------- 問いを作る

DIRS = ["DCIM", "100CANON", "101MSDCF", "100_FUJI", "1000_資料", "Camera", "写真", "写真 2", "写真 10", "旅行2024", "Windows", "AppData",
        "Program Files", ".hidden", "$RECYCLE.BIN", "lost+found", "a", "b", "書類"]
TIES = ["写真 02", "dcim", "A", "１00CANON", "1００CANON", "ß", "SS"]
ODD = ["①", "写真1①", "²"]
STEMS = ["IMG_0001", "IMG_2", "IMG_10", "IMG_9", "写真", "a.b", "DSC100", "x"]
TIED = ["IMG_02", "img_2", "IMG_1_", "Ａ"]
EXTS = [".JPG", ".jpg", ".jpeg", ".png", ".heic", ".tif", ".webp", ".bmp", ".gif", ".CR2", ".nef", ".dng", ".MP4", ".mov", ".txt", "", ".", ".xmp"]
SPECIAL = ["._IMG_2.JPG", ".jpg", "..jpg", "a.jpg.txt", "a..jpg", "...a.png", ".b.jpg"]


def tree(r, ties):
    dirs, stems = DIRS + (TIES if ties else []), STEMS + (TIED if ties else [])
    if ties and r.random() < 0.15:
        dirs = dirs + ODD
    folders = [""]
    for _ in range(r.randint(0, 14)):
        folders.append((r.choice(folders) + "/" + r.choice(dirs)).lstrip("/"))
    if r.random() < 0.03:
        folders.append("/".join("d" for _ in range(35)))
    files = {}
    for d in folders:
        files[d or "空"] = [d or "空", None, None]
        for _ in range(r.choice([0, 0, 1, 3, 8])):
            name = r.choice(SPECIAL) if r.random() < 0.15 else r.choice(stems) + r.choice(EXTS)
            path = f"{d}/{name}".lstrip("/")
            size = r.choice([0, 100, 20479, 20480, 20481, 30000, r.randint(20000, 9000000)])
            at = [r.choice([0, 1, 1700000000, 4000000000, r.randint(10 ** 8, 2 * 10 ** 9)]), r.choice([0, 0, 500000000, r.randrange(10 ** 7) * 100])]
            files.setdefault(path, [path, size, at])
    if not ties:  # 見本はどの PC でも同じ答えに：フォルダの並び順や OS で答えが変わるもの（大文字・小文字だけの違い、
        # 「.」で終わる名前、更新日時が 1970 年ちょうど＝Python は「まだ無し」と見なす）を除く
        seen, kept = set(), []
        for f in files.values():
            if f[0].endswith("."):
                continue
            if f[2] and f[2][0] == 0:
                f[2][0] = 1
            key = (os.path.dirname(f[0]), pf.natural_key(os.path.basename(f[0]))) if f[1] is None else f[0].lower()
            if str(key).lower() not in seen:
                seen.add(str(key).lower())
                kept.append(f)
        return kept, folders
    return list(files.values()), folders


def random_place(r, path, kind=None):
    total = r.choice([0, 32 * 2 ** 30, r.randint(1, 2 ** r.randint(1, 50))])
    return [path, kind or r.choice(KINDS), r.choice(["", "", "CANON_DC", "データ"]), total, r.randint(0, total), r.random() < 0.9, r.random() < 0.3]


def watch(r):
    pool = {letter: random_place(r, f"{letter}:\\", r.choice([k for k in KINDS if k != drives.KIND_FOLDER])) for letter in "CDEFZ"}
    folders = [[f"/home/a/{n}", drives.KIND_FOLDER, label, 0, 0, True, False]
               for n, label in (("Pictures", "ピクチャ"), ("Desktop", "デスクトップ")) if r.random() < 0.8]
    paths = [p[0] for p in pool.values()] + [f[0] for f in folders]
    now = {"C"}

    def step(do, change=False):
        if change:
            for _ in range(r.choice([1, 1, 2])):
                now.symmetric_difference_update({r.choice("CDEFZ")})
        shown = sorted(now)
        r.shuffle(shown)
        return {"do": do, "first": False, "scanning": r.random() < 0.4, "path": r.choice(paths),
                "drives": [pool[x] for x in shown], "mask": sum(1 << (ord(x) - 65) for x in now)}
    steps = [{**step("load"), "first": True}]
    for _ in range(r.randint(3, 14)):
        do = r.choice(["watch"] * 6 + ["select"] * 2 + ["load"])
        steps.append(step(do, do == "watch" and r.random() < 0.45))
    return {"op": "watch", "folders": folders, "steps": steps}


def cases(r, scale, ties=True):
    n = lambda k: range(max(1, round(k * scale)))  # noqa: E731
    out = [{"op": "place", "place": random_place(r, r.choice(["E:\\", "c:\\", "/", "/mnt/a", "E:\\写真", "ß:\\"]))} for _ in n(1500)]
    if not ties:  # 「E:\\」のフォルダ名の読み方は OS で違う（ドライブは、どの OS でも同じ）
        out = [c for c in out if c["place"][1] != drives.KIND_FOLDER]
    out += [{"op": "bytes", "size": r.choice([r.randint(0, 2 ** r.randint(1, 60)), 1023, 1024, 1536, 2560, 1048575, 1048576])} for _ in n(1500)]
    names = DIRS + TIES + ODD + ["099CANON", "100CANO", "100CANONS", "100あいうえお", "٣00CANON", "1٣٣CANON", "100CANON\n", "CAMERA", "camera2"]
    out += [{"op": "camera", "path": "/" + "/".join(r.choice(names) for _ in range(r.randint(1, 3)))} for _ in n(1000)]
    out += [{"op": "sort", "folders": [["/" + "/".join(r.choice(DIRS + TIES) for _ in range(r.randint(1, 3))), r.choice([0.0, 1.5, 1.7e9])]
                                       for _ in range(r.randint(0, 9))]} for _ in n(500)]
    out += [watch(r) for _ in n(3000)]
    for i in n(700):
        files, folders = tree(r, ties)
        out.append({"op": "find", "tree": f"t{i}", "files": files, "period": ties, "cancel_at": r.choice([None] * 6 + [1, 2, 5]),
                    "list": r.sample(folders, min(3, len(folders))) + ["無いフォルダ"]})
    return out


def difference(at, a, b):
    if isinstance(a, dict) and isinstance(b, dict) and a.keys() == b.keys():
        return next((d for k in a if (d := difference(f"{at}.{k}", a[k], b[k]))), None)
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        return next((d for i in range(len(a)) if (d := difference(f"{at}[{i}]", a[i], b[i]))), None)
    return None if a == b and isinstance(a, bool) == isinstance(b, bool) else f"{at}: {a!r} ／ {b!r}"


def plain(v):
    return json.loads(json.dumps(v, ensure_ascii=False))


def prepare(picked, folder):
    for c in picked:
        if c["op"] == "find":
            build(folder / c["tree"], c["files"])


def golden():
    picked = cases(random.Random(20261231), 0.04, ties=False)
    with tempfile.TemporaryDirectory() as tmp:
        prepare(picked, Path(tmp))
        items = [[c, plain(answer(c, tmp))] for c in picked]
    out = ROOT / "crates/places/tests/golden/places.json"
    out.write_text("[\n" + ",\n".join(json.dumps(i, ensure_ascii=False, separators=(",", ":")) for i in items) + "\n]\n",
                   encoding="utf-8", newline="\n")
    print(f"見本 {len(items)} 件・{out.stat().st_size:,} バイト")


def windows(v):
    if isinstance(v, dict):
        return {k: windows(x) for k, x in v.items()}
    if isinstance(v, list):
        return [windows(x) for x in v]
    return v.replace("/", "\\") if isinstance(v, str) and v.startswith("/") else v


def compare(seed, scale):
    subprocess.run(["cargo", "build", "-q", "-p", "pc-places", "--example", "places_answer"], cwd=ROOT, check=True)
    target = Path(os.environ.get("CARGO_TARGET_DIR", ROOT / "target"))
    exe = target / "debug" / "examples" / ("places_answer" + (".exe" if os.name == "nt" else ""))
    picked = cases(random.Random(seed), scale)
    if os.name == "nt":  # Windows の道の書き方にそろえる
        picked = [windows(c) for c in picked]
    with tempfile.TemporaryDirectory() as tmp:
        prepare(picked, Path(tmp))
        lines = Path(tmp) / "cases.jsonl"
        lines.write_text("".join(json.dumps(c, ensure_ascii=False) + "\n" for c in picked), encoding="utf-8", newline="\n")
        t = time.time()
        run = subprocess.run([str(exe), str(lines), tmp], capture_output=True)
        rust_time, t = time.time() - t, time.time()
        answers = run.stdout.decode("utf-8").splitlines()
        if run.returncode or len(answers) != len(picked):
            print(run.stderr.decode("utf-8", "replace")[-3000:], f"\nRust の答えが {len(answers)} 件で止まりました")
            return 1
        bad, seen, paths = Counter(), Counter(), Counter()
        for c, line in zip(picked, answers):
            seen[c["op"]] += 1
            mine = plain(answer(c, tmp))
            diff = difference("", mine, json.loads(line))
            if c["op"] == "watch":  # どの道も通っているかを見る
                paths.update(f"{s['do']}:{a and (a[1] if s['do'] != 'select' else a)[0]}" for s, (a, _) in zip(c["steps"], mine))
            elif c["op"] == "find":
                paths["find:" + ("エラー" if isinstance(mine["result"], dict) else "中止" if mine["result"][3] else "あり" if mine["found"] else "なし")] += 1
            if diff:
                bad[c["op"]] += 1
                if bad[c["op"]] <= 3:
                    print(f"違い {c['op']}: Python ／ Rust {diff[:600]}\n   問い {json.dumps(c, ensure_ascii=False)[:900]}")
        print(f"種 {seed}：{sum(seen.values())} 件（{dict(seen)}）・違い {sum(bad.values())} 件　Rust {rust_time:.1f} 秒・Python {time.time() - t:.1f} 秒")
        print(f"   通った道 {dict(paths)}")
        return 1 if bad else 0


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)  # 読めない写真などの記録で画面を埋めない
    if sys.argv[1:2] == ["golden"]:
        golden()
    else:
        sys.exit(compare(int(sys.argv[1]) if len(sys.argv) > 1 else 1, float(sys.argv[2]) if len(sys.argv) > 2 else 1.0))
