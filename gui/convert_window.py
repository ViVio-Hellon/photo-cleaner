"""画像の形式変換・サイズ変更の画面（1 枚でも、フォルダごとまとめてでも）。

ファイル・フォルダを選ぶかドラッグ＆ドロップすると、フォルダの中身を 1 つずつ調べ
（拡張子だけでなく中身も確認）、変換できる画像を一覧にする。同じ設定でまとめて変換する。
"""

from __future__ import annotations

import logging
import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import List, Optional, Tuple

from config import APP_NAME
from core.diagnostics import CATALOG, write_why_sheet
from core.imaging import batch, converter, geometry, wic
from core.models import ERROR
from gui.preview import PreviewPane
from gui.progress import ProgressTracker, format_duration, make_stages
from gui.win_dnd import FileDropTarget
from utils.file_utils import Cancelled, describe_error, format_size, open_file, open_in_explorer
from utils.logging_utils import current_log_dir, run_context

logger = logging.getLogger(__name__)

PAD = 10
FREE_RATIO = "自由入力（横:縦）"
NO_SOURCE = "画像またはフォルダを選んでください（ドラッグ＆ドロップもできます。フォルダは中身を調べて変換します）"
FORMAT_NOTES = {
    "jpg": "写真向き。画質を下げるほど小さくなります。透明な部分は白になります。",
    "jpeg": "JPGと同じ形式で、拡張子が「.jpeg」になります。透明な部分は白になります。",
    "png": "劣化しません。写真ではファイルが大きくなります。透明もそのまま残ります。",
    "gif": "256色までの形式です。写真は色の段差が出ます。透明な部分は白になります。",
    "webp": "劣化しない「可逆」形式で保存します。写真ではPNGと同じくらい大きくなることがあります"
            "（画質を下げて小さくするWebPは、追加ライブラリが必要なため作れません）。",
}


class ConvertWindow(tk.Toplevel):
    def __init__(self, parent: tk.Misc, initial: Optional[List[Path]] = None):
        super().__init__(parent)
        self.title("変換・修正（形式の変換・サイズ変更）")
        self.geometry("1160x960")
        self.minsize(1040, 900)
        self.transient(parent)

        self.sources: List[Path] = []
        self.collection: Optional[batch.Collection] = None
        self.info: Optional[converter.SourceInfo] = None  # 一覧で選んでいる画像
        self.result: Optional[batch.BatchResult] = None
        self.finished = False  # 変換が終わった状態（次に指定したら選び直し）
        self.worker: Optional[threading.Thread] = None
        self.worker_kind = ""
        self.cancel_event = threading.Event()
        self.recollect = False
        self.events: "queue.Queue[tuple]" = queue.Queue()
        self.tracker: Optional[ProgressTracker] = None
        self.last_edited = "width"
        self._updating = False

        self.var_summary = tk.StringVar(value=NO_SOURCE)
        self.var_recursive = tk.BooleanVar(value=True)
        self.var_format = tk.StringVar(value="jpg")
        self.var_quality = tk.IntVar(value=90)
        self.var_resize = tk.BooleanVar(value=False)
        self.var_ratio = tk.StringVar(value=geometry.ASPECT_RATIOS[0][0])
        self.var_free_ratio = tk.StringVar(value="4:3")
        self.var_width = tk.StringVar()
        self.var_height = tk.StringVar()
        self.var_fit = tk.StringVar(value=geometry.FIT_CROP)
        self.var_result_size = tk.StringVar(value="")
        self.var_output = tk.StringVar()
        self.custom_output: Optional[Path] = None
        self.var_status = tk.StringVar(value="")
        self.var_percent = tk.StringVar(value="")
        self.var_time = tk.StringVar(value="")

        self._build()
        self._on_format_changed()
        self._on_resize_toggled()
        self._refresh_output()
        self.drop_target = FileDropTarget(self, lambda paths: self.events.put(("drop", paths)))
        self.after(300, self._enable_drop)
        self.after(100, self._poll)
        self.protocol("WM_DELETE_WINDOW", self._close)
        if initial:
            self.after(200, lambda: self._add_sources([Path(p) for p in initial], "起動時の指定"))

    # ================================================================ 画面
    def _build(self) -> None:
        outer = ttk.Frame(self, padding=PAD)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)

        # 1. 画像
        box = ttk.LabelFrame(outer, text=" 1. 変換する画像（ファイル・フォルダ） ", padding=PAD)
        box.grid(row=0, column=0, sticky="nsew")
        box.columnconfigure(0, weight=1)
        buttons = ttk.Frame(box)
        buttons.grid(row=0, column=0, sticky="ew")
        self.btn_files = ttk.Button(buttons, text="画像を選択（複数可）", command=self._choose_files)
        self.btn_folder = ttk.Button(buttons, text="フォルダを選択", command=self._choose_folder)
        self.btn_clear = ttk.Button(buttons, text="クリア", command=self._clear)
        self.chk_recursive = ttk.Checkbutton(buttons, text="サブフォルダも含める", variable=self.var_recursive,
                                             command=self._recollect)
        self.btn_files.pack(side="left")
        self.btn_folder.pack(side="left", padx=(6, 0))
        self.btn_clear.pack(side="left", padx=(6, 0))
        self.chk_recursive.pack(side="left", padx=(16, 0))
        self.btn_find = ttk.Button(buttons, text="写真を探す（ドライブ・SDカード）", command=self._open_finder)
        self.btn_find.pack(side="left", padx=(16, 0))
        self.btn_issues = ttk.Button(buttons, text="対象外・エラーの一覧", command=self._show_issues)
        self.btn_issues.pack(side="right")
        ttk.Label(box, textvariable=self.var_summary, wraplength=1000, justify="left").grid(
            row=1, column=0, sticky="w", pady=(6, 0))
        self.drop_hint = ttk.Label(box, text="エクスプローラーから画像やフォルダを、この画面へドラッグ＆ドロップできます"
                                             "（複数まとめて可）。", style="Sub.TLabel")
        list_frame = ttk.Frame(box)
        list_frame.grid(row=3, column=0, sticky="nsew", pady=(6, 0))
        list_frame.columnconfigure(0, weight=1)
        self.image_list = tk.Listbox(list_frame, height=4, activestyle="none", borderwidth=1, relief="solid",
                                     highlightthickness=0, exportselection=False)
        scroll = ttk.Scrollbar(list_frame, orient="vertical", command=self.image_list.yview)
        self.image_list.configure(yscrollcommand=scroll.set)
        self.image_list.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self.image_list.bind("<<ListboxSelect>>", lambda e: self._on_image_selected())

        body = ttk.Frame(outer)
        body.grid(row=1, column=0, sticky="nsew", pady=(PAD, 0))
        outer.rowconfigure(1, weight=1)
        body.columnconfigure(0, weight=1)
        self.preview = PreviewPane(body, size=260)
        self.preview.grid(row=0, column=1, sticky="ns")
        options = ttk.Frame(body)
        options.grid(row=0, column=0, sticky="nsew")
        options.columnconfigure(0, weight=1)

        # 2. 形式
        fmt = ttk.LabelFrame(options, text=" 2. 変換後の形式 ", padding=PAD)
        fmt.grid(row=0, column=0, sticky="ew")
        row = ttk.Frame(fmt)
        row.pack(anchor="w")
        for key, (label, _, _) in converter.OUTPUT_FORMATS.items():
            ttk.Radiobutton(row, text=label, value=key, variable=self.var_format,
                            command=self._on_format_changed).pack(side="left", padx=(0, 12))
        quality = ttk.Frame(fmt)
        quality.pack(anchor="w", fill="x", pady=(6, 0))
        ttk.Label(quality, text="画質：").pack(side="left")
        self.quality_scale = ttk.Scale(quality, from_=10, to=100, orient="horizontal", length=220,
                                       command=lambda v: self.var_quality.set(int(float(v))))
        self.quality_scale.set(90)
        self.quality_scale.pack(side="left")
        ttk.Label(quality, textvariable=self.var_quality, width=4).pack(side="left", padx=(6, 0))
        ttk.Label(quality, text="（JPG・JPEGのみ。90前後がおすすめ）", style="Sub.TLabel").pack(side="left")
        self.format_note = ttk.Label(fmt, text="", style="Sub.TLabel", wraplength=740, justify="left")
        self.format_note.pack(anchor="w", pady=(6, 0))

        # 3. サイズ
        size = ttk.LabelFrame(options, text=" 3. サイズ ", padding=PAD)
        size.grid(row=1, column=0, sticky="ew", pady=(PAD, 0))
        ttk.Checkbutton(size, text="サイズを変更する（縦横比を選んで、幅か高さを指定）", variable=self.var_resize,
                        command=self._on_resize_toggled).grid(row=0, column=0, columnspan=4, sticky="w")
        ttk.Label(size, text="縦横比：").grid(row=1, column=0, sticky="w", pady=(8, 0))
        ratios = [name for name, _ in geometry.ASPECT_RATIOS] + [FREE_RATIO]
        self.ratio_box = ttk.Combobox(size, textvariable=self.var_ratio, values=ratios, state="readonly", width=22)
        self.ratio_box.grid(row=1, column=1, sticky="w", pady=(8, 0))
        self.ratio_box.bind("<<ComboboxSelected>>", lambda e: self._on_ratio_changed())
        self.free_ratio = ttk.Entry(size, textvariable=self.var_free_ratio, width=10)
        self.free_ratio.grid(row=1, column=2, sticky="w", padx=(8, 0), pady=(8, 0))
        self.var_free_ratio.trace_add("write", lambda *a: self._on_ratio_changed())
        dims = ttk.Frame(size)
        dims.grid(row=2, column=0, columnspan=4, sticky="w", pady=(8, 0))
        ttk.Label(dims, text="幅").pack(side="left")
        self.width_entry = ttk.Entry(dims, textvariable=self.var_width, width=8, justify="right")
        self.width_entry.pack(side="left", padx=(4, 0))
        ttk.Label(dims, text="px  ×  高さ").pack(side="left", padx=(4, 0))
        self.height_entry = ttk.Entry(dims, textvariable=self.var_height, width=8, justify="right")
        self.height_entry.pack(side="left", padx=(4, 0))
        ttk.Label(dims, text="px").pack(side="left", padx=(4, 0))
        self.width_entry.bind("<KeyRelease>", lambda e: self._on_dimension_typed("width"))
        self.height_entry.bind("<KeyRelease>", lambda e: self._on_dimension_typed("height"))
        fit = ttk.Frame(size)
        fit.grid(row=3, column=0, columnspan=4, sticky="w", pady=(8, 0))
        ttk.Label(fit, text="元の比率と違うとき：").pack(side="left")
        self.fit_crop = ttk.Radiobutton(fit, text="中央を切り抜いて合わせる", value=geometry.FIT_CROP,
                                        variable=self.var_fit, command=self._update_result_size)
        self.fit_pad = ttk.Radiobutton(fit, text="白い余白を付けて合わせる（全体を残す）", value=geometry.FIT_PAD,
                                       variable=self.var_fit, command=self._update_result_size)
        self.fit_crop.pack(side="left", padx=(4, 0))
        self.fit_pad.pack(side="left", padx=(8, 0))
        ttk.Label(size, textvariable=self.var_result_size, style="Value.TLabel", wraplength=740, justify="left").grid(
            row=4, column=0, columnspan=4, sticky="w", pady=(8, 0))
        ttk.Label(size, text="幅か高さの片方を入れると、もう片方は縦横比から自動で決まります。"
                             "「元の比率」でまとめて変換するときは、画像ごとの比率で決まります。",
                  style="Sub.TLabel", wraplength=740, justify="left").grid(row=5, column=0, columnspan=4, sticky="w")
        self.size_widgets = [self.ratio_box, self.free_ratio, self.width_entry, self.height_entry, self.fit_crop,
                             self.fit_pad]

        # 4. 保存先
        out = ttk.LabelFrame(options, text=" 4. 保存先 ", padding=PAD)
        out.grid(row=2, column=0, sticky="ew", pady=(PAD, 0))
        out.columnconfigure(0, weight=1)
        ttk.Entry(out, textvariable=self.var_output, state="readonly").grid(row=0, column=0, sticky="ew")
        ttk.Button(out, text="変更", command=self._choose_output).grid(row=0, column=1, padx=(6, 0))
        ttk.Button(out, text="既定に戻す", command=self._reset_output).grid(row=0, column=2, padx=(6, 0))
        ttk.Label(out, text="フォルダを指定したときは、元のフォルダ構成のまま保存します。同じ名前のファイルがあるときは"
                            "番号を付けて保存します（上書きしません）。変換後の画像には、撮影日時・GPSなどの情報は入りません。",
                  style="Sub.TLabel", wraplength=740, justify="left").grid(
            row=1, column=0, columnspan=3, sticky="w", pady=(4, 0))

        # 進み具合とボタン
        bottom = ttk.Frame(outer)
        bottom.grid(row=2, column=0, sticky="ew", pady=(PAD, 0))
        bottom.columnconfigure(0, weight=1)
        self.progress = ttk.Progressbar(bottom, mode="determinate", maximum=1000)
        self.progress.grid(row=0, column=0, sticky="ew")
        ttk.Label(bottom, textvariable=self.var_percent, width=5, anchor="e").grid(row=0, column=1, padx=(6, 0))
        ttk.Label(bottom, textvariable=self.var_status, wraplength=1000, justify="left").grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(4, 0))
        ttk.Label(bottom, textvariable=self.var_time, style="Sub.TLabel").grid(row=2, column=0, sticky="w")
        actions = ttk.Frame(bottom)
        actions.grid(row=3, column=0, columnspan=2, sticky="e", pady=(PAD, 0))
        self.btn_open = ttk.Button(actions, text="保存先を開く", command=self._open_output, state="disabled")
        self.btn_cancel = ttk.Button(actions, text="中止", command=self._cancel, state="disabled")
        self.btn_convert = ttk.Button(actions, text="変換する", style="Start.TButton", command=self._start)
        self.btn_open.pack(side="left")
        self.btn_cancel.pack(side="left", padx=(8, 0))
        self.btn_convert.pack(side="left", padx=(8, 0))
        ttk.Button(actions, text="閉じる", command=self._close).pack(side="left", padx=(8, 0))
        self._update_buttons()

    # ================================================================ 画像の指定
    def _enable_drop(self) -> None:
        if self.drop_target.enable():
            self.drop_hint.grid(row=2, column=0, sticky="w", pady=(4, 0))

    def _choose_files(self) -> None:
        patterns = " ".join(f"*{e} *{e.upper()}" for e in sorted(converter.INPUT_EXTENSIONS))
        paths = filedialog.askopenfilenames(parent=self, title="変換する画像を選択",
                                            filetypes=[("画像", patterns), ("すべてのファイル", "*.*")])
        if paths:
            self._add_sources([Path(p) for p in paths], "ファイル選択")

    def _choose_folder(self) -> None:
        path = filedialog.askdirectory(parent=self, title="変換する画像のフォルダを選択", mustexist=True)
        if path:
            self._add_sources([Path(path)], "フォルダ選択")

    def _add_sources(self, paths: List[Path], how: str) -> None:
        if self._busy() and self.worker_kind == "convert":
            self.bell()
            messagebox.showinfo(APP_NAME, "変換中のため受け付けませんでした。終わってから、もう一度指定してください。",
                                parent=self)
            return
        if self.finished:  # 変換が終わった後は、新しく選び直す
            self.sources = []
            self.finished = False
        known = {str(p) for p in self.sources}
        for p in paths:
            if str(p) not in known:
                self.sources.append(p)
                known.add(str(p))
        logger.info("変換する画像を指定（%s）: %d 件", how, len(paths),
                    extra={"event": {"type": "convert_sources", "how": how, "paths": [str(p) for p in paths]}})
        self._recollect()

    def _clear(self) -> None:
        if self._busy():
            return
        self.sources = []
        self.collection = None
        self.info = None
        self.result = None
        self.finished = False
        self.image_list.delete(0, "end")
        self.var_summary.set(NO_SOURCE)
        self.preview.show(None, [])
        self.var_status.set("")
        self.var_time.set("")
        self.progress.configure(value=0)
        self.var_percent.set("")
        self.btn_open.configure(state="disabled")
        self._refresh_output()
        self._update_result_size()

    def _recollect(self) -> None:
        """指定されたファイル・フォルダから、変換する画像を探し直す（別スレッド）。"""
        if not self.sources:
            return
        if self._busy():
            if self.worker_kind == "collect":
                self.recollect = True
                self.cancel_event.set()
            return
        sources, recursive = list(self.sources), self.var_recursive.get()
        self.var_summary.set(f"{len(sources):,}件を調べています…")
        self._run("collect", lambda cancel, progress: batch.collect_images(sources, recursive, cancel, progress))

    def _on_collected(self, collection: batch.Collection) -> None:
        if self.recollect:
            self.recollect = False
            self._recollect()
            return
        self.collection = collection
        self.result = None
        self.image_list.delete(0, "end")
        for item in collection.items:
            try:
                shown = item.path.relative_to(item.root.parent)
            except ValueError:
                shown = item.path
            self.image_list.insert("end", str(shown))
        files = sum(1 for s in self.sources if not s.is_dir())
        notes = []
        if collection.skipped:
            notes.append(f"画像以外 {collection.skipped:,}件は対象外")
        problems = sum(1 for i in collection.issues if i.level != "対象外")
        if problems:
            notes.append(f"確認が必要 {problems:,}件（「対象外・エラーの一覧」で確認）")
        self.var_summary.set(f"変換する画像：{len(collection.items):,}枚"
                             f"（フォルダ {collection.folders:,}・ファイル {files:,} を調べました）"
                             + ("／" + "／".join(notes) if notes else ""))
        if collection.items:
            self.image_list.selection_set(0)
            self._on_image_selected()
        else:
            self.info = None
            self.preview.show(None, [])
        self._refresh_output()
        self._update_result_size()

    def _on_image_selected(self) -> None:
        if self.collection is None or not self.image_list.curselection():
            return
        item = self.collection.items[self.image_list.curselection()[0]]
        try:
            self.info = converter.probe(item.path)
        except Exception as exc:
            self.info = None
            self.preview.show(item.path, [item.path.name, f"大きさを読み取れません（{describe_error(exc)}）"])
            self._update_result_size()
            return
        rotated = "（向きを補正した大きさ）" if self.info.orientation not in (None, 1) else ""
        self.preview.show(item.path, [item.path.name, f"{self.info.format_name}　{self.info.width:,}×{self.info.height:,}px"
                                      f"{rotated}", format_size(self.info.file_size), f"フォルダ：{item.path.parent}"])
        if not self.var_width.get() and not self.var_height.get():
            self.var_width.set(str(self.info.width))
            self.last_edited = "width"
        self._on_dimension_typed(self.last_edited)

    # ================================================================ サイズ
    def _ratio(self) -> Optional[Tuple[int, int]]:
        name = self.var_ratio.get()
        if name == FREE_RATIO:
            return geometry.parse_ratio(self.var_free_ratio.get())
        return dict(geometry.ASPECT_RATIOS).get(name)

    def _on_ratio_changed(self) -> None:
        self.free_ratio.configure(state="normal" if self.var_ratio.get() == FREE_RATIO and self.var_resize.get()
                                  else "disabled")
        self._on_dimension_typed(self.last_edited)

    def _on_dimension_typed(self, which: str) -> None:
        self.last_edited = which
        if not self._updating:
            self._updating = True
            try:
                ratio = self._ratio()
                source = (self.info.width, self.info.height) if self.info else None
                if ratio is not None or source is not None:
                    if which == "width" and self.var_width.get().strip().isdigit():
                        _, h = geometry.size_from_ratio(ratio, source or (1, 1), width=int(self.var_width.get()))
                        self.var_height.set(str(h))
                    elif which == "height" and self.var_height.get().strip().isdigit():
                        w, _ = geometry.size_from_ratio(ratio, source or (1, 1), height=int(self.var_height.get()))
                        self.var_width.set(str(w))
            except ValueError:
                pass
            finally:
                self._updating = False
        self._update_result_size()

    def _size_rule(self) -> Optional[batch.SizeRule]:
        if not self.var_resize.get():
            return None
        ratio = self._ratio()
        text = self.var_width.get() if self.last_edited == "width" else self.var_height.get()
        if not text.strip().isdigit() or int(text) < 1:
            raise ValueError("幅か高さを 1 以上の整数で入力してください")
        value = int(text)
        rule = batch.SizeRule(ratio, value if self.last_edited == "width" else None,
                              value if self.last_edited == "height" else None, self.var_fit.get())
        rule.target(self._example_source())  # 大きさが範囲内かを確かめる
        return rule

    def _example_source(self) -> Tuple[int, int]:
        return (self.info.width, self.info.height) if self.info else (1000, 1000)

    def _image_count(self) -> int:
        return len(self.collection.items) if self.collection else 0

    def _update_result_size(self) -> None:
        try:
            rule = self._size_rule()
            if rule is None:
                text = "出来上がり：元の大きさのまま"
            else:
                target = rule.target(self._example_source())
                if rule.ratio is None and self._image_count() > 1:
                    fixed = f"幅{rule.width:,}px" if rule.width else f"高さ{rule.height:,}px"
                    text = f"出来上がり：{fixed}（もう片方は画像ごとの元の比率で決まります）"
                    if self.info:
                        text += f"　選んでいる画像なら {target[0]:,}×{target[1]:,}px"
                else:
                    text = f"出来上がり：{target[0]:,}×{target[1]:,}px"
                    if self.info:
                        plan = geometry.plan((self.info.width, self.info.height), target, rule.fit)
                        if plan.needs_crop:
                            text += f"（選んでいる画像は{plan.crop[2]:,}×{plan.crop[3]:,}の範囲を使います）"
                        elif plan.needs_pad:
                            text += f"（選んでいる画像は{plan.scaled[0]:,}×{plan.scaled[1]:,}、残りは白い余白）"
                        if target[0] > self.info.width or target[1] > self.info.height:
                            text += "　※元より大きくするとぼやけます"
            self.var_result_size.set(text)
        except ValueError as exc:
            self.var_result_size.set(f"⚠ {exc}")
        self._update_buttons()

    def _on_resize_toggled(self) -> None:
        enabled = self.var_resize.get()
        for widget in self.size_widgets:
            if widget is self.ratio_box:
                widget.configure(state="readonly" if enabled else "disabled")
            else:
                widget.configure(state="normal" if enabled else "disabled")
        self._on_ratio_changed()

    def _on_format_changed(self) -> None:
        key = self.var_format.get()
        note = FORMAT_NOTES.get(key, "")
        if not wic.is_available() and key in ("jpg", "jpeg"):
            note += "\nこの環境（Windows 以外）では JPEG に書き出せません。"
        self.format_note.configure(text=note)
        self.quality_scale.configure(state="normal" if key in ("jpg", "jpeg") else "disabled")
        self._update_buttons()

    # ================================================================ 保存先
    def _default_output(self) -> Optional[Path]:
        return batch.default_output_dir(self.sources)

    def _refresh_output(self) -> None:
        if self.custom_output is not None:
            self.var_output.set(str(self.custom_output))
        elif any(s.is_dir() for s in self.sources):
            first = next(s for s in self.sources if s.is_dir())
            self.var_output.set(f"（フォルダを含むため、{first} の中に「{batch.OUTPUT_PREFIX}_日時」を作ります）")
        else:
            self.var_output.set("（元の画像と同じフォルダ）")

    def _choose_output(self) -> None:
        path = filedialog.askdirectory(parent=self, title="保存先フォルダを選択")
        if path:
            self.custom_output = Path(path)
            self._refresh_output()

    def _reset_output(self) -> None:
        self.custom_output = None
        self._refresh_output()

    # ================================================================ 変換
    def _busy(self) -> bool:
        return self.worker is not None and self.worker.is_alive()

    def _update_buttons(self) -> None:
        busy = self._busy()
        ready = self._image_count() > 0 and not busy
        if ready and self.var_resize.get():
            try:
                self._size_rule()
            except ValueError:
                ready = False
        self.btn_convert.configure(state="normal" if ready else "disabled")
        self.btn_cancel.configure(state="normal" if busy else "disabled")
        for widget in (self.btn_files, self.btn_folder, self.btn_clear, self.chk_recursive, self.btn_find):
            widget.configure(state="disabled" if busy and self.worker_kind == "convert" else "normal")
        issues = self._all_issues()
        self.btn_issues.configure(state="normal" if issues else "disabled")

    def _all_issues(self):
        issues = list(self.collection.issues) if self.collection else []
        if self.result is not None:
            issues += self.result.issues
        return issues

    def _run(self, kind: str, func) -> None:
        self.cancel_event = threading.Event()
        cancel, events = self.cancel_event, self.events
        self.worker_kind = kind

        def progress(stage: str, current: int, total: int, message: str) -> None:
            events.put(("progress", stage, current, total, message))

        def work() -> None:
            with run_context(kind if kind == "convert" else "convert-collect") as run_id:
                try:
                    events.put(("done", kind, func(cancel, progress) if kind == "collect"
                                else func(cancel, progress, run_id)))
                except Cancelled:
                    events.put(("cancelled", kind))
                except Exception as exc:
                    from core.diagnostics import record_failure

                    issue = record_failure(logger, "", "変換", exc, symptom="変換全体が止まりました")
                    events.put(("failed", kind, issue))

        self.worker = threading.Thread(target=work, name=f"photo-cleaner-{kind}", daemon=True)
        self.worker.start()
        self._update_buttons()

    def _start(self) -> None:
        if self.collection is None or not self.collection.items or self._busy():
            return
        try:
            rule = self._size_rule()
        except ValueError as exc:
            messagebox.showwarning(APP_NAME, str(exc), parent=self)
            return
        items = list(self.collection.items)
        target = self.var_format.get()
        label = converter.OUTPUT_FORMATS[target][0]
        output_dir = self.custom_output or self._default_output()
        if len(items) > 1:
            where = str(output_dir) if output_dir else "それぞれ元の画像と同じフォルダ"
            if not messagebox.askyesno(APP_NAME, f"{len(items):,}枚を {label} に変換します。\n\n保存先：{where}\n"
                                                 "元の画像は変更しません。よろしいですか？", parent=self):
                return
        quality = int(self.var_quality.get())
        report_dir = current_log_dir()
        self.tracker = ProgressTracker(make_stages([("convert", "変換", 1)]))
        self.progress.configure(value=0)
        self.var_percent.set("0%")
        self.var_status.set("変換しています…")
        self._run("convert", lambda cancel, progress, run_id: batch.convert_many(
            items, target, quality, rule, output_dir, cancel, progress, report_dir, run_id))

    def _cancel(self) -> None:
        if self._busy():
            logger.info("変換の中止ボタンが押されました（%s）", self.worker_kind)
            self.cancel_event.set()
            self.var_status.set("中止しています…（変換中の 1 枚が終わるまでお待ちください）")

    def _poll(self) -> None:
        try:
            while True:
                event = self.events.get_nowait()
                kind = event[0]
                if kind == "progress":
                    _, stage, current, total, message = event
                    if stage == "collect":
                        self.var_summary.set(message)
                    elif self.tracker is not None:
                        fraction = self.tracker.update(stage, current, total)
                        self.progress.configure(value=round(fraction * 1000))
                        self.var_percent.set(f"{int(fraction * 100)}%")
                        if not self.cancel_event.is_set():
                            self.var_status.set(f"変換しています：{message}")
                elif kind == "done":
                    self.worker = None
                    if event[1] == "collect":
                        self._on_collected(event[2])
                    else:
                        self._on_converted(event[2])
                    self._update_buttons()
                elif kind == "cancelled":
                    self.worker = None
                    if event[1] == "collect" and self.recollect:
                        self.recollect = False
                        self._recollect()
                    else:
                        self.var_summary.set("画像を探すのを中止しました。")
                    self._update_buttons()
                elif kind == "failed":
                    self.worker = None
                    issue = event[2]
                    self.var_status.set(f"止まりました：[{issue.code}] {issue.message}")
                    self._update_buttons()
                    messagebox.showerror(APP_NAME, f"[{issue.code}] {issue.message}\n\n実行ID：{issue.run_id}",
                                         parent=self)
                elif kind == "drop":
                    paths = [Path(p) for p in event[1] if p]
                    if paths:
                        self._add_sources(paths, "ドラッグ＆ドロップ")
        except queue.Empty:
            pass
        except tk.TclError:
            return
        if self._busy() and self.tracker is not None and self.worker_kind == "convert":
            self.var_time.set(self.tracker.time_text())
        try:
            self.after(100, self._poll)
        except tk.TclError:
            pass

    def _on_converted(self, result: batch.BatchResult) -> None:
        self.result = result
        self.finished = True
        self.progress.configure(value=1000 if not result.cancelled else self.progress["value"])
        self.var_percent.set("100%" if not result.cancelled else self.var_percent.get())
        self.var_time.set(f"かかった時間 {format_duration(result.seconds)}")
        ok, errors = len(result.results), result.error_count
        self.btn_open.configure(state="normal" if ok else "disabled")
        if result.total == 1 and ok == 1:
            r = result.results[0]
            notes = "（" + "・".join(r.notes) + "）" if r.notes else ""
            self.var_status.set(f"保存しました：{r.output}　{r.width:,}×{r.height:,}px・"
                                f"{format_size(r.size_bytes)}{notes}")
        else:
            head = "中止しました" if result.cancelled else "変換が終わりました"
            text = f"{head}：{result.total:,}枚中 {ok:,}枚を保存"
            if errors:
                text += f"／エラー {errors:,}件（「対象外・エラーの一覧」と、なぜなぜ分析シートで確認できます）"
            if result.report_path:
                text += f"\n変換結果の一覧：{result.report_path}"
            self.var_status.set(text)
        self.var_status.set(self.var_status.get() + "\n同じ画像を別の形式・サイズでも変換できます。新しく画像やフォルダを指定すると、選び直しになります。")
        if errors and result.total == 1:
            issue = next(i for i in result.issues if i.level == ERROR)
            title = CATALOG.get(issue.code, ("",))[0]
            whys = "\n".join(f"なぜ{n}：{w}" for n, w in enumerate(issue.whys[:3], start=1))
            messagebox.showerror(APP_NAME, f"変換できませんでした。\n\n[{issue.code}] {title}\n{whys}\n\n"
                                           f"対処：{issue.remedy}\n\n実行ID：{issue.run_id}", parent=self)

    # ================================================================ その他
    def _show_issues(self) -> None:
        from gui.main_window import IssueListWindow

        issues = self._all_issues()
        if issues:
            IssueListWindow(self, issues, lambda path, select=False: self._open_folder(path, select),
                            self._export_why_sheet)

    def _export_why_sheet(self, issues, parent) -> None:
        try:
            open_file(write_why_sheet(issues, current_log_dir() or Path.cwd()))
        except Exception as exc:
            messagebox.showerror(APP_NAME, f"なぜなぜ分析シートを作れませんでした。\n{describe_error(exc)}", parent=parent)

    def _open_folder(self, path: Path, select: bool = False) -> None:
        try:
            open_in_explorer(Path(path), select)
        except Exception as exc:
            messagebox.showerror(APP_NAME, f"フォルダを開けませんでした。\n{describe_error(exc)}", parent=self)

    def _open_output(self) -> None:
        if self.result is None or not self.result.results:
            return
        if self.result.output_dir is not None and self.result.output_dir.exists():
            self._open_folder(self.result.output_dir)
        else:
            self._open_folder(self.result.results[-1].output, True)

    # ================================================================ 写真を探す・メニューから使う
    def _open_finder(self) -> None:
        from gui.photo_finder_window import PhotoFinderWindow

        PhotoFinderWindow(self, [("この写真を変換に追加", lambda paths: self._add_sources(paths, "写真を探す"))])

    def add_paths(self, paths: List[Path], how: str) -> None:
        self._add_sources(paths, how)

    def is_working(self) -> bool:
        return self._busy()

    def stop_work(self) -> None:
        self.cancel_event.set()

    def _close(self) -> None:
        if self._busy() and self.worker_kind == "convert":
            if not messagebox.askyesno(APP_NAME, "変換中です。中止して閉じますか？（変換中の 1 枚は最後まで処理されます）",
                                       parent=self):
                return
            self.cancel_event.set()
        self.drop_target.disable()
        self.destroy()
