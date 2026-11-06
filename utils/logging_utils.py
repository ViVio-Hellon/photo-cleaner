"""ログ出力（エラーを後から追いかけ、なぜなぜ分析できるようにする）。

置き場所と名前の決まりは utils/log_names.py（日報複合ツール all-tools に合わせる）。
設定の「ログの保存先」（出力パス）の中に photocleaner フォルダを作り、その中に書く。ファイル名は
必ず photocleaner_ で始まり、PC の名前が入るので、何台の PC・何個のツールが同じ出力パスに書いても混ざらない:
    photocleaner_PC名_YYYYMMDD.log             … 人が読むためのログ（日付ごと）
    photocleaner_記録_PC名_YYYYMMDD.jsonl      … 1 行 1 件の詳しい記録（Excel や検索ツールで分析しやすい形）
    photocleaner_出来事_YYYY-MM-DD_PC名.jsonl  … エラー・警告・操作を番号つきで（なぜなぜ用。utils/event_log.py）
    photocleaner_なぜなぜ_PC名.jsonl           … 書いてもらったなぜなぜ

この PC の中のフォルダ（logs\\photocleaner）にだけ置くもの（共有に届かなくても書けるように）:
    photocleaner_異常終了_PC名.log  … プログラムが異常終了したときの記録
    photocleaner_起動中_PC名.json   … 起動中の印（正常終了で消える。残っていれば前回は異常終了）

前の場所（出力パスの直下・logs の直下）に前の名前で書いていたものは、移さない・消さない・もう書かない。
保存日数を過ぎた分の片付けでは、自分の（この PC の）ものだけを対象にする。

すべての行に「実行 ID」を付ける。読み込み・処理・変換のたびに新しい ID になり、
画面・CSV レポート・ログで同じ ID を使うので、どの操作で起きたかをたどれる。

書くのは裏のスレッド（utils/log_writer.py）。共有フォルダに届かなくても画面を待たせず、
書けなければこの PC の中へ書き、5 分後にもう一度保存先を試す。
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
from typing import Iterator, List, Optional

from utils import event_log, log_writer
from utils import log_names as names

_local = threading.local()
_state = {"dir": None, "local": None, "legacy": [], "handlers": [], "crash_file": None, "marker_owner": True}


def terminal_tag() -> str:
    """ファイル名に入れる PC の名前。"""
    return event_log.terminal_tag()


def _marker_name() -> str:
    return names.running_file(terminal_tag())


def crash_log_name() -> str:
    return names.crash_file(terminal_tag())


# ---------------------------------------------------------------- 実行 ID

def new_run_id(kind: str) -> str:
    """例: 20261001-143012-analyze-3f9a"""
    return f"{datetime.now():%Y%m%d-%H%M%S}-{kind}-{uuid.uuid4().hex[:4]}"


def current_run_id() -> str:
    return getattr(_local, "run_id", None) or "-"


def current_run_kind() -> str:
    return getattr(_local, "run_kind", None) or ""


@contextlib.contextmanager
def run_context(kind: str, run_id: Optional[str] = None) -> Iterator[str]:
    """この中で出したログに実行 ID を付ける（スレッドごと）。"""
    previous = (getattr(_local, "run_id", None), getattr(_local, "run_kind", None))
    _local.run_id = run_id or new_run_id(kind)
    _local.run_kind = kind
    started = time.monotonic()
    try:
        yield _local.run_id
    finally:
        logging.getLogger("photo_cleaner.run").debug("実行 %s の所要時間 %.2f 秒", _local.run_id,
                                                      time.monotonic() - started)
        _local.run_id, _local.run_kind = previous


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
        if getattr(record, "event_id", None):
            data["event_id"] = record.event_id
        if record.exc_info and "technical" not in data:
            data["traceback"] = self.formatException(record.exc_info)
        return json.dumps(data, ensure_ascii=False, default=str)


class _DailyHandler(logging.Handler):
    """日付ごと・PC ごとのファイルへ。書くのは裏のスレッド（utils/log_writer.py）で、ここは列に置くだけ。"""

    def __init__(self, folder: Path, local: Path, suffix: str):
        super().__init__()
        self.folder, self.local, self.suffix = folder, local, suffix

    def file_name(self, when: Optional[datetime] = None) -> str:
        day = (when or datetime.now()).date()
        return names.log_file(day, terminal_tag()) if self.suffix == ".log" else names.record_file(day, terminal_tag())

    def emit(self, record: logging.LogRecord) -> None:
        try:
            text = self.format(record) + "\n"
            log_writer.put(self.file_name(datetime.fromtimestamp(record.created)), text, self.folder, self.local)
        except Exception:
            self.handleError(record)


TEXT_FORMAT = "%(asctime)s.%(msecs)03d [%(levelname)s] [%(run_id)s] %(name)s: %(message)s"


# ---------------------------------------------------------------- 設定

def resolve_log_dir(setting: str, app_dir: Path) -> Path:
    """設定の文字列から、ログの出力パスを決める。%LOCALAPPDATA% や ~ も使える。相対パスはアプリのフォルダから。

    実際に書くのは、この中の photocleaner フォルダ（tool_log_dir）。"""
    text = os.path.expandvars(os.path.expanduser((setting or "logs").strip().strip('"')))
    path = Path(text)
    return path if path.is_absolute() else app_dir / path


def log_root(setting: str, app_dir: Path) -> Path:
    """設定の「ログの出力パス」。空ならこの端末の logs（local_log_dir）。"""
    if not (setting or "").strip().strip('"'):
        return local_log_dir(app_dir)
    return resolve_log_dir(setting, app_dir)


def tool_log_dir(setting: str, app_dir: Path) -> Path:
    """設定の出力パスの中の、このツールのフォルダ（実際に書く場所）。"""
    return names.tool_dir(log_root(setting, app_dir))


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


def local_log_dir(app_dir: Path) -> Path:
    """この PC の中のログの出力パス（保存先に書けないときの逃げ先。異常終了の記録もここ）。

    アプリのフォルダの logs。書けなければ（読み取り専用の場所に置いたときなど）%LOCALAPPDATA%。
    実際に書くのは、この中の photocleaner フォルダ（logs\\photocleaner\\photocleaner_…）。
    """
    folder = Path(app_dir) / "logs"
    return folder if _writable(names.tool_dir(folder)) else fallback_log_dir()


def setup_logging(log_dir: Path, level: str = "標準", keep_days: int = 90, local_dir: Optional[Path] = None,
                  version: str = "") -> Path:
    """ログ出力を設定する（何度呼んでもよい。保存先を変えたときも呼び直す）。

    log_dir はログの出力パス、local_dir は書けないときの逃げ先の出力パス（この PC の中。省略すると
    %LOCALAPPDATA%）。どちらも、その中の photocleaner フォルダに書く（utils/log_names.py）。
    起動のときに保存先に書けなければ、はじめから逃げ先に書く。戻り値は実際に書くフォルダ。
    起動のあとで書けなくなったとき（共有フォルダが切れたなど）は、裏のスレッドが逃げ先へ書き、
    5 分ごとに保存先を試し直す（utils/log_writer.py）。
    """
    requested_root = Path(log_dir)
    local_root = Path(local_dir) if local_dir is not None else fallback_log_dir()
    local = names.tool_dir(local_root)
    if not _writable(local):
        local_root = fallback_log_dir()
        local = names.tool_dir(local_root)
        local.mkdir(parents=True, exist_ok=True)
    requested = names.tool_dir(requested_root)
    folder = requested if _writable(requested) else local
    # 前の場所（出力パスの直下・この PC の logs の直下）。読む・片付けるときだけ見る（書かない）
    legacy = []
    for root, this_pc_only in ((requested_root, False), (local_root, True)):
        if all(root != d for d, _ in legacy):
            legacy.append((root, this_pc_only))
    log_writer.reset()

    root = logging.getLogger()
    for handler in _state["handlers"]:
        root.removeHandler(handler)
        handler.close()
    root.setLevel(logging.DEBUG if level == "詳細" else logging.INFO)

    text = _DailyHandler(folder, local, ".log")
    text.setFormatter(logging.Formatter(TEXT_FORMAT, datefmt="%Y-%m-%d %H:%M:%S"))
    jsonl = _DailyHandler(folder, local, ".jsonl")
    jsonl.setFormatter(JsonLinesFormatter())
    for handler in (text, jsonl):
        handler.addFilter(_RunIdFilter())
        root.addHandler(handler)
    _state["handlers"] = [text, jsonl]
    previous = _state["dir"]
    _state["dir"] = folder
    _state["local"] = local
    _state["legacy"] = legacy

    event_log.configure(folder, local, keep_days, version, legacy=[d for d, _ in legacy])
    event_log.install()
    _enable_crash_log(local)
    if folder != requested:
        logging.getLogger("photo_cleaner").warning(
            "設定のログフォルダ %s に書き込めないため、%s に保存します", requested, folder)
    if previous is not None and previous != folder:
        event_log.note(f"ログの書き先を移しました: {previous} → {folder}", label="ログの出力パスを変えた")
    removed = cleanup_old_logs(folder, keep_days, extra_dirs=[local], legacy_dirs=legacy)
    if removed:
        logging.getLogger("photo_cleaner").info("保存日数（%d 日）を過ぎたログを %d 件削除しました", keep_days, removed)
    return folder


def shutdown_logging() -> None:
    """書き残しを書いてから、ログの出力を外す（テストの後片付けなど）。"""
    log_writer.flush(5.0)
    root = logging.getLogger()
    for handler in _state["handlers"]:
        root.removeHandler(handler)
        handler.close()
    _state["handlers"] = []
    event_log.disable()
    if _state["crash_file"] is not None:
        try:
            faulthandler.disable()
            _state["crash_file"].close()
        except (OSError, ValueError):
            pass
        _state["crash_file"] = None
    _state["dir"] = _state["local"] = None
    _state["legacy"] = []


def current_log_dir() -> Optional[Path]:
    return _state["dir"]


def current_local_dir() -> Optional[Path]:
    return _state["local"]


def log_status() -> dict:
    """いまの保存先・逃げ先・この PC の名前、保存先に書けていないならその理由（設定画面に出す）。"""
    return event_log.status()


def flush_logs(timeout: float = 5.0) -> bool:
    """まだ書いていないログを書き終えるまで待つ。"""
    return log_writer.flush(timeout)


def _enable_crash_log(folder: Path) -> None:
    """ctypes で Windows の機能を呼ぶ部分などで、Python ごと落ちた場合の記録。"""
    try:
        if _state["crash_file"] is not None:
            faulthandler.disable()
            _state["crash_file"].close()
        crash = open(folder / crash_log_name(), "a", encoding="utf-8")
        crash.write(f"\n=== {datetime.now():%Y-%m-%d %H:%M:%S} 起動 (pid {os.getpid()}) ===\n")
        crash.flush()
        faulthandler.enable(file=crash, all_threads=True)
        _state["crash_file"] = crash
    except (OSError, RuntimeError, ValueError):
        pass


def cleanup_old_logs(folder: Path, keep_days: int, extra_dirs: Optional[List[Path]] = None,
                     legacy_dirs: Optional[List] = None) -> int:
    """保存日数を過ぎたログ・レポートを削除する（このツールが、この PC で作ったファイルだけ）。

    folder・extra_dirs（このツールのフォルダ）はいまの名前のもの、legacy_dirs（前の場所。
    (フォルダ, この PC だけのフォルダか) の組）は前の名前のものを見る。どれも、そのフォルダの直下だけを
    見て、下のフォルダ（ほかのツールの nippou\\ など）には入らない。ほかの PC・ほかのツールのファイルは消さない。
    """
    if keep_days <= 0:
        return 0
    limit = time.time() - keep_days * 86400
    tag = terminal_tag()
    targets = [(Path(d), lambda name: names.is_own_file(name, tag)) for d in [folder] + list(extra_dirs or [])]
    for item in legacy_dirs or []:
        root, this_pc_only = item if isinstance(item, tuple) else (item, False)
        targets.append((Path(root), lambda name, only=this_pc_only: names.is_own_legacy_file(name, tag, only)))
    removed, seen = 0, set()
    for directory, mine in targets:
        try:
            entries = list(os.scandir(directory))
        except OSError:
            continue
        for entry in entries:
            try:
                key = os.path.normcase(os.path.abspath(entry.path))
                if key in seen or not mine(entry.name) or not entry.is_file(follow_symlinks=False):
                    continue
                seen.add(key)
                if entry.stat().st_mtime < limit:
                    os.unlink(entry.path)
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
        "local_log_dir": str(_state["local"]),
        "terminal": event_log.terminal_name(),
        "user": event_log.user_name(),
        "settings_file": str(settings_file),
        "settings": getattr(settings, "__dict__", str(settings)),
    }
    logger.info("起動: %s / Python %s / %s", info["app"], sys.version.split()[0], info["platform"],
                extra={"event": {"type": "startup", "environment": info}})
    event_log.note(f"起動しました（{info['app']}・Python {sys.version.split()[0]}）", label="起動")


def check_previous_run(folder: Optional[Path] = None) -> Optional[str]:
    """前回が異常終了していたら、その説明を返す。今回の起動の印も作る（印はこの PC の中のログフォルダ）。"""
    folder = folder or _state["local"] or _state["dir"]
    if folder is None:
        return None
    marker = folder / _marker_name()
    message = None
    _state["marker_owner"] = True
    previous: dict = {}
    if marker.exists():
        try:
            previous = json.loads(marker.read_text(encoding="utf-8"))
            if not isinstance(previous, dict):
                previous = {}
        except (OSError, ValueError):
            previous = {}
        try:
            written = marker.stat().st_mtime
        except OSError:
            written = None
    if marker.exists() and still_running(previous, written):
        # もう 1 つの Photo Cleaner が動いている（二重に起動した）。異常終了ではないので知らせない。
        # 印はその起動のもの：こちらは書き換えない・消さない
        _state["marker_owner"] = False
        logging.getLogger("photo_cleaner").info("ほかの Photo Cleaner が動いています（pid %s）", previous.get("pid"))
        return None
    if marker.exists():
        message = (f"前回（{previous.get('started', '不明')} 起動）の Photo Cleaner は正常に終了しませんでした。"
                   f"最後の操作: {previous.get('activity', '不明')}")
        tail = _tail(folder / crash_log_name(), 4000)
        # なぜなぜの対象にする（番号を付けて、画面にも出す）
        event = event_log.failure(message, label="前回の異常終了", stage=str(previous.get("activity", "")),
                                  run_id=str(previous.get("run_id", "") or ""), trace=tail,
                                  where=f"{folder / crash_log_name()}（異常終了の記録）")
        message += f"\n番号：{event['id']}"
        logging.getLogger("photo_cleaner").warning("%s", message, extra={"event_id": event["id"], "event": {
            "type": "previous_abnormal_exit", "previous": previous, "crash_log_tail": tail}})
    _write_marker(folder, "起動")
    return message


def note_activity(activity: str) -> None:
    """いま何をしているかを印に書く（異常終了したときに「最後の操作」として分かる）。"""
    folder = _state["local"] or _state["dir"]
    if folder is not None:
        _write_marker(folder, activity)


def mark_clean_exit() -> None:
    folder = _state["local"] or _state["dir"]
    if folder is not None:
        try:
            _remove_marker(folder)
        except OSError:
            pass
    logging.getLogger("photo_cleaner").info("正常終了")
    event_log.note("終了しました", label="終了")
    log_writer.flush(5.0)


def mark_forced_exit(reason: str) -> str:
    """処理が止まらないため、強制的に終える前に呼ぶ。出来事（番号つき）に残し、書き終えるのを待つ。

    起動中の印は消す（次の起動で「正常に終了しませんでした」と二重に知らせない。理由はここで残す）。
    戻り値は出来事の番号。
    """
    event = event_log.failure(f"処理が止まらないため、強制的に終了しました（{reason}）", label="強制終了",
                              stage="終了", remedy="止まらなかった処理（それまでの経過）を確かめてください。"
                                                 "元の写真は変わっていません（書きかけの一時ファイル .~名前.partial が"
                                                 "残ることがあります）。")
    logging.getLogger("photo_cleaner").warning("処理が止まらないため、強制的に終了します: %s（番号 %s）", reason,
                                               event.get("id", ""), extra={"event_id": event.get("id") or None})
    folder = _state["local"] or _state["dir"]
    if folder is not None:
        try:
            _remove_marker(folder)
        except OSError:
            pass
    log_writer.flush(5.0)
    return str(event.get("id", ""))


def release_files() -> None:
    """起動に失敗したとき：アプリのフォルダの中で開いたままのファイルを閉じる（理由を出しているあいだも、
    アプリのフォルダを消したり置き換えたりできるように）。ログは書き終えてから閉じる。

    起動中の印も消す（失敗はもう記録したので、次の起動で「正常に終了しませんでした」と二重に知らせない）。
    """
    folder = _state["local"] or _state["dir"]
    if folder is not None:
        try:
            _remove_marker(folder)
        except OSError:
            pass
    shutdown_logging()


def process_start_time(pid: int) -> Optional[float]:
    """プロセスが起動した時刻（エポック秒）。そのプロセスが無い・調べられなければ None。

    Windows はプロセスの番号を使い回すので、番号だけでは「同じプロセス」と言えない。番号と起動時刻を組で見る。
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    if sys.platform.startswith("win"):
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        kernel32.GetProcessTimes.restype = wintypes.BOOL
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            code = wintypes.DWORD()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value != 259:  # STILL_ACTIVE
                return None
            times = [wintypes.FILETIME() for _ in range(4)]
            if not kernel32.GetProcessTimes(handle, *[ctypes.byref(t) for t in times]):
                return None
            ft = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
            return ft / 10_000_000 - 11_644_473_600
        finally:
            kernel32.CloseHandle(handle)
    try:  # Linux（開発環境）
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        boot = next(float(line.split()[1]) for line in Path("/proc/stat").read_text().splitlines()
                    if line.startswith("btime"))
        return boot + int(fields[19]) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, StopIteration):
        return None


START_TOLERANCE = 2.0  # 起動時刻の食い違いを許す秒数（丸め）


def still_running(marker: dict, written: Optional[float] = None) -> bool:
    """印を書いたプロセスがまだ動いているか。番号と起動時刻の両方が合うときだけ「動いている」。

    起動時刻の無い前の版の印は、「印を書いた時刻より後に起動したプロセスは、書いた本人ではない」とみなす。
    """
    try:
        pid = int(marker.get("pid") or 0)
    except (TypeError, ValueError):
        return False
    if pid <= 0 or pid == os.getpid():
        return False
    started = process_start_time(pid)
    if started is None:
        return False
    recorded = marker.get("process_started")
    if isinstance(recorded, (int, float)):
        return abs(started - recorded) <= START_TOLERANCE
    return written is not None and started <= written + START_TOLERANCE


def _remove_marker(folder: Path) -> None:
    if not _state.get("marker_owner", True):
        return  # ほかの起動の印
    try:
        (folder / _marker_name()).unlink()
    except OSError:
        pass


def _write_marker(folder: Path, activity: str) -> None:
    if not _state.get("marker_owner", True):
        return  # ほかの起動が動いている：その印を書き換えない
    data = {"pid": os.getpid(), "process_started": process_start_time(os.getpid()), "started": getattr(_write_marker, "started", None) or
            datetime.now().isoformat(timespec="seconds"), "activity": activity,
            "updated": datetime.now().isoformat(timespec="seconds"), "run_id": current_run_id()}
    _write_marker.started = data["started"]  # type: ignore[attr-defined]
    try:
        (folder / _marker_name()).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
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

