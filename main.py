"""Photo Cleaner の起動ファイル。

通常は start.bat をダブルクリックして起動する（コマンド入力は不要）。

【起動に失敗したとき】
フォルダの一部が欠けた・設定ファイルが壊れた・必要な部品が無い、などで本体を組み立てられないときも、
黙って消えず、理由を画面に出して、この PC の中に記録を残す（logs\photocleaner\photocleaner_起動できなかった_PC名.log）。
理由を出しているあいだも、アプリのフォルダの中のファイルを開いたままにしない（作業フォルダも
アプリのフォルダから外す）。理由の画面を閉じれば Python は終わり、フォルダを消したり置き換えたりできる。
"""

from __future__ import annotations

import os
import re
import platform
import sys
import traceback
from datetime import datetime
from pathlib import Path
from typing import List

APP_DIR = Path(__file__).resolve().parent
APP_NAME = "Photo Cleaner"  # config を読めなくても理由を出せるよう、ここにも持つ

# どのフォルダから起動しても core / gui / utils を読み込めるようにする
sys.path.insert(0, str(APP_DIR))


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
        try:
            messagebox.showerror(APP_NAME, message, parent=root)
        finally:
            root.destroy()
    except Exception:
        print(message, file=sys.stderr)


def _leave_app_folder() -> None:
    """作業フォルダをアプリのフォルダから外す（Python が残っているあいだも、フォルダを消せるように）。"""
    for folder in (os.environ.get("LOCALAPPDATA"), os.environ.get("TEMP"), str(Path.home())):
        try:
            if folder and Path(folder).is_dir():
                os.chdir(folder)
                return
        except OSError:
            continue


# ログの置き場所と名前の決まり（utils/log_names.py と同じ。起動に失敗したときは部品が壊れているかもしれないので、
# ここに直接書く。食い違わないことはテストで確かめる）
TOOL_ID = "photocleaner"


def _startup_log_dirs() -> List[Path]:
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share")
    return [APP_DIR / "logs" / TOOL_ID, base / "PhotoCleaner" / "logs" / TOOL_ID]


def write_startup_failure(what: str, exc: BaseException) -> str:
    """起動できなかった理由を、この PC の中に書く（プロジェクトの部品は使わない。壊れているかもしれないので）。

    書いた場所を返す（書けなければ空）。
    """
    # PC の名前（utils/event_rules.safe_name と同じ形）
    pc = re.sub(r'[\\/:*?"<>|\s]+', "_", os.environ.get("COMPUTERNAME") or platform.node() or "PC").strip("_") or "PC"
    text = (f"=== {datetime.now():%Y-%m-%d %H:%M:%S} 起動できませんでした（{what}）\n"
            f"Python {sys.version.split()[0]} / {platform.platform()} / {sys.executable}\n"
            f"アプリのフォルダ: {APP_DIR}\n"
            + "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)) + "\n")
    for folder in _startup_log_dirs():
        try:
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"{TOOL_ID}_起動できなかった_{pc}.log"
            with open(path, "a", encoding="utf-8") as f:
                f.write(text)
            return str(path)
        except OSError:
            continue
    return ""


def startup_failed(what: str, exc: BaseException, event_id: str = "") -> int:
    """起動に失敗した：記録を書き、開いているファイルを閉じ、アプリのフォルダから離れてから理由を出す。"""
    written = write_startup_failure(what, exc)
    try:
        from utils.logging_utils import release_files

        release_files()
    except Exception:  # 部品が壊れていて読めないときは、閉じるものも無い
        pass
    _leave_app_folder()
    message = (f"{APP_NAME} を起動できませんでした（{what}）。\n\n"
               f"理由：{type(exc).__name__}: {exc}\n")
    if event_id:
        message += f"番号：{event_id}\n"
    if isinstance(exc, (ImportError, SyntaxError)):
        message += "\nアプリのフォルダの一部が欠けているか、壊れている可能性があります。フォルダを入れ直してください。\n"
    if written:
        message += f"\n詳しい記録：{written}\n"
    message += "\nこの画面を閉じると、Photo Cleaner は終わります。"
    _show_fatal(message)
    return 1


def startup_paths(argv: List[str]) -> List[Path]:
    """start.bat（または EXE）のアイコンにドロップされた写真・フォルダ。"""
    return [Path(arg.strip().strip('"')) for arg in argv if arg.strip().strip('"')]


def main() -> int:
    # 1) 部品を読み込む（フォルダの一部が欠けた・壊れたときも、黙って消えない）
    try:
        import config
        from utils.logging_utils import (check_previous_run, install_exception_hooks, local_log_dir,
                                         log_environment, mark_clean_exit, resolve_log_dir, setup_logging)
    except Exception as exc:
        return startup_failed("部品を読み込めませんでした", exc)
    try:
        import tkinter  # noqa: F401
    except ImportError:
        print("tkinter が見つかりません。python.org の Windows 用インストーラーで Python を入れ直してください。",
              file=sys.stderr)
        return 1

    # 2) 設定とログの準備
    try:
        settings = config.load_settings()
        log_dir = setup_logging(resolve_log_dir(settings.log_folder, config.app_dir()), settings.log_level,
                                settings.log_keep_days, local_log_dir(config.app_dir()), config.APP_VERSION)
        install_exception_hooks()
    except Exception as exc:
        return startup_failed("設定とログの準備ができませんでした", exc)
    import logging

    logger = logging.getLogger("photo_cleaner")
    log_environment(config.APP_NAME, config.APP_VERSION, settings, config.settings_path())
    for warning in config.LOAD_WARNINGS:
        logger.warning("%s", warning)
    previous = check_previous_run()
    _enable_high_dpi()

    # 3) 画面を組み立てて動かす
    try:
        from gui.home_window import run

        initial = startup_paths(sys.argv[1:])
        if initial:
            logger.info("起動時に指定された写真・フォルダ: %d 件", len(initial),
                        extra={"event": {"type": "startup_paths", "paths": [str(p) for p in initial]}})
        run(settings, log_dir, initial, previous)
    except Exception as exc:
        event_id = ""
        try:
            from utils import event_log

            event_id = str(event_log.failure("起動中にエラーが発生しました", exc, label="起動").get("id", ""))
        except Exception:
            pass
        logger.critical("起動中にエラーが発生しました（番号 %s）:\n%s", event_id, traceback.format_exc(),
                        extra={"event_id": event_id or None})
        return startup_failed("画面を組み立てられませんでした", exc, event_id)
    mark_clean_exit()
    return 0


if __name__ == "__main__":
    sys.exit(main())
