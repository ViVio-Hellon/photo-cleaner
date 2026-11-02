"""設定画面（ログの出力パス・詳しさ・保存日数）。

ログの出力パスは日報複合ツールと同じ考え方: 指定したフォルダの中に photocleaner フォルダを作って書く。
空ならこの端末の logs。変更は config/settings.json（log_dir）に保存し、ログの書き先はその場で移す。
"""

from __future__ import annotations

import logging
from datetime import datetime
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Callable

import config
from config import APP_NAME, LOG_LEVELS, Settings
from utils import log_names
from utils.logging_utils import log_root, log_status, tool_log_dir

logger = logging.getLogger(__name__)


class SettingsDialog(tk.Toplevel):
    def __init__(self, parent: tk.Misc, settings: Settings, current_log_dir: Path,
                 on_saved: Callable[[Settings], None]):
        super().__init__(parent)
        self.title("設定")
        self.transient(parent)
        self.resizable(False, False)
        self.settings = settings
        self.on_saved = on_saved

        self.var_folder = tk.StringVar(value=settings.log_dir)
        self.var_level = tk.StringVar(value=settings.log_level)
        self.var_days = tk.StringVar(value=str(settings.log_keep_days))
        self.var_resolved = tk.StringVar()

        frame = ttk.Frame(self, padding=16)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)

        ttk.Label(frame, text="ログ", style="Value.TLabel").grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Label(frame, text="ログの出力パス：").grid(row=1, column=0, sticky="w", pady=(8, 0))
        entry = ttk.Entry(frame, textvariable=self.var_folder, width=56)
        entry.grid(row=1, column=1, sticky="ew", pady=(8, 0))
        ttk.Button(frame, text="参照", command=self._browse).grid(row=1, column=2, padx=(6, 0), pady=(8, 0))
        ttk.Button(frame, text="空にする（この端末の logs）", command=lambda: self.var_folder.set("")).grid(
            row=2, column=1, sticky="w", pady=(4, 0))
        ttk.Label(frame, textvariable=self.var_resolved, style="Sub.TLabel", wraplength=520, justify="left").grid(
            row=3, column=1, columnspan=2, sticky="w", pady=(4, 0))
        state = log_status()
        ttk.Label(frame, text="この中に「photocleaner」フォルダを作り、その中に「photocleaner_」で始まる名前で書きます"
                              "（出力パスの直下には置きません）。空なら、この端末の logs に書きます。"
                              "相対パスはアプリのフォルダから。%LOCALAPPDATA% などの環境変数も使えます。\n"
                              "日報などほかのツールと同じ共有フォルダ（\\\\サーバー\\共有\\logs など）にすると、"
                              "ツールごとのフォルダ（nippou・photocleaner …）に分かれて並びます。ファイル名に PC の名前"
                              f"（この PC は {state['terminal']}）が入るので、何台で同じフォルダにしても混ざりません。",
                  style="Sub.TLabel", wraplength=520, justify="left").grid(row=4, column=1, columnspan=2, sticky="w",
                                                                           pady=(4, 0))
        where = f"いま書いている先：{state['writing_to'] or current_log_dir}"
        if state["fallback"]:
            where += (f"\n※ {state['fallback']}。いまはこの端末の中に書いていて、"
                      "5 分ごとに出力パスを試し直します。")
        else:
            where += f"\n出力パスに書けないとき（共有フォルダに届かないなど）は、この端末の中（{state['local_dir']}）に書きます。"
        ttk.Label(frame, text=where, style="Sub.TLabel", wraplength=520, justify="left").grid(
            row=5, column=1, columnspan=2, sticky="w", pady=(4, 0))

        ttk.Label(frame, text="詳しさ：").grid(row=6, column=0, sticky="w", pady=(12, 0))
        level = ttk.Combobox(frame, textvariable=self.var_level, values=LOG_LEVELS, state="readonly", width=8)
        level.grid(row=6, column=1, sticky="w", pady=(12, 0))
        ttk.Label(frame, text="「詳細」は1枚ごとの解析結果や重複の判定理由も記録します（ログが大きくなります）。",
                  style="Sub.TLabel", wraplength=520).grid(row=7, column=1, columnspan=2, sticky="w")

        ttk.Label(frame, text="保存日数：").grid(row=8, column=0, sticky="w", pady=(12, 0))
        days = ttk.Spinbox(frame, from_=0, to=3650, textvariable=self.var_days, width=8)
        days.grid(row=8, column=1, sticky="w", pady=(12, 0))
        ttk.Label(frame, text="これより古いログとレポート（CSV）は、起動時に削除します（この PC の分だけ。"
                              "エラーの記録は 180 日より短くはしません）。0にすると削除しません。",
                  style="Sub.TLabel", wraplength=520).grid(row=9, column=1, columnspan=2, sticky="w")

        buttons = ttk.Frame(frame)
        buttons.grid(row=10, column=0, columnspan=3, sticky="e", pady=(16, 0))
        ttk.Button(buttons, text="保存", command=self._save).pack(side="left")
        ttk.Button(buttons, text="キャンセル", command=self.destroy).pack(side="left", padx=(6, 0))

        self.var_folder.trace_add("write", lambda *a: self._show_resolved())
        self._show_resolved()
        self.grab_set()
        entry.focus_set()

    def _show_resolved(self) -> None:
        folder = tool_log_dir(self.var_folder.get(), config.app_dir())
        example = log_names.log_file(datetime.now().date(), log_status()["terminal_tag"])
        head = "（空：この端末の logs）\n" if not self.var_folder.get().strip() else ""
        self.var_resolved.set(f"{head}書く場所：\n　{folder}\nファイルの例：\n　{example}")

    def _browse(self) -> None:
        current = log_root(self.var_folder.get(), config.app_dir())
        path = filedialog.askdirectory(parent=self, title="ログの出力パスを選択",
                                       initialdir=str(current if current.exists() else config.app_dir()))
        if path:
            self.var_folder.set(path)

    def _save(self) -> None:
        folder_text = self.var_folder.get().strip().strip('"')  # 空ならこの端末の logs
        try:
            keep_days = int(self.var_days.get())
            if keep_days < 0:
                raise ValueError
        except ValueError:
            messagebox.showwarning(APP_NAME, "保存日数は 0 以上の整数で入力してください。", parent=self)
            return
        folder = tool_log_dir(folder_text, config.app_dir())
        problem = _cannot_write(folder) if folder_text else ""  # 空（この端末の logs）は、書けなければ自動で逃げる
        if problem:
            # 共有フォルダが一時的に届かないこともあるので、決めるのは人（書けるまではこの端末の中に書く）
            if not messagebox.askyesno(APP_NAME, f"このフォルダには、いま書き込めません。\n{folder}\n\n{problem}\n\n"
                                                 "それでもこの出力パスにしますか？\n（書けないあいだは、この端末の中の"
                                                 f"logs（{tool_log_dir('', config.app_dir())}）に書き、5 分ごとに"
                                                 "出力パスを試し直します）",
                                       icon="warning", parent=self):
                return
        updates = {"log_dir": folder_text, "log_level": self.var_level.get(), "log_keep_days": keep_days}
        try:
            config.save_settings(updates, remove=[config.LEGACY_LOG_KEY])
        except OSError as exc:
            messagebox.showerror(APP_NAME, f"設定を保存できませんでした。\n{exc}", parent=self)
            return
        self.settings.log_dir = folder_text
        self.settings.log_level = self.var_level.get()
        self.settings.log_keep_days = keep_days
        logger.info("設定を変更しました: %s", updates, extra={"event": {"type": "settings_changed", **updates}})
        self.on_saved(self.settings)
        self.destroy()


def _cannot_write(folder: Path) -> str:
    """フォルダに書けなければ、その理由（書ければ空）。"""
    try:
        folder.mkdir(parents=True, exist_ok=True)
        probe = folder / ".write_test"
        probe.write_bytes(b"")
        probe.unlink()
        return ""
    except OSError as exc:
        return str(exc) or type(exc).__name__
