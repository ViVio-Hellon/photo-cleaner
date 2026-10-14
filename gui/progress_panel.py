"""進み具合の表示（バー・%・今していること・経過/残り時間）を 1 つにまとめた画面の部品。

どの画面の、どの処理でも同じ見た目で進み具合を出すために使う。

- 全体の量が分かる処理（何枚中何枚）… 手順ごとの持ち分で 1 本のバーを進める（戻らない）
- 全体の量が分からない処理（ドライブの中を探すなど）… バーを往復させ、件数を文字で出す
"""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from typing import List, Optional

from gui.progress import ProgressTracker, Stage, format_duration, make_stages


class ProgressPanel(ttk.Frame):
    def __init__(self, parent: tk.Misc, status_var: Optional[tk.StringVar] = None, wraplength: int = 1000,
                 bar_length: Optional[int] = None, show_time: bool = True):
        super().__init__(parent)
        self.columnconfigure(0, weight=1)
        self.var_status = status_var or tk.StringVar(value="")
        self.var_percent = tk.StringVar(value="")
        self.var_time = tk.StringVar(value="")
        options = {"length": bar_length} if bar_length else {}
        self.bar = ttk.Progressbar(self, mode="determinate", maximum=1000, **options)
        self.bar.grid(row=0, column=0, sticky="ew")
        ttk.Label(self, textvariable=self.var_percent, width=5, anchor="e").grid(row=0, column=1, padx=(6, 0))
        self.status = ttk.Label(self, textvariable=self.var_status, wraplength=wraplength, justify="left")
        self.status.grid(row=1, column=0, columnspan=2, sticky="w", pady=(4, 0))
        if show_time:
            ttk.Label(self, textvariable=self.var_time, style="Sub.TLabel").grid(row=2, column=0, sticky="w")
        self.tracker: Optional[ProgressTracker] = None
        self.active = False
        self.pulsing = False
        self._job = None

    # ---------------------------------------------------------------- 始める・進める・終える
    def begin(self, stages: Optional[List[Stage]] = None, text: str = "") -> None:
        """stages を省略すると「全体の量が分からない」処理として、バーを往復させる。"""
        self.bar.stop()  # 往復の動きが残っていると、% のバーが勝手に進んでしまう
        self.active = True
        self.tracker = ProgressTracker(stages or make_stages([("work", "", 1)]))
        self.pulsing = stages is None
        if self.pulsing:
            self.bar.configure(mode="indeterminate")
            self.bar.start(15)
            self.var_percent.set("")
        else:
            self.bar.configure(mode="determinate", maximum=1000, value=0)
            self.var_percent.set("0%")
        self.var_status.set(text)
        self.var_time.set("")
        self._schedule()

    def update(self, stage: str, current: float, total: float, message: str = "") -> None:
        if not self.active or self.tracker is None:
            return
        if self.pulsing:
            if message:
                self.var_status.set(message)
            return
        fraction = self.tracker.update(stage, current, total)
        self.bar.configure(value=round(fraction * 1000))
        self.var_percent.set(f"{int(fraction * 100)}%")
        if message:
            label = self.tracker.step_label(stage) if len(self.tracker.stages) > 1 else ""
            self.var_status.set(f"{label}：{message}" if label else message)

    def switch_to_counting(self, stages: List[Stage], text: str = "") -> None:
        """量の分からない手順（探す）が終わり、量の分かる手順（調べる）に移る。"""
        started = self.tracker.started if self.tracker else None
        self.begin(stages, text)
        if started is not None and self.tracker is not None:
            self.tracker.started = started  # 経過時間は最初から数える

    def end(self, text: Optional[str] = None, completed: bool = True) -> None:
        self.bar.stop()
        if self.pulsing:
            self.bar.configure(mode="determinate", maximum=1000)
        if completed:
            self.bar.configure(value=1000)
            self.var_percent.set("100%")
        elif self.pulsing:
            self.bar.configure(value=0)
            self.var_percent.set("")
        if self.tracker is not None:
            self.var_time.set(f"かかった時間 {format_duration(self.tracker.elapsed())}")
        if text is not None:
            self.var_status.set(text)
        self.active = False
        self.pulsing = False

    def reset(self, text: str = "") -> None:
        self.bar.stop()
        self.bar.configure(mode="determinate", maximum=1000, value=0)
        self.var_percent.set("")
        self.var_time.set("")
        self.var_status.set(text)
        self.active = False
        self.pulsing = False
        self.tracker = None

    @property
    def fraction(self) -> float:
        return self.tracker.fraction if self.tracker else 0.0

    # ---------------------------------------------------------------- 経過時間
    def _schedule(self) -> None:
        if self._job is None:
            try:
                self._job = self.after(500, self._tick)
            except tk.TclError:
                pass

    def _tick(self) -> None:
        self._job = None
        if not self.active or self.tracker is None:
            return
        if self.pulsing:
            self.var_time.set(f"経過 {format_duration(self.tracker.elapsed())}")
        else:
            self.var_time.set(self.tracker.time_text())
        self._schedule()
