"""Photo Cleaner のメイン画面（tkinter）。

画面は表示と操作の受付だけを担当し、写真の処理はすべて core パッケージに任せる。
時間のかかる処理は別スレッドで実行し、進み具合をキュー経由で画面に反映する
（tkinter の部品は画面のスレッドからしか触らない）。
"""

from __future__ import annotations

import logging
import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, font as tkfont, messagebox, ttk
from typing import Callable, List, Optional, Tuple

import config
from config import APP_NAME, APP_VERSION, Settings
from core.models import ERROR, SKIPPED, WARNING
from core.photo_processor import (AnalysisResult, PhotoProcessor, ProcessOptions, ProcessResult,
                                  default_output_dir, free_space, required_space)
from core.metadata_cleaner import MetadataInfo
from core.diagnostics import CATALOG, record_failure, write_why_sheet
from gui.preview import PreviewPane
from gui.settings_dialog import SettingsDialog
from gui.progress import ANALYSIS_STAGES, ProgressTracker, format_duration, processing_stages
from gui.win_dnd import FileDropTarget
from utils.file_utils import describe_error, format_size, open_file, open_in_explorer
from utils.logging_utils import current_log_dir, note_activity, resolve_log_dir, setup_logging

logger = logging.getLogger(__name__)

PAD = 10
SOURCES_TITLE = " 1. 写真・フォルダを指定して下さい "
JAPANESE_FONTS = ("Yu Gothic UI", "Meiryo UI", "Meiryo", "MS UI Gothic", "Noto Sans CJK JP", "Noto Sans JP")


def configure_fonts(root: tk.Tk) -> None:
    families = set(tkfont.families(root))
    family = next((f for f in JAPANESE_FONTS if f in families), None)
    for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont", "TkCaptionFont"):
        try:
            f = tkfont.nametofont(name)
            if family:
                f.configure(family=family)
            f.configure(size=10)
        except tk.TclError:
            pass


class MainWindow:
    def __init__(self, root: tk.Tk, settings: Settings, log_dir: Path,
                 initial_sources: Optional[List[Path]] = None, previous_exit: Optional[str] = None):
        self.root = root
        self.settings = settings
        self.log_dir = log_dir
        self.processor = PhotoProcessor(settings)

        self.sources: List[Path] = []
        self.analysis: Optional[AnalysisResult] = None
        self.result: Optional[ProcessResult] = None
        self.analysis_stale = False
        self.custom_output: Optional[Path] = None
        self.default_output: Optional[Path] = None

        self.worker: Optional[threading.Thread] = None
        self.worker_kind = ""
        self.cancel_event = threading.Event()
        self.events: "queue.Queue[tuple]" = queue.Queue()
        self.closing = False
        self.restart_analysis = False  # 読み込み中に写真が追加されたら、読み込み直す
        self.tracker: Optional[ProgressTracker] = None

        self.var_subfolders = tk.BooleanVar(value=settings.include_subfolders)
        self.var_organize = tk.BooleanVar(value=settings.organize_duplicates)
        self.var_gps = tk.BooleanVar(value=settings.remove_gps)
        self.var_exif = tk.BooleanVar(value=settings.remove_exif)
        self.var_output = tk.StringVar()
        self.var_status = tk.StringVar(value="写真またはフォルダを指定してください。")
        self.var_percent = tk.StringVar(value="")
        self.var_time = tk.StringVar(value="")
        self.summary_vars = {key: tk.StringVar(value="－") for key in ("loaded", "dups", "gps", "errors")}

        self._build()
        self._on_options_changed()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(100, self._poll_events)

        # エクスプローラーからのドラッグ＆ドロップ（画面が表示されてから有効にする）
        self.drop_target = FileDropTarget(root, lambda paths: self.events.put(("drop", paths)))
        self.root.after(300, self._enable_drop)
        if initial_sources:
            # start.bat のアイコンに写真・フォルダを落として起動した場合
            self.root.after(400, lambda: self._add_sources(list(initial_sources), "起動時の指定"))
        # 画面の操作中に起きた想定外のエラーも、ログに残してから知らせる
        self.root.report_callback_exception = self._on_ui_error
        if previous_exit:
            self.root.after(600, lambda: self._notify_previous_exit(previous_exit))

    # ================================================================ 画面の組み立て
    def _build(self) -> None:
        root = self.root
        root.title(f"{APP_NAME} {APP_VERSION}")
        root.geometry("780x840")
        root.minsize(680, 780)
        style = ttk.Style(root)
        if "vista" not in style.theme_names() and "clam" in style.theme_names():
            style.theme_use("clam")
        base = tkfont.nametofont("TkDefaultFont")
        style.configure("Title.TLabel", font=(base.cget("family"), 18, "bold"))
        style.configure("Sub.TLabel", foreground="#555555")
        style.configure("Count.TLabel", font=(base.cget("family"), 16, "bold"))
        style.configure("Value.TLabel", font=(base.cget("family"), 11, "bold"))
        style.configure("Percent.TLabel", font=(base.cget("family"), 10, "bold"))
        style.configure("Start.TButton", font=(base.cget("family"), 12, "bold"), padding=(24, 8))

        outer = ttk.Frame(root, padding=PAD)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)

        header = ttk.Frame(outer)
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(0, weight=1)
        ttk.Label(header, text="Photo Cleaner", style="Title.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(header, text="写真はこのパソコンの中だけで処理します（外部へは送信しません）。",
                  style="Sub.TLabel").grid(row=1, column=0, sticky="w")
        tools = ttk.Frame(header)
        tools.grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Button(tools, text="写真を探す（ドライブ・SDカード）", command=self._open_finder).pack(side="left")
        ttk.Button(tools, text="A4 に並べて印刷", command=self._open_print).pack(side="left", padx=(6, 0))
        ttk.Button(tools, text="画像の変換・サイズ変更", command=self._open_converter).pack(side="left", padx=(6, 0))

        # --- 1. 写真の指定
        box = ttk.LabelFrame(outer, text=SOURCES_TITLE, padding=PAD)
        box.grid(row=1, column=0, sticky="nsew", pady=(PAD, 0))
        self.box_sources = box
        box.columnconfigure(0, weight=1)
        buttons = ttk.Frame(box)
        buttons.grid(row=0, column=0, sticky="ew")
        self.btn_files = ttk.Button(buttons, text="ファイル選択", command=self._choose_files)
        self.btn_folder = ttk.Button(buttons, text="フォルダ選択", command=self._choose_folder)
        self.btn_clear = ttk.Button(buttons, text="選択をクリア", command=self._clear_sources)
        self.chk_sub = ttk.Checkbutton(buttons, text="サブフォルダも含める", variable=self.var_subfolders,
                                       command=self._on_subfolders_changed)
        self.btn_files.pack(side="left")
        self.btn_folder.pack(side="left", padx=(6, 0))
        self.btn_clear.pack(side="left", padx=(6, 0))
        self.chk_sub.pack(side="left", padx=(16, 0))
        self.drop_hint = ttk.Label(box, text="エクスプローラーから写真やフォルダを、この画面へドラッグ＆ドロップすることもできます"
                                             "（複数まとめて可）。", style="Sub.TLabel")
        list_frame = ttk.Frame(box)
        list_frame.grid(row=2, column=0, sticky="nsew", pady=(6, 0))
        list_frame.columnconfigure(0, weight=1)
        list_frame.rowconfigure(0, weight=1)
        box.rowconfigure(2, weight=1)
        self.source_list = tk.Listbox(list_frame, height=4, activestyle="none", borderwidth=1, relief="solid",
                                      highlightthickness=0)
        scroll = ttk.Scrollbar(list_frame, orient="vertical", command=self.source_list.yview)
        self.source_list.configure(yscrollcommand=scroll.set)
        self.source_list.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")

        # --- 2. 読み込み結果
        summary = ttk.LabelFrame(outer, text=" 2. 読み込み結果 ", padding=PAD)
        summary.grid(row=2, column=0, sticky="ew", pady=(PAD, 0))
        for col, (key, label, unit) in enumerate((("loaded", "読み込み", "枚"), ("dups", "重複", "枚"),
                                                  ("gps", "GPSあり", "枚"), ("errors", "エラー", "件"))):
            summary.columnconfigure(col, weight=1)
            cell = ttk.Frame(summary)
            cell.grid(row=0, column=col, sticky="w")
            ttk.Label(cell, text=label, style="Sub.TLabel").pack(anchor="w")
            row = ttk.Frame(cell)
            row.pack(anchor="w")
            ttk.Label(row, textvariable=self.summary_vars[key], style="Count.TLabel").pack(side="left")
            ttk.Label(row, text=f" {unit}").pack(side="left", pady=(6, 0))
        links = ttk.Frame(summary)
        links.grid(row=1, column=0, columnspan=4, sticky="w", pady=(8, 0))
        self.btn_dups = ttk.Button(links, text="重複一覧", command=self._show_duplicates)
        self.btn_issues = ttk.Button(links, text="エラー・対象外の一覧", command=self._show_issues)
        self.btn_rescan = ttk.Button(links, text="再読み込み", command=self._start_analysis)
        self.btn_dups.pack(side="left")
        self.btn_issues.pack(side="left", padx=(6, 0))
        self.btn_rescan.pack(side="left", padx=(6, 0))

        # --- 3. 処理内容
        opts = ttk.LabelFrame(outer, text=" 3. 処理内容 ", padding=PAD)
        opts.grid(row=3, column=0, sticky="ew", pady=(PAD, 0))
        opts.columnconfigure(1, weight=1)
        self.chk_organize = ttk.Checkbutton(opts, text="重複写真を整理", variable=self.var_organize,
                                            command=self._on_options_changed)
        self.chk_gps = ttk.Checkbutton(opts, text="GPS位置情報を削除", variable=self.var_gps,
                                       command=self._on_options_changed)
        self.chk_exif = ttk.Checkbutton(opts, text="EXIF情報をすべて削除", variable=self.var_exif,
                                        command=self._on_options_changed)
        notes = (
            "同じフォルダ内の「{}」フォルダへ移動します（削除はしません）".format(self.settings.duplicate_folder_name),
            "削除したコピーを出力先へ保存します（元の写真はそのまま）",
            "撮影日時・機種なども削除します（写真の向きの情報だけ残します）",
        )
        for row, (chk, note) in enumerate(zip((self.chk_organize, self.chk_gps, self.chk_exif), notes)):
            chk.grid(row=row, column=0, sticky="w", pady=2)
            ttk.Label(opts, text=note, style="Sub.TLabel").grid(row=row, column=1, sticky="w", padx=(12, 0))
        out_row = ttk.Frame(opts)
        out_row.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        out_row.columnconfigure(1, weight=1)
        ttk.Label(out_row, text="出力先：").grid(row=0, column=0, sticky="w")
        self.entry_output = ttk.Entry(out_row, textvariable=self.var_output, state="readonly")
        self.entry_output.grid(row=0, column=1, sticky="ew")
        self.btn_output = ttk.Button(out_row, text="変更", command=self._choose_output)
        self.btn_output.grid(row=0, column=2, padx=(6, 0))

        # --- 進み具合と開始ボタン
        bottom = ttk.Frame(outer)
        bottom.grid(row=4, column=0, sticky="ew", pady=(PAD, 0))
        bottom.columnconfigure(0, weight=1)
        self.progress = ttk.Progressbar(bottom, mode="determinate", maximum=100)
        self.progress.grid(row=0, column=0, columnspan=2, sticky="ew")
        ttk.Label(bottom, textvariable=self.var_percent, style="Percent.TLabel", width=5, anchor="e").grid(
            row=0, column=2, sticky="e", padx=(8, 0))
        status = ttk.Label(bottom, textvariable=self.var_status, wraplength=600, justify="left")
        status.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(4, 0))
        status.bind("<Configure>", lambda e: status.configure(wraplength=max(200, e.width - 4)))
        ttk.Label(bottom, textvariable=self.var_time, style="Sub.TLabel").grid(
            row=2, column=0, columnspan=3, sticky="w")
        actions = ttk.Frame(bottom)
        actions.grid(row=3, column=0, columnspan=3, pady=(PAD, 0))
        self.btn_start = ttk.Button(actions, text="処理開始", style="Start.TButton", command=self._start_processing)
        self.btn_cancel = ttk.Button(actions, text="中止", command=self._cancel)
        self.btn_start.pack(side="left")
        self.btn_cancel.pack(side="left", padx=(8, 0))
        tools = ttk.Frame(bottom)
        tools.grid(row=3, column=2, sticky="e", pady=(PAD, 0))
        ttk.Button(tools, text="設定", command=self._open_settings).pack(side="left")
        ttk.Button(tools, text="ログフォルダ", command=lambda: self._open_folder(self.log_dir)).pack(
            side="left", padx=(6, 0))

        outer.rowconfigure(1, weight=1)
        self._update_buttons()

    # ================================================================ 状態の更新
    @property
    def busy(self) -> bool:
        return self.worker is not None and self.worker.is_alive()

    def _options(self) -> ProcessOptions:
        return ProcessOptions(
            organize_duplicates=self.var_organize.get(),
            remove_gps=self.var_gps.get() or self.var_exif.get(),
            remove_exif=self.var_exif.get(),
            output_dir=self._output_dir(),
        )

    def _output_dir(self) -> Optional[Path]:
        return self.custom_output or self.default_output

    def _on_options_changed(self) -> None:
        if self.var_exif.get():
            self.var_gps.set(True)  # EXIF をすべて削除する場合は GPS も必ず消える
        self._update_buttons()

    def _on_subfolders_changed(self) -> None:
        if self.sources:
            self._start_analysis()

    def _update_buttons(self) -> None:
        busy = self.busy
        state = "disabled" if busy else "normal"
        for widget in (self.btn_files, self.btn_folder, self.btn_clear, self.chk_sub,
                       self.chk_organize, self.chk_exif):
            widget.configure(state=state)
        self.chk_gps.configure(state="disabled" if busy or self.var_exif.get() else "normal")
        clean = self.var_gps.get() or self.var_exif.get()
        self.btn_output.configure(state="normal" if clean and not busy else "disabled")
        output = self._output_dir()
        self.var_output.set(str(output) if clean and output else ("（GPS・EXIF を削除しない場合は不要）" if not clean else ""))
        has_analysis = self.analysis is not None and not self.analysis.cancelled
        self.btn_dups.configure(state="normal" if has_analysis and self.analysis.groups else "disabled")
        self.btn_issues.configure(state="normal" if self._all_issues() else "disabled")
        self.btn_rescan.configure(state="normal" if self.sources and not busy else "disabled")
        ready = (has_analysis and not self.analysis_stale and not busy and self.analysis.loaded > 0
                 and (self.var_organize.get() or clean))
        self.btn_start.configure(state="normal" if ready else "disabled")
        self.btn_cancel.configure(state="normal" if busy else "disabled")

    def _refresh_sources(self) -> None:
        self.source_list.delete(0, "end")
        for source in self.sources:
            kind = "フォルダ" if source.is_dir() else "ファイル"
            self.source_list.insert("end", f"[{kind}] {source}")
        count = len(self.sources)
        self.box_sources.configure(text=f"{SOURCES_TITLE.rstrip()}（{count:,}件） " if count else SOURCES_TITLE)

    def _refresh_summary(self) -> None:
        a = self.analysis
        if a is None or a.cancelled:
            for var in self.summary_vars.values():
                var.set("－")
            return
        self.summary_vars["loaded"].set(f"{a.loaded:,}")
        self.summary_vars["dups"].set(f"{a.duplicate_count:,}")
        self.summary_vars["gps"].set(f"{a.gps_count:,}")
        self.summary_vars["errors"].set(f"{a.error_count:,}")

    def _all_issues(self):
        issues = list(self.analysis.issues) if self.analysis else []
        if self.result is not None:
            issues += self.result.issues
        return issues

    # ================================================================ 写真の指定
    def _choose_files(self) -> None:
        patterns = " ".join(f"*{e} *{e.upper()}" for e in sorted(self.settings.extensions))
        paths = filedialog.askopenfilenames(
            parent=self.root, title="写真を選択",
            filetypes=[("写真", patterns), ("すべてのファイル", "*.*")])
        if paths:
            self._add_sources([Path(p) for p in paths], "ファイル選択")

    def _choose_folder(self) -> None:
        path = filedialog.askdirectory(parent=self.root, title="写真のフォルダを選択", mustexist=True)
        if path:
            self._add_sources([Path(path)], "フォルダ選択")

    def _add_sources(self, paths: List[Path], how: str = "") -> None:
        logger.info("写真を指定（%s）: %d 件", how or "-", len(paths),
                    extra={"event": {"type": "sources_added", "how": how, "paths": [str(p) for p in paths]}})
        if self.analysis_stale:
            self.sources = []  # 処理済みの状態から新しく選び直す
            self.result = None
        known = {str(p) for p in self.sources}
        for p in paths:
            if str(p) not in known:
                self.sources.append(p)
                known.add(str(p))
        self.default_output = default_output_dir(self.sources, self.settings.output_folder_prefix)
        self._refresh_sources()
        self._start_analysis()

    def _enable_drop(self) -> None:
        if self.drop_target.enable():
            self.drop_hint.grid(row=1, column=0, sticky="w", pady=(6, 0))

    def _on_drop(self, raw_paths: List[str]) -> None:
        """エクスプローラーからドロップされた（複数可）。"""
        paths = [Path(p) for p in raw_paths if p]
        if not paths:
            return
        if self.busy and self.worker_kind == "process":
            self.root.bell()
            messagebox.showinfo(APP_NAME, "処理中のため、ドロップされた写真は受け付けませんでした。\n"
                                "処理が終わってから、もう一度ドロップしてください。", parent=self.root)
            return
        self._add_sources(paths, "ドラッグ＆ドロップ")

    def _clear_sources(self) -> None:
        self.sources = []
        self.analysis = None
        self.result = None
        self.analysis_stale = False
        self.default_output = None
        self.custom_output = None
        self._refresh_sources()
        self._refresh_summary()
        self.progress.configure(value=0)
        self.var_percent.set("")
        self.var_time.set("")
        self.var_status.set("写真またはフォルダを指定してください。")
        self._update_buttons()

    def _choose_output(self) -> None:
        initial = self._output_dir()
        path = filedialog.askdirectory(parent=self.root, title="出力先フォルダを選択",
                                       initialdir=str(initial.parent) if initial else None)
        if not path:
            return
        chosen = Path(path)
        source_dirs = {str(s if s.is_dir() else s.parent) for s in self.sources}
        if str(chosen) in source_dirs:
            messagebox.showwarning(APP_NAME, "元の写真と同じフォルダは出力先にできません。\n別のフォルダを選んでください。",
                                   parent=self.root)
            return
        self.custom_output = chosen
        self._update_buttons()

    # ================================================================ 解析
    def _start_analysis(self) -> None:
        if not self.sources:
            return
        if self.busy:
            if self.worker_kind == "analyze":
                # 読み込み中に写真が追加された。今の読み込みを止め、全部まとめて読み込み直す
                self.restart_analysis = True
                self.cancel_event.set()
                self.var_status.set("追加された写真も含めて、読み込み直しています…")
            return
        self.analysis = None
        self.result = None
        self.analysis_stale = False
        self._refresh_summary()
        sources = list(self.sources)
        recursive = self.var_subfolders.get()
        self._run_worker("analyze", ANALYSIS_STAGES, lambda cancel, progress: self.processor.analyze(
            sources, recursive, cancel, progress))
        count = len(sources)
        self.var_status.set(f"{count:,}件を読み込んでいます…" if count > 1 else "写真を読み込んでいます…")

    def _on_analysis_done(self, analysis: AnalysisResult) -> None:
        if self.restart_analysis:
            self.restart_analysis = False
            self._start_analysis()
            return
        self.analysis = analysis
        self._refresh_summary()
        self._finish_progress(analysis.cancelled)
        if analysis.cancelled:
            self.var_status.set("読み込みを中止しました。")
        elif analysis.loaded == 0:
            self.var_status.set("対象の写真（JPG / JPEG / HEIC / HEIF / PNG）が見つかりませんでした。")
        else:
            text = f"{analysis.loaded:,}枚を読み込みました。処理内容を確認して「処理開始」を押してください。"
            if analysis.error_count:
                text += f"（読み込めなかったファイルが{analysis.error_count:,}件あります）"
            self.var_status.set(text)

    # ================================================================ 処理
    def _start_processing(self) -> None:
        if self.analysis is None or self.busy:
            return
        options = self._options()
        if not options.organize_duplicates and not options.clean_metadata:
            messagebox.showinfo(APP_NAME, "処理内容を 1 つ以上選んでください。", parent=self.root)
            return
        if options.clean_metadata and options.output_dir is None:
            messagebox.showwarning(APP_NAME, "出力先を指定してください。", parent=self.root)
            return
        if not messagebox.askyesno(APP_NAME, self._confirm_text(options), parent=self.root):
            return
        analysis = self.analysis
        report_dir = self.log_dir
        stages = processing_stages(
            analysis.duplicate_count if options.organize_duplicates else 0,
            len(analysis.kept_files(options.organize_duplicates)) if options.clean_metadata else 0)
        self._run_worker("process", stages, lambda cancel, progress: self.processor.process(
            analysis, options, cancel, progress, report_dir=report_dir))
        self.var_status.set("処理しています…")

    def _confirm_text(self, options: ProcessOptions) -> str:
        a = self.analysis
        lines = ["以下の内容で処理を開始します。", "", f"・読み込み：{a.loaded:,} 枚"]
        if options.organize_duplicates:
            if a.duplicate_count:
                lines.append(f"・重複写真 {a.duplicate_count:,} 枚を「{self.settings.duplicate_folder_name}」"
                             "フォルダへ移動します（削除はしません）")
            else:
                lines.append("・重複写真はありません")
        if options.clean_metadata:
            kept = len(a.kept_files(options.organize_duplicates))
            what = "EXIF・GPS" if options.remove_exif else "GPS位置情報"
            lines.append(f"・{what}を削除したコピー {kept:,} 枚を次の場所へ保存します：")
            lines.append(f"    {options.output_dir}")
            need = required_space(a, options)
            free = free_space(options.output_dir)
            space = f"・必要な空き容量：約 {format_size(need)}"
            if free is not None:
                space += f"（空き：{format_size(free)}）"
            lines.append(space)
            if free is not None and free < need:
                lines += ["", "※ 空き容量が足りない可能性があります。保存できなかった写真はエラーとして表示されます。"]
        lines += ["・元の写真の中身は変更・削除しません", "", "よろしいですか？"]
        return "\n".join(lines)

    def _on_process_done(self, result: ProcessResult) -> None:
        self.result = result
        self.analysis_stale = True
        self._finish_progress(result.cancelled)
        if result.cancelled:
            self.var_status.set("処理を中止しました（それまでに処理した分は完了しています）。")
        else:
            self.var_status.set("処理が完了しました。続けて処理する場合は「再読み込み」するか、写真を選び直してください。")
        # 次回の既定の出力先は新しい日時のフォルダにする
        self.default_output = default_output_dir(self.sources, self.settings.output_folder_prefix)
        self.custom_output = None
        ResultDialog(self.root, result, self.settings, self._show_issues, self._open_folder)
        note_activity("待機中")

    # ================================================================ 別スレッド実行
    def _run_worker(self, kind: str, stages, func: Callable) -> None:
        self.cancel_event = threading.Event()
        cancel = self.cancel_event
        events = self.events
        self.worker_kind = kind
        self.tracker = ProgressTracker(stages)

        def progress(stage: str, current: int, total: int, message: str) -> None:
            events.put(("progress", stage, current, total, message))

        def target() -> None:
            try:
                events.put(("done", kind, func(cancel, progress)))
            except Exception as exc:  # 想定外のエラーも画面に知らせる
                issue = record_failure(logger, "", "読み込み" if kind == "analyze" else "処理", exc,
                                       symptom="処理全体が止まりました")
                events.put(("failed", kind, exc, issue))
            finally:
                note_activity("待機中")

        self.worker = threading.Thread(target=target, name=f"photo-cleaner-{kind}", daemon=True)
        self.worker.start()
        self.progress.configure(mode="determinate", maximum=1000, value=0)
        self.var_percent.set("0%")
        self.var_time.set("")
        self._update_buttons()

    def _show_progress(self, stage: str, current: int, total: int, message: str) -> None:
        """全体の中の進み具合を 1 本のバーと % で表示する（手順が変わっても戻らない）。"""
        if self.tracker is None:
            return
        fraction = self.tracker.update(stage, current, total)
        self.progress.configure(mode="determinate", maximum=1000, value=round(fraction * 1000))
        self.var_percent.set(f"{int(fraction * 100)}%")
        label = self.tracker.step_label(stage)
        if not self.cancel_event.is_set():
            self.var_status.set(f"{label}：{message}" if label else message)

    def _finish_progress(self, cancelled: bool) -> None:
        elapsed = self.tracker.elapsed() if self.tracker else 0.0
        self.progress.configure(mode="determinate", maximum=1000, value=0 if cancelled else 1000)
        self.var_percent.set("" if cancelled else "100%")
        self.var_time.set(f"かかった時間 {format_duration(elapsed)}" if self.tracker else "")
        self.tracker = None

    def _poll_events(self) -> None:
        last_progress = None
        try:
            while True:
                event = self.events.get_nowait()
                if event[0] == "progress":
                    last_progress = event
                elif event[0] == "drop":
                    if not self.closing:
                        self._on_drop(event[1])
                elif event[0] == "done":
                    self.worker = None
                    if self.closing:
                        continue  # 終了処理中は結果を表示しない
                    if event[1] == "analyze":
                        self._on_analysis_done(event[2])
                    else:
                        self._on_process_done(event[2])
                    self._update_buttons()
                elif event[0] == "failed":
                    self.worker = None
                    self.restart_analysis = False
                    if self.closing:
                        continue
                    self._finish_progress(True)
                    self.var_status.set("エラーが発生しました。")
                    self._update_buttons()
                    issue = event[3]
                    messagebox.showerror(APP_NAME, f"処理中にエラーが発生しました。\n\n[{issue.code}] {issue.message}\n"
                                         f"実行ID：{issue.run_id}\n\n詳しくはログフォルダ（{self.log_dir}）の"
                                         "photo_cleaner_日付.log を確認してください。", parent=self.root)
        except queue.Empty:
            pass
        if last_progress is not None and self.busy:
            self._show_progress(*last_progress[1:])
        if self.busy and self.tracker is not None:
            self.var_time.set(self.tracker.time_text())
        if self.closing and not self.busy:
            self.drop_target.disable()
            self.root.destroy()
            return
        self.root.after(100, self._poll_events)

    def _cancel(self) -> None:
        if self.busy:
            logger.info("中止ボタンが押されました（%s）", self.worker_kind)
            self.cancel_event.set()
            self.var_status.set("中止しています…（処理中の 1 枚が終わるまでお待ちください）")

    def _on_close(self) -> None:
        if self.busy:
            if not messagebox.askyesno(APP_NAME, "処理中です。中止して終了しますか？", parent=self.root):
                return
            self.cancel_event.set()
            self.closing = True
            return
        self.drop_target.disable()
        self.root.destroy()

    # ================================================================ 一覧画面
    def _show_duplicates(self) -> None:
        if self.analysis and self.analysis.groups:
            DuplicateListWindow(self.root, self.analysis, self._open_folder)

    def _show_issues(self) -> None:
        issues = self._all_issues()
        if issues:
            IssueListWindow(self.root, issues, self._open_folder, self._export_why_sheet)
        else:
            messagebox.showinfo(APP_NAME, "エラーはありません。", parent=self.root)

    def _export_why_sheet(self, issues, parent: tk.Misc) -> None:
        try:
            path = write_why_sheet(issues, self.log_dir)
            open_file(path)
        except Exception as exc:
            messagebox.showerror(APP_NAME, f"なぜなぜ分析シートを作れませんでした。\n{describe_error(exc)}",
                                 parent=parent)

    # ================================================================ 画像の変換
    def _open_converter(self) -> None:
        from gui.convert_window import ConvertWindow

        logger.info("画像の変換画面を開きました")
        ConvertWindow(self.root)

    # ================================================================ 写真を探す・印刷
    def _open_finder(self) -> None:
        from gui.convert_window import ConvertWindow
        from gui.photo_finder_window import PhotoFinderWindow
        from gui.print_window import PrintWindow

        logger.info("写真を探す画面を開きました")
        PhotoFinderWindow(self.root, [
            ("A4 に並べて印刷", lambda paths: PrintWindow(self.root, paths)),
            ("形式変換・サイズ変更", lambda paths: ConvertWindow(self.root, paths)),
            ("重複・GPS の処理に追加", lambda paths: self._add_sources(paths, "写真を探す")),
        ])

    def _open_print(self) -> None:
        from gui.print_window import PrintWindow

        logger.info("印刷の画面を開きました")
        PrintWindow(self.root)

    # ================================================================ 設定・ログ
    def _open_settings(self) -> None:
        SettingsDialog(self.root, self.settings, self.log_dir, self._on_settings_saved)

    def _on_settings_saved(self, settings: Settings) -> None:
        self.log_dir = setup_logging(resolve_log_dir(settings.log_folder, config.app_dir()), settings.log_level,
                                     settings.log_keep_days)
        note_activity("待機中")
        message = f"設定を保存しました。\n\nログの保存先：{self.log_dir}"
        if current_log_dir() != resolve_log_dir(settings.log_folder, config.app_dir()):
            message += "\n（指定のフォルダに書き込めないため、別の場所を使っています）"
        messagebox.showinfo(APP_NAME, message, parent=self.root)

    def _notify_previous_exit(self, message: str) -> None:
        if messagebox.askyesno(APP_NAME, f"{message}\n\n原因を調べるため、ログフォルダを開きますか？\n"
                                         f"（crash.log と photo_cleaner_日付.log に記録があります）",
                               parent=self.root):
            self._open_folder(self.log_dir)

    def _on_ui_error(self, exc_type, exc, tb) -> None:
        issue = record_failure(logger, "", "画面の操作", exc, symptom="画面の操作中にエラーが起きました")
        messagebox.showerror(APP_NAME, f"エラーが発生しました。\n\n[{issue.code}] {issue.message}\n\n"
                                       f"ログフォルダ（{self.log_dir}）に詳しい記録があります。", parent=self.root)

    def _open_folder(self, path: Path, select: bool = False) -> None:
        try:
            open_in_explorer(Path(path), select)
        except Exception as exc:
            messagebox.showerror(APP_NAME, f"フォルダを開けませんでした。\n{describe_error(exc)}", parent=self.root)


class _ListWindow(tk.Toplevel):
    """一覧（左）と、選んだ写真のプレビュー（右）を並べた画面。"""

    def __init__(self, parent: tk.Misc, title: str, columns, widths, show_tree: bool = False):
        super().__init__(parent)
        self.title(title)
        self.geometry("1220x640")
        self.minsize(900, 600)
        self.transient(parent)
        frame = ttk.Frame(self, padding=PAD)
        frame.pack(fill="both", expand=True)
        self.header = ttk.Label(frame)
        self.header.pack(anchor="w", pady=(0, 6))
        body = ttk.Frame(frame)
        body.pack(fill="both", expand=True)
        self.preview = PreviewPane(body)
        self.preview.pack(side="right", fill="y")
        tree_frame = ttk.Frame(body)
        tree_frame.pack(side="left", fill="both", expand=True)
        self.tree = ttk.Treeview(tree_frame, columns=columns, show="tree headings" if show_tree else "headings")
        for col, width in zip(columns, widths):
            self.tree.heading(col, text=col)
            self.tree.column(col, width=width, anchor="w", stretch=col == columns[-1])
        yscroll = ttk.Scrollbar(tree_frame, orient="vertical", command=self.tree.yview)
        xscroll = ttk.Scrollbar(tree_frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        yscroll.grid(row=0, column=1, sticky="ns")
        xscroll.grid(row=1, column=0, sticky="ew")
        tree_frame.rowconfigure(0, weight=1)
        tree_frame.columnconfigure(0, weight=1)
        footer = ttk.Frame(frame)
        footer.pack(fill="x", pady=(6, 0))
        self.footer = footer
        ttk.Label(footer, text="行を選ぶと右にプレビューを表示します。ダブルクリックでファイルの場所を開きます。",
                  style="Sub.TLabel").pack(side="left")
        ttk.Button(footer, text="閉じる", command=self.destroy).pack(side="right")
        self.paths = {}
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._on_select())

    def _on_select(self) -> None:
        item = self.tree.focus()
        path, lines = self.describe(item)
        self.preview.show(path, lines)

    def describe(self, item: str) -> Tuple[Optional[Path], List[str]]:
        """プレビューする写真と、その下に出す説明（一覧ごとに決める）。"""
        return self.paths.get(item), []


def photo_lines(path: Path, size: int, info: Optional[MetadataInfo]) -> List[str]:
    lines = [path.name]
    if info is not None:
        detail = info.format_name
        if info.width and info.height:
            detail += f"　{info.width:,} × {info.height:,}"
        lines.append(f"形式：{detail}")
    lines.append(f"サイズ：{format_size(size)}")
    if info is not None:
        lines.append("GPS：あり（" + "・".join(info.gps_places) + "）" if info.has_gps else "GPS：なし")
    lines.append(f"フォルダ：{path.parent}")
    return lines


class DuplicateListWindow(_ListWindow):
    def __init__(self, parent: tk.Misc, analysis: AnalysisResult, open_folder):
        super().__init__(parent, "重複一覧", ("状態", "ファイル名", "サイズ", "フォルダ"), (90, 240, 90, 400),
                         show_tree=True)
        self.analysis = analysis
        self.photos = {}
        self.header.configure(text=f"完全に同じ写真のグループ：{len(analysis.groups):,} 組 ／ "
                                   f"退避の対象：{analysis.duplicate_count:,} 枚"
                                   "（「残す」写真はそのままの場所に残ります）")
        self.tree.column("#0", width=110, stretch=False)
        for number, group in enumerate(analysis.groups, start=1):
            parent_id = self.tree.insert("", "end", text=f"グループ {number}",
                                         values=("", f"{len(group.all_files)} 枚が同一", format_size(group.size), ""),
                                         open=True)
            self.photos[parent_id] = (group.representative, "残す（グループの代表）")
            for photo in group.all_files:
                status = "残す" if photo is group.representative else "退避"
                item = self.tree.insert(parent_id, "end", text="",
                                        values=(status, photo.name, format_size(photo.size), str(photo.path.parent)))
                self.paths[item] = photo.path
                self.photos[item] = (photo, status)
        self.tree.bind("<Double-1>", lambda e: self._open(open_folder))
        first = self.tree.get_children()
        if first:  # 最初のグループを選んだ状態で開く
            self.tree.focus(first[0])
            self.tree.selection_set(first[0])

    def describe(self, item: str):
        if item not in self.photos:
            return None, []
        photo, status = self.photos[item]
        info = self.analysis.infos.get(str(photo.path))
        return photo.path, [f"状態：{status}"] + photo_lines(photo.path, photo.size, info)

    def _open(self, open_folder) -> None:
        item = self.tree.focus()
        if item in self.paths:
            open_folder(self.paths[item], True)


class IssueListWindow(_ListWindow):
    def __init__(self, parent: tk.Misc, issues, open_folder, export_why_sheet=None):
        super().__init__(parent, "エラー・対象外の一覧", ("種類", "コード", "段階", "ファイル", "内容"),
                         (60, 60, 100, 300, 340))
        if export_why_sheet is not None and any(i.level == ERROR for i in issues):
            ttk.Button(self.footer, text="なぜなぜ分析シートに出力（CSV）",
                       command=lambda: export_why_sheet(issues, self)).pack(side="right", padx=(0, 6))
        order = {ERROR: 0, WARNING: 1, SKIPPED: 2}
        errors = sum(1 for i in issues if i.level == ERROR)
        warnings = sum(1 for i in issues if i.level == WARNING)
        skipped = sum(1 for i in issues if i.level == SKIPPED)
        self.header.configure(text=f"エラー：{errors:,} 件 ／ 警告：{warnings:,} 件 ／ 対象外：{skipped:,} 件")
        self.issues = {}
        for issue in sorted(issues, key=lambda i: order.get(i.level, 3)):
            item = self.tree.insert("", "end", values=(issue.level, issue.code, issue.stage, issue.path,
                                                       issue.message))
            self.paths[item] = Path(issue.path)
            self.issues[item] = issue
        self.tree.bind("<Double-1>", lambda e: self._open(open_folder))

    def describe(self, item: str):
        issue = self.issues.get(item)
        if issue is None:
            return None, []
        path = Path(issue.path) if issue.path else None
        title = CATALOG.get(issue.code, ("",))[0]
        lines = [f"[{issue.code}] {title}" if issue.code else issue.level,
                 f"現象：{issue.symptom or issue.stage + 'に失敗'}" if issue.level == ERROR else issue.message]
        lines += [f"なぜ{n}：{why}" for n, why in enumerate(issue.whys, start=1)]
        if issue.remedy:
            lines.append(f"対処：{issue.remedy}")
        if path is not None:
            lines.append(f"ファイル：{path}")
        if issue.run_id:
            lines.append(f"実行ID：{issue.run_id}")
        return (path if path is not None and path.is_file() else None), lines

    def _open(self, open_folder) -> None:
        item = self.tree.focus()
        if item in self.paths:
            open_folder(self.paths[item], True)


class ResultDialog(tk.Toplevel):
    def __init__(self, parent: tk.Misc, result: ProcessResult, settings: Settings, show_issues, open_folder):
        super().__init__(parent)
        self.title("処理結果")
        self.transient(parent)
        self.resizable(False, False)
        frame = ttk.Frame(self, padding=20)
        frame.pack(fill="both", expand=True)
        title = "処理を中止しました" if result.cancelled else "処理完了"
        ttk.Label(frame, text=title, style="Title.TLabel").grid(row=0, column=0, columnspan=2, sticky="w",
                                                              pady=(0, 12))
        rows = [
            ("読み込み", f"{result.loaded:,} 枚"),
            ("重複検出", f"{result.duplicates_found:,} 枚"),
            ("重複を退避", f"{result.duplicates_moved:,} 枚"),
            ("残した写真", f"{result.kept:,} 枚"),
        ]
        if result.output_dir is not None:
            rows.append(("GPS削除", f"{result.gps_removed:,} 枚"))
            if result.exif_removed:
                rows.append(("EXIF削除", f"{result.exif_removed:,} 枚"))
            rows.append(("出力先へ保存", f"{result.saved:,} 枚"))
        rows.append(("エラー", f"{result.error_count:,} 件"))
        rows.append(("実行ID", result.run_id or "-"))
        for i, (label, value) in enumerate(rows, start=1):
            ttk.Label(frame, text=f"{label}：").grid(row=i, column=0, sticky="w", pady=1)
            ttk.Label(frame, text=value, style="Value.TLabel").grid(row=i, column=1, sticky="e", pady=1, padx=(24, 0))
        note = "元の写真は削除・変更していません。"
        if result.duplicates_moved:
            note += f"\n重複写真は各フォルダの「{settings.duplicate_folder_name}」フォルダにあります。"
        ttk.Label(frame, text=note, style="Sub.TLabel").grid(row=len(rows) + 1, column=0, columnspan=2, sticky="w",
                                                             pady=(12, 0))
        buttons = ttk.Frame(frame)
        buttons.grid(row=len(rows) + 2, column=0, columnspan=2, sticky="ew", pady=(16, 0))
        if result.output_dir is not None and result.output_dir.exists():
            ttk.Button(buttons, text="出力フォルダを開く",
                       command=lambda: open_folder(result.output_dir)).pack(side="left")
        if result.report_path is not None:
            ttk.Button(buttons, text="レポート（CSV）を開く",
                       command=lambda: self._open_report(result.report_path)).pack(side="left", padx=(6, 0))
        if result.error_count:
            ttk.Button(buttons, text="エラー一覧", command=show_issues).pack(side="left", padx=(6, 0))
        if result.why_sheet_path is not None:
            ttk.Button(buttons, text="なぜなぜ分析シート",
                       command=lambda: self._open_report(result.why_sheet_path)).pack(side="left", padx=(6, 0))
        ttk.Button(buttons, text="閉じる", command=self.destroy).pack(side="right", padx=(12, 0))
        self.grab_set()
        self.focus_set()

    def _open_report(self, path: Path) -> None:
        try:
            open_file(path)
        except Exception as exc:
            messagebox.showerror(APP_NAME, f"レポートを開けませんでした。\n{describe_error(exc)}", parent=self)


def run(settings: Settings, log_dir: Path, initial_sources: Optional[List[Path]] = None,
        previous_exit: Optional[str] = None) -> None:
    root = tk.Tk()
    configure_fonts(root)
    MainWindow(root, settings, log_dir, initial_sources, previous_exit)
    root.mainloop()
