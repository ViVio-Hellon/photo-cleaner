"""選んだ写真を A4 の用紙に並べて印刷する画面。

写真の追加（ファイル・フォルダ・ドラッグ＆ドロップ・「写真を探す」）→ 並べ方を選ぶ →
プレビューで確かめる → いつものプリンターの画面でプリンター・部数を選んで印刷。
PDF にしたいときは、プリンターの画面で「Microsoft Print to PDF」を選ぶ。
写真ファイルは読むだけで、書き換えない。
"""

from __future__ import annotations

import logging
import queue
import threading
import time
import tkinter as tk
from dataclasses import replace
from pathlib import Path
from tkinter import filedialog, font as tkfont, messagebox, ttk
from typing import Dict, List, Optional

from config import APP_NAME
from core.imaging import batch, converter, enhance as en, raster as rs
from core.printing import job, layout as lay, win_printer
from gui.progress import format_duration, make_stages
from gui.progress_panel import ProgressPanel
from gui.thumbnail import bgra_to_ppm
from gui.win_dnd import FileDropTarget
from utils.file_utils import Cancelled, describe_error, open_file, open_in_explorer
from utils import event_log
from utils.logging_utils import current_log_dir, run_context

logger = logging.getLogger(__name__)

PAD = 10
PREVIEW_W, PREVIEW_H = 470, 640
NO_PHOTOS = "写真を追加してください（ドラッグ＆ドロップ、「写真を探す」からも追加できます）"
MARGINS = ["5", "10", "15", "20"]
CACHE_LIMIT = 240


class PrintWindow(tk.Toplevel):
    def __init__(self, parent: tk.Misc, initial: Optional[List[Path]] = None):
        super().__init__(parent)
        self.title("印刷（A4 に並べて印刷）")
        self.geometry("1240x990")
        self.minsize(1100, 920)
        self.transient(parent)

        self.photos: List[job.PrintPhoto] = []
        self.issues = []  # 追加できなかったもの（画像でない・読めない）
        self.pages: List[job.PagePlan] = []
        self.frame_error = ""
        self.page_index = 0
        self.events: "queue.Queue[tuple]" = queue.Queue()
        self.worker: Optional[threading.Thread] = None
        self.worker_kind = ""
        self.cancel_event = threading.Event()
        self.pending: List[List[Path]] = []  # 追加中に、さらに追加されたもの
        self.preview_cache: Dict[tuple, Optional[bytes]] = {}
        self.preview_images: List[tk.PhotoImage] = []
        self.preview_generation = 0
        self.preview_requests: "queue.Queue[tuple]" = queue.Queue()
        self._refresh_job = None
        self.fonts: Dict[int, tkfont.Font] = {}

        self.var_orientation = tk.StringVar(value=lay.PORTRAIT)
        self.var_arrangement = tk.StringVar(value="4")
        self.var_fit = tk.StringVar(value=lay.FIT_WHOLE)
        self.var_rotate = tk.BooleanVar(value=False)
        self.var_caption = tk.StringVar(value=dict(lay.CAPTIONS)[lay.CAPTION_NONE])
        self.var_title = tk.StringVar()
        self.var_page_numbers = tk.BooleanVar(value=True)
        self.var_margin = tk.StringVar(value=f"{lay.DEFAULT_MARGIN_MM:g}")
        self.var_margin_note = tk.StringVar(value="")
        # プリンターが印刷できない縁（プリンター・向き・設定ごと）。プレビューも印刷と同じ余白で並べるため
        self.printer_edges: Dict[tuple, Optional[tuple]] = {}
        self.edges_pending: set = set()
        self.var_enhance = tk.StringVar(value=en.NONE)
        self.var_enhance_level = tk.IntVar(value=en.DEFAULT_LEVEL)
        self.var_enhance_note = tk.StringVar(value=en.DESCRIPTIONS[en.NONE])
        self.var_count = tk.StringVar(value="")
        self.var_summary = tk.StringVar(value=NO_PHOTOS)
        self.var_page = tk.StringVar(value="")
        self.var_status = tk.StringVar(value="")
        self.var_preview = tk.StringVar(value="")
        self.printers: List[win_printer.PrinterInfo] = []
        self.printer_devmodes: Dict[str, bytes] = {}  # 「プリンターの設定…」で変えた設定（プリンターごと）
        self.var_printer = tk.StringVar(value="プリンターを調べています…")
        self.var_copies = tk.StringVar(value="1")
        self.var_page_mode = tk.StringVar(value="all")
        self.var_page_range = tk.StringVar(value="")
        self.preview_total = 0  # 表示中のページで、作っているプレビューの数
        self.preview_done = 0

        self._build()
        self.drop_target = FileDropTarget(self, lambda paths: self.events.put(("drop", paths)))
        self.after(300, self._enable_drop)
        self.preview_thread = threading.Thread(target=self._preview_work, name="photo-cleaner-print-preview",
                                               daemon=True)
        self.preview_thread.start()
        if win_printer.is_available():
            threading.Thread(target=self._load_printers, name="photo-cleaner-printers", daemon=True).start()
        else:
            self.var_printer.set("（印刷は Windows でできます）")
        self.after(100, self._poll)
        self.protocol("WM_DELETE_WINDOW", self._close)
        for var in (self.var_orientation, self.var_arrangement, self.var_fit, self.var_rotate, self.var_caption,
                    self.var_title, self.var_page_numbers, self.var_margin, self.var_printer):
            var.trace_add("write", lambda *a: self._schedule_refresh())
        self._refresh()
        if initial:
            self.after(200, lambda: self.add_paths([Path(p) for p in initial], "起動時の指定"))

    # ================================================================ 画面
    def _build(self) -> None:
        outer = ttk.Frame(self, padding=PAD)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(2, weight=1)
        outer.rowconfigure(0, weight=1)

        # 1. 写真
        left = ttk.LabelFrame(outer, text=" 1. 印刷する写真 ", padding=PAD)
        left.grid(row=0, column=0, sticky="nsew")
        left.rowconfigure(3, weight=1)
        left.columnconfigure(0, weight=1)
        add = ttk.Frame(left)
        add.grid(row=0, column=0, sticky="ew")
        self.btn_files = ttk.Button(add, text="画像を追加", command=self._choose_files)
        self.btn_folder = ttk.Button(add, text="フォルダを追加", command=self._choose_folder)
        self.btn_files.pack(side="left")
        self.btn_folder.pack(side="left", padx=(6, 0))
        self.btn_find = ttk.Button(left, text="写真を探す（ドライブ・SDカード）", command=self._open_finder)
        self.btn_find.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        ttk.Label(left, textvariable=self.var_count, style="Sub.TLabel").grid(row=2, column=0, sticky="w",
                                                                               pady=(6, 2))
        list_frame = ttk.Frame(left)
        list_frame.grid(row=3, column=0, sticky="nsew")
        list_frame.rowconfigure(0, weight=1)
        list_frame.columnconfigure(0, weight=1)
        self.photo_list = tk.Listbox(list_frame, width=34, activestyle="none", borderwidth=1, relief="solid",
                                     highlightthickness=0, selectmode="extended", exportselection=False)
        scroll = ttk.Scrollbar(list_frame, orient="vertical", command=self.photo_list.yview)
        self.photo_list.configure(yscrollcommand=scroll.set)
        self.photo_list.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self.photo_list.bind("<<ListboxSelect>>", lambda e: self._show_selected_page())
        order = ttk.Frame(left)
        order.grid(row=4, column=0, sticky="ew", pady=(6, 0))
        self.order_buttons = [
            ttk.Button(order, text="↑", width=3, command=lambda: self._move(-1)),
            ttk.Button(order, text="↓", width=3, command=lambda: self._move(1)),
            ttk.Button(order, text="外す", command=self._remove),
            ttk.Button(order, text="すべて外す", command=self._clear),
        ]
        for i, button in enumerate(self.order_buttons):
            button.pack(side="left", padx=(0 if i == 0 else 4, 0))
        sort = ttk.Frame(left)
        sort.grid(row=5, column=0, sticky="ew", pady=(6, 0))
        ttk.Label(sort, text="並び順：").pack(side="left")
        self.sort_buttons = [
            ttk.Button(sort, text="名前順", command=lambda: self._sort("name")),
            ttk.Button(sort, text="撮影日順", command=lambda: self._sort("taken")),
        ]
        for button in self.sort_buttons:
            button.pack(side="left", padx=(4, 0))
        self.drop_hint = ttk.Label(left, text="画像やフォルダをこの画面へドラッグ＆ドロップできます。",
                                   style="Sub.TLabel", wraplength=280, justify="left")

        # 2. 並べ方
        mid = ttk.LabelFrame(outer, text=" 2. 並べ方 ", padding=PAD)
        mid.grid(row=0, column=1, sticky="nsew", padx=(PAD, 0))
        row = 0

        def label(text):
            nonlocal row
            ttk.Label(mid, text=text).grid(row=row, column=0, sticky="w", pady=(8 if row else 0, 2))
            row += 1

        paper = ttk.Frame(mid)
        paper.grid(row=row, column=0, sticky="w")
        row += 1
        ttk.Label(paper, text="用紙").pack(side="left")
        ttk.Label(paper, text="A4", style="Value.TLabel").pack(side="left", padx=(6, 0))
        ttk.Label(paper, text="向き").pack(side="left", padx=(24, 0))
        ttk.Radiobutton(paper, text="縦", value=lay.PORTRAIT, variable=self.var_orientation).pack(
            side="left", padx=(6, 0))
        ttk.Radiobutton(paper, text="横", value=lay.LANDSCAPE, variable=self.var_orientation).pack(
            side="left", padx=(8, 0))
        label("1ページに並べる枚数")
        counts = ttk.Frame(mid)
        counts.grid(row=row, column=0, sticky="w")
        row += 1
        grids = [a for a in lay.ARRANGEMENTS if a.grid]
        for i, arrangement in enumerate(grids):  # 全部が一度に見えるように、選択肢を並べる
            ttk.Radiobutton(counts, text=arrangement.label.replace("（大きく）", ""), value=arrangement.key,
                            variable=self.var_arrangement, width=5).grid(row=i // 5, column=i % 5, sticky="w")
        sizes = [a for a in lay.ARRANGEMENTS if a.cell_mm]
        for i, arrangement in enumerate(sizes):
            ttk.Radiobutton(counts, text=arrangement.label.split("の大きさ")[0], value=arrangement.key,
                            variable=self.var_arrangement).grid(row=2, column=i, sticky="w", pady=(4, 0))
        ttk.Label(mid, text="L判・2L判・名刺は、その大きさで並べます\n（89×127mm・127×178mm・55×91mm）",
                  style="Sub.TLabel", wraplength=320, justify="left").grid(row=row, column=0, sticky="w")
        row += 1
        label("写真の合わせ方")
        ttk.Radiobutton(mid, text="写真全体を入れる（枠に余白が出ることがある）", value=lay.FIT_WHOLE,
                        variable=self.var_fit).grid(row=row, column=0, sticky="w")
        row += 1
        ttk.Radiobutton(mid, text="枠いっぱいに入れる（はみ出す部分は切る）", value=lay.FIT_FILL,
                        variable=self.var_fit).grid(row=row, column=0, sticky="w")
        row += 1
        ttk.Checkbutton(mid, text="写真を回して枠の向きに合わせる（大きく入る）", variable=self.var_rotate).grid(
            row=row, column=0, sticky="w", pady=(4, 0))
        row += 1
        ttk.Label(mid, text="縦長の写真が横向きに印刷されることがあります", style="Sub.TLabel").grid(
            row=row, column=0, sticky="w", padx=(22, 0))
        row += 1
        label("文字をくっきりさせる加工（印刷のときに行う）")
        modes = ttk.Frame(mid)
        modes.grid(row=row, column=0, sticky="w")
        row += 1
        for i, (key, name) in enumerate(en.MODES):
            ttk.Radiobutton(modes, text=name, value=key, variable=self.var_enhance,
                            command=self._on_enhance_changed).pack(side="left", padx=(0 if i == 0 else 8, 0))
        self.strength = StrengthControl(mid, self.var_enhance_level)
        self.strength.grid(row=row, column=0, sticky="w", pady=(4, 0))
        self.strength.set_enabled(False)
        # 見本の画面で加工を変えたときも、ここの表示を合わせる
        self.var_enhance.trace_add("write", lambda *a: self._on_enhance_changed())
        row += 1
        ttk.Label(mid, textvariable=self.var_enhance_note, style="Sub.TLabel", wraplength=320,
                  justify="left").grid(row=row, column=0, sticky="w", pady=(2, 0))
        row += 1
        self.btn_sample = ttk.Button(mid, text="見本を見る（効き具合を拡大して確かめる）",
                                     command=self._open_sample)
        self.btn_sample.grid(row=row, column=0, sticky="w", pady=(4, 0))
        row += 1
        line = ttk.Frame(mid)
        line.grid(row=row, column=0, sticky="w", pady=(10, 0))
        row += 1
        ttk.Label(line, text="写真の下の文字").pack(side="left")
        ttk.Combobox(line, textvariable=self.var_caption, values=[name for _, name in lay.CAPTIONS],
                     state="readonly", width=20).pack(side="left", padx=(6, 0))
        label("タイトル（各ページの上に入れる。空なら入れない）")
        ttk.Entry(mid, textvariable=self.var_title, width=32).grid(row=row, column=0, sticky="w")
        row += 1
        line = ttk.Frame(mid)
        line.grid(row=row, column=0, sticky="w", pady=(10, 0))
        row += 1
        ttk.Checkbutton(line, text="ページ番号を入れる", variable=self.var_page_numbers).pack(side="left")
        ttk.Label(line, text="余白").pack(side="left", padx=(20, 0))
        ttk.Combobox(line, textvariable=self.var_margin, values=MARGINS, state="readonly", width=4).pack(
            side="left", padx=(6, 0))
        ttk.Label(line, text="mm").pack(side="left", padx=(4, 0))
        ttk.Label(mid, textvariable=self.var_margin_note, style="Sub.TLabel", wraplength=300,
                  justify="left").grid(row=row, column=0, sticky="w", pady=(4, 0))
        row += 1

        # 3. プレビュー
        right = ttk.LabelFrame(outer, text=" 3. プレビュー ", padding=PAD)
        right.grid(row=0, column=2, sticky="nsew", padx=(PAD, 0))
        right.columnconfigure(0, weight=1)
        right.rowconfigure(1, weight=1)
        nav = ttk.Frame(right)
        nav.grid(row=0, column=0, sticky="ew")
        self.btn_prev = ttk.Button(nav, text="◀ 前のページ", command=lambda: self._go_page(-1))
        self.btn_next = ttk.Button(nav, text="次のページ ▶", command=lambda: self._go_page(1))
        self.btn_prev.pack(side="left")
        ttk.Label(nav, textvariable=self.var_page, width=14, anchor="center").pack(side="left", padx=8)
        self.btn_next.pack(side="left")
        # プレビューを作っている間の進み具合
        self.preview_bar = ttk.Progressbar(nav, mode="determinate", length=110)
        self.preview_label = ttk.Label(nav, textvariable=self.var_preview, style="Sub.TLabel")
        self.canvas = tk.Canvas(right, width=PREVIEW_W, height=PREVIEW_H, background="#c8c8c8",
                                highlightthickness=0)
        self.canvas.grid(row=1, column=0, sticky="nsew", pady=(6, 0))
        self.canvas.bind("<Configure>", lambda e: self._schedule_refresh(keep_cache=True))

        # 進み具合とボタン
        bottom = ttk.Frame(outer)
        bottom.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(PAD, 0))
        bottom.columnconfigure(0, weight=1)
        ttk.Label(bottom, textvariable=self.var_summary, style="Value.TLabel").grid(row=0, column=0, columnspan=2,
                                                                                   sticky="w")
        self.panel = ProgressPanel(bottom, status_var=self.var_status, wraplength=1150)
        self.panel.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        # プリンター・部数・ページ（Windows の印刷の画面は使わず、ここで選ぶ）
        target = ttk.Frame(bottom)
        target.grid(row=3, column=0, columnspan=2, sticky="w", pady=(PAD, 0))
        ttk.Label(target, text="プリンター").pack(side="left")
        self.printer_box = ttk.Combobox(target, textvariable=self.var_printer, state="disabled", width=42)
        self.printer_box.pack(side="left", padx=(6, 0))
        self.btn_printer_settings = ttk.Button(target, text="プリンターの設定…", command=self._edit_printer_settings)
        self.btn_printer_settings.pack(side="left", padx=(6, 0))
        ttk.Label(target, text="部数").pack(side="left", padx=(18, 0))
        self.copies_box = ttk.Spinbox(target, from_=1, to=99, width=4, textvariable=self.var_copies, justify="right")
        self.copies_box.pack(side="left", padx=(6, 0))
        ttk.Label(target, text="ページ").pack(side="left", padx=(18, 0))
        for value, text in (("all", "すべて"), ("current", "表示中のページ"), ("range", "指定")):
            ttk.Radiobutton(target, text=text, value=value, variable=self.var_page_mode).pack(side="left", padx=(6, 0))
        self.range_entry = ttk.Entry(target, textvariable=self.var_page_range, width=8)
        self.range_entry.pack(side="left", padx=(4, 0))
        self.range_entry.bind("<FocusIn>", lambda e: self.var_page_mode.set("range"))
        ttk.Label(target, text="例 2-5", style="Sub.TLabel").pack(side="left", padx=(4, 0))
        ttk.Label(bottom, text="写真ファイルは読むだけで、書き換えません。PDFにしたいときは、プリンターで"
                               "「Microsoft Print to PDF」を選ぶと、保存先を聞きます。",
                  style="Sub.TLabel").grid(row=4, column=0, sticky="sw", pady=(6, 0))
        actions = ttk.Frame(bottom)
        actions.grid(row=5, column=0, columnspan=2, sticky="e", pady=(4, 0))
        self.btn_issues = ttk.Button(actions, text="追加できなかった写真・エラー", command=self._show_issues)
        self.btn_cancel = ttk.Button(actions, text="中止", command=self._cancel)
        self.btn_print = ttk.Button(actions, text="印刷する", style="Start.TButton", command=self._print)
        self.btn_issues.pack(side="left")
        self.btn_cancel.pack(side="left", padx=(8, 0))
        self.btn_print.pack(side="left", padx=(8, 0))
        ttk.Button(actions, text="閉じる", command=self._close).pack(side="left", padx=(8, 0))
        if not win_printer.is_available():
            ttk.Label(actions, text="（印刷は Windows でできます）", style="Sub.TLabel").pack(side="left", padx=(8, 0))
        self._update_buttons()

    def _enable_drop(self) -> None:
        if self.drop_target.enable():
            self.drop_hint.grid(row=6, column=0, sticky="w", pady=(6, 0))

    # ================================================================ 設定
    def settings(self) -> lay.PrintSettings:
        arrangement = self.var_arrangement.get() if self.var_arrangement.get() in lay.ARRANGEMENT_BY_KEY else "4"
        caption = next((k for k, name in lay.CAPTIONS if name == self.var_caption.get()), lay.CAPTION_NONE)
        try:
            margin = float(self.var_margin.get())
        except ValueError:
            margin = lay.DEFAULT_MARGIN_MM
        edges = self.printer_edges.get(self._edges_key()) or (0.0, 0.0, 0.0, 0.0)
        return lay.PrintSettings(orientation=self.var_orientation.get(), arrangement=arrangement,
                                 fit=self.var_fit.get(), auto_rotate=bool(self.var_rotate.get()), caption=caption,
                                 title=self.var_title.get(), page_numbers=bool(self.var_page_numbers.get()),
                                 margin_mm=margin, enhance=self.var_enhance.get(),
                                 enhance_level=self.var_enhance_level.get(), printer_edges_mm=tuple(edges))

    # ---------------------------------------------------------------- プリンターの印刷できない縁
    def _edges_key(self) -> Optional[tuple]:
        printer = self._printer()
        if printer is None:
            return None
        devmode = self.printer_devmodes.get(printer.name)
        return printer.name, self.var_orientation.get(), hash(devmode) if devmode else 0

    def _ensure_edges(self) -> None:
        """選んでいるプリンターの、印刷できない縁を調べる（まだなら。裏で調べ、分かったら並べ直す）。"""
        key = self._edges_key()
        if key is None or key in self.printer_edges or key in self.edges_pending:
            return
        self.edges_pending.add(key)
        name, orientation, _ = key
        devmode = self.printer_devmodes.get(name)

        def work() -> None:
            try:
                edges, paper = win_printer.printable_edges(name, orientation, devmode)
                if paper != orientation:  # プリンターが向きを変えなかった：どの辺か分からないので、いちばん広い縁を全部の辺に
                    edges = (max(edges),) * 4
                self.events.put(("edges", key, edges, None))
            except Exception as exc:
                self.events.put(("edges", key, None, exc))

        threading.Thread(target=work, name="photo-cleaner-printer-edges", daemon=True).start()

    def _on_edges(self, key: tuple, edges, error) -> None:
        self.edges_pending.discard(key)
        self.printer_edges[key] = edges
        if error is not None:
            logger.warning("プリンターの印刷できない縁を調べられません: %s（%s）", key[0], error)
        else:
            logger.info("プリンターの印刷できない縁: %s 左 %.1f・上 %.1f・右 %.1f・下 %.1f mm", key[0], *edges)
        self._schedule_refresh()

    def _margin_note(self, settings: lay.PrintSettings) -> str:
        key = self._edges_key()
        if key is None:
            return "印刷のときに、プリンターが印刷できない縁を確かめて、余白の内側に収めます。"
        if key in self.edges_pending or key not in self.printer_edges:
            return "プリンターが印刷できない縁を調べています…"
        if self.printer_edges[key] is None:
            return "プリンターが印刷できない縁を調べられませんでした（印刷のときにもう一度確かめます）。"
        widened = lay.widened_sides(settings)
        if not widened:
            return (f"このプリンターの印刷できない縁は最大 {max(settings.printer_edges_mm):.1f}mm です。"
                    f"余白 {settings.margin_mm:g}mm の内側に収まります。")
        edges = "、".join(f"{side}の端から {edge:.1f}mm" for side, edge, _ in widened)
        used = "、".join(f"{side} {used:.1f}mm" for side, _, used in widened)
        return f"このプリンターは{edges} が印刷できないため、余白を{used} にします（ほかの辺は {settings.margin_mm:g}mm。" \
               "プレビューにも反映）。"

    def _on_enhance_changed(self) -> None:
        self.strength.set_enabled(self.var_enhance.get() != en.NONE)
        self.var_enhance_note.set(en.DESCRIPTIONS.get(self.var_enhance.get(), ""))

    def _open_sample(self) -> None:
        """選んでいる写真（なければ表示中のページの 1 枚目）で、加工の見本を出す。"""
        if not self.pages:
            messagebox.showinfo(APP_NAME, "写真を追加してください。", parent=self)
            return
        placed = None
        selected = self._selected()
        if selected:
            target = self.photos[selected[0]]
            placed = next((p for page in self.pages for p in page.placed if p.photo is target), None)
        if placed is None:
            placed = self.pages[self.page_index].placed[0]
        if not placed.photo.ok:
            messagebox.showinfo(APP_NAME, "この写真は読み込めません。別の写真を選んでください。", parent=self)
            return
        EnhanceSampleWindow(self, placed, self.settings(), self.var_enhance, self.var_enhance_level)

    def _schedule_refresh(self, keep_cache: bool = True) -> None:
        if self._refresh_job is not None:
            try:
                self.after_cancel(self._refresh_job)
            except tk.TclError:
                pass
        self._refresh_job = self.after(150, self._refresh)

    def _refresh(self) -> None:
        """並べ方を計算し直して、プレビューを描き直す。"""
        self._refresh_job = None
        self._ensure_edges()
        settings = self.settings()
        self.var_margin_note.set(self._margin_note(settings))
        try:
            frame = lay.page_frame(settings)
            self.pages = job.plan_pages(self.photos, settings, frame)
            self.frame_error = ""
            self.var_summary.set(lay.describe(settings, frame, len(self.photos)) if self.photos else NO_PHOTOS)
        except ValueError as exc:
            self.pages, self.frame_error = [], str(exc)
            self.var_summary.set(f"この設定では並べられません：{exc}")
        self.page_index = min(self.page_index, max(0, len(self.pages) - 1))
        self._draw_page()
        self._update_buttons()

    # ================================================================ 写真の追加・並べ替え
    def _choose_files(self) -> None:
        patterns = " ".join(f"*{e} *{e.upper()}" for e in sorted(converter.INPUT_EXTENSIONS))
        paths = filedialog.askopenfilenames(parent=self, title="印刷する画像を選択",
                                            filetypes=[("画像", patterns), ("すべてのファイル", "*.*")])
        if paths:
            self.add_paths([Path(p) for p in paths], "ファイル選択")

    def _choose_folder(self) -> None:
        path = filedialog.askdirectory(parent=self, title="印刷する写真のフォルダを選択", mustexist=True)
        if path:
            self.add_paths([Path(path)], "フォルダ選択")

    def _open_finder(self) -> None:
        from gui.photo_finder_window import PhotoFinderWindow

        PhotoFinderWindow(self, [("この写真を印刷に追加", lambda paths: self.add_paths(paths, "写真を探す"))])

    def add_paths(self, paths: List[Path], how: str) -> None:
        """画像・フォルダを追加する（フォルダは中身を調べる）。"""
        if not paths:
            return
        if self._busy():
            if self.worker_kind == "print":
                self.bell()
                messagebox.showinfo(APP_NAME, "印刷中のため追加できません。終わってからもう一度追加してください。",
                                    parent=self)
                return
            self.pending.append(list(paths))
            return
        logger.info("印刷する写真を追加（%s）: %d 件", how, len(paths),
                    extra={"event": {"type": "print_sources", "how": how, "paths": [str(p) for p in paths]}})
        known = {str(p.path) for p in self.photos}
        self.panel.begin(None, "写真を探しています…")

        def work(cancel, progress):
            found = batch.collect_images(paths, True, cancel, progress)
            new = [item.path for item in found.items if str(item.path) not in known]
            photos = job.inspect_photos(new, cancel, lambda i, n, name: progress("inspect", i, n, name))
            return found.issues, photos

        self._run("add", work)

    def _on_added(self, issues, photos: List[job.PrintPhoto]) -> None:
        self.issues.extend(issues)
        self.photos.extend(photos)
        bad = sum(1 for p in photos if not p.ok)
        text = f"{len(photos):,}枚を追加しました"
        if bad:
            text += f"（うち {bad:,}枚は読めないため「読み込めません」と印刷されます。外すこともできます）"
        if issues:
            text += f"／追加できなかったもの {len(issues):,}件"
        self.panel.end(text)
        self._refresh_list()
        self._refresh()
        if self.pending:
            paths = [p for group in self.pending for p in group]
            self.pending = []
            self.add_paths(paths, "追加中に指定")

    def _refresh_list(self) -> None:
        self.photo_list.delete(0, "end")
        for i, photo in enumerate(self.photos, start=1):
            mark = "" if photo.ok else "（読めません）"
            self.photo_list.insert("end", f"{i:>3}. {photo.path.name}{mark}")
            if not photo.ok:
                self.photo_list.itemconfigure("end", foreground="#b00020")
        bad = sum(1 for p in self.photos if not p.ok)
        self.var_count.set(f"{len(self.photos):,}枚" + (f"（読めない写真 {bad:,}枚）" if bad else "")
                           + ("　↑↓で順番を変えられます" if len(self.photos) > 1 else ""))

    def _selected(self) -> List[int]:
        return list(self.photo_list.curselection())

    def _move(self, step: int) -> None:
        selected = self._selected()
        if not selected or self._busy():
            return
        if step < 0 and selected[0] == 0 or step > 0 and selected[-1] == len(self.photos) - 1:
            return
        order = selected if step < 0 else list(reversed(selected))
        for i in order:
            self.photos[i], self.photos[i + step] = self.photos[i + step], self.photos[i]
        self._refresh_list()
        for i in selected:
            self.photo_list.selection_set(i + step)
        self.photo_list.see(selected[0] + step)
        self._refresh()
        self._show_selected_page()

    def _remove(self) -> None:
        selected = set(self._selected())
        if not selected or self._busy():
            return
        self.photos = [p for i, p in enumerate(self.photos) if i not in selected]
        self._refresh_list()
        self._refresh()

    def _clear(self) -> None:
        if self._busy() or not self.photos:
            return
        self.photos = []
        self.issues = []
        self.page_index = 0
        self._refresh_list()
        self.var_status.set("")
        self._refresh()

    def _sort(self, key: str) -> None:
        if self._busy() or not self.photos:
            return
        from core.photo_scanner import natural_key

        if key == "taken":
            # 撮影日が分からない写真は、ファイルの日時で並べる
            def taken(p: job.PrintPhoto):
                if p.info and p.info.taken:
                    return p.info.taken.replace(":", "")
                try:
                    return time.strftime("%Y%m%d %H%M%S", time.localtime(p.path.stat().st_mtime))
                except OSError:
                    return "99999999"
            self.photos.sort(key=lambda p: (taken(p), natural_key(p.path.name)))
        else:
            self.photos.sort(key=lambda p: (natural_key(p.path.name), str(p.path)))
        self._refresh_list()
        self._refresh()

    def _show_selected_page(self) -> None:
        selected = self._selected()
        if not selected or not self.pages:
            return
        try:
            per_page = lay.page_frame(self.settings()).per_page
        except ValueError:
            return
        index = selected[0] // per_page
        if index != self.page_index:
            self.page_index = index
            self._draw_page()
            self._update_buttons()

    # ================================================================ プレビュー
    def _go_page(self, step: int) -> None:
        index = self.page_index + step
        if 0 <= index < len(self.pages):
            self.page_index = index
            self._draw_page()
            self._update_buttons()

    def _draw_page(self) -> None:
        canvas = self.canvas
        canvas.delete("all")
        self.preview_images = []
        self.preview_generation += 1
        self.preview_total, self.preview_done = 0, 0
        self._show_preview_progress()
        cw = max(100, canvas.winfo_width() if canvas.winfo_width() > 1 else PREVIEW_W)
        ch = max(100, canvas.winfo_height() if canvas.winfo_height() > 1 else PREVIEW_H)
        settings = self.settings()
        width, height = settings.page_size()
        scale = min((cw - 24) / width, (ch - 24) / height)  # 1mm あたりの点
        ox, oy = (cw - width * scale) / 2, (ch - height * scale) / 2
        self.preview_origin = (ox, oy, scale)
        canvas.create_rectangle(ox + 3, oy + 3, ox + width * scale + 3, oy + height * scale + 3, fill="#9a9a9a",
                                outline="")
        canvas.create_rectangle(ox, oy, ox + width * scale, oy + height * scale, fill="white", outline="#888888")
        if any(settings.printer_edges_mm):  # プリンターが印刷できない縁（この線の外は印刷されない）
            left, top, right, bottom = settings.printer_edges_mm
            canvas.create_rectangle(ox + left * scale, oy + top * scale, ox + (width - right) * scale,
                                    oy + (height - bottom) * scale, outline="#e3a3a3", dash=(1, 3))
        if self.frame_error:
            canvas.create_text(cw / 2, ch / 2, text=self.frame_error, width=width * scale - 40, fill="#b00020")
            self.var_page.set("")
            return
        if not self.pages:
            canvas.create_text(cw / 2, ch / 2, text="写真を追加すると、\nここに印刷の見本が出ます",
                               fill="#777777", justify="center")
            self.var_page.set("")
            return
        page = self.pages[self.page_index]
        self.var_page.set(f"{page.number} / {page.total} ページ")
        frame = lay.page_frame(settings)
        self.preview_total, self.preview_done = 0, 0

        def box(r: lay.Rect):
            return ox + r.x * scale, oy + r.y * scale, ox + r.right * scale, oy + r.bottom * scale

        small = max(7, int(scale * 2.6))
        if frame.title is not None and page.title:
            x0, y0, x1, y1 = box(frame.title)
            canvas.create_text(x0, (y0 + y1) / 2, text=page.title, anchor="w", width=x1 - x0,
                               font=("TkDefaultFont", max(8, int(scale * lay.TITLE_MM * 0.42)), "bold"))
        for slot in frame.slots:
            canvas.create_rectangle(*box(slot.photo), outline="#d6d6d6", dash=(2, 3))
        for placed in page.placed:
            x0, y0, x1, y1 = box(placed.drawn)
            if not placed.photo.ok:
                self._placeholder(placed.slot.photo, box, "読み込めません")
            else:
                size = (max(1, round(x1 - x0)), max(1, round(y1 - y0)))
                key = (str(placed.photo.path), size, settings.fit, placed.rotate)
                tag = f"p{id(placed)}"
                canvas.create_rectangle(x0, y0, x1, y1, fill="#eeeeee", outline="", tags=tag)
                canvas.create_text((x0 + x1) / 2, (y0 + y1) / 2, text="読み込み中…", fill="#888888",
                                   font=("TkDefaultFont", small), tags=tag)
                if key in self.preview_cache:
                    self._show_preview_image(tag, (x0, y0), self.preview_cache[key], placed.slot.photo, box)
                else:
                    self.preview_requests.put((self.preview_generation, key, placed.photo.info, tag, (x0, y0),
                                               placed.slot.photo))
                    self.preview_total += 1
            if placed.caption and placed.slot.caption is not None:
                cx0, cy0, cx1, cy1 = box(placed.slot.caption)
                font = self._font(small)
                canvas.create_text((cx0 + cx1) / 2, (cy0 + cy1) / 2, text=_ellipsis(placed.caption, cx1 - cx0, font),
                                   font=font)
        if frame.footer is not None:
            x0, y0, x1, y1 = box(frame.footer)
            canvas.create_text((x0 + x1) / 2, (y0 + y1) / 2, text=page.footer_text(), font=self._font(small))
        self._show_preview_progress()

    def _show_preview_progress(self) -> None:
        """プレビューを作っている間だけ、ページ送りの横に小さなバーと枚数を出す。"""
        if self.preview_total and self.preview_done < self.preview_total:
            self.preview_bar.configure(maximum=self.preview_total, value=self.preview_done)
            self.var_preview.set(f"プレビューを作っています {self.preview_done}／{self.preview_total}枚")
            if not self.preview_bar.winfo_ismapped():
                self.preview_bar.pack(side="left", padx=(16, 0))
                self.preview_label.pack(side="left", padx=(6, 0))
        else:
            self.preview_bar.pack_forget()
            self.preview_label.pack_forget()

    def _font(self, size: int) -> tkfont.Font:
        if size not in self.fonts:
            base = tkfont.nametofont("TkDefaultFont")
            self.fonts[size] = tkfont.Font(self, family=base.cget("family"), size=size)
        return self.fonts[size]

    def _placeholder(self, rect: lay.Rect, box, text: str, tag: str = "") -> None:
        x0, y0, x1, y1 = box(rect)
        self.canvas.create_rectangle(x0, y0, x1, y1, fill="#e6e6e6", outline="#999999", tags=tag)
        self.canvas.create_text((x0 + x1) / 2, (y0 + y1) / 2, text=text, fill="#555555", width=max(20, x1 - x0 - 6),
                                justify="center", font=("TkDefaultFont", 8), tags=tag)

    def _show_preview_image(self, tag: str, origin, ppm: Optional[bytes], slot_rect, box) -> None:
        self.canvas.delete(tag)
        if ppm is None:
            self._placeholder(slot_rect, box, "プレビューできません\n（印刷はできることがあります）", tag)
            return
        try:
            photo = tk.PhotoImage(data=ppm, format="PPM")
        except tk.TclError:
            self._placeholder(slot_rect, box, "プレビューできません", tag)
            return
        self.preview_images.append(photo)
        self.canvas.create_image(round(origin[0]), round(origin[1]), image=photo, anchor="nw", tags=tag)

    def _preview_work(self) -> None:
        """プレビュー用に、写真を枠の大きさで読み込む（別スレッド）。"""
        while True:
            generation, key, info, tag, origin, slot_rect = self.preview_requests.get()
            if generation != self.preview_generation:
                continue  # もう別のページ・設定を表示している
            _, size, fit, rotate = key
            try:
                raster = converter.load_fitted(info, size, fit, rotate)
                ppm = bgra_to_ppm(raster.data, raster.width, raster.height)
            except Exception as exc:
                logger.debug("プレビューを作れません: %s (%s)", info.path, exc)
                ppm = None
            self.events.put(("preview", generation, key, tag, origin, slot_rect, ppm))

    # ================================================================ 印刷
    # ---------------------------------------------------------------- プリンター
    def _load_printers(self) -> None:
        try:
            self.events.put(("printers", win_printer.list_printers(), None))
        except Exception as exc:
            self.events.put(("printers", [], exc))

    def _on_printers(self, printers: List[win_printer.PrinterInfo], error) -> None:
        self.printers = printers
        if error is not None or not printers:
            self.var_printer.set("プリンターがありません（Windows の設定で追加してください）")
            if error is not None:
                logger.warning("プリンターの一覧を取得できません: %s", error)
        else:
            self.printer_box.configure(values=[p.label() for p in printers], state="readonly")
            self.var_printer.set(printers[0].label())
        self._update_buttons()

    def _printer(self) -> Optional[win_printer.PrinterInfo]:
        return next((p for p in self.printers if p.label() == self.var_printer.get()), None)

    def _edit_printer_settings(self) -> None:
        """プリンターのメーカーの設定画面（用紙トレイ・画質など）を出す。"""
        printer = self._printer()
        if printer is None:
            return
        orientation = self.var_orientation.get()
        try:
            devmode = win_printer.printer_settings(printer.name, orientation, self.printer_devmodes.get(printer.name))
            changed = win_printer.edit_printer_settings(int(self.wm_frame(), 16), printer.name, devmode)
        except Exception as exc:
            from core.diagnostics import record_failure

            issue = record_failure(logger, "", "印刷（プリンターの設定）", exc)
            messagebox.showerror(APP_NAME, f"プリンターの設定を開けませんでした。\n[{issue.code}] {issue.message}\n"
                                           f"{issue.number_text}",
                                 parent=self)
            return
        if changed is None:
            return
        self.printer_devmodes[printer.name] = changed
        paper, new_orientation, _ = win_printer.read_devmode(changed)
        notes = []
        if new_orientation != orientation:
            self.var_orientation.set(new_orientation)  # プレビューも向きに合わせて並べ直す
            notes.append(f"用紙の向きを「{'横' if new_orientation == lay.LANDSCAPE else '縦'}」にしました")
        if paper and paper != win_printer.DMPAPER_A4:
            notes.append("用紙が A4 以外になっています（印刷のときは、その用紙に合わせて並べます）")
        self.var_status.set(f"「{printer.name}」の設定を変えました。" + "　".join(notes))
        self._schedule_refresh()  # 用紙・設定が変わったので、印刷できない縁を調べ直して並べ直す

    def _pages_to_print(self):
        mode = self.var_page_mode.get()
        if mode == "current":
            return self.page_index + 1, self.page_index + 1
        if mode == "range":
            return win_printer.parse_pages(self.var_page_range.get(), len(self.pages))
        return 1, len(self.pages)

    def _print(self) -> None:
        if self._busy() or not self.pages:
            return
        printer = self._printer()
        if printer is None:
            messagebox.showinfo(APP_NAME, "プリンターを選んでください。", parent=self)
            return
        try:
            first, last = self._pages_to_print()
        except ValueError as exc:
            messagebox.showwarning(APP_NAME, str(exc), parent=self)
            return
        try:
            copies = int(self.var_copies.get())
            if not 1 <= copies <= 99:
                raise ValueError
        except ValueError:
            messagebox.showwarning(APP_NAME, "部数は 1〜99 で入れてください。", parent=self)
            return
        output = None
        if printer.is_pdf:
            output = filedialog.asksaveasfilename(
                parent=self, title="PDF の保存先", defaultextension=".pdf", filetypes=[("PDF", "*.pdf")],
                initialfile=f"写真_{time.strftime('%Y%m%d_%H%M%S')}.pdf")
            if not output:
                return
        settings = self.settings()
        pages = last - first + 1
        enhance = en.MODE_NAMES.get(settings.enhance, "")
        if settings.enhance != en.NONE:
            enhance += f"（強さ {settings.enhance_level}／5・{en.LEVEL_NAMES[settings.enhance_level]}）"
        message = (f"「{printer.name}」で印刷します。\n\n"
                   f"ページ：{first}〜{last}ページ（{pages}ページ）\n部数：{copies}部\n"
                   f"用紙：A4 {'横' if settings.orientation == lay.LANDSCAPE else '縦'}\n加工：{enhance}")
        if output:
            message += f"\n保存先：{output}"
        if not messagebox.askyesno(APP_NAME, message + "\n\nよろしいですか？", parent=self):
            return
        photos = list(self.photos)
        devmode = self.printer_devmodes.get(printer.name)
        self.panel.begin(make_stages([("print", "印刷", 1)]), f"「{printer.name}」へ送る準備をしています…")

        def work(cancel, progress):
            choice = win_printer.prepare(printer.name, settings.orientation, devmode, first, last, copies, output)
            return win_printer.print_photos(choice, photos, settings, cancel,
                                            lambda i, n, text: progress("print", i, n, text))

        self._run("print", work)

    def _on_printed(self, outcome: win_printer.PrintOutcome) -> None:
        self.panel.end(completed=not outcome.cancelled)
        self.panel.var_time.set(f"かかった時間 {format_duration(outcome.seconds)}")
        head = "印刷を中止しました" if outcome.cancelled else "プリンターへ送りました"
        text = f"{head}：「{outcome.device}」 {outcome.pages:,}ページ・写真 {outcome.photos:,}枚"
        if outcome.issues:
            text += f"／読み込めなかった写真 {len(outcome.issues):,}枚（「追加できなかった写真・エラー」で確認できます）"
            self.issues.extend(i for i in outcome.issues if i not in self.issues)
        if outcome.notes:
            text += "\n" + "\n".join(outcome.notes)
        self.var_status.set(text)

    # ================================================================ 作業（別スレッド）
    def _busy(self) -> bool:
        return self.worker is not None and self.worker.is_alive()

    def _run(self, kind: str, func) -> None:
        event_log.operation({"print": "印刷を始める", "add": "写真を追加する"}.get(kind, kind),
                            screen=event_log.SCREEN_PRINT)
        self.cancel_event = threading.Event()
        cancel, events = self.cancel_event, self.events
        self.worker_kind = kind

        def progress(stage: str, current: int, total: int, message: str) -> None:
            events.put(("progress", stage, current, total, message))

        def work() -> None:
            with run_context("print" if kind == "print" else "print-add"):
                try:
                    events.put(("done", kind, func(cancel, progress)))
                except Cancelled:
                    events.put(("cancelled", kind))
                except Exception as exc:
                    from core.diagnostics import record_failure

                    events.put(("failed", kind, record_failure(logger, "", "印刷" if kind == "print" else
                                                               "印刷（写真の追加）", exc)))

        self.worker = threading.Thread(target=work, name=f"photo-cleaner-{kind}", daemon=True)
        self.worker.start()
        self._update_buttons()

    def _cancel(self) -> None:
        if self._busy():
            logger.info("印刷画面の中止ボタンが押されました（%s）", self.worker_kind)
            event_log.operation("中止を押した", screen=event_log.SCREEN_PRINT)
            self.cancel_event.set()
            self.var_status.set("中止しています…")

    def _poll(self) -> None:
        try:
            while True:
                event = self.events.get_nowait()
                kind = event[0]
                if kind == "progress":
                    _, stage, current, total, message = event
                    if self.cancel_event.is_set():
                        continue  # 「中止しています」を表示したままにする
                    if stage == "print":
                        self.panel.update("print", current, total, f"印刷しています：{message}")
                    elif stage == "inspect":
                        if self.panel.pulsing:  # 探し終わり、何枚を調べるか分かった
                            self.panel.switch_to_counting(make_stages([("inspect", "写真を調べる", 1)]))
                        self.panel.update("inspect", current, total,
                                          f"写真を調べています：{message}（{current + 1:,}／{total:,}枚）")
                    else:
                        self.panel.update(stage, current, total, message)
                elif kind == "preview":
                    _, generation, key, tag, origin, slot_rect, ppm = event
                    if len(self.preview_cache) > CACHE_LIMIT:
                        self.preview_cache.clear()
                    self.preview_cache[key] = ppm
                    if generation == self.preview_generation:
                        self.preview_done += 1
                        self._show_preview_progress()
                        ox, oy, scale = self.preview_origin

                        def box(r: lay.Rect):
                            return ox + r.x * scale, oy + r.y * scale, ox + r.right * scale, oy + r.bottom * scale
                        self._show_preview_image(tag, origin, ppm, slot_rect, box)
                elif kind == "done":
                    self.worker = None
                    if event[1] == "add":
                        self._on_added(*event[2])
                    else:
                        self._on_printed(event[2])
                    self._update_buttons()
                elif kind == "cancelled":
                    self.worker = None
                    self.panel.end("中止しました。", completed=False)
                    self.pending = []
                    self._update_buttons()
                elif kind == "failed":
                    self.worker = None
                    issue = event[2]
                    self.issues.append(issue)
                    self.panel.end(f"止まりました：[{issue.code}] {issue.message}", completed=False)
                    self._update_buttons()
                    messagebox.showerror(APP_NAME, f"[{issue.code}] {issue.message}\n\n{issue.number_text}\n"
                                                   f"実行ID：{issue.run_id}",
                                         parent=self)
                elif kind == "edges":
                    self._on_edges(event[1], event[2], event[3])
                elif kind == "printers":
                    self._on_printers(event[1], event[2])
                elif kind == "drop":
                    paths = [Path(p) for p in event[1] if p]
                    if paths:
                        self.add_paths(paths, "ドラッグ＆ドロップ")
        except queue.Empty:
            pass
        except tk.TclError:
            return
        try:
            self.after(100, self._poll)
        except tk.TclError:
            pass

    def _update_buttons(self) -> None:
        busy = self._busy()
        printing = busy and self.worker_kind == "print"
        has = bool(self.photos)
        ready = bool(self.pages and not busy and self.printers)
        self.btn_print.configure(state="normal" if ready else "disabled")
        self.btn_printer_settings.configure(state="normal" if self.printers and not busy else "disabled")
        self.btn_cancel.configure(state="normal" if busy else "disabled")
        for button in (self.btn_files, self.btn_folder, self.btn_find):
            button.configure(state="disabled" if printing else "normal")
        for button in self.order_buttons + self.sort_buttons:
            button.configure(state="normal" if has and not busy else "disabled")
        self.btn_prev.configure(state="normal" if self.page_index > 0 else "disabled")
        self.btn_next.configure(state="normal" if self.page_index < len(self.pages) - 1 else "disabled")
        self.btn_issues.configure(state="normal" if self.issues or any(not p.ok for p in self.photos)
                                  else "disabled")

    # ================================================================ その他
    def _show_issues(self) -> None:
        from gui.main_window import IssueListWindow

        issues = list(self.issues) + [p.issue for p in self.photos if p.issue is not None and p.issue not in self.issues]
        if issues:
            IssueListWindow(self, issues, lambda path, select=False: self._open_folder(path, select),
                            self._export_why_sheet)

    def _export_why_sheet(self, issues, parent) -> None:
        from core.diagnostics import write_why_sheet

        try:
            open_file(write_why_sheet(issues, current_log_dir() or Path.cwd()))
        except Exception as exc:
            messagebox.showerror(APP_NAME, f"なぜなぜ分析シートを作れませんでした。\n{describe_error(exc)}", parent=parent)

    def _open_folder(self, path: Path, select: bool = False) -> None:
        try:
            open_in_explorer(Path(path), select)
        except Exception as exc:
            messagebox.showerror(APP_NAME, f"フォルダを開けませんでした。\n{describe_error(exc)}", parent=self)

    # ================================================================ メニューから使う
    def is_working(self) -> bool:
        return self._busy()

    def stop_work(self) -> None:
        self.cancel_event.set()

    def _close(self) -> None:
        if self._busy() and self.worker_kind == "print":
            if not messagebox.askyesno(APP_NAME, "印刷中です。中止して閉じますか？", parent=self):
                return
        self.cancel_event.set()
        self.preview_generation += 1
        self.drop_target.disable()
        self.destroy()


def _ellipsis(text: str, width_px: float, font: tkfont.Font) -> str:
    """プレビューの文字が枠からはみ出さないよう、後ろを「…」で切る（印刷でも同じように切る）。"""
    if font.measure(text) <= width_px:
        return text
    while len(text) > 1 and font.measure(text + "…") > width_px:
        text = text[:-1]
    return text + "…"


class EnhanceSampleWindow(tk.Toplevel):
    """加工の見本：写真の真ん中あたりを、印刷と同じ細かさ（300dpi 相当）で、加工なしと並べて見せる。"""

    SIZE = 420

    def __init__(self, parent: tk.Misc, placed: job.Placed, settings: lay.PrintSettings, var_mode: tk.StringVar,
                 var_level: tk.IntVar):
        super().__init__(parent)
        self.title(f"加工の見本 - {placed.photo.path.name}")
        self.geometry("920x700")
        self.transient(parent)
        self.var_mode = var_mode
        self.var_level = var_level
        self.levels_by_strength = {}  # 鮮明の明るさの範囲（強さごとに測る）
        self.thresholds = {}  # ざらつきとみなす差（加工・強さごとに、写真全体から測る）
        self.scale = 1.0  # 元の写真から何倍に拡大したか（滑らかに用）
        size = placed.photo.size
        self.photo_size = (size[1], size[0]) if placed.rotate else size  # 回したあとの元の写真の大きさ
        self.base: Optional[rs.Raster] = None  # 印刷の大きさまで拡大した写真の、真ん中の部分
        self.native: Optional[rs.Raster] = None  # 元の細かさ（印刷で 300dpi を超えない）
        self.full: Optional[rs.Raster] = None  # 印刷の細かさまで拡大したもの（滑らかに用）
        self.rect = (0, 0, 0, 0)
        self.levels = None
        self.images: List[tk.PhotoImage] = []
        self.events: "queue.Queue[tuple]" = queue.Queue()
        self.var_status = tk.StringVar(value="")

        outer = ttk.Frame(self, padding=PAD)
        outer.pack(fill="both", expand=True)
        ttk.Label(outer, text="写真の真ん中あたりを、印刷と同じ細かさで表示しています（画面では紙より大きく見えます）。",
                  style="Sub.TLabel").grid(row=0, column=0, columnspan=2, sticky="w")
        modes = ttk.Frame(outer)
        modes.grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 6))
        ttk.Label(modes, text="加工：").pack(side="left")
        for key, name in en.MODES:
            ttk.Radiobutton(modes, text=name, value=key, variable=var_mode, command=self._redraw).pack(
                side="left", padx=(0, 8))
        self.strength = StrengthControl(modes, var_level, on_change=self._redraw)
        self.strength.pack(side="left", padx=(16, 0))
        self.titles = [tk.StringVar(value="加工なし（目安）"), tk.StringVar(value=en.MODE_NAMES.get(var_mode.get(), ""))]
        self.canvases = []
        for col in range(2):
            ttk.Label(outer, textvariable=self.titles[col], style="Value.TLabel").grid(row=2, column=col, sticky="w")
            canvas = tk.Canvas(outer, width=self.SIZE, height=self.SIZE, background="#e6e6e6", highlightthickness=0)
            canvas.grid(row=3, column=col, padx=(0 if col == 0 else PAD, 0), pady=(4, 0))
            self.canvases.append(canvas)
        ttk.Label(outer, textvariable=self.var_status, style="Sub.TLabel", wraplength=860, justify="left").grid(
            row=4, column=0, columnspan=2, sticky="w", pady=(8, 0))
        self.panel = ProgressPanel(outer, wraplength=860)
        self.panel.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        self.panel.begin(None, "元の細かさで読み込んでいます（1／2）")
        ttk.Button(outer, text="閉じる", command=self.destroy).grid(row=7, column=1, sticky="e", pady=(8, 0))

        threading.Thread(target=self._load, args=(placed, settings), daemon=True,
                         name="photo-cleaner-enhance-sample").start()
        self.after(100, self._poll)

    def _load(self, placed: job.Placed, settings: lay.PrintSettings) -> None:
        try:
            info = placed.photo.info
            # 加工なし・輪郭を強める加工は「元の細かさ」で、滑らかには「印刷の細かさ」で読み込む
            native = converter.load_fitted(info, render_size(placed, replace(settings, enhance=en.NONE)),
                                           settings.fit, placed.rotate)
            self.events.put(("step", "印刷の細かさまで拡大して読み込んでいます（2／2）"))
            target = render_size(placed, replace(settings, enhance=en.SMOOTH))
            full = native if (native.width, native.height) == tuple(target) else \
                converter.load_fitted(info, target, settings.fit, placed.rotate)
            side = self.SIZE
            w, h = min(side, full.width), min(side, full.height)
            rect = ((full.width - w) // 2, (full.height - h) // 2, w, h)
            self.events.put(("loaded", native, full, None, rect))
        except Exception as exc:
            self.events.put(("failed", str(exc)))

    def _poll(self) -> None:
        try:
            event = self.events.get_nowait()
        except queue.Empty:
            try:
                self.after(100, self._poll)
            except tk.TclError:
                pass
            return
        except tk.TclError:
            return
        if event[0] == "step":
            self.panel.update("work", 0, 0, event[1])
            self.after(100, self._poll)
            return
        if event[0] == "failed":
            self.panel.end(f"見本を作れませんでした：{event[1]}", completed=False)
            return
        self.panel.end("読み込み終わりました。")
        self.panel.grid_remove()
        _, self.native, self.full, self.levels, self.rect = event
        sw, sh = self.photo_size
        self.scale = max(self.full.width / max(1, sw), self.full.height / max(1, sh))
        self.base = self.full
        self._redraw()

    def _view(self, mode: str) -> rs.Raster:
        """表示する部分（印刷の細かさでの真ん中あたり）を、mode の加工をして作る。"""
        native, full, (x, y, w, h) = self.native, self.full, self.rect
        level = self.var_level.get()
        if mode == en.SMOOTH:
            if "smooth" not in self.thresholds:  # ざらつきは写真全体で測る（表示する部分だけで測らない）
                self.thresholds["smooth"] = en.auto_threshold(full, mode)
            return en.enhance(rs.crop(full, x, y, w, h), mode, strength=level, scale=self.scale,
                              threshold=self.thresholds["smooth"])
        nw, nh = native.width, native.height
        # 元の細かさの写真のうち、表示する部分（＋ぼかしが参照する周り）だけを加工する
        margin = 20  # 加工が周りの画素を参照する分
        sx0 = max(0, x * nw // full.width - margin)
        sy0 = max(0, y * nh // full.height - margin)
        sx1 = min(nw, (x + w) * nw // full.width + margin + 1)
        sy1 = min(nh, (y + h) * nh // full.height + margin + 1)
        part = rs.crop(native, sx0, sy0, sx1 - sx0, sy1 - sy0)
        levels = None
        key = (mode, level)
        if key not in self.thresholds:  # 明るさの範囲・ざらつきは、写真全体から測る（表示する部分だけで測らない）
            whole = native
            if mode == en.CLEAR:
                levels = en.measure_levels(native, max_gain=en.max_gain_for(level))
                whole = en.apply_levels(native, levels or ((0, 255),) * 3, en.gamma_for(level))
                self.levels_by_strength[level] = levels
            self.thresholds[key] = en.auto_threshold(whole, mode)
        if mode == en.CLEAR:
            levels = self.levels_by_strength[level]
        part = en.enhance(part, mode, levels, strength=level, threshold=self.thresholds[key])
        return _nearest_view(part, (sx0, sy0), (nw, nh), (full.width, full.height), self.rect)

    def _redraw(self) -> None:
        mode = self.var_mode.get()
        self.strength.set_enabled(mode != en.NONE)
        title = en.MODE_NAMES.get(mode, "")
        if mode != en.NONE:
            title += f"（強さ {self.var_level.get()}／5）"
        self.titles[1].set(title)
        if self.base is None:
            return
        nw, nh = self.native.width, self.native.height
        tw, th = self.full.width, self.full.height
        if mode == en.SMOOTH:
            text = f"滑らかには、写真を {tw:,}×{th:,} 画素（300dpi 相当）まで高画質に拡大してから、ギザギザをならします。"
        elif (nw, nh) == (tw, th):
            text = f"この写真は印刷の細かさ（{nw:,}×{nh:,} 画素）で加工します。"
        else:
            text = (f"元の細かさ（{nw:,}×{nh:,} 画素）で加工し、プリンターが {tw:,}×{th:,} 画素ほどに引き伸ばします。"
                    "画面の表示は引き伸ばしの目安です（プリンターによって少し違います）。")
        self.var_status.set(text + "　左は加工なし、右は選んだ加工です。")
        self.images = []
        for canvas, image in zip(self.canvases, (self._view(en.NONE), self._view(mode))):
            photo = tk.PhotoImage(data=bgra_to_ppm(image.data, image.width, image.height), format="PPM")
            self.images.append(photo)
            canvas.delete("all")
            canvas.create_image(self.SIZE // 2, self.SIZE // 2, image=photo)


def _nearest_view(part: rs.Raster, origin, native_size, target_size, rect) -> rs.Raster:
    """元の細かさの画像（の一部 part。左上は origin）を target_size まで「画素を繰り返して」
    引き伸ばしたときの、rect (x, y, 幅, 高さ) の部分。"""
    ox, oy = origin
    nw, nh = native_size
    tw, th = target_size
    x, y, w, h = rect
    columns = [min(part.width - 1, max(0, min(nw - 1, tx * nw // tw) - ox)) * 4 for tx in range(x, x + w)]
    stride = part.width * 4
    rows = []
    for ty in range(y, y + h):
        sy = min(part.height - 1, max(0, min(nh - 1, ty * nh // th) - oy))
        line = part.data[sy * stride:(sy + 1) * stride]
        rows.append(b"".join(line[c:c + 4] for c in columns))
    return rs.Raster(w, h, b"".join(rows))


def render_size(placed: job.Placed, settings: lay.PrintSettings):
    """印刷のときと同じ、写真を読み込む大きさ（300dpi 相当）。"""
    dpi = (lay.MAX_PRINT_DPI, lay.MAX_PRINT_DPI)
    _, _, w, h = lay.to_device(placed.drawn, dpi)
    return lay.decode_size(placed.photo.size, (w, h), (placed.drawn.w, placed.drawn.h), settings.fit,
                           placed.rotate, upscale=en.needs_upscale(settings.enhance))


class StrengthControl(ttk.Frame):
    """加工の強さ（1〜5）を「－」「＋」で選ぶ部品。■■■□□ と言葉で今の強さを見せる。"""

    def __init__(self, parent: tk.Misc, variable: tk.IntVar, on_change=None):
        super().__init__(parent)
        self.variable = variable
        self.on_change = on_change
        self.var_text = tk.StringVar()
        ttk.Label(self, text="強さ").pack(side="left")
        self.btn_down = ttk.Button(self, text="－", width=3, command=lambda: self._step(-1))
        self.btn_down.pack(side="left", padx=(6, 0))
        self.label = ttk.Label(self, textvariable=self.var_text, width=19, anchor="w")
        self.label.pack(side="left", padx=(4, 0))
        self.btn_up = ttk.Button(self, text="＋", width=3, command=lambda: self._step(1))
        self.btn_up.pack(side="left", padx=(4, 0))
        self.enabled = True
        self._trace = variable.trace_add("write", lambda *a: self._show())
        self.bind("<Destroy>", lambda e: self._untrace() if e.widget is self else None)
        self._show()

    def _untrace(self) -> None:
        try:
            self.variable.trace_remove("write", self._trace)
        except tk.TclError:
            pass

    def _step(self, delta: int) -> None:
        level = en.clamp_level(self.variable.get() + delta)
        if level != self.variable.get():
            self.variable.set(level)
            if self.on_change:
                self.on_change()

    def _show(self) -> None:
        try:
            level = en.clamp_level(self.variable.get())
        except tk.TclError:
            return
        self.var_text.set(f"{'■' * level}{'□' * (5 - level)} {level} {en.LEVEL_NAMES[level]}")
        self._update_buttons()

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = enabled
        self.label.configure(state="normal" if enabled else "disabled")
        self._update_buttons()

    def _update_buttons(self) -> None:
        level = en.clamp_level(self.variable.get())
        self.btn_down.configure(state="normal" if self.enabled and level > en.LEVELS[0] else "disabled")
        self.btn_up.configure(state="normal" if self.enabled and level < en.LEVELS[-1] else "disabled")
