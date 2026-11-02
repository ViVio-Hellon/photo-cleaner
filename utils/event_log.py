"""出来事の記録を書く・読む（決まりごとは utils/event_rules.py）。

【置き場所】
設定の「ログの保存先」（出力パス）の中の photocleaner フォルダ（utils/log_names.py）。PC ごと・日ごとに分ける:

    photocleaner_出来事_2026-10-16_LINE-PC1.jsonl   1 行が 1 件（JSON）
    photocleaner_なぜなぜ_LINE-PC1.jsonl            書いてもらったなぜなぜ（1 行が 1 回の保存。上書きしない）

共有フォルダを指しても、ほかの PC・ほかのツールと同じファイルに書かない（名前にツールと PC の名前が入る）。
読むときはフォルダの中の photocleaner_出来事_* を全部読むので、どの PC で起きたことも 1 つの一覧に並ぶ。

【前の場所】 出力パスの直下・logs の直下の 出来事_*・なぜなぜ_*（前の名前）も読む。日報の前の形も同じ名前なので、
1 件ずつ「どのツールの記録か（app）」か、無ければ版で見分け、自分のものだけを並べる。前の場所には書かない・消さない。

【書けないとき】 utils/log_writer.py（裏のスレッドで書き、書けなければこの PC の中へ。5 分後にもう一度）。

【古いもの】 保存日数（ただし 180 日より短くはしない）より前の、自分の PC の分（いまの名前）だけ消す。
ほかの PC・ほかのツールのファイルと、前の名前のファイル（日報の記録が入っているかもしれない）には触らない。
"""

from __future__ import annotations

import csv
import getpass
import io
import json
import logging
import os
import platform
import threading
import time
import traceback
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from utils import event_rules as rule
from utils import log_names as names
from utils import log_writer

EXPORT_DIR = names.EXPORT_DIR
MIN_KEEP_DAYS = 180  # 出来事は半年は残す（同じエラーがまた起きたかを見られる長さ）
REPEAT_SECONDS = 60  # 同じ警告を続けて残さない間（秒）
READ_LIMIT = 50_000  # 一覧を作るときに読む最大の件数（古いほうから捨てる）

APP_ROOT = Path(__file__).resolve().parent.parent

_state: Dict[str, Any] = {"dir": None, "local": None, "legacy": [], "keep_days": MIN_KEEP_DAYS, "version": ""}

# 画面の名前（実行の種類・スレッドの名前から決める）
SCREEN_CLEAN = "重複削除・GPS/EXIF削除"
SCREEN_CONVERT = "変換・修正"
SCREEN_PRINT = "印刷"
SCREEN_FINDER = "写真を探す"
SCREEN_HOME = "メニュー"
SCREEN_AUDIO = "音声の加工"
_RUN_SCREENS = {"analyze": SCREEN_CLEAN, "process": SCREEN_CLEAN, "convert": SCREEN_CONVERT,
                "convert-collect": SCREEN_CONVERT, "print": SCREEN_PRINT, "print-add": SCREEN_PRINT,
                "audio": SCREEN_AUDIO, "audio-collect": SCREEN_AUDIO, "audio-preview": SCREEN_AUDIO}
OUR_SCREENS = {SCREEN_CLEAN, SCREEN_CONVERT, SCREEN_PRINT, SCREEN_FINDER, SCREEN_HOME, SCREEN_AUDIO}
_THREAD_SCREENS = (("audio", SCREEN_AUDIO), ("finder", SCREEN_FINDER), ("print", SCREEN_PRINT), ("enhance", SCREEN_PRINT),
                   ("printers", SCREEN_PRINT), ("convert", SCREEN_CONVERT), ("collect", SCREEN_CONVERT),
                   ("analyze", SCREEN_CLEAN), ("process", SCREEN_CLEAN), ("preview", SCREEN_CLEAN))


# ---------------------------------------------------------------- PC・置き場所

def terminal_name() -> str:
    return os.environ.get("COMPUTERNAME") or platform.node() or "PC"


def user_name() -> str:
    try:
        return os.environ.get("USERNAME") or getpass.getuser()
    except Exception:  # 名前が分からなくても記録は止めない
        return ""


def terminal_tag() -> str:
    """ファイル名に入れる PC の名前。"""
    return rule.safe_name(terminal_name())


def configure(folder: Path, local: Path, keep_days: int = 0, version: str = "",
              legacy: Optional[List[Path]] = None) -> None:
    """書く先（このツールのフォルダ）と、書けないときの逃げ先（この PC の中）を決める。

    legacy は前の場所（出力パスの直下など）。読むだけで、書かない・消さない。
    """
    _state.update(dir=Path(folder), local=Path(local), version=version,
                  legacy=[Path(d) for d in (legacy or [])],
                  keep_days=0 if keep_days <= 0 else max(MIN_KEEP_DAYS, keep_days))


def disable() -> None:
    """記録をやめる（ログを閉じるとき・テストの後片付け）。"""
    log_writer.flush(5.0)
    _state.update(dir=None, local=None, legacy=[])
    root = logging.getLogger()
    if _handler is not None and _handler in root.handlers:
        root.removeHandler(_handler)


def configured_dir() -> Optional[Path]:
    return _state["dir"]


def local_dir() -> Optional[Path]:
    return _state["local"]


def read_dirs() -> List[Path]:
    """読むフォルダ。設定の先と、逃げ先の両方（同じなら 1 つ）。"""
    dirs = [d for d in (_state["dir"], _state["local"]) if d is not None]
    out: List[Path] = []
    for d in dirs:
        if d not in out:
            out.append(d)
    return out


def legacy_dirs() -> List[Path]:
    """前の場所（読むだけ）。いまのフォルダと同じものは除く。"""
    current = read_dirs()
    out: List[Path] = []
    for d in _state["legacy"]:
        if d not in current and d not in out:
            out.append(d)
    return out


def is_own_legacy_record(item: Dict[str, Any]) -> bool:
    """前の名前のファイルにあった記録が、このツールのものか（日報の前の形と同じ名前のため）。"""
    app = str(item.get("app") or "")
    if app:
        return app == names.TOOL_ID
    version = str(item.get("version") or "")
    if version:
        return version in names.LEGACY_VERSIONS
    return str(item.get("screen") or "") in OUR_SCREENS


def status() -> Dict[str, Any]:
    """いまどこへ書いているか。書けていないなら、そう言う。"""
    want = _state["dir"]
    written = log_writer.status()
    return {"dir": str(want or ""), "local_dir": str(_state["local"] or ""),
            "writing_to": written["fallback_dir"] or str(want or ""), "fallback": written["reason"],
            "keep_days": _state["keep_days"], "terminal": terminal_name(), "terminal_tag": terminal_tag()}


# ---------------------------------------------------------------- そのときの状態

def context() -> Dict[str, str]:
    """どの画面・どの実行の最中か（呼んだスレッドから決める）。"""
    from utils.logging_utils import current_run_id, current_run_kind

    run_id = current_run_id()
    screen = _RUN_SCREENS.get(current_run_kind() or "", "")
    if not screen:
        name = threading.current_thread().name
        screen = next((label for key, label in _THREAD_SCREENS if key in name), "")
    return {"run_id": "" if run_id == "-" else run_id, "screen": screen}


def _base(**fields: Any) -> Dict[str, Any]:
    base: Dict[str, Any] = {"app": names.TOOL_ID, "terminal": terminal_name(), "user": user_name(),
                            "version": _state["version"]}
    for key, value in context().items():
        if value:
            base[key] = value
    base.update({k: v for k, v in fields.items() if v not in (None, "")})
    return base


# ---------------------------------------------------------------- 書く

def record(item: Dict[str, Any]) -> Dict[str, Any]:
    """1 件を列に置く。すぐ戻る（書くのは裏のスレッド）。"""
    if _state["dir"] is None:
        return item
    at = rule.parse_at(item.get("at", "")) or datetime.now()
    tag = rule.safe_name(item.get("terminal") or terminal_name())
    _put(names.event_file(at.date(), tag), item)
    return item


def _put(name: str, item: Dict[str, Any]) -> None:
    log_writer.put(name, json.dumps(item, ensure_ascii=False, default=str) + "\n", _state["dir"], _state["local"])


def operation(label: str, *, screen: str = "", **fields: Any) -> Dict[str, Any]:
    """操作（押した・開いた）を残す。エラーのときに「それまでの経過」になる。"""
    return record(rule.make(rule.KIND_OP, at=datetime.now(), **_base(label=label, screen=screen, **fields)))


def note(message: str, *, kind: str = rule.KIND_INFO, **fields: Any) -> Dict[str, Any]:
    """残しておく出来事（起動・終了・設定の変更など）。"""
    return record(rule.make(kind, at=datetime.now(), **_base(message=message, **fields)))


def failure(message: str, exc: Optional[BaseException] = None, *, kind: str = rule.KIND_ERROR,
            **fields: Any) -> Dict[str, Any]:
    """エラー 1 件を残し、その記録（番号つき）を返す。"""
    extra = describe_exception(exc) if exc is not None else {}
    extra.update(fields)
    return record(rule.make(kind, at=datetime.now(), **_base(message=message, **extra)))


def describe_exception(exc: BaseException) -> Dict[str, str]:
    """例外を、なぜなぜの 2 段目の形にする（種類と文・コードの場所・通り道）。"""
    frames = traceback.extract_tb(exc.__traceback__) if exc.__traceback__ else []
    where = rule.where_in_code([(f.filename, f.lineno or 0, f.name) for f in frames], [str(APP_ROOT)])
    trace = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)) if frames else ""
    return {"cause": f"{type(exc).__name__}: {exc}", "where": where, "trace": trace.replace(str(APP_ROOT), "")}


def save_analysis(event_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
    """なぜなぜを残す。上書きせず足していく（読むときは新しいものが勝つ）。"""
    item = rule.clean_analysis(body)
    item.update({"id": event_id, "at": datetime.now().isoformat(timespec="seconds"), "terminal": terminal_name(),
                 "app": names.TOOL_ID})
    _put(names.note_file(terminal_tag()), item)
    log_writer.flush()
    return item


def flush(timeout: float = 5.0) -> bool:
    return log_writer.flush(timeout)


# ---------------------------------------------------------------- 記録（logging）から拾う

_SKIP_LOGGERS = ("photo_cleaner.run",)


class EventHandler(logging.Handler):
    """WARNING 以上の記録を、出来事として残す。

    すでに出来事として残したもの（event_id を持つ記録）は二重に残さない。
    同じ警告が続くときは 1 分に 1 度だけ残し、間引いた数を次の 1 件に添える。
    """

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self._seen: Dict[Tuple[str, str, int], List[float]] = {}

    def emit(self, rec: logging.LogRecord) -> None:
        try:
            if getattr(rec, "event_id", None) or rec.name.startswith(_SKIP_LOGGERS):
                return
            key = (rec.name, str(rec.msg), rec.levelno)
            now = time.monotonic()
            seen = self._seen.get(key)
            if seen is not None and now - seen[0] < REPEAT_SECONDS:
                seen[1] += 1
                return
            skipped = int(seen[1]) if seen else 0
            self._seen[key] = [now, 0]
            if len(self._seen) > 500:
                self._seen.clear()
            record(from_log_record(rec, skipped=skipped))
        except Exception:  # 記録で落とさない
            self.handleError(rec)


def from_log_record(rec: logging.LogRecord, *, skipped: int = 0) -> Dict[str, Any]:
    kind = rule.KIND_ERROR if rec.levelno >= logging.ERROR else rule.KIND_WARN
    fields: Dict[str, Any] = {"logger": rec.name}
    if rec.exc_info and rec.exc_info[1] is not None:
        fields.update(describe_exception(rec.exc_info[1]))
    else:
        fields["where"] = f"{_short(rec.pathname)}:{rec.lineno} ({rec.funcName})"
    if skipped:
        fields["count"] = f"前の 1 分に同じものがほか {skipped} 件"
    event = getattr(rec, "event", None)
    if isinstance(event, dict):
        for key in ("code", "stage", "path"):
            if event.get(key):
                fields[key] = event[key]
    return rule.make(kind, at=datetime.fromtimestamp(rec.created), **_base(message=rec.getMessage(), **fields))


def _short(path: str) -> str:
    text, root = str(path), str(APP_ROOT)
    return text[len(root):].lstrip("\\/") if text.startswith(root) else Path(text).name


_handler: Optional[EventHandler] = None


def install() -> None:
    """記録（logging）へ拾う口を付け、古い分を片付ける。何度呼んでも 1 つ。"""
    global _handler
    root = logging.getLogger()
    if _handler is None or _handler not in root.handlers:
        _handler = EventHandler()
        root.addHandler(_handler)
    try:
        purge()
    except Exception:  # 片付けで止めない
        pass


def purge(today: Optional[date] = None, keep_days: Optional[int] = None) -> int:
    """保存日数より前の、自分の PC の分（いまの名前）を消す。消した数を返す。

    前の名前の 出来事_* は消さない（日報の前の形と同じ名前で、ほかのツールの記録が入っているかもしれない）。
    """
    keep = _state["keep_days"] if keep_days is None else keep_days
    if keep <= 0:
        return 0
    limit = (today or date.today()) - timedelta(days=keep)
    removed = 0
    tag = terminal_tag()
    for folder in read_dirs():
        try:
            files = list(folder.glob(names.EVENT_GLOB))
        except OSError:
            continue
        for path in files:
            day = names.event_file_day(path.name)
            if day is not None and path.name == names.event_file(day, tag) and day < limit:
                try:
                    path.unlink()
                    removed += 1
                except OSError:
                    continue
    return removed


# ---------------------------------------------------------------- 読む

def _event_files(start: date, end: date) -> List[Tuple[Path, bool]]:
    """期間の出来事のファイルと、前の名前か。いまのフォルダはいまの名前、前の場所は前の名前を探す（直下だけ）。"""
    out: List[Tuple[Path, bool]] = []
    seen = set()
    places = [(d, False) for d in read_dirs()] + [(d, True) for d in legacy_dirs()]
    for folder, legacy in places:
        try:
            found = sorted(folder.glob((names.LEGACY_EVENT_PREFIX + "*.jsonl") if legacy else names.EVENT_GLOB))
        except OSError:
            continue
        for path in found:
            day = names.event_file_day(path.name, legacy)
            if day is None or day < start or day > end:
                continue
            try:
                key = str(path.resolve())
            except OSError:
                key = str(path)
            if key not in seen:
                seen.add(key)
                out.append((path, legacy))
    return out


def files_between(start: date, end: date) -> List[Path]:
    return [path for path, _ in _event_files(start, end)]


def _read_lines(paths: Iterable[Path]) -> List[dict]:
    out: List[dict] = []
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except ValueError:
                continue  # 書きかけで切れた行
            if isinstance(item, dict):
                out.append(item)
    return out[-READ_LIMIT:]


def load(start: date, end: date) -> List[dict]:
    """期間の出来事ぜんぶ（全 PC）。同じ番号は 1 件にする（逃げ先と二重のとき）。"""
    flush(1.0)
    seen = set()
    out = []
    files = _event_files(start, end)
    items = _read_lines([p for p, legacy in files if not legacy])
    items += [r for r in _read_lines([p for p, legacy in files if legacy]) if is_own_legacy_record(r)]
    for item in items[-READ_LIMIT:]:
        key = str(item.get("id", ""))
        if key and key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def find(event_id: str) -> Tuple[Optional[dict], List[dict]]:
    """番号の 1 件と、その日（と前後 1 日）の出来事（経過を作るため）。"""
    event_id = str(event_id or "").strip().upper()
    m = rule.ID_PATTERN.match(event_id)
    if not m:
        return None, []
    today = date.today()
    try:
        day = date(today.year, int(m.group(1)), int(m.group(2)))
    except ValueError:
        return None, []
    if day > today + timedelta(days=1):
        day = day.replace(year=today.year - 1)
    records = load(day - timedelta(days=1), day + timedelta(days=1))
    return next((r for r in records if r.get("id") == event_id), None), records


def analyses() -> Dict[str, dict]:
    """書いてもらったなぜなぜ。番号ごとに新しいもの（全 PC）。"""
    flush(1.0)
    paths: List[Path] = []
    places = [(d, names.NOTE_GLOB) for d in read_dirs()] + [(d, names.LEGACY_NOTE_PREFIX + "*.jsonl")
                                                            for d in legacy_dirs()]
    for folder, pattern in places:
        try:
            paths.extend(sorted(folder.glob(pattern)))
        except OSError:
            continue
    latest: Dict[str, dict] = {}
    for item in _read_lines(paths):
        if str(item.get("app") or names.TOOL_ID) != names.TOOL_ID:
            continue  # ほかのツールのなぜなぜ
        key = str(item.get("id", ""))
        if key and (key not in latest or str(item.get("at", "")) >= str(latest[key].get("at", ""))):
            latest[key] = item
    return latest


def open_errors(days: int = 7, *, today: Optional[date] = None) -> int:
    """まだなぜなぜを済ませていないエラーの数（この days 日・全 PC）。メニューに出す。"""
    today = today or date.today()
    notes = analyses()
    return sum(1 for r in load(today - timedelta(days=days - 1), today)
               if rule.is_open_error(r, notes.get(str(r.get("id", "")))))


def terminals(records: Iterable[dict]) -> List[str]:
    return sorted({str(r.get("terminal", "")) for r in records if r.get("terminal")})


def export_csv(records: List[dict], notes: Dict[str, dict], *, now: Optional[datetime] = None) -> Path:
    """一覧を CSV にする（Excel で開ける UTF-8 BOM 付き）。ログの保存先の「書き出し」に置き、その場所を返す。"""
    now = now or datetime.now()
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(rule.CSV_HEADER)
    for rec in records:
        writer.writerow(rule.csv_row(rec, notes.get(str(rec.get("id", "")))))
    name = names.report_file(names.REPORT_EVENTS, now, terminal_tag())
    for folder in read_dirs():
        path = folder / EXPORT_DIR / name
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(buf.getvalue(), encoding="utf-8-sig")
            return path
        except OSError:
            continue
    raise OSError("CSV を書けるフォルダがありません")
