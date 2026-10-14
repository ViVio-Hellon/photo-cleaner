"""起動したときのメニュー画面：使う機能を選ぶ。

    印刷                     … A4 に写真を並べて印刷
    変換・修正               … 形式の変換（JPG・PNG・GIF・WebP）・サイズ変更
    重複削除・GPS/EXIF削除   … 同じ写真の退避と、位置情報・撮影情報を消したコピーづくり

どの機能の画面にも「写真を探す（ドライブ・SDカード）」がある。
start.bat のアイコンやこの画面に写真を落としたときは、預かっておいて、選んだ機能に渡す。
"""

from __future__ import annotations

import logging
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Callable, Dict, List, Optional

import config
from config import APP_NAME, APP_VERSION, Settings
from core.diagnostics import record_failure
from gui.main_window import CleanerWindow, configure_fonts, configure_styles
from gui.settings_dialog import SettingsDialog
from gui.win_dnd import FileDropTarget
from utils.file_utils import describe_error, open_in_explorer
from utils.logging_utils import current_log_dir, note_activity, resolve_log_dir, setup_logging

logger = logging.getLogger(__name__)

PAD = 12
PRINT, CONVERT, CLEAN = "print", "convert", "clean"
FUNCTIONS = [
    (PRINT, "印刷", "選んだ写真をA4に並べて印刷します（1〜20枚・L判・2L判など）。PDFにもできます。"),
    (CONVERT, "変換・修正", "写真の形式を変換（JPG・PNG・GIF・WebP）したり、縦横比を決めてサイズを変えたりします。"),
    (CLEAN, "重複削除・GPS/EXIF削除", "同じ写真を「重複」フォルダへ退避し、位置情報・撮影情報を消したコピーを作ります（元の写真は削除しません）。"),
]


class HomeWindow:
    def __init__(self, root: tk.Tk, settings: Settings, log_dir: Path,
                 initial: Optional[List[Path]] = None, previous_exit: Optional[str] = None):
        self.root = root
        self.settings = settings
        self.log_dir = log_dir
        self.windows: Dict[str, object] = {}
        self.pending: List[Path] = []  # 機能を選ぶまで預かっている写真・フォルダ
        self.closing = False
        self.var_pending = tk.StringVar(value="")

        configure_styles(root)
        self._build()
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        root.report_callback_exception = self._on_ui_error
        self.drop_target = FileDropTarget(root, self._on_drop)
        root.after(300, self._enable_drop)
        if initial:
            self._hold(list(initial), "起動時の指定")
        if previous_exit:
            root.after(600, lambda: self._notify_previous_exit(previous_exit))

    # ================================================================ 画面
    def _build(self) -> None:
        root = self.root
        root.title(f"{APP_NAME} {APP_VERSION}")
        root.geometry("680x600")
        root.minsize(600, 560)
        outer = ttk.Frame(root, padding=PAD * 2)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        ttk.Label(outer, text="Photo Cleaner", style="Title.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(outer, text="使う機能を選んでください。写真はこのパソコンの中だけで扱い、外部へは送信しません。",
                  style="Sub.TLabel", wraplength=600, justify="left").grid(row=1, column=0, sticky="w", pady=(2, 0))

        tiles = ttk.Frame(outer)
        tiles.grid(row=2, column=0, sticky="ew", pady=(PAD * 2, 0))
        tiles.columnconfigure(1, weight=1)
        self.tile_buttons: Dict[str, ttk.Button] = {}
        for row, (key, title, note) in enumerate(FUNCTIONS):
            button = ttk.Button(tiles, text=title, style="Tile.TButton", width=20,
                                command=lambda k=key: self.open(k))
            button.grid(row=row, column=0, sticky="nsew", pady=(0 if row == 0 else PAD, 0))
            ttk.Label(tiles, text=note, wraplength=330, justify="left").grid(
                row=row, column=1, sticky="w", padx=(PAD, 0), pady=(0 if row == 0 else PAD, 0))
            self.tile_buttons[key] = button
        ttk.Label(outer, text="どの機能の画面にも「写真を探す（ドライブ・SDカード）」があり、"
                              "デジカメのSDカードなどから写真を選べます。",
                  style="Sub.TLabel", wraplength=600, justify="left").grid(row=3, column=0, sticky="w",
                                                                          pady=(PAD * 2, 0))

        self.pending_box = ttk.Frame(outer)
        ttk.Label(self.pending_box, textvariable=self.var_pending, style="Value.TLabel", wraplength=500,
                  justify="left").pack(side="left")
        ttk.Button(self.pending_box, text="取り消し", command=self._clear_pending).pack(side="left", padx=(8, 0))
        self.drop_hint = ttk.Label(outer, text="写真やフォルダをこの画面に落とすと、預かって、選んだ機能に渡します。",
                                   style="Sub.TLabel")

        outer.rowconfigure(6, weight=1)
        footer = ttk.Frame(outer)
        footer.grid(row=7, column=0, sticky="ew")
        footer.columnconfigure(0, weight=1)
        ttk.Label(footer, text=f"バージョン {APP_VERSION}", style="Sub.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Button(footer, text="設定", command=self._open_settings).grid(row=0, column=1)
        ttk.Button(footer, text="ログフォルダ", command=lambda: self._open_folder(self.log_dir)).grid(
            row=0, column=2, padx=(6, 0))
        ttk.Button(footer, text="終了", command=self._on_close).grid(row=0, column=3, padx=(6, 0))

    def _enable_drop(self) -> None:
        if self.drop_target.enable():
            self.drop_hint.grid(row=5, column=0, sticky="w", pady=(6, 0))

    # ================================================================ 写真を預かる
    def _on_drop(self, raw_paths: List[str]) -> None:
        paths = [Path(p) for p in raw_paths if p]
        if paths:
            self._hold(paths, "メニューへのドラッグ＆ドロップ")

    def _hold(self, paths: List[Path], how: str) -> None:
        known = {str(p) for p in self.pending}
        self.pending.extend(p for p in paths if str(p) not in known)
        logger.info("写真を預かりました（%s）: %d 件", how, len(paths),
                    extra={"event": {"type": "home_hold", "how": how, "paths": [str(p) for p in paths]}})
        self.var_pending.set(f"写真・フォルダを{len(self.pending):,}件預かっています。\n使う機能のボタンを押すと渡します。")
        self.pending_box.grid(row=4, column=0, sticky="w", pady=(PAD, 0))

    def _clear_pending(self) -> None:
        self.pending = []
        self.pending_box.grid_remove()

    # ================================================================ 機能を開く
    def _alive(self, key: str):
        window = self.windows.get(key)
        if window is None:
            return None
        top = window.root if isinstance(window, CleanerWindow) else window
        try:
            if top.winfo_exists():
                return window
        except tk.TclError:
            pass
        self.windows.pop(key, None)
        return None

    def open(self, key: str) -> None:
        """機能の画面を開く（開いていれば手前に出す）。預かっている写真があれば渡す。"""
        paths, self.pending = list(self.pending), []
        self.pending_box.grid_remove()
        window = self._alive(key)
        if window is not None:
            top = window.root if isinstance(window, CleanerWindow) else window
            top.deiconify()
            top.lift()
            top.focus_force()
            if paths:
                window.add_paths(paths, "メニューから")
            return
        logger.info("機能を開きました: %s（預かっていた写真 %d 件）", key, len(paths))
        note_activity(f"画面: {key}")
        if key == PRINT:
            from gui.print_window import PrintWindow

            self.windows[key] = PrintWindow(self.root, paths or None)
        elif key == CONVERT:
            from gui.convert_window import ConvertWindow

            self.windows[key] = ConvertWindow(self.root, paths or None)
        else:
            self.windows[key] = CleanerWindow(self.root, self.settings, self.log_dir, paths or None,
                                              on_closed=lambda: self.windows.pop(CLEAN, None))

    # ================================================================ 終了
    def _working(self) -> List[object]:
        working = []
        for key in list(self.windows):
            window = self._alive(key)
            if window is not None and window.is_working():
                working.append(window)
        return working

    def _on_close(self) -> None:
        working = self._working()
        if working:
            if not messagebox.askyesno(APP_NAME, "処理中の画面があります。中止して終了しますか？\n"
                                                 "（処理中の 1 枚が終わってから終了します）", parent=self.root):
                return
            for window in working:
                window.stop_work()
            self.closing = True
            for button in self.tile_buttons.values():
                button.configure(state="disabled")
            self._wait_and_close()
            return
        self._quit()

    def _wait_and_close(self) -> None:
        """途中で止めると写真の書き込みが半端になるので、処理が止まるのを待ってから終える。"""
        if self._working():
            self.root.after(200, self._wait_and_close)
            return
        self._quit()

    def _quit(self) -> None:
        self.drop_target.disable()
        self.root.destroy()

    # ================================================================ 設定・ログ
    def _open_settings(self) -> None:
        SettingsDialog(self.root, self.settings, self.log_dir, self._on_settings_saved)

    def _on_settings_saved(self, settings: Settings) -> None:
        self.settings = settings
        self.log_dir = setup_logging(resolve_log_dir(settings.log_folder, config.app_dir()), settings.log_level,
                                     settings.log_keep_days)
        note_activity("待機中")
        message = f"設定を保存しました。\n\nログの保存先：{self.log_dir}"
        if current_log_dir() != resolve_log_dir(settings.log_folder, config.app_dir()):
            message += "\n（指定のフォルダに書き込めないため、別の場所を使っています）"
        if self._alive(CLEAN) is not None:
            message += "\n\n重複削除・GPS/EXIF削除の画面には、次に開いたときから反映されます。"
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

    def _open_folder(self, path: Path) -> None:
        try:
            open_in_explorer(Path(path))
        except Exception as exc:
            messagebox.showerror(APP_NAME, f"フォルダを開けませんでした。\n{describe_error(exc)}", parent=self.root)


def run(settings: Settings, log_dir: Path, initial_sources: Optional[List[Path]] = None,
        previous_exit: Optional[str] = None, on_ready: Optional[Callable[[HomeWindow], None]] = None) -> None:
    root = tk.Tk()
    configure_fonts(root)
    home = HomeWindow(root, settings, log_dir, initial_sources, previous_exit)
    if on_ready:
        on_ready(home)
    root.mainloop()
