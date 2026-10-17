"""波形（編集前・編集後）を見ながら、音声の加工を調節する窓。

    編集前  … 元の音（左右の変換はしたあと）。削る所（切り取り・無音を詰める）は赤く塗る。
              「無音とみなす大きさ」の線（オレンジの点線）は、上下にドラッグして動かせる。
              倍率の線（紫）は、かたまりごとに掛ける倍率（真ん中が 0 dB、上下の端が ±40 dB）。
              波形の上を左右にドラッグすると範囲を選べ、「選んだ範囲を切り取りにする」で切り取りに使える。
    編集後  … 加工した結果（削った所は詰めて短くなる）。赤い点線は -1 dB（これを超えないよう抑える）。
              緑の線は分割の位置。
    薄い色はいちばん大きい値、濃い色は音の大きさ（2 乗の平均）。

    再生    … 波形をクリックすると、その位置に青い縦線（再生位置）を置く。「▶ 編集前をここから」「▶ 編集後をここから」
              で、そこから決めた長さを鳴らす（ダブルクリックでもすぐ鳴らす）。鳴っている間は、再生位置の線が動く。
              編集後は、削る所を飛ばし、倍率を掛けた音（保存のときと同じ計算）。再生は Windows だけ（winsound）。

音声の加工の画面で加工を変えると、編集後をすぐに描き直す（音を書き出し直さず、計画だけ作り直すので速い）。
"""

from __future__ import annotations

import logging
import os
import queue
import tempfile
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import ttk
from typing import List, Optional, Tuple

from core.audio import effects as fx
from core.audio import waveform as wf
from utils.file_utils import Cancelled, describe_error

try:
    import winsound  # Windows の標準ライブラリ（WAV を鳴らす）
except ImportError:  # Windows 以外
    winsound = None

logger = logging.getLogger(__name__)

PAD = 10
CANVAS_HEIGHT = 220
RULER = 18  # 目盛りの高さ
BEFORE_PEAK, BEFORE_RMS = "#a9c1dc", "#2f639b"
AFTER_PEAK, AFTER_RMS = "#a9d8b4", "#24834a"
REMOVED = "#f6d3d3"
QUIET = "#d77a00"
CEILING = "#c62828"
SPLIT = "#2e7d32"
GAIN = "#7b3fb0"
SELECT = "#ffd54f"
CURSOR = "#1565c0"
PLAY_LENGTHS = [("10 秒", 10.0), ("30 秒", 30.0), ("60 秒", 60.0)]
MIN_VIEW_SECONDS = 2.0
REPLAN_DELAY_MS = 250


class WaveformWindow(tk.Toplevel):
    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner  # gui/audio_window.AudioWindow（wave_items・_effects・set_cut_range・set_quiet_db）
        self.title("波形（編集前・編集後）")
        self.geometry("1240x780")
        self.minsize(900, 680)
        self.events: "queue.Queue[tuple]" = queue.Queue()
        self.generation = 0
        self.cancel = threading.Event()
        self.stats_key = None
        self.stats = None
        self.wave: Optional[wf.Waveform] = None
        self.message = ""
        self.view: Tuple[int, int] = (0, 0)
        self.selection: Optional[Tuple[int, int]] = None
        self.drag_mode = ""
        self.drag_start = 0
        self.drag_quiet: Optional[float] = None
        self.replan_after: Optional[str] = None
        self.effects: Optional[fx.Effects] = None
        self.items = []
        self.rates = []
        self.plan: Optional[fx.Plan] = None
        self.cursor: Optional[int] = None  # 再生位置（編集前のかたまりの番号）
        self.playing: Optional[Tuple[str, int, float, float]] = None  # (編集前/後, 始めのかたまり, 始めた時刻, 長さ)
        self.play_generation = 0
        self.clip_path = Path(tempfile.gettempdir()) / f"PhotoCleaner_再生_{os.getpid()}.wav"
        self.var_length = tk.StringVar(value=PLAY_LENGTHS[0][0])

        self.var_scale = tk.StringVar(value="db")
        self.var_gain = tk.BooleanVar(value=True)
        self.var_info = tk.StringVar(value="")
        self.var_hover = tk.StringVar(value="")
        self._build()
        self.after(100, self._poll)
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.refresh()

    # ================================================================ 画面
    def _build(self) -> None:
        outer = ttk.Frame(self, padding=PAD)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        ttk.Label(outer, textvariable=self.var_info, style="Value.TLabel", wraplength=1180, justify="left").grid(
            row=0, column=0, sticky="w")
        bar = ttk.Frame(outer)
        bar.grid(row=1, column=0, sticky="ew", pady=(6, 6))
        ttk.Button(bar, text="全体を表示", command=self._view_all).pack(side="left")
        ttk.Button(bar, text="－ 縮小", command=lambda: self._zoom(2.0)).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="＋ 拡大", command=lambda: self._zoom(0.5)).pack(side="left", padx=(6, 0))
        ttk.Label(bar, text="縦の目盛り：").pack(side="left", padx=(16, 0))
        for key, label in (("db", "dB（小さい音も見やすい）"), ("amp", "振幅")):
            ttk.Radiobutton(bar, text=label, value=key, variable=self.var_scale, command=self.redraw).pack(
                side="left", padx=(0, 6))
        ttk.Checkbutton(bar, text="倍率の線", variable=self.var_gain, command=self.redraw).pack(side="left", padx=(10, 0))
        self.btn_cut = ttk.Button(bar, text="選んだ範囲を切り取りにする", command=self._use_selection, state="disabled")
        self.btn_cut.pack(side="right")
        ttk.Button(bar, text="無音の線を自動に戻す", command=lambda: self.owner.set_quiet_db(None)).pack(
            side="right", padx=(0, 6))

        play = ttk.Frame(outer)
        play.grid(row=2, column=0, sticky="ew", pady=(0, 6))
        ttk.Label(play, text="再生：").pack(side="left")
        self.btn_play_before = ttk.Button(play, text="▶ 編集前をここから", command=lambda: self.play("before"))
        self.btn_play_after = ttk.Button(play, text="▶ 編集後をここから", command=lambda: self.play("after"))
        self.btn_play_stop = ttk.Button(play, text="■ 止める", command=self.stop_sound)
        self.btn_play_before.pack(side="left")
        self.btn_play_after.pack(side="left", padx=(6, 0))
        self.btn_play_stop.pack(side="left", padx=(6, 0))
        ttk.Label(play, text="長さ").pack(side="left", padx=(12, 4))
        ttk.Combobox(play, textvariable=self.var_length, values=[label for label, _ in PLAY_LENGTHS], state="readonly",
                     width=6).pack(side="left")
        self.var_play = tk.StringVar(value="波形をクリックすると、その位置（青い縦線）から再生できます。ダブルクリックですぐ再生。"
                                           if winsound is not None else "再生は Windows だけです（波形の表示と調節はできます）。")
        ttk.Label(play, textvariable=self.var_play, style="Sub.TLabel").pack(side="left", padx=(12, 0))

        ttk.Label(outer, text="編集前（クリックで再生位置・ドラッグで範囲を選ぶ・オレンジの点線は上下にドラッグ）",
                  style="Sub.TLabel").grid(row=20, column=0, sticky="w")
        self.before = tk.Canvas(outer, height=CANVAS_HEIGHT + RULER, background="white", highlightthickness=1,
                                highlightbackground="#c8c8c8", cursor="crosshair")
        self.before.grid(row=21, column=0, sticky="nsew")
        ttk.Label(outer, text="編集後（加工した結果。削った所は詰めて短くなります。クリックで再生位置）", style="Sub.TLabel").grid(
            row=22, column=0, sticky="w", pady=(8, 0))
        self.after_canvas = tk.Canvas(outer, height=CANVAS_HEIGHT + RULER, background="white", highlightthickness=1,
                                      highlightbackground="#c8c8c8")
        self.after_canvas.grid(row=23, column=0, sticky="nsew")
        outer.rowconfigure(21, weight=1)
        outer.rowconfigure(23, weight=1)
        self.scroll = ttk.Scrollbar(outer, orient="horizontal", command=self._on_scroll)
        self.scroll.grid(row=24, column=0, sticky="ew", pady=(4, 0))
        ttk.Label(outer, textvariable=self.var_hover, wraplength=1180, justify="left").grid(
            row=25, column=0, sticky="w", pady=(4, 0))
        legend = ("色：薄い色＝いちばん大きい値・濃い色＝音の大きさ／赤い所＝削る所／オレンジの点線＝無音とみなす大きさ"
                  "（音の大きさがこれより下の所を無音・雑音だけとする）／紫の線＝倍率（真ん中 0 dB・上下の端 ±40 dB）"
                  "／赤い点線＝-1 dB（割れない上限）／緑の線＝分割の位置／青い線＝再生位置")
        ttk.Label(outer, text=legend, style="Sub.TLabel", wraplength=1180, justify="left").grid(
            row=26, column=0, sticky="w", pady=(2, 0))
        ttk.Button(outer, text="閉じる", command=self.close).grid(row=27, column=0, sticky="e", pady=(8, 0))

        for canvas in (self.before, self.after_canvas):
            canvas.bind("<Configure>", lambda e: self.redraw())
            canvas.bind("<MouseWheel>", self._on_wheel)
            canvas.bind("<Button-4>", lambda e: self._zoom(0.8, e.x))
            canvas.bind("<Button-5>", lambda e: self._zoom(1.25, e.x))
            canvas.bind("<Motion>", self._on_motion)
        self.before.bind("<ButtonPress-1>", self._on_press)
        self.before.bind("<B1-Motion>", self._on_drag)
        self.before.bind("<ButtonRelease-1>", self._on_release)
        self.before.bind("<Double-Button-1>", lambda e: self.play("before"))
        self.after_canvas.bind("<ButtonRelease-1>", self._on_after_click)
        self.after_canvas.bind("<Double-Button-1>", lambda e: self.play("after"))

    # ================================================================ 読み込みと計画（裏のスレッド）
    def refresh(self) -> None:
        """音声の加工の画面で、音声か加工が変わった。必要なら読み込み直し、計画を作り直して描く。"""
        items = self.owner.wave_items()
        try:
            effects = self.owner._effects()
            self.message = ""
        except ValueError as exc:
            effects, self.message = None, f"⚠ {exc}"
        if not items:
            self.stats, self.wave, self.stats_key = None, None, None
            self.var_info.set("音声の加工の画面で、一覧から音声を選んでください。")
            self.redraw()
            return
        base = effects or fx.Effects(volume=fx.VOL_NONE)
        try:
            kind, rate, channels, rates, _ = fx._decide(items, base)
        except Exception as exc:
            self.stats, self.wave = None, None
            self.var_info.set(f"波形を作れません：{describe_error(exc)}")
            self.redraw()
            return
        key = (tuple(str(i.path) for i in items), base.channels, rate, channels, tuple(rates))
        self.items, self.rates = list(items), list(rates)
        if effects is not None:
            self.effects = effects
        elif self.stats is not None and key == self.stats_key:  # 入力がおかしいあいだは、前の加工のまま
            self.var_info.set(self.message + "（いまの入力では描けないため、前の加工のまま表示しています）")
            return
        names = items[0].path.name + (f" ほか {len(items) - 1} 件（結合）" if len(items) > 1 else "")
        self.title(f"波形（編集前・編集後） - {names}")
        if key != self.stats_key:
            self.stats_key, self.stats, self.wave, self.plan, self.cursor = key, None, None, None, None
            self.stop_sound()
            self._load(items, base, key)
        else:
            self._schedule_replan()

    def _load(self, items, base: fx.Effects, key) -> None:
        self.cancel.set()
        self.cancel = threading.Event()
        self.generation += 1
        generation, cancel = self.generation, self.cancel
        self.var_info.set("波形を作っています…（音声を最初から最後まで読みます）")
        self.redraw()

        def work() -> None:
            try:
                stats, _, _, _ = fx.measure(items, base, cancel,
                                            lambda part, text: self.events.put(("progress", generation, part, text)),
                                            share=1.0)
                self.events.put(("loaded", generation, key, stats))
            except Cancelled:
                pass
            except Exception as exc:
                logger.warning("波形を作れませんでした: %s", exc)
                self.events.put(("failed", generation, describe_error(exc)))

        threading.Thread(target=work, name="photo-cleaner-audio-waveform", daemon=True).start()

    def _schedule_replan(self) -> None:
        if self.replan_after is not None:
            try:
                self.after_cancel(self.replan_after)
            except tk.TclError:
                pass
        self.replan_after = self.after(REPLAN_DELAY_MS, self._replan)

    def _replan(self) -> None:
        self.replan_after = None
        if self.stats is None:
            return
        self.generation += 1
        generation, stats = self.generation, self.stats
        effects = self.effects or fx.Effects(volume=fx.VOL_NONE)
        self.message = ""

        def work() -> None:
            try:
                plan = fx.make_plan(list(stats.peaks), list(stats.squares), list(stats.frames), stats.rate, effects)
                self.events.put(("planned", generation, wf.build(stats, plan), plan, effects))
            except ValueError as exc:
                self.events.put(("plan_failed", generation, str(exc)))
            except Exception as exc:
                logger.warning("波形の計画を作れませんでした: %s", exc)
                self.events.put(("plan_failed", generation, describe_error(exc)))

        threading.Thread(target=work, name="photo-cleaner-audio-waveplan", daemon=True).start()

    def _poll(self) -> None:
        try:
            while True:
                event = self.events.get_nowait()
                if event[1] != self.generation:
                    continue
                if event[0] == "progress":
                    self.var_info.set(f"波形を作っています… {event[2] * 100:.0f}%　{event[3]}")
                elif event[0] == "loaded":
                    if event[2] == self.stats_key:
                        self.stats = event[3]
                        self.view = (0, len(self.stats.peaks))
                        self.selection = None
                        self._replan()
                elif event[0] == "failed":
                    self.var_info.set(f"波形を作れませんでした：{event[2]}")
                elif event[0] == "planned":
                    _, _, self.wave, plan, effects = event
                    self.plan = plan
                    self._show_info(plan, effects)
                    self.redraw()
                elif event[0] == "clip":
                    self._start_sound(event[2], event[3], event[4])
                elif event[0] == "clip_failed":
                    if event[2] == self.play_generation:
                        self.var_play.set(f"再生できませんでした：{event[3]}")
                elif event[0] == "plan_failed":
                    self.wave = None
                    self.message = f"⚠ {event[2]}"
                    self.var_info.set(self.message)
                    self.redraw()
        except queue.Empty:
            pass
        except tk.TclError:
            return
        try:
            self.after(100, self._poll)
        except tk.TclError:
            pass

    def _show_info(self, plan: fx.Plan, effects: fx.Effects) -> None:
        wave = self.wave
        before = wave.blocks * wave.block_seconds
        after = wave.after_blocks * wave.block_seconds
        text = f"元 {fx.format_time(before)} → 加工後 {fx.format_time(after)}"
        if wave.segment_blocks:
            parts = -(-wave.after_blocks // wave.segment_blocks)
            text += f"（{parts} 個に分割）"
        peak = max(wave.after_peaks) if wave.after_peaks else 0
        text += f"・いちばん大きい所 {wf.peak_db(peak):.1f} dB・雑音 {plan.noise_db:.0f} dB"
        text += f"・無音とみなす大きさ {plan.quiet_db:.0f} dB（{'手で決めた値' if effects.quiet_db is not None else '自動'}）"
        if plan.notes:
            text += "／" + "・".join(plan.notes)
        if self.message:
            text = self.message + "（いまの入力では描けないため、前の加工のまま表示しています）\n" + text
        self.var_info.set(f"加工：{effects.describe()}\n{text}")

    # ================================================================ 表示の範囲
    def _view_all(self) -> None:
        if self.stats is not None:
            self.view = (0, len(self.stats.peaks))
            self.redraw()

    def _min_blocks(self) -> int:
        if self.wave is None:
            return 1
        return max(8, int(MIN_VIEW_SECONDS / self.wave.block_seconds))

    def _zoom(self, factor: float, x: Optional[int] = None) -> None:
        if self.stats is None:
            return
        n = len(self.stats.peaks)
        a, b = self.view
        width = max(1, self.before.winfo_width())
        center = a + (b - a) * ((x / width) if x is not None else 0.5)
        span = max(self._min_blocks(), min(n, int((b - a) * factor)))
        a = int(max(0, min(n - span, center - span * ((x / width) if x is not None else 0.5))))
        self.view = (a, a + span)
        self.redraw()

    def _on_wheel(self, event) -> None:
        self._zoom(0.8 if event.delta > 0 else 1.25, event.x)

    def _on_scroll(self, *args) -> None:
        if self.stats is None:
            return
        n = len(self.stats.peaks)
        a, b = self.view
        span = b - a
        if args[0] == "moveto":
            a = int(float(args[1]) * n)
        elif args[0] == "scroll":
            step = span if args[2] == "pages" else max(1, span // 10)
            a += int(args[1]) * step
        a = max(0, min(n - span, a))
        self.view = (a, a + span)
        self.redraw()

    # ================================================================ 描く
    def redraw(self) -> None:
        try:
            self._draw_before()
            self._draw_after()
        except tk.TclError:
            return
        if self.stats is not None and len(self.stats.peaks):
            n = len(self.stats.peaks)
            self.scroll.set(self.view[0] / n, self.view[1] / n)
        self.btn_cut.configure(state="normal" if self.selection else "disabled")
        ready = winsound is not None and self.plan is not None and self.stats is not None
        for button in (self.btn_play_before, self.btn_play_after):
            button.configure(state="normal" if ready else "disabled")
        self.btn_play_stop.configure(state="normal" if winsound is not None else "disabled")
        self._draw_playhead()

    def _size(self, canvas: tk.Canvas) -> Tuple[int, int]:
        return max(50, canvas.winfo_width() - 2), max(60, canvas.winfo_height() - 2 - RULER)

    def _note(self, canvas: tk.Canvas, text: str) -> None:
        w, h = self._size(canvas)
        canvas.create_text(w // 2, h // 2, text=text, fill="#666666")

    def _wave(self, canvas: tk.Canvas, peaks, squares, a: int, b: int, peak_color: str, rms_color: str) -> None:
        w, h = self._size(canvas)
        mid, half = h / 2, h / 2 - 2
        scale = self.var_scale.get()
        canvas.create_line(0, mid, w, mid, fill="#dddddd")
        col_peak, col_square = wf.columns(peaks, squares, a, b, w)
        for x, (p, sq) in enumerate(zip(col_peak, col_square)):
            hp = wf.height(wf.peak_db(p), scale) * half
            if hp >= 0.5:
                canvas.create_line(x, mid - hp, x, mid + hp + 1, fill=peak_color)
            hr = wf.height(wf.square_db(sq), scale) * half
            if hr >= 0.5:
                canvas.create_line(x, mid - hr, x, mid + hr + 1, fill=rms_color)

    def _ruler(self, canvas: tk.Canvas, start_seconds: float, seconds: float) -> None:
        w, h = self._size(canvas)
        canvas.create_line(0, h, w, h, fill="#bbbbbb")
        if seconds <= 0:
            return
        step = wf.tick_step(seconds, max(2, w // 120))
        t = (int(start_seconds / step) + 1) * step if start_seconds % step else start_seconds
        while t <= start_seconds + seconds:
            x = (t - start_seconds) / seconds * w
            canvas.create_line(x, h, x, h + 5, fill="#888888")
            canvas.create_text(x + 2, h + 4, text=fx.format_time(t), anchor="nw", fill="#555555",
                               font=("TkDefaultFont", 8))
            t += step

    def _hline(self, canvas: tk.Canvas, db: float, color: str, label: str) -> None:
        w, h = self._size(canvas)
        mid, half = h / 2, h / 2 - 2
        offset = wf.height(db, self.var_scale.get()) * half
        for y in (mid - offset, mid + offset):
            canvas.create_line(0, y, w, y, fill=color, dash=(4, 3))
        canvas.create_text(w - 4, mid - offset - 2, text=label, anchor="se", fill=color, font=("TkDefaultFont", 8))

    def _draw_before(self) -> None:
        canvas = self.before
        canvas.delete("all")
        if self.stats is None:
            self._note(canvas, "波形を作っています…" if self.stats_key else "音声を選んでください")
            return
        w, h = self._size(canvas)
        a, b = self.view
        wave = self.wave
        if wave is not None:  # 削る所
            run = None
            for x in range(w + 1):
                lo = a + (b - a) * x // w if x < w else b
                hi = max(lo + 1, a + (b - a) * (x + 1) // w)
                removed = x < w and wave.kept_part(lo, min(hi, wave.blocks)) < 0.5
                if removed and run is None:
                    run = x
                elif not removed and run is not None:
                    canvas.create_rectangle(run, 0, x, h, fill=REMOVED, outline="")
                    if x - run > 40:
                        canvas.create_text((run + x) / 2, 10, text="削る", fill="#b03030")
                    run = None
        self._wave(canvas, self.stats.peaks, self.stats.squares, a, b, BEFORE_PEAK, BEFORE_RMS)
        if wave is not None:
            quiet = self.drag_quiet if self.drag_quiet is not None else wave.quiet_db
            self._hline(canvas, quiet, QUIET, f"無音とみなす大きさ {quiet:.0f} dB")
            if self.var_gain.get():
                self._gain_curve(canvas, wave, a, b)
            effects = self.effects
            if effects is not None and effects.cutting:
                for t, label in ((effects.cut_start, "切り取り始め"), (effects.cut_end, "切り取り終わり")):
                    if t is not None:
                        k = t / wave.block_seconds
                        if a <= k <= b:
                            x = (k - a) / max(1, b - a) * w
                            canvas.create_line(x, 0, x, h, fill="#b03030", width=2)
                            canvas.create_text(x + 3, h - 4, text=label, anchor="sw", fill="#b03030")
        if self.selection is not None:
            s0, s1 = self.selection
            x0, x1 = (s0 - a) / max(1, b - a) * w, (s1 - a) / max(1, b - a) * w
            canvas.create_rectangle(x0, 0, x1, h, fill=SELECT, stipple="gray25", outline="#c9a227")
        seconds = (b - a) * self._block_seconds()
        self._ruler(canvas, a * self._block_seconds(), seconds)

    def _gain_curve(self, canvas: tk.Canvas, wave: wf.Waveform, a: int, b: int) -> None:
        w, h = self._size(canvas)
        mid, half = h / 2, h / 2 - 2
        points: List[float] = []
        for x in range(w):
            k = min(wave.blocks - 1, a + (b - a) * x // w + max(0, (b - a) // w // 2))
            g = wave.gains_db[k]
            if g is None:
                if len(points) >= 4:
                    canvas.create_line(*points, fill=GAIN, width=2)
                points = []
                continue
            g = max(-wf.GAIN_RANGE_DB, min(wf.GAIN_RANGE_DB, g))
            points += [x, mid - g / wf.GAIN_RANGE_DB * half]
        if len(points) >= 4:
            canvas.create_line(*points, fill=GAIN, width=2)
        canvas.create_text(4, 4, text="倍率 +40 dB", anchor="nw", fill=GAIN, font=("TkDefaultFont", 8))
        canvas.create_text(4, h - 4, text="-40 dB", anchor="sw", fill=GAIN, font=("TkDefaultFont", 8))

    def _draw_after(self) -> None:
        canvas = self.after_canvas
        canvas.delete("all")
        wave = self.wave
        if wave is None:
            self._note(canvas, self.message or ("加工した結果を計算しています…" if self.stats is not None else ""))
            return
        w, h = self._size(canvas)
        j0, j1 = wave.after_range(*self.view)
        if j1 <= j0:
            self._note(canvas, "（この範囲は、加工すると残りません）")
            self._ruler(canvas, j0 * wave.block_seconds, 0)
            return
        self._wave(canvas, wave.after_peaks, wave.after_squares, j0, j1, AFTER_PEAK, AFTER_RMS)
        self._hline(canvas, -1.0, CEILING, "-1 dB")
        if wave.segment_blocks:
            first = (j0 // wave.segment_blocks + 1) * wave.segment_blocks
            for j in range(first, j1, wave.segment_blocks):
                x = (j - j0) / (j1 - j0) * w
                canvas.create_line(x, 0, x, h, fill=SPLIT, width=2)
                canvas.create_text(x + 3, 4, text=f"_{j // wave.segment_blocks + 1:02d} から", anchor="nw", fill=SPLIT)
        self._ruler(canvas, j0 * wave.block_seconds, (j1 - j0) * wave.block_seconds)

    def _block_seconds(self) -> float:
        if self.wave is not None:
            return self.wave.block_seconds
        if self.stats is not None:
            return self.stats.block_seconds
        return 0.005

    # ================================================================ マウス
    def _block_at(self, x: float) -> int:
        a, b = self.view
        w, _ = self._size(self.before)
        return int(a + (b - a) * max(0.0, min(1.0, x / w)))

    def _quiet_y(self) -> Optional[Tuple[float, float]]:
        if self.wave is None:
            return None
        w, h = self._size(self.before)
        mid, half = h / 2, h / 2 - 2
        offset = wf.height(self.wave.quiet_db, self.var_scale.get()) * half
        return mid - offset, mid + offset

    def _on_press(self, event) -> None:
        lines = self._quiet_y()
        if lines and min(abs(event.y - y) for y in lines) <= 6:
            self.drag_mode = "quiet"
            self.drag_quiet = self.wave.quiet_db
        else:
            self.drag_mode = "select"
            self.drag_start = self._block_at(event.x)
            self.selection = None

    def _on_drag(self, event) -> None:
        if self.drag_mode == "quiet":
            w, h = self._size(self.before)
            mid, half = h / 2, h / 2 - 2
            ratio = abs(event.y - mid) / half
            db = wf.db_from_height(ratio, self.var_scale.get())
            self.drag_quiet = max(fx.QUIET_RANGE[0], min(fx.QUIET_RANGE[1], round(db)))
            self.var_hover.set(f"無音とみなす大きさ：{self.drag_quiet:.0f} dB（離すと加工に使います）")
            self._draw_before()
        elif self.drag_mode == "select":
            k = self._block_at(event.x)
            self.selection = (min(self.drag_start, k), max(self.drag_start, k))
            self._draw_before()
            s0, s1 = self.selection
            bs = self._block_seconds()
            self.var_hover.set(f"選んだ範囲：{fx.format_time(s0 * bs)} 〜 {fx.format_time(s1 * bs)}"
                               f"（{fx.format_time((s1 - s0) * bs)}）")

    def _on_release(self, event) -> None:
        if self.drag_mode == "quiet" and self.drag_quiet is not None:
            value, self.drag_quiet = self.drag_quiet, None
            self.owner.set_quiet_db(value)
        elif self.drag_mode == "select":
            if self.selection is None or self.selection[1] - self.selection[0] < 2:  # ドラッグしなかった：再生位置
                self.selection = None
                self.cursor = self.drag_start
                self.var_hover.set(f"再生位置：{fx.format_time(self.cursor * self._block_seconds())}（編集前）")
        self.drag_mode = ""
        self.redraw()

    def _use_selection(self) -> None:
        if self.selection is None:
            return
        bs = self._block_seconds()
        self.owner.set_cut_range(self.selection[0] * bs, self.selection[1] * bs)
        self.selection = None
        self.redraw()

    def _on_motion(self, event) -> None:
        if self.drag_mode or self.stats is None:
            return
        k = self._block_at(event.x)
        bs = self._block_seconds()
        a, b = self.view
        w, _ = self._size(self.before)
        lo, hi = k, max(k + 1, int(k + (b - a) / max(1, w)))
        text = f"{fx.format_time(k * bs)}　編集前 {wf.square_db(sum(self.stats.squares[lo:hi]) / (hi - lo)):.0f} dB"
        if self.wave is not None:
            if self.wave.gains_db[min(k, self.wave.blocks - 1)] is None:
                text += "　→ 削る所"
            else:
                j = self.wave.keep_prefix[min(k, self.wave.blocks)]
                jj = min(self.wave.after_blocks, j + max(1, hi - lo))
                if jj > j:
                    after = sum(self.wave.after_squares[j:jj]) / (jj - j)
                    text += (f"　→ 編集後 {fx.format_time(j * bs)} の所 {wf.square_db(after):.0f} dB"
                             f"（倍率 {self.wave.gains_db[min(k, self.wave.blocks - 1)]:+.1f} dB）")
        self.var_hover.set(text)

    # ================================================================ 再生
    def _on_after_click(self, event) -> None:
        """編集後をクリック：その所に当たる編集前のかたまりを、再生位置にする。"""
        wave = self.wave
        if wave is None or not wave.after_blocks:
            return
        j0, j1 = wave.after_range(*self.view)
        if j1 <= j0:
            return
        w, _ = self._size(self.after_canvas)
        j = min(wave.after_blocks - 1, int(j0 + (j1 - j0) * max(0.0, min(1.0, event.x / w))))
        self.cursor = wave.after_index[j]
        self.var_hover.set(f"再生位置：編集後 {fx.format_time(j * wave.block_seconds)}"
                           f"（編集前 {fx.format_time(self.cursor * wave.block_seconds)}）")
        self.redraw()

    def _length(self) -> float:
        return dict(PLAY_LENGTHS).get(self.var_length.get(), 10.0)

    def _start_block(self, kind: str) -> int:
        """再生を始めるかたまり。編集後のときは、再生位置より後で最初に残るかたまり。"""
        start = self.cursor if self.cursor is not None else self.view[0]
        if kind == "after" and self.wave is not None and self.plan is not None:
            j = self.wave.keep_prefix[min(start, self.wave.blocks)]
            if j >= self.wave.after_blocks:
                raise ValueError("再生位置より後ろは、加工すると残りません")
            start = self.wave.after_index[j]
        return start

    def prepare_clip(self, kind: str) -> Tuple[Path, int, float]:
        """再生する WAV を作る（裏のスレッドから呼ぶ）。(ファイル, 始めのかたまり, 長さ・秒)。"""
        stats, plan = self.stats, self.plan
        start = self._start_block(kind)
        effects = self.effects or fx.Effects(volume=fx.VOL_NONE)
        data = fx.render_clip(self.items, self.rates, stats, plan, effects.channels, start, self._length(),
                              kind == "after", self.cancel)
        if not data:
            raise ValueError("再生する音がありません")
        path = fx.write_clip(data, stats.rate, stats.channels, self.clip_path)
        return path, start, len(data) / (2 * stats.channels * stats.rate)

    def play(self, kind: str) -> None:
        if winsound is None or self.stats is None or self.plan is None:
            return
        self.stop_sound()
        self.play_generation += 1
        generation = self.play_generation
        self.var_play.set("再生の準備をしています…")

        def work() -> None:
            try:
                self.events.put(("clip", self.generation, generation, kind, self.prepare_clip(kind)))
            except Cancelled:
                pass
            except Exception as exc:
                self.events.put(("clip_failed", self.generation, generation, str(exc) if isinstance(exc, ValueError)
                                 else describe_error(exc)))

        threading.Thread(target=work, name="photo-cleaner-audio-clip", daemon=True).start()

    def _start_sound(self, generation: int, kind: str, clip: Tuple[Path, int, float]) -> None:
        if generation != self.play_generation:
            return
        path, start, length = clip
        try:
            winsound.PlaySound(str(path), winsound.SND_FILENAME | winsound.SND_ASYNC)
        except RuntimeError as exc:
            self.var_play.set(f"音を鳴らせませんでした：{exc}")
            return
        self.playing = (kind, start, time.monotonic(), length)
        bs = self._block_seconds()
        self.var_play.set(f"{'編集前' if kind == 'before' else '編集後'}を {fx.format_time(start * bs)} から"
                          f" {fx.format_time(length)} 再生しています")
        self._tick()

    def stop_sound(self) -> None:
        self.play_generation += 1
        self.playing = None
        if winsound is not None:
            try:
                winsound.PlaySound(None, 0)
            except RuntimeError:
                pass
        try:
            self._draw_playhead()
        except tk.TclError:
            pass

    def _play_position(self) -> Optional[Tuple[int, Optional[int]]]:
        """いま鳴っている所 (編集前のかたまり, 編集後のかたまり)。鳴っていなければ None。"""
        if self.playing is None or self.wave is None:
            return None
        kind, start, began, length = self.playing
        elapsed = time.monotonic() - began
        if elapsed > length:
            return None
        steps = int(elapsed / self.wave.block_seconds)
        if kind == "before":
            k = min(self.wave.blocks - 1, start + steps)
            j = self.wave.keep_prefix[k] if self.wave.gains_db[k] is not None else None
            return k, j
        j = min(self.wave.after_blocks - 1, self.wave.keep_prefix[start] + steps)
        return self.wave.after_index[j], j

    def _tick(self) -> None:
        if self.playing is None:
            return
        if self._play_position() is None:
            self.playing = None
            self.var_play.set("再生が終わりました。")
        try:
            self._draw_playhead()
            if self.playing is not None:
                self.after(50, self._tick)
        except tk.TclError:
            pass

    def _draw_playhead(self) -> None:
        for canvas in (self.before, self.after_canvas):
            canvas.delete("playhead")
        wave = self.wave
        if wave is None:
            return
        position = self._play_position()
        k, j = position if position is not None else (self.cursor, None)
        if k is None:
            return
        if j is None and wave.gains_db[min(k, wave.blocks - 1)] is not None:
            j = wave.keep_prefix[min(k, wave.blocks)]
        a, b = self.view
        w, h = self._size(self.before)
        if a <= k <= b:
            x = (k - a) / max(1, b - a) * w
            self.before.create_line(x, 0, x, h, fill=CURSOR, width=2, tags="playhead")
        if j is not None:
            j0, j1 = wave.after_range(a, b)
            if j0 <= j <= j1 and j1 > j0:
                w2, h2 = self._size(self.after_canvas)
                x = (j - j0) / (j1 - j0) * w2
                self.after_canvas.create_line(x, 0, x, h2, fill=CURSOR, width=2, tags="playhead")

    def close(self) -> None:
        self.stop_sound()
        try:
            if self.clip_path.exists():
                self.clip_path.unlink()
        except OSError:
            pass
        self.cancel.set()
        try:
            self.destroy()
        except tk.TclError:
            pass
