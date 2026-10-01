"""画像 1 枚の形式変換・サイズ変更の画面。"""

from __future__ import annotations

import logging
import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Optional, Tuple

from config import APP_NAME
from core.diagnostics import CATALOG, record_failure
from core.imaging import converter, geometry, wic
from gui.preview import PreviewPane
from gui.progress import ProgressTracker, format_duration, make_stages
from gui.win_dnd import FileDropTarget
from utils.file_utils import describe_error, format_size, open_in_explorer
from utils.logging_utils import note_activity, run_context

logger = logging.getLogger(__name__)

PAD = 10
FREE_RATIO = "自由入力（横:縦）"
FORMAT_NOTES = {
    "jpg": "写真向き。画質を下げるほど小さくなります。透明な部分は白になります。",
    "jpeg": "JPGと同じ形式で、拡張子が「.jpeg」になります。透明な部分は白になります。",
    "png": "劣化しません。写真ではファイルが大きくなります。透明もそのまま残ります。",
    "gif": "256色までの形式です。写真は色の段差が出ます。透明な部分は白になります。",
    "webp": "劣化しない「可逆」形式で保存します。写真ではPNGと同じくらい大きくなることがあります"
            "（画質を下げて小さくするWebPは、追加ライブラリが必要なため作れません）。",
}


class ConvertWindow(tk.Toplevel):
    def __init__(self, parent: tk.Misc, initial: Optional[Path] = None):
        super().__init__(parent)
        self.title("画像の変換・サイズ変更")
        self.geometry("1120x860")
        self.minsize(1000, 800)
        self.transient(parent)

        self.info: Optional[converter.SourceInfo] = None
        self.worker: Optional[threading.Thread] = None
        self.events: "queue.Queue[tuple]" = queue.Queue()
        self.tracker: Optional[ProgressTracker] = None
        self.last_output: Optional[Path] = None
        self._updating = False

        self.var_source = tk.StringVar(value="画像を1枚選んでください（ドラッグ＆ドロップもできます）")
        self.var_source_info = tk.StringVar(value="")
        self.var_format = tk.StringVar(value="jpg")
        self.var_quality = tk.IntVar(value=90)
        self.var_resize = tk.BooleanVar(value=False)
        self.var_ratio = tk.StringVar(value=geometry.ASPECT_RATIOS[0][0])
        self.var_free_ratio = tk.StringVar(value="4:3")
        self.var_width = tk.StringVar()
        self.var_height = tk.StringVar()
        self.var_fit = tk.StringVar(value=geometry.FIT_CROP)
        self.var_result_size = tk.StringVar(value="")
        self.var_output = tk.StringVar(value="（元の画像と同じフォルダ）")
        self.custom_output: Optional[Path] = None
        self.var_status = tk.StringVar(value="")
        self.var_percent = tk.StringVar(value="")

        self._build()
        self._on_format_changed()
        self._on_resize_toggled()
        self.drop_target = FileDropTarget(self, lambda paths: self.events.put(("drop", paths)))
        self.after(300, self._enable_drop)
        self.after(100, self._poll)
        self.protocol("WM_DELETE_WINDOW", self._close)
        if initial is not None:
            self.after(200, lambda: self._set_source(Path(initial)))

    # ================================================================ 画面
    def _build(self) -> None:
        outer = ttk.Frame(self, padding=PAD)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)

        # 1. 画像
        box = ttk.LabelFrame(outer, text=" 1. 変換する画像（1 枚） ", padding=PAD)
        box.grid(row=0, column=0, sticky="ew")
        box.columnconfigure(1, weight=1)
        ttk.Button(box, text="画像を選択", command=self._choose_source).grid(row=0, column=0, sticky="w")
        ttk.Label(box, textvariable=self.var_source, wraplength=640).grid(row=0, column=1, sticky="w", padx=(10, 0))
        ttk.Label(box, textvariable=self.var_source_info, style="Sub.TLabel").grid(
            row=1, column=1, sticky="w", padx=(10, 0))
        self.drop_hint = ttk.Label(box, text="エクスプローラーから画像をこの画面へドラッグ＆ドロップできます。",
                                   style="Sub.TLabel")

        body = ttk.Frame(outer)
        body.grid(row=1, column=0, sticky="nsew", pady=(PAD, 0))
        outer.rowconfigure(1, weight=1)
        body.columnconfigure(0, weight=1)
        self.preview = PreviewPane(body, size=280)
        self.preview.grid(row=0, column=1, sticky="ns")
        options = ttk.Frame(body)
        options.grid(row=0, column=0, sticky="nsew")
        options.columnconfigure(0, weight=1)

        # 2. 形式
        fmt = ttk.LabelFrame(options, text=" 2. 変換後の形式 ", padding=PAD)
        fmt.grid(row=0, column=0, sticky="ew")
        row = ttk.Frame(fmt)
        row.pack(anchor="w")
        self.format_buttons = {}
        for key, (label, _, _) in converter.OUTPUT_FORMATS.items():
            button = ttk.Radiobutton(row, text=label, value=key, variable=self.var_format,
                                     command=self._on_format_changed)
            button.pack(side="left", padx=(0, 12))
            self.format_buttons[key] = button
        quality = ttk.Frame(fmt)
        quality.pack(anchor="w", fill="x", pady=(6, 0))
        ttk.Label(quality, text="画質：").pack(side="left")
        self.quality_scale = ttk.Scale(quality, from_=10, to=100, orient="horizontal", length=220,
                                       command=lambda v: self.var_quality.set(int(float(v))))
        self.quality_scale.set(90)
        self.quality_scale.pack(side="left")
        ttk.Label(quality, textvariable=self.var_quality, width=4).pack(side="left", padx=(6, 0))
        ttk.Label(quality, text="（JPG・JPEGのみ。90前後がおすすめ）", style="Sub.TLabel").pack(side="left")
        self.format_note = ttk.Label(fmt, text="", style="Sub.TLabel", wraplength=700, justify="left")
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
        ttk.Label(size, text="幅か高さの片方を入れると、もう片方は縦横比から自動で決まります。", style="Sub.TLabel").grid(
            row=5, column=0, columnspan=4, sticky="w")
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
        ttk.Label(size, textvariable=self.var_result_size, style="Value.TLabel", wraplength=700, justify="left").grid(
            row=4, column=0, columnspan=4, sticky="w", pady=(8, 0))
        self.size_widgets = [self.ratio_box, self.free_ratio, self.width_entry, self.height_entry, self.fit_crop,
                             self.fit_pad]

        # 4. 保存先
        out = ttk.LabelFrame(options, text=" 4. 保存先 ", padding=PAD)
        out.grid(row=2, column=0, sticky="ew", pady=(PAD, 0))
        out.columnconfigure(0, weight=1)
        ttk.Entry(out, textvariable=self.var_output, state="readonly").grid(row=0, column=0, sticky="ew")
        ttk.Button(out, text="変更", command=self._choose_output).grid(row=0, column=1, padx=(6, 0))
        ttk.Button(out, text="元のフォルダに戻す", command=self._reset_output).grid(row=0, column=2, padx=(6, 0))
        ttk.Label(out, text="同じ名前のファイルがあるときは、番号を付けて別の名前で保存します（上書きしません）。"
                            "変換後の画像には、撮影日時・GPSなどの情報は入りません。",
                  style="Sub.TLabel", wraplength=700).grid(row=1, column=0, columnspan=3, sticky="w", pady=(4, 0))

        # 進み具合とボタン
        bottom = ttk.Frame(outer)
        bottom.grid(row=2, column=0, sticky="ew", pady=(PAD, 0))
        bottom.columnconfigure(0, weight=1)
        self.progress = ttk.Progressbar(bottom, mode="determinate", maximum=1000)
        self.progress.grid(row=0, column=0, sticky="ew")
        ttk.Label(bottom, textvariable=self.var_percent, width=5, anchor="e").grid(row=0, column=1, padx=(6, 0))
        ttk.Label(bottom, textvariable=self.var_status, wraplength=900, justify="left").grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(4, 0))
        buttons = ttk.Frame(bottom)
        buttons.grid(row=2, column=0, columnspan=2, sticky="e", pady=(PAD, 0))
        self.btn_open = ttk.Button(buttons, text="保存先を開く", command=self._open_output, state="disabled")
        self.btn_convert = ttk.Button(buttons, text="変換する", style="Start.TButton", command=self._start)
        self.btn_open.pack(side="left")
        self.btn_convert.pack(side="left", padx=(8, 0))
        ttk.Button(buttons, text="閉じる", command=self._close).pack(side="left", padx=(8, 0))
        self._update_buttons()

    # ================================================================ 入力
    def _enable_drop(self) -> None:
        if self.drop_target.enable():
            self.drop_hint.grid(row=2, column=1, sticky="w", padx=(10, 0))

    def _choose_source(self) -> None:
        patterns = " ".join(f"*{e} *{e.upper()}" for e in sorted(converter.INPUT_EXTENSIONS))
        path = filedialog.askopenfilename(parent=self, title="変換する画像を選択",
                                          filetypes=[("画像", patterns), ("すべてのファイル", "*.*")])
        if path:
            self._set_source(Path(path))

    def _set_source(self, path: Path) -> None:
        if self._busy():
            return
        logger.info("変換する画像を指定: %s", path)
        try:
            info = converter.probe(path)
        except Exception as exc:
            issue = record_failure(logger, path, "変換（画像の確認）", exc)
            self.info = None
            self.var_source.set(str(path))
            self.var_source_info.set(f"[{issue.code}] {issue.message}")
            self.preview.show(None, [])
            self._update_buttons()
            return
        self.info = info
        self.var_source.set(str(path))
        rotated = "（向きを補正した大きさ）" if info.orientation not in (None, 1) else ""
        self.var_source_info.set(f"{info.format_name}　{info.width:,} × {info.height:,} px{rotated}　"
                                 f"{format_size(info.file_size)}")
        self.preview.show(path, [path.name, f"{info.format_name}　{info.width:,} × {info.height:,} px"])
        if not self.var_width.get():
            self.var_width.set(str(info.width))
        self._on_dimension_typed("width")
        self.var_status.set("")
        self._update_buttons()

    def _ratio(self) -> Optional[Tuple[int, int]]:
        name = self.var_ratio.get()
        if name == FREE_RATIO:
            return geometry.parse_ratio(self.var_free_ratio.get())
        return dict(geometry.ASPECT_RATIOS).get(name)

    def _on_ratio_changed(self) -> None:
        self.free_ratio.configure(state="normal" if self.var_ratio.get() == FREE_RATIO and self.var_resize.get()
                                  else "disabled")
        self._on_dimension_typed("width")

    def _on_dimension_typed(self, which: str) -> None:
        if self._updating or self.info is None:
            self._update_result_size()
            return
        self._updating = True
        try:
            ratio = self._ratio()
            source = (self.info.width, self.info.height)
            if which == "width" and self.var_width.get().strip().isdigit():
                w, h = geometry.size_from_ratio(ratio, source, width=int(self.var_width.get()))
                self.var_height.set(str(h))
            elif which == "height" and self.var_height.get().strip().isdigit():
                w, h = geometry.size_from_ratio(ratio, source, height=int(self.var_height.get()))
                self.var_width.set(str(w))
        except ValueError:
            pass
        finally:
            self._updating = False
        self._update_result_size()

    def _target_size(self) -> Optional[Tuple[int, int]]:
        if not self.var_resize.get() or self.info is None:
            return None
        w, h = int(self.var_width.get()), int(self.var_height.get())
        geometry.validate_size(w, h)
        return w, h

    def _update_result_size(self) -> None:
        if self.info is None:
            self.var_result_size.set("")
            return
        try:
            size = self._target_size()
            if size is None:
                self.var_result_size.set(f"出来上がり：{self.info.width:,}×{self.info.height:,}px（元の大きさのまま）")
            else:
                plan = geometry.plan((self.info.width, self.info.height), size, self.var_fit.get())
                detail = ""
                if plan.needs_crop:
                    detail = f"（元の画像の{plan.crop[2]:,}×{plan.crop[3]:,}の範囲を使います）"
                elif plan.needs_pad:
                    detail = f"（画像は{plan.scaled[0]:,}×{plan.scaled[1]:,}、残りは白い余白）"
                if size[0] > self.info.width or size[1] > self.info.height:
                    detail += "　※元より大きくするとぼやけます"
                self.var_result_size.set(f"出来上がり：{size[0]:,}×{size[1]:,}px{detail}")
        except ValueError as exc:
            self.var_result_size.set(f"⚠ {exc}")
        self._update_buttons()

    def _on_resize_toggled(self) -> None:
        state = "normal" if self.var_resize.get() else "disabled"
        for widget in self.size_widgets:
            widget.configure(state=("readonly" if widget is self.ratio_box and state == "normal" else state))
        self._on_ratio_changed()

    def _on_format_changed(self) -> None:
        key = self.var_format.get()
        note = FORMAT_NOTES.get(key, "")
        if not wic.is_available() and key in ("jpg", "jpeg"):
            note += "\nこの環境（Windows 以外）では JPEG に書き出せません。"
        self.format_note.configure(text=note)
        self.quality_scale.configure(state="normal" if key in ("jpg", "jpeg") else "disabled")
        self._update_buttons()

    def _choose_output(self) -> None:
        path = filedialog.askdirectory(parent=self, title="保存先フォルダを選択")
        if path:
            self.custom_output = Path(path)
            self.var_output.set(path)

    def _reset_output(self) -> None:
        self.custom_output = None
        self.var_output.set("（元の画像と同じフォルダ）")

    # ================================================================ 変換
    def _busy(self) -> bool:
        return self.worker is not None and self.worker.is_alive()

    def _update_buttons(self) -> None:
        ready = self.info is not None and not self._busy()
        if ready and self.var_resize.get():
            try:
                self._target_size()
            except ValueError:
                ready = False
        self.btn_convert.configure(state="normal" if ready else "disabled")

    def _start(self) -> None:
        if self.info is None or self._busy():
            return
        try:
            size = self._target_size()
        except ValueError as exc:
            messagebox.showwarning(APP_NAME, str(exc), parent=self)
            return
        request = converter.ConvertRequest(
            source=self.info.path, target=self.var_format.get(), output_dir=self.custom_output,
            quality=int(self.var_quality.get()),
            resize=converter.ResizeSpec(size[0], size[1], self.var_fit.get()) if size else None)
        self.tracker = ProgressTracker(make_stages([("decode", "読み込み・サイズ変更", 1), ("encode", "書き出し", 1)]))
        events = self.events

        def progress(stage: str, current: int, total: int, message: str) -> None:
            events.put(("progress", stage, current, total, message))

        def work() -> None:
            with run_context("convert"):
                note_activity(f"変換: {request.source}")
                try:
                    events.put(("done", converter.convert(request, progress)))
                except Exception as exc:
                    issue = record_failure(logger, request.source, "変換", exc, context={
                        "target": request.target, "quality": request.quality,
                        "resize": request.resize.__dict__ if request.resize else None,
                        "output_dir": str(request.output_dir or "")})
                    events.put(("failed", issue))
                finally:
                    note_activity("待機中")

        self.worker = threading.Thread(target=work, name="photo-cleaner-convert", daemon=True)
        self.worker.start()
        self.progress.configure(value=0)
        self.var_percent.set("0%")
        self.var_status.set("変換しています…")
        self._update_buttons()

    def _poll(self) -> None:
        try:
            while True:
                event = self.events.get_nowait()
                if event[0] == "progress" and self.tracker is not None:
                    _, stage, current, total, message = event
                    fraction = self.tracker.update(stage, current, total)
                    self.progress.configure(value=round(fraction * 1000))
                    self.var_percent.set(f"{int(fraction * 100)}%")
                    self.var_status.set(f"{self.tracker.step_label(stage)}：{message}")
                elif event[0] == "done":
                    self._on_done(event[1])
                elif event[0] == "failed":
                    self._on_failed(event[1])
                elif event[0] == "drop":
                    paths = [Path(p) for p in event[1] if p]
                    if paths and not self._busy():
                        if len(paths) > 1:
                            self.var_status.set("1 枚ずつ変換します。最初の 1 枚を選びました。")
                        self._set_source(paths[0])
        except queue.Empty:
            pass
        except tk.TclError:
            return
        try:
            self.after(100, self._poll)
        except tk.TclError:
            pass

    def _on_done(self, result: converter.ConvertResult) -> None:
        self.worker = None
        self.progress.configure(value=1000)
        self.var_percent.set("100%")
        self.last_output = result.output
        notes = "（" + "・".join(result.notes) + "）" if result.notes else ""
        self.var_status.set(f"保存しました：{result.output}　{result.width:,} × {result.height:,} px・"
                            f"{format_size(result.size_bytes)}・{format_duration(result.seconds)}{notes}")
        self.btn_open.configure(state="normal")
        self._update_buttons()

    def _on_failed(self, issue) -> None:
        self.worker = None
        self.progress.configure(value=0)
        self.var_percent.set("")
        self.var_status.set(f"変換できませんでした：[{issue.code}] {issue.message}")
        self._update_buttons()
        title = CATALOG.get(issue.code, ("",))[0]
        whys = "\n".join(f"なぜ{n}：{w}" for n, w in enumerate(issue.whys[:3], start=1))
        messagebox.showerror(APP_NAME, f"変換できませんでした。\n\n[{issue.code}] {title}\n{whys}\n\n"
                                       f"対処：{issue.remedy}\n\n実行ID：{issue.run_id}", parent=self)

    def _open_output(self) -> None:
        if self.last_output is not None:
            try:
                open_in_explorer(self.last_output, select=True)
            except Exception as exc:
                messagebox.showerror(APP_NAME, f"フォルダを開けませんでした。\n{describe_error(exc)}", parent=self)

    def _close(self) -> None:
        if self._busy() and not messagebox.askyesno(
                APP_NAME, "変換中です。閉じても、いま変換中の画像は最後まで処理されます。閉じますか？", parent=self):
            return
        self.drop_target.disable()
        self.destroy()
