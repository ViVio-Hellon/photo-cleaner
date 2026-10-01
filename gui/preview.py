"""写真の簡単なプレビュー（選んだ写真の縮小画像と情報を表示する枠）。

縮小画像づくりは gui/thumbnail.py が担当する。写真ファイルは読むだけで、書き換えない。
"""

from __future__ import annotations

import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import ttk
from typing import List, Optional, Tuple

from gui.thumbnail import PREVIEW_SIZE, PreviewImage, load_preview, shrink_factor


class PreviewPane(ttk.Frame):
    """選んだ写真の縮小画像と、簡単な情報を表示する枠。

    縮小画像づくり（HEIC では少し時間がかかる）は別スレッドで行い、
    一覧の選択を素早く切り替えても画面が固まらないようにする。
    """

    def __init__(self, parent: tk.Misc, size: int = PREVIEW_SIZE):
        super().__init__(parent, padding=(10, 0, 0, 0))
        self.size = size
        # 画像を置く場所の大きさを固定する（文字の大きさで変わらないようにする）
        self._blank = tk.PhotoImage(width=size, height=size)
        self.canvas = tk.Label(self, image=self._blank, width=size, height=size, bg="#ececec",
                               text="写真を選ぶと\nプレビューを表示します", fg="#555555",
                               compound="center", wraplength=size - 20, justify="center")
        self.canvas.pack()
        # 説明（エラーの「なぜ」など長くなることがあるので、スクロールできる枠にする）
        info_frame = ttk.Frame(self)
        info_frame.pack(fill="both", expand=True, pady=(8, 0))
        self.info = tk.Text(info_frame, width=1, height=10, wrap="char", relief="flat", borderwidth=0,
                            highlightthickness=0, background=self._background(), cursor="arrow",
                            font="TkDefaultFont")
        scroll = ttk.Scrollbar(info_frame, orient="vertical", command=self.info.yview)
        self.info.configure(yscrollcommand=scroll.set, state="disabled")
        self.info.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self._photo: Optional[tk.PhotoImage] = None
        self._generation = 0
        self._requests: "queue.Queue[Tuple[int, Path]]" = queue.Queue()
        self._results: "queue.Queue[Tuple[int, Optional[PreviewImage], str]]" = queue.Queue()
        self._worker = threading.Thread(target=self._work, name="photo-cleaner-preview", daemon=True)
        self._worker.start()
        self.after(50, self._poll)

    def _background(self) -> str:
        try:
            return ttk.Style(self).lookup("TFrame", "background") or "#f0f0f0"
        except tk.TclError:
            return "#f0f0f0"

    def info_text(self) -> str:
        return self.info.get("1.0", "end").rstrip("\n")

    def show(self, path: Optional[Path], info_lines: List[str]) -> None:
        self._generation += 1
        self.info.configure(state="normal")
        self.info.delete("1.0", "end")
        self.info.insert("1.0", "\n".join(info_lines))
        self.info.configure(state="disabled")
        if path is None:
            self._set_image(None, "写真を選ぶと\nプレビューを表示します")
            return
        self._set_image(None, "読み込み中…")
        self._requests.put((self._generation, Path(path)))

    def _work(self) -> None:
        while True:
            generation, path = self._requests.get()
            try:  # 溜まっている依頼は最新だけを処理する
                while True:
                    generation, path = self._requests.get_nowait()
            except queue.Empty:
                pass
            try:
                image, message = load_preview(path, self.size)
            except Exception as exc:
                image, message = None, f"プレビューできません（{exc}）"
            self._results.put((generation, image, message))

    def _poll(self) -> None:
        try:
            while True:
                generation, image, message = self._results.get_nowait()
                if generation == self._generation:
                    self._display(image, message)
        except queue.Empty:
            pass
        except tk.TclError:
            return
        try:
            self.after(50, self._poll)
        except tk.TclError:
            pass

    def _display(self, image: Optional[PreviewImage], message: str) -> None:
        if image is None:
            self._set_image(None, message)
            return
        try:
            if image.kind == "ppm":
                photo = tk.PhotoImage(data=image.data, format="PPM")
            else:
                photo = tk.PhotoImage(file=str(image.path))
            factor = shrink_factor(photo.width(), photo.height(), self.size)
            if factor > 1:
                photo = photo.subsample(factor, factor)
        except tk.TclError:
            self._set_image(None, "プレビューできません（画像を読み取れません）。")
            return
        self._set_image(photo, "")

    def _set_image(self, photo: Optional[tk.PhotoImage], text: str) -> None:
        self._photo = photo  # 参照を持っておかないと画像が消える
        self.canvas.configure(image=photo or self._blank, text=text)
