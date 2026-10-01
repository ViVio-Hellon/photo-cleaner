"""ログ出力（エラーを後から追いかけ、なぜなぜ分析できるようにする）。

出力するもの（保存先は設定で変更できる）:
    photo_cleaner_YYYYMMDD.log    … 人が読むためのログ（日付ごと）
    photo_cleaner_YYYYMMDD.jsonl  … 1 行 1 件の詳しい記録（Excel や検索ツールで分析しやすい形）
    crash.log                     … プログラムが異常終了したときの記録
    running.json                  … 起動中の印（正常終了で消える。残っていれば前回は異常終了）

すべての行に「実行 ID」を付ける。読み込み・処理・変換のたびに新しい ID になり、
画面・CSV レポート・ログで同じ ID を使うので、どの操作で起きたかをたどれる。
"""

from __future__ import annotations

import contextlib
import faulthandler
import json
import locale
import logging
import os
import platform
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Iterator, Optional

LOG_PREFIX = "photo_cleaner_"
_MARKER = "running.json"
_KEEP_PATTERNS = ("photo_cleaner_*.log", "photo_cleaner_*.jsonl", "処理結果_*.csv", "変換結果_*.csv",
                  "なぜなぜ分析_*.csv")

_local = threading.local()
_state = {"dir": None, "handlers": [], "crash_file": None}


# ---------------------------------------------------------------- 実行 ID

def new_run_id(kind: str) -> str:
    """例: 20261001-143012-analyze-3f9a"""
    return f"{datetime.now():%Y%m%d-%H%M%S}-{kind}-{uuid.uuid4().hex[:4]}"


def current_run_id() -> str:
    return getattr(_local, "run_id", "-")


@contextlib.contextmanager
def run_context(kind: str, run_id: Optional[str] = None) -> Iterator[str]:
    """この中で出したログに実行 ID を付ける（スレッドごと）。"""
    previous = getattr(_local, "run_id", None)
    _local.run_id = run_id or new_run_id(kind)
    started = time.monotonic()
    try:
        yield _local.run_id
    finally:
        logging.getLogger("photo_cleaner.run").debug("実行 %s の所要時間 %.2f 秒", _local.run_id,
                                                      time.monotonic() - started)
        _local.run_id = previous


class _RunIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "run_id"):
            record.run_id = current_run_id()
        return True


# ---------------------------------------------------------------- 出力形式

class JsonLinesFormatter(logging.Formatter):
    """1 行 1 件の JSON。extra={"event": {...}} の内容もそのまま記録する。"""

    def format(self, record: logging.LogRecord) -> str:
        data = {
            "time": datetime.fromtimestamp(record.created).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "run_id": getattr(record, "run_id", "-"),
            "logger": record.name,
            "thread": record.threadName,
            "message": record.getMessage(),
        }
        event = getattr(record, "event", None)
        if isinstance(event, dict):
            data.update(event)
        if record.exc_info and "technical" not in data:
            data["traceback"] = self.formatException(record.exc_info)
        return json.dumps(data, ensure_ascii=False, default=str)


class _DailyFileHandler(logging.FileHandler):
    """日付が変わったら、新しい日付のファイルへ切り替える。"""

    def __init__(self, folder: Path, suffix: str):
        self.folder = folder
        self.suffix = suffix
        self.day = datetime.now().strftime("%Y%m%d")
        super().__init__(self._path(), encoding="utf-8", delay=True)

    def _path(self) -> str:
        return str(self.folder / f"{LOG_PREFIX}{self.day}{self.suffix}")

    def emit(self, record: logging.LogRecord) -> None:
        day = datetime.now().strftime("%Y%m%d")
        if day != self.day:
            self.acquire()
            try:
                self.close()
                self.day = day
                self.baseFilename = os.path.abspath(self._path())
            finally:
                self.release()
        super().emit(record)


TEXT_FORMAT = "%(asctime)s.%(msecs)03d [%(levelname)s] [%(run_id)s] %(name)s: %(message)s"


# ---------------------------------------------------------------- 設定

def resolve_log_dir(setting: str, app_dir: Path) -> Path:
    """設定の文字列からログフォルダを決める。%LOCALAPPDATA% や ~ も使える。相対パスはアプリのフォルダから。"""
    text = os.path.expandvars(os.path.expanduser((setting or "logs").strip().strip('"')))
    path = Path(text)
    return path if path.is_absolute() else app_dir / path


def _writable(folder: Path) -> bool:
    try:
        folder.mkdir(parents=True, exist_ok=True)
        probe = folder / f".write_test_{os.getpid()}"
        probe.write_bytes(b"")
        probe.unlink()
        return True
    except OSError:
        return False


def fallback_log_dir() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share")
    return base / "PhotoCleaner" / "logs"


def setup_logging(log_dir: Path, level: str = "標準", keep_days: int = 90) -> Path:
    """ログ出力を設定する（何度呼んでもよい。保存先を変えたときも呼び直す）。

    指定のフォルダに書き込めないときは、ユーザーのフォルダ（%LOCALAPPDATA%）に切り替える。
    戻り値は実際に使うフォルダ。
    """
    requested = Path(log_dir)
    folder = requested if _writable(requested) else fallback_log_dir()
    folder.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger()
    for handler in _state["handlers"]:
        root.removeHandler(handler)
        handler.close()
    root.setLevel(logging.DEBUG if level == "詳細" else logging.INFO)

    text = _DailyFileHandler(folder, ".log")
    text.setFormatter(logging.Formatter(TEXT_FORMAT, datefmt="%Y-%m-%d %H:%M:%S"))
    jsonl = _DailyFileHandler(folder, ".jsonl")
    jsonl.setFormatter(JsonLinesFormatter())
    for handler in (text, jsonl):
        handler.addFilter(_RunIdFilter())
        root.addHandler(handler)
    _state["handlers"] = [text, jsonl]
    _state["dir"] = folder

    _enable_crash_log(folder)
    if folder != requested:
        logging.getLogger("photo_cleaner").warning(
            "設定のログフォルダ %s に書き込めないため、%s に保存します", requested, folder)
    removed = cleanup_old_logs(folder, keep_days)
    if removed:
        logging.getLogger("photo_cleaner").info("保存日数（%d 日）を過ぎたログを %d 件削除しました", keep_days, removed)
    return folder


def current_log_dir() -> Optional[Path]:
    return _state["dir"]


def _enable_crash_log(folder: Path) -> None:
    """ctypes で Windows の機能を呼ぶ部分などで、Python ごと落ちた場合の記録。"""
    try:
        if _state["crash_file"] is not None:
            faulthandler.disable()
            _state["crash_file"].close()
        crash = open(folder / "crash.log", "a", encoding="utf-8")
        crash.write(f"\n=== {datetime.now():%Y-%m-%d %H:%M:%S} 起動 (pid {os.getpid()}) ===\n")
        crash.flush()
        faulthandler.enable(file=crash, all_threads=True)
        _state["crash_file"] = crash
    except (OSError, RuntimeError, ValueError):
        pass


def cleanup_old_logs(folder: Path, keep_days: int) -> int:
    """保存日数を過ぎたログ・レポートを削除する（このツールが作ったファイルだけ）。"""
    if keep_days <= 0:
        return 0
    limit = time.time() - keep_days * 86400
    removed = 0
    for pattern in _KEEP_PATTERNS:
        for path in folder.glob(pattern):
            try:
                if path.is_file() and path.stat().st_mtime < limit:
                    path.unlink()
                    removed += 1
            except OSError:
                pass
    return removed


# ---------------------------------------------------------------- 起動・終了の記録

def log_environment(app_name: str, version: str, settings: object, settings_file: Path) -> None:
    """起動時に、動作環境と設定を記録する（不具合の再現に必要な情報）。"""
    logger = logging.getLogger("photo_cleaner.env")
    info = {
        "app": f"{app_name} {version}",
        "python": sys.version.replace("\n", " "),
        "executable": sys.executable,
        "frozen": bool(getattr(sys, "frozen", False)),
        "platform": platform.platform(),
        "windows": getattr(sys, "getwindowsversion", lambda: None)() and str(sys.getwindowsversion()),
        "machine": platform.machine(),
        "encoding": locale.getpreferredencoding(False),
        "cwd": os.getcwd(),
        "log_dir": str(_state["dir"]),
        "settings_file": str(settings_file),
        "settings": getattr(settings, "__dict__", str(settings)),
    }
    logger.info("起動: %s / Python %s / %s", info["app"], sys.version.split()[0], info["platform"],
                extra={"event": {"type": "startup", "environment": info}})


def check_previous_run(folder: Path) -> Optional[str]:
    """前回が異常終了していたら、その説明を返す。今回の起動の印も作る。"""
    marker = folder / _MARKER
    message = None
    if marker.exists():
        try:
            previous = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            previous = {}
        message = (f"前回（{previous.get('started', '不明')} 起動）の Photo Cleaner は正常に終了しませんでした。"
                   f"最後の操作: {previous.get('activity', '不明')}")
        logging.getLogger("photo_cleaner").warning("%s", message, extra={"event": {
            "type": "previous_abnormal_exit", "previous": previous,
            "crash_log_tail": _tail(folder / "crash.log", 4000)}})
    _write_marker(folder, "起動")
    return message


def note_activity(activity: str) -> None:
    """いま何をしているかを印に書く（異常終了したときに「最後の操作」として分かる）。"""
    folder = _state["dir"]
    if folder is not None:
        _write_marker(folder, activity)


def mark_clean_exit() -> None:
    folder = _state["dir"]
    if folder is not None:
        try:
            (folder / _MARKER).unlink()
        except OSError:
            pass
    logging.getLogger("photo_cleaner").info("正常終了")


def _write_marker(folder: Path, activity: str) -> None:
    data = {"pid": os.getpid(), "started": getattr(_write_marker, "started", None) or
            datetime.now().isoformat(timespec="seconds"), "activity": activity,
            "updated": datetime.now().isoformat(timespec="seconds"), "run_id": current_run_id()}
    _write_marker.started = data["started"]  # type: ignore[attr-defined]
    try:
        (folder / _MARKER).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def _tail(path: Path, size: int) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - size))
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def install_exception_hooks() -> None:
    """どこでも捕まえられなかった例外も、ログに残す。"""
    logger = logging.getLogger("photo_cleaner.uncaught")

    def hook(exc_type, exc, tb):
        logger.critical("捕捉されなかったエラー: %s: %s", exc_type.__name__, exc, exc_info=(exc_type, exc, tb))

    sys.excepthook = hook

    def thread_hook(args):
        if args.exc_type is SystemExit:
            return
        logger.critical("スレッド %s で捕捉されなかったエラー: %s", getattr(args.thread, "name", "?"), args.exc_value,
                        exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    threading.excepthook = thread_hook

