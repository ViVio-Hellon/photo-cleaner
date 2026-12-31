"""Windows での印刷の突き合わせ：同じ写真・同じ設定を、いまの Python と Rust で印刷して、紙面が同じかを確かめる。

    python compat/print_compare.py [--printer "Microsoft Print to PDF"] [--keep フォルダ] [--need-pdf]

確かめること（1 つでも違えば終了コード 1）:
  1. プリンターの一覧・設定（DEVMODE）・印刷できない縁が同じ
  2. EMF（CreateEnhMetaFile。プリンターが無くても動く）に描いた紙面が、バイトまで同じ（文字の記録の詰め物を除く）
  3. 「Microsoft Print to PDF」で作った PDF が同じ（作成日時・ID を除く）
  4. 2 と 3 のどちらでも、GDI の呼び出しの列（関数名・引数・戻り値）が同じ

PDF のプリンターが無い PC では 3 をとばし、そう書く（--need-pdf なら失敗にする）。
PDF は、まず Python どうしで 2 回作って比べる。毎回変わる PC では、PDF の違いは判定に使わず、4 で判定する。
"""
import argparse
import ctypes
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "compat"))
import print_cases as pc  # noqa: E402
from core.printing import layout as lay, win_printer as wp  # noqa: E402

TITLE = "第2ライン 段替え作業の記録"
SCENES = {
    "4枚・題名・名前と日付": dict(arrangement="4", title=TITLE, caption=lay.CAPTION_NAME_DATE),
    "1枚・横向き・枠いっぱい・回す": dict(arrangement="1", orientation=lay.LANDSCAPE, fit=lay.FIT_FILL, auto_rotate=True),
    "L判・鮮明・2部": dict(arrangement="L", caption=lay.CAPTION_NAME, enhance="clear", enhance_level=4),
    "20枚・滑らかに・余白10": dict(arrangement="20", caption=lay.CAPTION_DATE, margin_mm=10.0, enhance="smooth"),
    "1枚・大きな写真（帯に分ける）": dict(arrangement="1", orientation=lay.LANDSCAPE, page_numbers=False),
}
FILES = ["wide.png", "tall.png", "broken.jpg", "alpha.png", "turned.png", "big.png", "missing.png"]
# 見せかけのプリンター（600dpi・A4・下の縁が広い）。EMF に描くときに使う
CAPS = {lay.PORTRAIT: [600, 600, 100, 100, 4960, 7016, 4760, 6616], lay.LANDSCAPE: [600, 600, 100, 100, 7016, 4960, 6616, 4760]}


def case_of(name, folder, device, output):
    s = SCENES[name]
    orientation = s.get("orientation", lay.PORTRAIT)
    printer = {"caps": CAPS[orientation], "devmode": "00" * 220, "max_copies": 1}
    return {"settings": s, "files": ["huge.png"] if "大きな" in name else FILES, "device": device, "from": 1, "to": 99,
            "copies": 2 if "2部" in name else 1, "output": output, "devmode": None, "cancel_at": None, "folder": str(folder),
            "printer": printer}


def normal_emf(data):
    """文字の記録（EMR_EXTTEXTOUTW）で、奇数文字のあとの詰め物 2 バイトを 0 にする（GDI が初期化しない、意味の無いバイト）。"""
    d, at = bytearray(data), 0
    while at + 8 <= len(d):
        kind, size = int.from_bytes(d[at:at + 4], "little"), int.from_bytes(d[at + 4:at + 8], "little")
        if size < 8:
            break
        if kind == 84:
            n, text, dx = (int.from_bytes(d[at + o:at + o + 4], "little") for o in (44, 48, 72))
            stop = text + 2 * n
            if 0 < dx - stop < 4:
                d[at + stop:at + dx] = bytes(dx - stop)
        at += size
    return bytes(d)


def call_api():
    """EMF の関数（引数の型つき）。"""
    gdi = ctypes.WinDLL("gdi32")
    handle, text = ctypes.c_void_p, ctypes.c_wchar_p
    for name, args, result in (("CreateEnhMetaFileW", [handle, text, handle, text], handle), ("CloseEnhMetaFile", [handle], handle),
                               ("GetEnhMetaFileBits", [handle, ctypes.c_uint, handle], ctypes.c_uint), ("DeleteEnhMetaFile", [handle], ctypes.c_int)):
        fn = getattr(gdi, name)
        fn.argtypes, fn.restype = args, result
    return gdi


def python_print(case):
    log, real = [], wp._api()
    if case["mode"] == "printer":
        out = pc.with_api(pc.Trace(real, log), None, lambda: pc.run_print(case, case["folder"]))
    else:
        gdi = call_api()
        hdc = gdi.CreateEnhMetaFileW(None, None, None, None)
        out = pc.with_api(pc.Trace(pc.FakeApi(case["printer"], (real, hdc)), log), None, lambda: pc.run_print(case, case["folder"]))
        emf = gdi.CloseEnhMetaFile(hdc)
        size = gdi.GetEnhMetaFileBits(emf, 0, None)
        bits = ctypes.create_string_buffer(size)
        gdi.GetEnhMetaFileBits(emf, size, bits)
        gdi.DeleteEnhMetaFile(emf)
        Path(case["emf"]).write_bytes(bits.raw)
    out["calls"] = log
    return json.loads(json.dumps(out))


def rust_print(exe, case, work):
    (work / "case.json").write_text(json.dumps(case), encoding="utf-8")
    subprocess.run([str(exe), str(work / "case.json"), str(work / "answer.json")], check=True)
    return json.loads((work / "answer.json").read_text(encoding="utf-8"))


def python_printers():
    def show(work):
        try:
            return work()
        except wp.PrintError as exc:
            return pc.error(exc)

    def settings(name, o):
        d = wp.printer_settings(name, o)
        return [pc.sha(d), wp.read_devmode(d)]
    return json.loads(json.dumps([[p.name, p.label(), p.is_pdf, [[show(lambda: settings(p.name, o)), show(lambda: wp.printable_edges(p.name, o))]
                                                                 for o in (lay.PORTRAIT, lay.LANDSCAPE)], wp.max_copies(p.name)]
                                  for p in wp.list_printers()]))


# ---------------------------------------------------------------- PDF

def take_pdf(path, to):
    """プリンターが PDF を書き終えるのを待って、名前を変える。"""
    end, size = time.time() + 120, -1
    while time.time() < end:
        try:
            data = path.read_bytes()
            if len(data) == size and b"%%EOF" in data[-64:]:
                path.rename(to)
                return data
            size = len(data)
        except OSError:
            pass
        time.sleep(0.5)
    raise TimeoutError(f"PDF ができません: {path}")


def normal_pdf(data):
    """圧縮をほどき、作成日時・ID を消した PDF（比べるための形）。"""
    def inflate(m):
        try:
            return b"stream\n" + zlib.decompressobj().decompress(m.group(1)) + b"\nendstream"
        except zlib.error:
            return m.group(0)
    data = re.sub(rb"stream\r?\n(.*?)\r?\n?endstream", inflate, data, flags=re.S)
    data = re.sub(rb"/(CreationDate|ModDate)\s*(\((\\.|[^\\)])*\)|<[^>]*>)", rb"/\1", data)
    data = re.sub(rb"/ID\s*\[[^\]]*\]", b"/ID", data)
    data = re.sub(rb"<(xmp:\w*Date|xmpMM:\w+ID)>[^<]*<", rb"<\1><", data)
    # 圧縮後の長さと位置の表は、日時の長さだけで変わるので除く
    return re.sub(rb"(/Length \d+)|(\d{10} \d{5} [nf])|(startxref\s+\d+)", b"", data)


def where(a, b):
    i = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
    return f"{len(a):,} バイト ／ {len(b):,} バイト・{i:,} バイト目から違う {a[max(0, i - 40):i + 40]!r} ／ {b[max(0, i - 40):i + 40]!r}"


# ---------------------------------------------------------------- 比べる

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--printer", default="Microsoft Print to PDF")
    parser.add_argument("--keep", help="できた EMF・PDF を残すフォルダ")
    parser.add_argument("--need-pdf", action="store_true")
    parser.add_argument("--exe", help="作っておいた print_page.exe")
    options = parser.parse_args()
    if not wp.is_available():
        print("Windows でだけ動きます（計算と手順は compat/print_compare_core.py で比べられます）")
        return 2
    exe = Path(options.exe) if options.exe else None
    if exe is None:
        made = subprocess.run(["cargo", "build", "-p", "pc-print", "--example", "print_page", "--message-format=json"], cwd=ROOT, check=True,
                              stdout=subprocess.PIPE, encoding="utf-8").stdout
        exe = next(Path(m["executable"]) for m in map(json.loads, made.splitlines()) if m.get("executable"))
    bad = []

    def same(name, a, b):
        diff = pc.difference("", a, b)
        print(f"{'違う' if diff else '同じ'}　{name}" + (f"　Python ／ Rust {diff[:800]}" if diff else ""), flush=True)
        if diff:
            bad.append(name)

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        photos = work / "photos"
        pc.make_files(photos)
        pc.huge_case(photos)
        printers = python_printers()
        same(f"プリンターの一覧と設定（{len(printers)} 台）", printers, rust_print(exe, {"mode": "printers", "folder": str(photos), "settings": {}}, work))
        has_pdf = any(p[0] == options.printer for p in printers)
        for n, name in enumerate(SCENES, start=1):
            case = {**case_of(name, photos, "見せかけ", None), "mode": "emf", "emf": str(work / f"{n}-python.emf")}
            mine = python_print(case)
            theirs = rust_print(exe, {**case, "emf": str(work / f"{n}-rust.emf")}, work)
            same(f"EMF の呼び出し：{name}（{len(mine['calls'])} 回・{mine['outcome'][1:3]}）", mine, theirs)
            a, b = normal_emf((work / f"{n}-python.emf").read_bytes()), normal_emf((work / f"{n}-rust.emf").read_bytes())
            print(f"{'同じ' if a == b else '違う'}　EMF の紙面：{name}（" + (f"{len(a):,} バイト）" if a == b else where(a, b) + "）"), flush=True)
            if a != b or len(a) < 1000:
                bad.append(f"EMF {name}")
            if not has_pdf:
                continue
            target = work / f"{n}.pdf"
            case = {**case_of(name, photos, options.printer, str(target)), "mode": "printer"}
            pdfs, answers = [], []
            for who in ("python", "python2", "rust"):
                answers.append(rust_print(exe, case, work) if who == "rust" else python_print(case))
                pdfs.append(normal_pdf(take_pdf(target, work / f"{n}-{who}.pdf")))
            same(f"PDF の呼び出し：{name}（{len(answers[0]['calls'])} 回・{answers[0]['outcome'][1:3]}）", answers[0], answers[2])
            if pdfs[0] == pdfs[2]:
                print(f"同じ　PDF の紙面：{name}（{len(pdfs[0]):,} バイト・圧縮をほどいた長さ）")
            elif pdfs[0] != pdfs[1]:
                print(f"判定なし　PDF の紙面：{name}（Python どうしでも毎回違う。{where(pdfs[0], pdfs[1])}）")
            else:
                print(f"違う　PDF の紙面：{name}（{where(pdfs[0], pdfs[2])}）")
                bad.append(f"PDF {name}")
        if not has_pdf:
            print(f"とばした　PDF：この PC に「{options.printer}」がありません")
            if options.need_pdf:
                bad.append("PDF のプリンター")
        if options.keep:
            keep = Path(options.keep)
            keep.mkdir(parents=True, exist_ok=True)
            for f in [*work.glob("*.pdf"), *work.glob("*.emf")]:
                shutil.copy2(f, keep / f.name)
    print(f"違い {len(bad)} 件" + "".join(f"\n  ・{b}" for b in bad))
    return 1 if bad else 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    sys.exit(main())
