"""印刷の突き合わせ：問いを作る（cases）・いまの Python で答える（answer）・見せかけのプリンター（FakeApi）と記録（Trace）。

Rust の側は crates/print/tests/common/mod.rs（同じ形の問いと答え）。
"""
import ctypes
import hashlib
import os
import sys
import threading
from ctypes import wintypes
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.imaging import converter, png_codec, raster as rs  # noqa: E402
from core.printing import job, layout as lay, render, win_printer as wp  # noqa: E402

CAPS = (wp.LOGPIXELSX, wp.LOGPIXELSY, wp.PHYSICALOFFSETX, wp.PHYSICALOFFSETY, wp.PHYSICALWIDTH, wp.PHYSICALHEIGHT,
        wp.HORZRES, wp.VERTRES)


# ---------------------------------------------------------------- いまの Python の答え

def sha(data):
    return None if data is None else hashlib.sha256(bytes(data)).hexdigest()


def error(exc):
    return {"error": [type(exc).__name__, str(exc)]}


def unrect(r):
    return None if r is None else [r.x, r.y, r.w, r.h]


def issue(i):
    return None if i is None else [Path(i.path).name, i.stage, i.message, i.code]


def settings_of(v):
    v = dict(v)
    for key in ("paper_mm", "printer_edges_mm"):
        if key in v:
            v[key] = tuple(v[key])
    return lay.PrintSettings(**v)


def photo_of(p):
    info = converter.SourceInfo(Path(p[0]), "jpeg", p[1], p[2], taken=p[3]) if len(p) > 1 else None
    return job.PrintPhoto(Path(p[0]), info)


def frame_case(c):
    s = settings_of(c["settings"])
    out, metrics = {}, None
    if c["caps"] is not None:
        try:
            metrics = wp.page_metrics(lambda i: c["caps"][CAPS.index(i)])
            s = replace(s, printer_edges_mm=metrics.edges_mm)
            out["metrics"] = [metrics.edges_mm, metrics.paper_mm, metrics.orientation]
        except wp.PrintError as exc:
            out["metrics"] = error(exc)
    out["margins"], out["widened"] = lay.margins(s), lay.widened_sides(s)
    out["inner"] = unrect(lay.inner_area(s))
    try:
        f = lay.page_frame(s)
    except ValueError as exc:
        out["frame"] = error(exc)
        return out
    pages = job.plan_pages([photo_of(p) for p in c["photos"]], s, f)
    out["frame"] = {"size": f.size, "slots": [[unrect(x.cell), unrect(x.photo), unrect(x.caption)] for x in f.slots],
                    "title": unrect(f.title), "footer": unrect(f.footer)}
    n = c["count"]
    out["describe"] = [lay.describe(s, f, n), lay.page_count(n, f), [len(x) for x in lay.paginate([0] * min(n, 99), f)]]
    out["pages"] = [[p.number, p.total, p.title, p.footer_text(),
                     [[x.photo.path.name, x.rotate, unrect(x.drawn), x.caption] for x in p.placed]] for p in pages]
    out["problems"] = job.fit_problems(pages, f, s)
    other = replace(s, margin_mm=c["check_margin"])
    more = (metrics.dpi, metrics.offset, metrics.printable_px) if metrics else ()
    out["checked"] = job.fit_problems(pages, f, other, *more)
    return out


def sizes_case(c):
    source, box = tuple(c["source"]), lay.Rect(*c["box"])
    placed = lay.place(source, box, c["fit"], c["rotate"])
    dots = lay.to_device(placed, c["dpi"], c["offset"])
    size = lay.decode_size(source, dots[2:], (placed.w, placed.h), c["fit"], c["rotate"], c["max_dpi"], c["upscale"])
    return [lay.should_rotate(source, box, True), lay.should_rotate(source, box, False), unrect(placed), dots, size,
            unrect(box.inset(c["inset"])), lay.format_taken(c["taken"]), lay.caption_text(c["caption"], c["name"], c["taken"])]


def raster_case(c, folder):
    s = settings_of(c["settings"])
    looked = []
    photos = job.inspect_photos([Path(folder) / f for f in c["files"]], None, lambda *a: looked.append(a))
    f = lay.page_frame(s)
    pages = []
    for page in job.plan_pages(photos, s):
        painter, steps = render.RasterPainter(f.size, c["dpi"]), []
        drawn, issues = render.draw_page(painter, page, f, s, None,
                                         lambda placed, part, text: steps.append([placed.photo.path.name, part, text]))
        pages.append({"drawn": drawn, "issues": [issue(i) for i in issues], "steps": steps, "texts": painter.texts,
                      "placeholders": painter.placeholders, "images": painter.images,
                      "size": [painter.width, painter.height], "sha256": sha(painter.data)})
    return {"looked": looked, "photos": [[p.path.name, p.ok, p.size, p.info.taken if p.info else None, issue(p.issue)]
                                         for p in photos], "pages": pages}


def with_api(api, last_error, work):
    """win_printer の Win32 の入り口を差し替えて動かす。"""
    saved = wp._api, getattr(ctypes, "get_last_error", None)
    wp._api = lambda: api
    if last_error is not None:
        ctypes.get_last_error = lambda: last_error
    try:
        return work()
    finally:
        wp._api = saved[0]
        if saved[1] is not None:
            ctypes.get_last_error = saved[1]


def run_print(c, folder):
    """prepare() → print_photos() を通しで動かし、結果と進み具合を返す。"""
    s = settings_of(c["settings"])
    given = bytes.fromhex(c["devmode"]) if c["devmode"] is not None else None
    photos = job.inspect_photos([Path(folder) / f for f in c["files"]])
    try:
        choice = wp.prepare(c["device"], s.orientation, given, c["from"], c["to"], c["copies"], c["output"])
    except wp.PrintError as exc:
        return {"prepare": error(exc)}
    out = {"prepare": [sha(choice.devmode), choice.copies, choice.repeat]}
    cancel, progress = threading.Event(), []

    def report(done, total, text):
        progress.append([done, total, text])
        if c["cancel_at"] == len(progress):
            cancel.set()
    try:
        o = wp.print_photos(choice, photos, s, cancel, report)
        out["outcome"] = [o.device, o.pages, o.photos, [issue(i) for i in o.issues], o.notes, o.cancelled]
    except Exception as exc:
        out["outcome"] = error(exc)
    out["progress"] = progress
    return out


def print_case(c, folder):
    log = []
    api = Trace(FakeApi(c["printer"]), log)

    def work():
        s = settings_of(c["settings"])
        given = bytes.fromhex(c["devmode"]) if c["devmode"] is not None else None
        out = run_print(c, folder)
        try:
            out["edges"] = wp.printable_edges("P1", s.orientation, given)
        except wp.PrintError as exc:
            out["edges"] = error(exc)
        try:
            edited = wp.edit_printer_settings(77, "P1", given or b"")
            out["edited"] = edited.hex() if edited is not None else None
        except wp.PrintError as exc:
            out["edited"] = error(exc)
        return out
    out = with_api(api, c["printer"].get("last_error", 0), work)
    out["calls"] = log
    return out


def answer(c, folder):
    op = c["op"]
    if op == "frame":
        return frame_case(c)
    if op == "sizes":
        return sizes_case(c)
    if op == "pages":
        try:
            return wp.parse_pages(c["text"], c["count"])
        except ValueError as exc:
            return error(exc)
    if op == "devmode":
        data = bytes.fromhex(c["data"])
        d = wp.patch_devmode(data, c["orientation"], c["a4"], c["copies"])
        return [d.hex(), wp.read_devmode(d), wp.read_devmode(data)]
    if op == "printers":
        try:
            found = with_api(FakeApi(c), c.get("last_error", 0), wp.list_printers)
            return [[p.name, p.is_default, p.is_pdf, p.label()] for p in found]
        except wp.PrintError as exc:
            return error(exc)
    if op == "raster":
        return raster_case(c, folder)
    return print_case(c, folder)


# ---------------------------------------------------------------- 見せかけのプリンター

class PRINTER_INFO_4W(ctypes.Structure):
    _fields_ = [("pPrinterName", wintypes.LPWSTR), ("pServerName", wintypes.LPWSTR), ("Attributes", wintypes.DWORD)]


class DOCINFOW(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_int), ("lpszDocName", wintypes.LPCWSTR), ("lpszOutput", wintypes.LPCWSTR),
                ("lpszDatatype", wintypes.LPCWSTR), ("fwType", wintypes.DWORD)]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG), ("biYPelsPerMeter", wintypes.LONG),
                ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]


class FakeApi:
    """決まった答えを返すプリンター（Rust の Fake と同じ答え）。draw（本物の _api(), 描く先の HDC）を渡すと、
    描く呼び出しだけは本物へ送る（EMF に描くとき）。"""

    PRINTER_INFO_4W, DOCINFOW, BITMAPINFOHEADER, RECT = PRINTER_INFO_4W, DOCINFOW, BITMAPINFOHEADER, wintypes.RECT
    DRAWING = ("SetStretchBltMode", "SetBrushOrgEx", "SetBkMode", "SetTextColor", "StretchDIBits", "CreateFontW",
               "CreateSolidBrush", "SelectObject", "DeleteObject", "DrawTextW", "FillRect", "FrameRect")

    def __init__(self, config, draw=None):
        self.config, self.next, self.draws, self.keep = config, 100, 0, []
        self.winspool = self.gdi32 = self.user32 = self
        if draw is not None:
            for name in self.DRAWING:
                setattr(self, name, getattr(draw[0].user32 if name in ("DrawTextW", "FillRect", "FrameRect") else draw[0].gdi32, name))
            self.CreateDCW = lambda *_: draw[1]
            for name in ("PRINTER_INFO_4W", "DOCINFOW", "BITMAPINFOHEADER", "RECT"):
                setattr(self, name, getattr(draw[0], name))

    def _handle(self):
        self.next += 1
        return self.next

    def _status(self, name):
        return 0 if self.config.get("fail") == name else 1

    def EnumPrintersW(self, flags, name, level, buf, size, needed, count):
        assert (flags, name, level) == (6, None, 4)
        names = self.config["names"]
        needed._obj.value = ctypes.sizeof(PRINTER_INFO_4W) * len(names)
        if buf is None:
            return 0
        if not self._status("EnumPrintersW"):
            return 0
        items = ctypes.cast(buf, ctypes.POINTER(PRINTER_INFO_4W))
        for i, n in enumerate(names):
            items[i].pPrinterName = n
        self.keep.append(items)
        count._obj.value = len(names)
        return 1

    def GetDefaultPrinterW(self, text, size):
        default = self.config.get("default") or ""
        if text is None:
            size._obj.value = len(default) + 1 if default else 0
            return 0
        text.value = default
        return 1

    def OpenPrinterW(self, name, handle, defaults):
        if not self._status("OpenPrinterW"):
            return 0
        handle._obj.value = self._handle()
        return 1

    def ClosePrinter(self, handle):
        return 1

    def DocumentPropertiesW(self, hwnd, handle, name, out, source, mode):
        base = bytes.fromhex(self.config["devmode"])
        if out is None:
            return len(base) if self._status("size") else -1
        if not self._status("DocumentPropertiesW"):
            return -2
        data = (source.raw if source is not None else base)[:len(out)]
        out[:len(data)] = data
        return 2 if mode & 4 and not self._status("prompt") else 1

    def DeviceCapabilitiesW(self, name, port, capability, output, devmode):
        return self.config["max_copies"]

    def CreateDCW(self, driver, device, port, devmode):
        return self._handle() if self._status("CreateDCW") else None

    def GetDeviceCaps(self, hdc, index):
        return self.config["caps"][CAPS.index(index)]

    def StartDocW(self, hdc, info):
        return self._status("StartDocW")

    def StartPage(self, hdc):
        return self._status("StartPage")

    def EndPage(self, hdc):
        return self._status("EndPage")

    def EndDoc(self, hdc):
        return self._status("EndDoc")

    def StretchDIBits(self, *args):
        self.draws += 1
        return 0 if self.config.get("fail_draw") == self.draws else args[8]

    def CreateFontW(self, *args):
        return self._handle()

    def CreateSolidBrush(self, color):
        return self._handle()

    def SelectObject(self, hdc, obj):
        return 7

    def _one(self, *args):
        return 1
    DeleteDC = AbortDoc = SetStretchBltMode = SetBrushOrgEx = SetBkMode = SetTextColor = DeleteObject = _one
    DrawTextW = FillRect = FrameRect = _one


# ---------------------------------------------------------------- 呼び出しの記録

class Trace:
    """呼び出しを [関数名, 引数…, 戻り値] で記録しながら、中身へ渡す（Rust の Trace と同じ形）。"""

    def __init__(self, inner, log):
        self.inner, self.log, self.handles = inner, log, []
        self.winspool, self.gdi32, self.user32 = (_Part(self, p) for p in (inner.winspool, inner.gdi32, inner.user32))
        for name in ("PRINTER_INFO_4W", "DOCINFOW", "BITMAPINFOHEADER", "RECT"):
            setattr(self, name, getattr(inner, name))

    def h(self, handle):
        handle = getattr(handle, "value", handle)
        if not handle:
            return None
        if handle not in self.handles:
            self.handles.append(handle)
        return f"h{self.handles.index(handle)}"

    def record(self, name, a, r):
        h = self.h

        def raw(b):
            return None if b is None else sha(b.raw)

        def four(ref):
            b = ref._obj
            return [b.left, b.top, b.right, b.bottom]
        if name == "OpenPrinterW":
            assert a[2] is None
            entry = [a[0], h(a[1]._obj) if r else None]
        elif name == "DocumentPropertiesW":
            entry = [a[0], h(a[1]), a[2], None if a[3] is None else len(a[3]), raw(a[4]), a[5], r]
        elif name == "DeviceCapabilitiesW":
            assert a[1] is None and a[3] is None
            entry = [a[0], a[2], raw(a[4]), r]
        elif name == "CreateDCW":
            assert a[0] is None and a[2] is None
            entry = [a[1], raw(a[3]), h(r)]
        elif name == "GetDeviceCaps":
            entry = [h(a[0]), a[1], r]
        elif name == "StartDocW":
            d = a[1]._obj
            assert (d.cbSize, d.lpszDatatype, d.fwType) == (ctypes.sizeof(d), None, 0)
            entry = [h(a[0]), d.lpszDocName, d.lpszOutput, r > 0]
        elif name in ("StartPage", "EndPage", "EndDoc", "AbortDoc"):
            entry = [h(a[0]), r]
        elif name == "SetBrushOrgEx":
            assert a[3] is None
            entry = [h(a[0]), a[1], a[2]]
        elif name in ("SetStretchBltMode", "SetBkMode", "SetTextColor"):
            entry = [h(a[0]), a[1]]
        elif name == "StretchDIBits":
            b = a[10]._obj
            assert (b.biSize, b.biCompression, b.biSizeImage, b.biXPelsPerMeter, b.biYPelsPerMeter, b.biClrUsed,
                    b.biClrImportant) == (ctypes.sizeof(b), 0, 0, 0, 0, 0, 0)
            entry = [h(a[0]), *a[1:9], raw(a[9]), [b.biWidth, b.biHeight, b.biPlanes, b.biBitCount], a[11], a[12], r]
        elif name == "CreateFontW":
            assert a[1:4] == (0, 0, 0) and a[5:8] == (0, 0, 0) and a[9:13] == (0, 0, 0, 0)
            entry = [a[0], a[4], a[8], a[13], h(r)]
        elif name == "CreateSolidBrush":
            entry = [a[0], h(r)]
        elif name == "SelectObject":
            entry = [h(a[0]), h(a[1]), h(r)]
        elif name == "DrawTextW":
            assert a[2] == -1
            entry = [h(a[0]), a[1], self.box, a[4]]
        elif name in ("FillRect", "FrameRect"):
            entry = [h(a[0]), four(a[1]), h(a[2])]
        else:  # ClosePrinter / DeleteDC / DeleteObject
            entry = [h(a[0])]
            closed = getattr(a[0], "value", a[0])  # 閉じた値は Windows が使い回すので、次に出たら新しい番号にする
            self.handles = [0 if x == closed else x for x in self.handles]
        self.log.append([name, *entry])


class _Part:
    def __init__(self, trace, inner):
        self._trace, self._inner = trace, inner

    def __getattr__(self, name):
        fn = getattr(self._inner, name)
        if name in ("EnumPrintersW", "GetDefaultPrinterW"):
            return fn

        def call(*args):
            if name == "DrawTextW":  # 呼ぶと枠が書き換わることがあるので、先に読む
                b = args[3]._obj
                self._trace.box = [b.left, b.top, b.right, b.bottom]
            r = fn(*args)
            self._trace.record(name, args, r)
            return r
        return call


# ---------------------------------------------------------------- 問いを作る

NAMES = ["IMG_0001.jpg", "とても長いファイル名の写真_第2ライン段替え作業の記録.jpg", "a b.png", "写真'1'.heic", "x.tar.gz", "無題"]
TAKEN = [None, "", "2024:07:01 09:30:15", "2024:07:01", "2024:07:01 09:30", "2024:07:01 09:3", "短い", "    :  :     :  :  ",
         "撮影日のような長い文字の並びです", "2024:07:01\x1f\x1f\x1f\x1f\x1f\x1f\x1f"]
TITLES = ["", "", "  ", "記録", " 第2ライン 段替え作業の記録\u3000", "\x1f", "長い題名" * 20]
SIZES = [(4032, 3024), (3024, 4032), (1000, 1000), (6000, 400), (400, 6000), (640, 480), (17, 23), (1, 1), (1, 9000)]
FILES = ["wide.png", "tall.png", "tiny.png", "alpha.png", "turned.png", "broken.jpg", "empty.png", "missing.png", "notes.txt", "big.png"]


def make_files(folder):
    """合成の写真（小さい PNG と、読めないファイル）。"""
    from tests import builders as b
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)

    def png(w, h, pixel):
        return png_codec.encode_png(rs.Raster(w, h, b"".join(bytes(pixel(x, y)) for y in range(h) for x in range(w))))
    files = {
        "wide.png": png(160, 90, lambda x, y: (x, y * 2, (x * y) % 251, 255)),
        "tall.png": png(61, 143, lambda x, y: ((x * 4) % 256, 200 if (x // 8 + y // 8) % 2 else 30, y, 255)),
        "tiny.png": png(3, 2, lambda x, y: (x * 80, y * 200, 128, 255)),
        "alpha.png": png(40, 40, lambda x, y: (200, 10, 90, x * 6)),
        "big.png": png(700, 500, lambda x, y: ((x // 3) % 256, (y // 2) % 256, ((x ^ y) // 4) % 256, 255)),
        "turned.png": b.make_png(tiff=b.iphone_tiff(orientation=6)),
        "broken.jpg": b"\xff\xd8\xff" + b"broken", "empty.png": b"", "notes.txt": b"hello",
    }
    for name, data in files.items():
        (folder / name).write_bytes(data)


def random_settings(r):
    s = {"orientation": r.choice([lay.PORTRAIT, lay.LANDSCAPE]), "arrangement": r.choice([a.key for a in lay.ARRANGEMENTS] + ["7"]),
         "fit": r.choice([lay.FIT_WHOLE, lay.FIT_FILL]), "auto_rotate": r.random() < 0.5,
         "caption": r.choice([k for k, _ in lay.CAPTIONS]), "title": r.choice(TITLES), "page_numbers": r.random() < 0.6,
         "margin_mm": r.choice([5.0, 10.0, 15.0, 0.0, -3.0, 4.99, r.uniform(0, 30), r.uniform(0, 110)]),
         "gap_mm": r.choice([4.0, 0.0, -1.0, r.uniform(0, 12)]), "enhance": "none", "enhance_level": 3}
    if r.random() < 0.2:
        s["paper_mm"] = [r.uniform(60, 330), r.uniform(60, 480)]
    if r.random() < 0.3:
        s["printer_edges_mm"] = [r.choice([0.0, 4.23, 5.0, 4.99, 12.7, r.uniform(0, 15)]) for _ in range(4)]
    return s


def random_caps(r):
    dpi = r.choice([(600, 600), (300, 300), (360, 360), (1200, 600), (203, 203), (72, 96)])
    paper = r.choice([(210, 297), (297, 210), (210, 297), (182, 257), (148, 210), (215.9, 279.4)])
    px = [round(paper[i] / 25.4 * dpi[i]) for i in (0, 1)]
    edge = [r.choice([0, 0, r.randint(0, d // 3), round(4.23 / 25.4 * d)]) for d in dpi * 2]
    caps = [*dpi, edge[0], edge[1], *px, px[0] - edge[0] - edge[2], px[1] - edge[1] - edge[3]]
    if r.random() < 0.02:
        caps[r.randrange(8)] = r.choice([0, -1])
    return caps


def random_photo(r):
    if r.random() < 0.15:
        return [r.choice(NAMES)]
    size = r.choice(SIZES) if r.random() < 0.6 else (r.randint(1, 9000), r.randint(1, 9000))
    return [r.choice(NAMES), *size, r.choice(TAKEN)]


def case_frame(r):
    return {"op": "frame", "settings": random_settings(r), "photos": [random_photo(r) for _ in range(r.choice([0, 1, 3, 7, 23]))],
            "count": r.choice([0, 1, 4, 5, 99, 1234, 1234567]), "caps": random_caps(r) if r.random() < 0.6 else None,
            "check_margin": r.choice([5.0, 6.0, 12.5, 40.0])}


def case_sizes(r):
    return {"op": "sizes", "source": r.choice([list(r.choice(SIZES)), [r.randint(0, 12000), r.randint(0, 12000)], [0, 0]]),
            "box": [r.uniform(-5, 200), r.uniform(-5, 280), r.choice([100.0, r.uniform(0.01, 300)]), r.choice([100.0, r.uniform(0.01, 300)])],
            "fit": r.choice([lay.FIT_WHOLE, lay.FIT_FILL]), "rotate": r.random() < 0.5,
            "dpi": r.choice([[600, 600], [300, 300], [1200, 600], [r.randint(1, 2400), r.randint(1, 2400)]]),
            "offset": [r.randint(0, 200), r.randint(0, 200)], "max_dpi": r.choice([300, 300, 150, 72]), "upscale": r.random() < 0.3,
            "inset": r.uniform(-3, 60), "taken": r.choice(TAKEN), "caption": r.choice([k for k, _ in lay.CAPTIONS] + ["?"]),
            "name": r.choice(NAMES)}


def case_pages(r):
    if r.random() < 0.5:
        text = f"{r.choice(['', ' '])}{r.randint(0, 12)}{r.choice(['', '-', '〜', '～', 'ー', '－', ' - '])}{r.choice(['', r.randint(0, 12)])}"
    else:
        text = "".join(r.choice("0123456789０１２３９-〜～ー－ 　a²①٣५\t.+") for _ in range(r.randint(0, 6)))
    if r.random() < 0.02:
        text = "9" * 40 + r.choice(["", "-3", "-" + "9" * 41])
    return {"op": "pages", "text": text, "count": r.choice([0, 1, 5, 12, 1000])}


def case_devmode(r):
    size = r.choice([0, 5, 80, 87, 88, 103, 104, 220, 220, r.randint(0, 400)])
    return {"op": "devmode", "data": r.randbytes(size).hex(), "orientation": r.choice([None, lay.PORTRAIT, lay.LANDSCAPE]),
            "a4": r.random() < 0.5, "copies": r.choice([None, 1, 3, 0, -4, 9999, 10000, 99999])}


def case_printers(r):
    names = r.sample(["Microsoft Print to PDF", "プリンター 1", "printer b", "Printer A", "PRINTER C", "CubePDF", "", "ＦＡＸ"], r.randint(0, 6))
    return {"op": "printers", "names": names, "default": r.choice(names + ["", "無いプリンター"]), "last_error": r.choice([5, 1801]),
            "fail": r.choice([None] * 9 + ["EnumPrintersW"])}


def case_raster(r):
    s = random_settings(r)
    s["arrangement"] = r.choice(["1", "2", "4", "6", "L", "card", "20"])
    s["margin_mm"] = r.choice([5.0, 8.0, 12.0])
    s["enhance"] = r.choice(["none", "none", "sharp", "clear", "strong", "smooth"])
    s["enhance_level"] = r.choice([1, 2, 3, 4, 5, 0, 9])
    s.pop("paper_mm", None)
    return {"op": "raster", "settings": s, "files": [r.choice(FILES) for _ in range(r.randint(1, 5))], "dpi": r.choice([20, 30, 37])}


def random_devmode(r):
    data = bytearray(r.randbytes(r.choice([220, 220, 104, 90])))
    data[76:78] = bytes((r.choice([1, 2]), 0))
    data[78:80] = bytes((r.choice([9, 9, 11]), 0))
    data[86:88] = bytes((r.choice([1, 2]), 0))
    return bytes(data)


def case_print(r):
    s = case_raster(r)["settings"]
    if r.random() < 0.8:  # 加工は時間がかかるので少しだけ
        s["enhance"] = "none"
    caps = random_caps(r)
    if s["enhance"] != "none":
        caps = [100, 100, 10, 10, 827, 1169, 807, 1149]
    printer = {"caps": caps, "devmode": random_devmode(r).hex(), "max_copies": r.choice([-1, 1, 99, 9999]),
               "fail": r.choice([None] * 14 + ["OpenPrinterW", "size", "DocumentPropertiesW", "CreateDCW", "StartDocW", "StartDocW",
                                               "StartPage", "EndPage", "EndDoc", "prompt"]),
               "fail_draw": r.choice([None] * 9 + [1, 2]), "last_error": r.choice([5, 1223])}
    return {"op": "print", "device": r.choice(["P1", "Microsoft Print to PDF", "プリンター 1"]), "settings": s, "printer": printer,
            "files": [r.choice(FILES[:-1]) for _ in range(r.randint(1, 6))], "from": r.choice([1, 1, 1, 2]), "to": r.choice([1, 2, 3, 99]),
            "copies": r.choice([1, 1, 2, 3]), "output": r.choice([None, "C:\\出力\\a.pdf", ""]),
            "devmode": random_devmode(r).hex() if r.random() < 0.3 else None, "cancel_at": r.choice([None] * 5 + [1, 2, 3, 4, 7])}


COUNTS = {case_frame: 6000, case_sizes: 6000, case_pages: 3000, case_devmode: 2000, case_printers: 500, case_raster: 250, case_print: 500}


def cases(r, scale=1.0):
    return [make(r) for make, n in COUNTS.items() for _ in range(max(1, round(n * scale)))]


def huge_case(folder):
    """16MB を超える写真（横長の帯に分けて送る所を通す）。"""
    w, h = 2600, 1900
    rows = [bytes((x * k + y) % 256 if k < 4 else 255 for x in range(w) for k in (1, 2, 3, 4)) for y in range(256)]
    data = png_codec.encode_png(rs.Raster(w, h, b"".join(rows[y % 256] for y in range(h))))
    (Path(folder) / "huge.png").write_bytes(data)
    settings = {"orientation": lay.LANDSCAPE, "arrangement": "1", "caption": lay.CAPTION_NAME}
    printer = {"caps": [600, 600, 100, 100, 7016, 4961, 6816, 4761], "devmode": "00" * 220, "max_copies": 1}
    return {"op": "print", "device": "P1", "settings": settings, "printer": printer, "files": ["huge.png"], "from": 1, "to": 1,
            "copies": 1, "output": None, "devmode": None, "cancel_at": None}


def difference(at, a, b):
    if isinstance(a, dict) and isinstance(b, dict) and a.keys() == b.keys():
        return next((d for k in a if (d := difference(f"{at}.{k}", a[k], b[k]))), None)
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        return next((d for i in range(len(a)) if (d := difference(f"{at}[{i}]", a[i], b[i]))), None)
    return None if a == b and isinstance(a, bool) == isinstance(b, bool) else f"{at}: {a!r} ／ {b!r}"
