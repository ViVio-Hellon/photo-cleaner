"""Photo Cleaner の起動ファイル。

通常は start.bat をダブルクリックして起動する（コマンド入力は不要）。
"""

from __future__ import annotations

import logging
import sys
import traceback
from pathlib import Path
from typing import List

# どのフォルダから起動しても core / gui / utils を読み込めるようにする
sys.path.insert(0, str(Path(__file__).resolve().parent))

import config  # noqa: E402
from utils.logging_utils import setup_logging  # noqa: E402


def _enable_high_dpi() -> None:
    """Windows の高解像度ディスプレイで文字がぼやけないようにする。"""
    if not sys.platform.startswith("win"):
        return
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass


def _show_fatal(message: str) -> None:
    try:
        import tkinter as tk
        from tkinter import messagebox

        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(config.APP_NAME, message)
        root.destroy()
    except Exception:
        print(message, file=sys.stderr)


def startup_paths(argv: List[str]) -> List[Path]:
    """start.bat（または EXE）のアイコンにドロップされた写真・フォルダ。"""
    return [Path(arg.strip().strip('"')) for arg in argv if arg.strip().strip('"')]


def main() -> int:
    settings = config.load_settings()
    log_dir = config.writable_dir(settings.log_folder)
    log_file = setup_logging(log_dir)
    logger = logging.getLogger("photo_cleaner")
    logger.info("%s %s を起動 (Python %s)", config.APP_NAME, config.APP_VERSION, sys.version.split()[0])
    try:
        import tkinter  # noqa: F401
    except ImportError:
        print("tkinter が見つかりません。python.org の Windows 用インストーラーで Python を入れ直してください。",
              file=sys.stderr)
        return 1
    _enable_high_dpi()
    try:
        from gui.main_window import run

        initial = startup_paths(sys.argv[1:])
        if initial:
            logger.info("起動時に指定された写真・フォルダ: %d 件", len(initial))
        run(settings, log_dir, initial)
    except Exception:
        logger.error("起動中にエラーが発生しました:\n%s", traceback.format_exc())
        _show_fatal(f"Photo Cleaner を起動できませんでした。\n\n詳しくは次のログを確認してください。\n{log_file}")
        return 1
    logger.info("終了")
    return 0


if __name__ == "__main__":
    sys.exit(main())
