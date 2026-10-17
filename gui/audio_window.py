"""音声の加工の画面（音量・ノイズゲート・無音を詰める・フェード・切り取り・分割・結合・左右）。

    1. 音声（ファイル・フォルダ。ドラッグ＆ドロップも可。フォルダは中身を調べる。結合の順は ↑↓ で並べ替え）
    2. 加工（チェックしたものを、決まった順にかける）と、試しに聴く（元の音と聴き比べる）
    3. 保存の形式（元と同じ・M4A・MP3・WAV）
    4. 保存先（元のファイルは変えず、「名前_加工」などで保存）
"""

from __future__ import annotations

import logging
import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Dict, List, Optional, Tuple

from config import APP_NAME
from core.audio import batch, boost, effects as fx, mf
from core.diagnostics import CATALOG, write_why_sheet
from core.models import ERROR
from gui.print_window import StrengthControl
from gui.progress import format_duration, make_stages
from gui.progress_panel import ProgressPanel
from gui.win_dnd import FileDropTarget
from utils import event_log
from utils.file_utils import Cancelled, describe_error, open_file, open_in_explorer
from utils.logging_utils import current_log_dir, run_context

try:
    import winsound  # Windows の標準ライブラリ（WAV を鳴らす）
except ImportError:  # Windows 以外
    winsound = None

logger = logging.getLogger(__name__)

PAD = 10
TITLE = "音声の加工"
NO_SOURCE = "音声ファイルまたはフォルダを選んでください（ドラッグ＆ドロップもできます。フォルダは中身を調べます）"
FORMAT_NOTES = {
    boost.SAME: "WAV・FLAC は WAV に、MP3 は MP3 に、M4A・AAC・WMA・3GP は M4A にします。",
    boost.M4A: "iPhone・Android で再生しやすい形式です（128kbps）。",
    boost.MP3: "多くの機器で再生できる形式です（128kbps）。",
    boost.WAV: "音を劣化させない形式です。ファイルは大きくなります。",
}


def _clock(seconds: float) -> str:
    seconds = int(round(seconds))
    if seconds >= 3600:
        return f"{seconds // 3600}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"
    return f"{seconds // 60}:{seconds % 60:02d}"


class AudioWindow(tk.Toplevel):
    def __init__(self, parent: tk.Misc, initial: Optional[List[Path]] = None):
        super().__init__(parent)
        self.title(TITLE)
        self.geometry("1180x980")
        self.minsize(1080, 900)
        self.transient(parent)

        self.sources: List[Path] = []
        self.collection: Optional[batch.Collection] = None
        self.result: Optional[batch.BatchResult] = None
        self.finished = False
        self.worker: Optional[threading.Thread] = None
        self.worker_kind = ""
        self.cancel_event = threading.Event()
        self.recollect = False
        self.events: "queue.Queue[tuple]" = queue.Queue()
        self.by_item: Dict[str, batch.AudioItem] = {}
        # 試しに聴く音（いま選んでいる音声・強さの 1 つだけ。ファイルは毎回同じ名前に作り直す）
        self.preview: Optional[fx.Preview] = None
        self.preview_key: Optional[Tuple[str, str]] = None
        self.play_after: Optional[str] = None  # 試聴を作り終えたら鳴らすもの（"original" / "boosted"）

        self.var_summary = tk.StringVar(value=NO_SOURCE)
        self.var_recursive = tk.BooleanVar(value=True)
        self.var_level = tk.IntVar(value=boost.DEFAULT_LEVEL)
        self.var_volume = tk.StringVar(value=fx.VOL_BOOST)
        self.var_gain = tk.StringVar(value="+6")
        self.var_gate = tk.BooleanVar(value=False)
        self.var_gate_db = tk.StringVar(value=dict(fx.GATE_CHOICES)[-20.0])
        self.var_trim_on = tk.BooleanVar(value=False)
        self.var_trim = tk.StringVar(value=fx.TRIM_CHOICES[0][1])
        self.var_fade = tk.BooleanVar(value=False)
        self.var_fade_in = tk.StringVar(value="2")
        self.var_fade_out = tk.StringVar(value="2")
        self.var_cut = tk.BooleanVar(value=False)
        self.var_cut_start = tk.StringVar(value="")
        self.var_cut_end = tk.StringVar(value="")
        self.var_split = tk.BooleanVar(value=False)
        self.var_split_minutes = tk.StringVar(value="10")
        self.var_join = tk.BooleanVar(value=False)
        self.var_channels = tk.StringVar(value=fx.CHANNEL_CHOICES[0][1])
        self.var_effects = tk.StringVar(value="")
        self.var_quiet = tk.StringVar(value="")  # 無音とみなす大きさ（空なら自動）
        self.wave_window = None
        self.var_format = tk.StringVar(value=boost.SAME)
        self.var_format_note = tk.StringVar(value=FORMAT_NOTES[boost.SAME])
        self.var_preview = tk.StringVar(value="")
        self.var_output = tk.StringVar()
        self.custom_output: Optional[Path] = None
        self.var_status = tk.StringVar(value="")

        self._build()
        self._refresh_output()
        self._on_effects_changed()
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
        outer.rowconfigure(0, weight=1)

        # 1. 音声
        box = ttk.LabelFrame(outer, text=" 1. 加工する音声（ファイル・フォルダ） ", padding=PAD)
        box.grid(row=0, column=0, sticky="nsew")
        box.columnconfigure(0, weight=1)
        box.rowconfigure(3, weight=1)
        buttons = ttk.Frame(box)
        buttons.grid(row=0, column=0, sticky="ew")
        self.btn_files = ttk.Button(buttons, text="音声を選択（複数可）", command=self._choose_files)
        self.btn_folder = ttk.Button(buttons, text="フォルダを選択", command=self._choose_folder)
        self.btn_clear = ttk.Button(buttons, text="クリア", command=self._clear)
        self.chk_recursive = ttk.Checkbutton(buttons, text="サブフォルダも含める", variable=self.var_recursive,
                                             command=self._recollect)
        self.btn_files.pack(side="left")
        self.btn_folder.pack(side="left", padx=(6, 0))
        self.btn_clear.pack(side="left", padx=(6, 0))
        self.chk_recursive.pack(side="left", padx=(16, 0))
        self.btn_issues = ttk.Button(buttons, text="対象外・エラーの一覧", command=self._show_issues)
        self.btn_issues.pack(side="right")
        ttk.Label(box, textvariable=self.var_summary, wraplength=1000, justify="left").grid(
            row=1, column=0, sticky="w", pady=(6, 0))
        self.drop_hint = ttk.Label(box, text="エクスプローラーから音声やフォルダを、この画面へドラッグ＆ドロップできます"
                                             "（複数まとめて可）。", style="Sub.TLabel")
        frame = ttk.Frame(box)
        frame.grid(row=3, column=0, sticky="nsew", pady=(6, 0))
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        columns = ("name", "format", "length", "detail", "folder")
        self.tree = ttk.Treeview(frame, columns=columns, show="headings", height=4, selectmode="browse")
        for col, head, width, stretch in (("name", "ファイル", 260, False), ("format", "形式", 60, False),
                                          ("length", "長さ", 80, False), ("detail", "周波数・チャンネル", 150, False),
                                          ("folder", "フォルダ", 380, True)):
            self.tree.heading(col, text=head)
            self.tree.column(col, width=width, stretch=stretch, anchor="w")
        scroll = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._on_selected())
        order = ttk.Frame(frame)
        order.grid(row=0, column=2, sticky="n", padx=(6, 0))
        self.btn_up = ttk.Button(order, text="↑", width=3, command=lambda: self._move(-1))
        self.btn_down = ttk.Button(order, text="↓", width=3, command=lambda: self._move(1))
        self.btn_up.pack()
        self.btn_down.pack(pady=(4, 0))
        ttk.Label(order, text="順番", style="Sub.TLabel").pack(pady=(4, 0))

        # 2. 加工
        how = ttk.LabelFrame(outer, text=" 2. 加工（チェックしたものを、上から順にかけます） ", padding=PAD)
        how.grid(row=1, column=0, sticky="ew", pady=(PAD, 0))
        how.columnconfigure(1, weight=1)
        self.effect_widgets: List[tk.Widget] = []
        row = 0

        def line(label: str, widget: tk.Widget = None) -> ttk.Frame:
            nonlocal row
            if widget is None:
                ttk.Label(how, text=label).grid(row=row, column=0, sticky="nw", pady=(4, 0), padx=(0, 8))
            else:
                widget.grid(row=row, column=0, sticky="nw", pady=(4, 0), padx=(0, 8))
            body = ttk.Frame(how)
            body.grid(row=row, column=1, sticky="w", pady=(4, 0))
            row += 1
            return body

        def check(text: str, variable: tk.BooleanVar) -> ttk.Checkbutton:
            widget = ttk.Checkbutton(how, text=text, variable=variable, command=self._on_effects_changed)
            self.effect_widgets.append(widget)
            return widget

        def entry(parent, variable, width=7) -> ttk.Entry:
            widget = ttk.Entry(parent, textvariable=variable, width=width, justify="right")
            widget.bind("<KeyRelease>", lambda e: self._on_effects_changed())
            self.effect_widgets.append(widget)
            return widget

        def combo(parent, variable, values, width) -> ttk.Combobox:
            widget = ttk.Combobox(parent, textvariable=variable, values=values, state="readonly", width=width)
            widget.bind("<<ComboboxSelected>>", lambda e: self._on_effects_changed())
            self.effect_widgets.append(widget)
            return widget

        def inline_check(parent, text: str, variable: tk.BooleanVar) -> ttk.Checkbutton:
            widget = ttk.Checkbutton(parent, text=text, variable=variable, command=self._on_effects_changed)
            self.effect_widgets.append(widget)
            return widget

        body = line("", check("結合", self.var_join))
        ttk.Label(body, text="一覧の音声を上から順に 1 つにつなぐ（並べ替えは右の ↑↓）").pack(side="left")
        ttk.Label(body, text="左右").pack(side="left", padx=(28, 6))
        combo(body, self.var_channels, [label for _, label in fx.CHANNEL_CHOICES], 28).pack(side="left")
        body = line("", check("切り取り", self.var_cut))
        entry(body, self.var_cut_start, 9).pack(side="left")
        ttk.Label(body, text="から").pack(side="left", padx=(4, 8))
        entry(body, self.var_cut_end, 9).pack(side="left")
        ttk.Label(body, text="まで（「12:30」「1:02:03」の形。空なら最初から・最後まで）", style="Sub.TLabel").pack(
            side="left", padx=(4, 0))
        body = line("", check("無音を詰める", self.var_trim_on))
        combo(body, self.var_trim, [label for _, label in fx.TRIM_CHOICES], 36).pack(side="left")
        inline_check(body, "ノイズゲート", self.var_gate).pack(side="left", padx=(16, 4))
        combo(body, self.var_gate_db, [label for _, label in fx.GATE_CHOICES], 17).pack(side="left")
        ttk.Label(body, text="無音とみなす大きさ").pack(side="left", padx=(16, 4))
        entry(body, self.var_quiet, 5).pack(side="left")
        ttk.Label(body, text="dB（空＝自動）", style="Sub.TLabel").pack(side="left", padx=(4, 0))
        body = line("音量")
        for key, label in fx.VOLUME_CHOICES:
            radio = ttk.Radiobutton(body, text=label, value=key, variable=self.var_volume,
                                    command=self._on_effects_changed)
            radio.pack(side="left", padx=(0, 8))
            self.effect_widgets.append(radio)
            if key == fx.VOL_BOOST:
                self.strength = StrengthControl(body, self.var_level, on_change=self._on_effects_changed)
                self.strength.pack(side="left", padx=(0, 16))
            elif key == fx.VOL_GAIN:
                self.gain_entry = entry(body, self.var_gain, 6)
                self.gain_entry.pack(side="left")
                ttk.Label(body, text="dB").pack(side="left", padx=(4, 0))
        body = line("", check("フェード", self.var_fade))
        ttk.Label(body, text="始め").pack(side="left")
        entry(body, self.var_fade_in, 5).pack(side="left", padx=(4, 0))
        ttk.Label(body, text="秒・終わり").pack(side="left", padx=(4, 0))
        entry(body, self.var_fade_out, 5).pack(side="left", padx=(4, 0))
        ttk.Label(body, text="秒").pack(side="left", padx=(4, 0))
        inline_check(body, "分割：", self.var_split).pack(side="left", padx=(28, 4))
        entry(body, self.var_split_minutes, 5).pack(side="left")
        ttk.Label(body, text="分ごとに分ける（名前_01・名前_02 …）").pack(side="left", padx=(4, 0))
        ttk.Label(how, text="「小さい声を聞きやすく」は話し声を聞きやすい大きさまで上げ、声の大小をそろえます（雑音は話し声より上げない）。"
                            "上げた所は -1 dB を超えないよう抑えます（割れない）。",
                  style="Sub.TLabel", wraplength=1080, justify="left").grid(row=row, column=0, columnspan=2, sticky="w",
                                                                            pady=(6, 0))
        row += 1
        ttk.Label(how, textvariable=self.var_effects, style="Value.TLabel", wraplength=1080, justify="left").grid(
            row=row, column=0, columnspan=2, sticky="w", pady=(4, 0))
        row += 1
        listen = ttk.Frame(how)
        listen.grid(row=row, column=0, columnspan=2, sticky="w", pady=(8, 0))
        self.btn_play_original = ttk.Button(listen, text="▶ 元の音を聴く", command=lambda: self._play("original"))
        self.btn_play_boosted = ttk.Button(listen, text="▶ 加工した音を聴く", command=lambda: self._play("boosted"))
        self.btn_stop = ttk.Button(listen, text="■ 止める", command=self._stop_sound)
        self.btn_play_original.pack(side="left")
        self.btn_play_boosted.pack(side="left", padx=(6, 0))
        self.btn_stop.pack(side="left", padx=(6, 0))
        self.btn_wave = ttk.Button(listen, text="📈 波形を見る（編集前・編集後）", command=self._open_wave)
        self.btn_wave.pack(side="left", padx=(16, 0))
        ttk.Label(listen, textvariable=self.var_preview, style="Sub.TLabel", wraplength=520, justify="left").pack(
            side="left", padx=(12, 0))

        # 3. 形式
        pair = ttk.Frame(outer)  # 形式と保存先は横に並べる（縦の場所を空ける）
        pair.grid(row=2, column=0, sticky="ew", pady=(PAD, 0))
        pair.columnconfigure(1, weight=1)
        fmt = ttk.LabelFrame(pair, text=" 3. 保存の形式 ", padding=PAD)
        fmt.grid(row=0, column=0, sticky="nsew")
        row = ttk.Frame(fmt)
        row.pack(anchor="w")
        for key, label in boost.OUTPUT_CHOICES:
            ttk.Radiobutton(row, text=label, value=key, variable=self.var_format,
                            command=self._on_format_changed).pack(side="left", padx=(0, 12))
        ttk.Label(fmt, textvariable=self.var_format_note, style="Sub.TLabel", wraplength=380, justify="left").pack(
            anchor="w", pady=(4, 0))

        # 4. 保存先
        out = ttk.LabelFrame(pair, text=" 4. 保存先 ", padding=PAD)
        out.grid(row=0, column=1, sticky="nsew", padx=(PAD, 0))
        out.columnconfigure(0, weight=1)
        ttk.Entry(out, textvariable=self.var_output, state="readonly").grid(row=0, column=0, sticky="ew")
        ttk.Button(out, text="変更", command=self._choose_output).grid(row=0, column=1, padx=(6, 0))
        ttk.Button(out, text="既定に戻す", command=self._reset_output).grid(row=0, column=2, padx=(6, 0))
        ttk.Label(out, text=f"元のファイルは変えず「名前{fx.SUFFIX}」（音量アップだけなら「名前{boost.SUFFIX}」）で保存"
                            "（上書きしません）。フォルダは元の構成のまま保存します。曲名などの情報は入りません。",
                  style="Sub.TLabel", wraplength=640, justify="left").grid(
            row=1, column=0, columnspan=3, sticky="w", pady=(4, 0))

        # 進み具合とボタン
        bottom = ttk.Frame(outer)
        bottom.grid(row=3, column=0, sticky="ew", pady=(PAD, 0))
        bottom.columnconfigure(0, weight=1)
        self.panel = ProgressPanel(bottom, status_var=self.var_status, wraplength=1000)
        self.panel.grid(row=0, column=0, sticky="ew")
        actions = ttk.Frame(bottom)
        actions.grid(row=1, column=0, sticky="e", pady=(PAD, 0))
        self.btn_open = ttk.Button(actions, text="保存先を開く", command=self._open_output, state="disabled")
        self.btn_cancel = ttk.Button(actions, text="中止", command=self._cancel, state="disabled")
        self.btn_start = ttk.Button(actions, text="加工して保存", style="Start.TButton", command=self._start)
        self.btn_open.pack(side="left")
        self.btn_cancel.pack(side="left", padx=(8, 0))
        self.btn_start.pack(side="left", padx=(8, 0))
        ttk.Button(actions, text="閉じる", command=self._close).pack(side="left", padx=(8, 0))
        self._update_buttons()

    # ================================================================ 音声の指定
    def _enable_drop(self) -> None:
        if self.drop_target.enable():
            self.drop_hint.grid(row=2, column=0, sticky="w", pady=(4, 0))

    def _choose_files(self) -> None:
        patterns = " ".join(f"*{e} *{e.upper()}" for e in sorted(boost.INPUT_EXTENSIONS))
        paths = filedialog.askopenfilenames(parent=self, title="加工する音声を選択",
                                            filetypes=[("音声", patterns), ("すべてのファイル", "*.*")])
        if paths:
            self._add_sources([Path(p) for p in paths], "ファイル選択")

    def _choose_folder(self) -> None:
        path = filedialog.askdirectory(parent=self, title="加工する音声のフォルダを選択", mustexist=True)
        if path:
            self._add_sources([Path(path)], "フォルダ選択")

    def _add_sources(self, paths: List[Path], how: str) -> None:
        if self._busy() and self.worker_kind == "audio":
            self.bell()
            messagebox.showinfo(APP_NAME, "加工している最中のため受け付けませんでした。終わってから、もう一度指定してください。",
                                parent=self)
            return
        if self.finished:
            self.sources = []
            self.finished = False
        known = {str(p) for p in self.sources}
        for p in paths:
            if str(p) not in known:
                self.sources.append(p)
                known.add(str(p))
        logger.info("加工する音声を指定（%s）: %d 件", how, len(paths),
                    extra={"event": {"type": "audio_sources", "how": how, "paths": [str(p) for p in paths]}})
        self._recollect()

    def _clear(self) -> None:
        if self._busy():
            return
        self._stop_sound()
        self.sources = []
        self.collection = None
        self.result = None
        self.finished = False
        self.tree.delete(*self.tree.get_children())
        self.by_item = {}
        self.var_summary.set(NO_SOURCE)
        self.var_preview.set("")
        self.panel.reset()
        self.btn_open.configure(state="disabled")
        self._refresh_output()
        self._update_buttons()

    def _recollect(self) -> None:
        if not self.sources:
            return
        if self._busy():
            if self.worker_kind == "collect":
                self.recollect = True
                self.cancel_event.set()
            return
        sources, recursive = list(self.sources), self.var_recursive.get()
        self.var_summary.set(f"{len(sources):,}件を調べています…")
        self.panel.begin(None, "音声を探しています…")
        self._run("collect", lambda cancel, progress, run_id: batch.collect_audio(sources, recursive, cancel, progress))

    def _on_collected(self, collection: batch.Collection) -> None:
        if self.recollect:
            self.recollect = False
            self._recollect()
            return
        self.collection = collection
        self.result = None
        self.panel.end(f"音声を探し終わりました：{len(collection.items):,}件（合計 {_clock(collection.seconds)}）。"
                       + ("加工と形式を選んで「加工して保存」を押してください。" if collection.items else ""))
        self.tree.delete(*self.tree.get_children())
        self.by_item = {}
        for item in collection.items:
            info = item.info
            ch = {1: "モノラル", 2: "ステレオ"}.get(info.channels, f"{info.channels}ch")
            iid = self.tree.insert("", "end", values=(info.path.name, info.format_name, _clock(info.seconds),
                                                      f"{info.rate / 1000:g} kHz・{ch}", str(info.path.parent)))
            self.by_item[iid] = item
        notes = []
        if collection.skipped:
            notes.append(f"音声以外 {collection.skipped:,}件は対象外")
        problems = sum(1 for i in collection.issues if i.level != "対象外")
        if problems:
            notes.append(f"確認が必要 {problems:,}件（「対象外・エラーの一覧」で確認）")
        self.var_summary.set(f"加工する音声：{len(collection.items):,}件・合計 {_clock(collection.seconds)}"
                             + ("／" + "／".join(notes) if notes else ""))
        children = self.tree.get_children()
        if children:
            self.tree.selection_set(children[0])
        self._refresh_output()
        self._on_effects_changed()

    def _selected(self) -> Optional[batch.AudioItem]:
        selection = self.tree.selection()
        return self.by_item.get(selection[0]) if selection else None

    def _on_selected(self) -> None:
        self._stop_sound()
        self._show_preview_text()
        self._update_buttons()
        if not self.var_join.get():
            self._refresh_wave()

    # ================================================================ 加工の設定
    def _effects(self) -> fx.Effects:
        """画面の選択から加工の設定を作る（入力がおかしければ ValueError）。"""
        def number(text: str, what: str) -> float:
            try:
                return float(text.strip().replace("＋", "+").replace("－", "-").replace("−", "-"))
            except ValueError:
                raise ValueError(f"{what}は数字で入力してください（{text}）") from None

        effects = fx.Effects(volume=self.var_volume.get(), level=self.var_level.get(), output=self.var_format.get(),
                             channels=next(k for k, v in fx.CHANNEL_CHOICES if v == self.var_channels.get()),
                             join=self.var_join.get())
        if effects.volume == fx.VOL_GAIN:
            effects.gain_db = number(self.var_gain.get(), "音量（dB）")
        if self.var_gate.get():
            effects.gate = True
            effects.gate_db = next(k for k, v in fx.GATE_CHOICES if v == self.var_gate_db.get())
        if self.var_trim_on.get():
            effects.trim = next(k for k, v in fx.TRIM_CHOICES if v == self.var_trim.get())
        if self.var_fade.get():
            effects.fade_in = number(self.var_fade_in.get() or "0", "フェードの秒数")
            effects.fade_out = number(self.var_fade_out.get() or "0", "フェードの秒数")
        if self.var_cut.get():
            effects.cut_start = fx.parse_time(self.var_cut_start.get())
            effects.cut_end = fx.parse_time(self.var_cut_end.get())
            if not effects.cutting:
                raise ValueError("切り取りの始まりか終わりを入力してください")
        if self.var_split.get():
            effects.split_minutes = number(self.var_split_minutes.get(), "分割の長さ（分）")
        if self.var_quiet.get().strip():
            effects.quiet_db = number(self.var_quiet.get(), "無音とみなす大きさ（dB）")
        effects.validate()
        return effects

    def _on_effects_changed(self) -> None:
        self._stop_sound()
        self.strength.set_enabled(self.var_volume.get() == fx.VOL_BOOST)
        self.gain_entry.configure(state="normal" if self.var_volume.get() == fx.VOL_GAIN else "disabled")
        try:
            effects = self._effects()
            text = f"かける加工：{effects.describe()}"
            if effects.join and self._count() > 1:
                text += f"（{self._count():,}件を 1 つに）"
        except ValueError as exc:
            text = f"⚠ {exc}"
        self.var_effects.set(text)
        self._show_preview_text()
        self._update_buttons()
        self._refresh_wave()

    # ================================================================ 波形（gui/waveform_window.py）
    def _open_wave(self) -> None:
        from gui.waveform_window import WaveformWindow

        if self.wave_window is not None:
            try:
                if self.wave_window.winfo_exists():
                    self.wave_window.deiconify()
                    self.wave_window.lift()
                    self.wave_window.refresh()
                    return
            except tk.TclError:
                pass
        event_log.operation("波形を見る", screen=event_log.SCREEN_AUDIO)
        self.wave_window = WaveformWindow(self)

    def _refresh_wave(self) -> None:
        if self.wave_window is not None:
            try:
                if self.wave_window.winfo_exists():
                    self.wave_window.refresh()
                    return
            except tk.TclError:
                pass
            self.wave_window = None

    def wave_items(self) -> List[boost.AudioInfo]:
        """波形に出す音声（結合なら一覧の全部、そうでなければ選んでいる 1 件）。"""
        if self.collection is None or not self.collection.items:
            return []
        if self.var_join.get():
            return [item.info for item in self.collection.items]
        item = self._selected()
        return [item.info] if item is not None else []

    def set_cut_range(self, start: float, end: float) -> None:
        """波形で選んだ範囲を、切り取りにする。"""
        self.var_cut.set(True)
        self.var_cut_start.set(fx.format_time(start))
        self.var_cut_end.set(fx.format_time(end))
        self._on_effects_changed()

    def set_quiet_db(self, value: Optional[float]) -> None:
        """波形で動かした「無音とみなす大きさ」を使う（None は自動に戻す）。"""
        self.var_quiet.set("" if value is None else f"{value:.0f}")
        self._on_effects_changed()

    def _move(self, delta: int) -> None:
        """一覧の並び（結合の順）を入れ替える。"""
        selection = self.tree.selection()
        if not selection or self.collection is None or self._busy():
            return
        iid = selection[0]
        index = self.tree.index(iid)
        target = index + delta
        if not 0 <= target < len(self.collection.items):
            return
        items = self.collection.items
        items[index], items[target] = items[target], items[index]
        self.tree.move(iid, "", target)
        self.tree.see(iid)
        if self.var_join.get():
            self._refresh_wave()

    def _on_format_changed(self) -> None:
        key = self.var_format.get()
        note = FORMAT_NOTES.get(key, "")
        if key in (boost.M4A, boost.MP3) or key == boost.SAME:
            if not mf.is_available():
                note += "\nこの環境（Windows 以外）では WAV で保存します。"
            elif key == boost.M4A:
                note += "\nM4A にできない周波数（44.1kHz・48kHz 以外）の WAV は、WAV で保存します。"
        self.var_format_note.set(note)

    def _show_preview_text(self) -> None:
        item = self._selected()
        if winsound is None:
            self.var_preview.set("試しに聴くのは Windows だけです。")
            return
        if item is None:
            self.var_preview.set("")
            return
        preview = self._current_preview(item)
        if preview is None:
            self.var_preview.set("最初の 3 分から声のある 15 秒を選んで、音量・ノイズゲート・左右の効き具合を聴き比べられます"
                                 "（切り取り・無音を詰める・フェード・分割・結合は、保存した結果で確かめてください）。")
        else:
            self.var_preview.set(f"{_clock(preview.start)}〜{_clock(preview.start + preview.seconds)} の 15 秒："
                                 f"話し声 {preview.before_db:.0f} dB → {preview.after_db:.0f} dB")

    def _play(self, which: str) -> None:
        item = self._selected()
        if item is None or winsound is None or self._busy():
            return
        try:
            effects = self._effects()
        except ValueError as exc:
            messagebox.showwarning(APP_NAME, str(exc), parent=self)
            return
        preview = self._current_preview(item)
        if preview is None:
            self._stop_sound()  # 鳴っている試聴のファイルを作り直すので、先に止める
            self.play_after = which
            self.preview_key = self._preview_key(item)
            self.panel.begin(None, "試しに聴く音を作っています…")
            info = item.info
            self._run("preview", lambda cancel, progress, run_id: fx.make_preview(
                info, effects, cancel=cancel, step=lambda part, text: progress("preview", part, 1, text)))
            return
        self._sound(preview.original if which == "original" else preview.boosted)

    def _preview_key(self, item: batch.AudioItem) -> Tuple[str, str]:
        try:
            return str(item.path), repr(self._effects().for_preview())
        except ValueError:
            return str(item.path), ""

    def _current_preview(self, item: batch.AudioItem) -> Optional[fx.Preview]:
        if self.preview is not None and self.preview_key == self._preview_key(item):
            return self.preview
        return None

    def _sound(self, path: Path) -> None:
        try:
            winsound.PlaySound(str(path), winsound.SND_FILENAME | winsound.SND_ASYNC)
        except RuntimeError as exc:
            messagebox.showerror(APP_NAME, f"音を鳴らせませんでした。\n{exc}", parent=self)

    def _stop_sound(self) -> None:
        if winsound is not None:
            try:
                winsound.PlaySound(None, 0)
            except RuntimeError:
                pass

    def _on_preview(self, preview: fx.Preview) -> None:
        self.panel.end("試しに聴く音を作りました。")
        self.preview = preview  # preview_key は作り始めたときに決めてある
        self._show_preview_text()
        which, self.play_after = self.play_after, None
        if which:
            self._sound(preview.original if which == "original" else preview.boosted)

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
            self.var_output.set("（元の音声と同じフォルダ）")

    def _choose_output(self) -> None:
        path = filedialog.askdirectory(parent=self, title="保存先フォルダを選択")
        if path:
            self.custom_output = Path(path)
            self._refresh_output()

    def _reset_output(self) -> None:
        self.custom_output = None
        self._refresh_output()

    # ================================================================ 実行
    def _busy(self) -> bool:
        return self.worker is not None and self.worker.is_alive()

    def _count(self) -> int:
        return len(self.collection.items) if self.collection else 0

    def _update_buttons(self) -> None:
        busy = self._busy()
        valid = not self.var_effects.get().startswith("⚠")
        self.btn_start.configure(state="normal" if self._count() and not busy and valid else "disabled")
        for widget in (self.btn_up, self.btn_down):
            widget.configure(state="normal" if self._count() > 1 and not busy else "disabled")
        self.btn_cancel.configure(state="normal" if busy else "disabled")
        for widget in (self.btn_files, self.btn_folder, self.btn_clear, self.chk_recursive):
            widget.configure(state="disabled" if busy and self.worker_kind == "audio" else "normal")
        self.btn_wave.configure(state="normal" if self._count() else "disabled")
        can_play = winsound is not None and self._selected() is not None and not busy
        for widget in (self.btn_play_original, self.btn_play_boosted):
            widget.configure(state="normal" if can_play else "disabled")
        self.btn_stop.configure(state="normal" if winsound is not None else "disabled")
        self.btn_issues.configure(state="normal" if self._all_issues() else "disabled")

    def _all_issues(self):
        issues = list(self.collection.issues) if self.collection else []
        if self.result is not None:
            issues += self.result.issues
        return issues

    def _run(self, kind: str, func) -> None:
        event_log.operation({"collect": "音声を集める", "audio": "加工を始める", "preview": "試しに聴く"}.get(kind, kind),
                            screen=event_log.SCREEN_AUDIO)
        self.cancel_event = threading.Event()
        cancel, events = self.cancel_event, self.events
        self.worker_kind = kind

        def progress(stage: str, current: float, total: float, message: str) -> None:
            events.put(("progress", stage, current, total, message))

        def work() -> None:
            with run_context({"collect": "audio-collect", "preview": "audio-preview"}.get(kind, "audio")) as run_id:
                try:
                    events.put(("done", kind, func(cancel, progress, run_id)))
                except Cancelled:
                    events.put(("cancelled", kind))
                except Exception as exc:
                    from core.diagnostics import record_failure

                    stage = {"collect": batch.STAGE_COLLECT, "preview": "試しに聴く"}.get(kind, batch.STAGE)
                    events.put(("failed", kind, record_failure(logger, "", stage, exc,
                                                               symptom="音声の加工全体が止まりました"
                                                               if kind == "audio" else "")))

        self.worker = threading.Thread(target=work, name=f"photo-cleaner-audio-{kind}", daemon=True)
        self.worker.start()
        self._update_buttons()

    def _start(self) -> None:
        if self.collection is None or not self.collection.items or self._busy():
            return
        try:
            effects = self._effects()
        except ValueError as exc:
            messagebox.showwarning(APP_NAME, str(exc), parent=self)
            return
        self._stop_sound()
        items = list(self.collection.items)
        output_dir = self.custom_output or self._default_output()
        if len(items) > 1 or effects.join:
            where = str(output_dir) if output_dir else "それぞれ元の音声と同じフォルダ"
            what = f"{len(items):,}件を 1 つにつなぎます" if effects.join and len(items) > 1 else \
                f"{len(items):,}件（合計 {_clock(self.collection.seconds)}）を加工します"
            if not messagebox.askyesno(APP_NAME, f"{what}。\n\n加工：{effects.describe()}\n保存先：{where}\n"
                                                 "元のファイルは変更しません。よろしいですか？", parent=self):
                return
        report_dir = current_log_dir()
        self.panel.begin(make_stages([("audio", "音声の加工", 1)]), "加工しています…")
        self._run("audio", lambda cancel, progress, run_id: batch.process_many(
            items, effects, output_dir, cancel, progress, report_dir, run_id))

    def _cancel(self) -> None:
        if self._busy():
            logger.info("音声の加工の中止ボタンが押されました（%s）", self.worker_kind)
            event_log.operation("中止を押した", screen=event_log.SCREEN_AUDIO)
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
                        continue
                    if stage == "collect":
                        self.panel.update(stage, current, total, message)
                    elif stage == "preview":
                        self.var_status.set(message)
                    else:
                        self.panel.update(stage, current, total, message)
                elif kind == "done":
                    self.worker = None
                    if event[1] == "collect":
                        self._on_collected(event[2])
                    elif event[1] == "preview":
                        self._on_preview(event[2])
                    else:
                        self._on_boosted(event[2])
                    self._update_buttons()
                elif kind == "cancelled":
                    self.worker = None
                    self.play_after = None
                    if event[1] == "collect" and self.recollect:
                        self.recollect = False
                        self._recollect()
                    else:
                        self.panel.end("中止しました。", completed=False)
                    self._update_buttons()
                elif kind == "failed":
                    self.worker = None
                    self.play_after = None
                    issue = event[2]
                    self.panel.end(f"止まりました：[{issue.code}] {issue.message}", completed=False)
                    self._update_buttons()
                    messagebox.showerror(APP_NAME, f"[{issue.code}] {issue.message}\n\n{issue.number_text}\n"
                                                   f"実行ID：{issue.run_id}", parent=self)
                elif kind == "drop":
                    paths = [Path(p) for p in event[1] if p]
                    if paths:
                        self._add_sources(paths, "ドラッグ＆ドロップ")
        except queue.Empty:
            pass
        except tk.TclError:
            return
        try:
            self.after(100, self._poll)
        except tk.TclError:
            pass

    def _on_boosted(self, result: batch.BatchResult) -> None:
        self.result = result
        self.finished = True
        self.panel.end(completed=not result.cancelled)
        self.panel.var_time.set(f"かかった時間 {format_duration(result.seconds)}")
        outputs, errors = result.results, result.error_count
        self.btn_open.configure(state="normal" if outputs else "disabled")
        if result.jobs == 1 and outputs and not errors:
            r = outputs[0]
            notes = sorted({n for o in outputs for n in o.notes})
            where = str(r.output) if len(outputs) == 1 else f"{r.output.parent}（{len(outputs):,}個に分けました：" \
                f"{outputs[0].output.name} 〜 {outputs[-1].output.name}）"
            length = sum(o.seconds for o in outputs)
            text = f"保存しました：{where}\n{r.effects}・長さ {_clock(length)}"
            if r.effects and ("聞きやすく" in r.effects or "音量" in r.effects or "ノーマライズ" in r.effects):
                text += f"・話し声の大きさ {r.before_db:.0f} dB → {r.after_db:.0f} dB"
            if notes:
                text += "（" + "・".join(notes) + "）"
            self.var_status.set(text)
        else:
            head = "中止しました" if result.cancelled else "加工が終わりました"
            text = f"{head}：{result.jobs:,}件中 {result.done_jobs:,}件を保存（ファイル {len(outputs):,}個）"
            if errors:
                text += f"／エラー {errors:,}件（「対象外・エラーの一覧」と、なぜなぜ分析シートで確認できます）"
            if result.report_path:
                text += f"\n結果の一覧：{result.report_path}"
            self.var_status.set(text)
        self.var_status.set(self.var_status.get() + "\n同じ音声を別の加工・形式でも保存できます。新しく指定すると、選び直しになります。")
        if errors and result.jobs == 1:
            issue = next(i for i in result.issues if i.level == ERROR)
            title = CATALOG.get(issue.code, ("",))[0]
            whys = "\n".join(f"なぜ{n}：{w}" for n, w in enumerate(issue.whys[:3], start=1))
            messagebox.showerror(APP_NAME, f"加工できませんでした。\n\n[{issue.code}] {title}\n{whys}\n\n"
                                           f"対処：{issue.remedy}\n\n{issue.number_text}\n実行ID：{issue.run_id}",
                                 parent=self)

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

    # ================================================================ メニューから使う
    def add_paths(self, paths: List[Path], how: str) -> None:
        self._add_sources(paths, how)

    def is_working(self) -> bool:
        return self._busy() and self.worker_kind == "audio"

    def stop_work(self) -> None:
        self.cancel_event.set()

    def _close(self) -> None:
        if self._busy() and self.worker_kind == "audio":
            if not messagebox.askyesno(APP_NAME, "加工している最中です。中止して閉じますか？", parent=self):
                return
        self.cancel_event.set()
        self._stop_sound()
        if self.wave_window is not None:
            try:
                self.wave_window.close()
            except tk.TclError:
                pass
        if self.preview is not None:
            for path in (self.preview.original, self.preview.boosted):
                try:
                    path.unlink()
                except OSError:
                    pass
        self.drop_target.disable()
        self.destroy()
