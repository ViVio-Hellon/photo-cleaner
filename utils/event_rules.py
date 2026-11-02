"""出来事の記録 ── あとから「なぜ」を辿れる形に残す（決まりごとだけ。ファイルも時計も触らない）。

日報（vba-daily-report-python-migration の logic/event_log.py）と同じ考え方で作っている。

【何を残すか ── なぜなぜの段に合わせる】

    起きたこと      … いつ・どの PC・どの画面・何をした（操作）・何と出た
    直接の原因      … 例外の種類と文・コードのどこで（ファイル:行）・エラーコード（E101 など）
    そのときの状態  … どの写真・どの段階・実行 ID・版
    それまでの経過  … 同じ PC で、その前に何をしていたか（操作の並び）

1 件ずつに番号を付ける（E1016-1253-7KX）。画面のエラーにも同じ番号を出すので、
「この番号のエラーが出た」と言ってもらえば、記録の 1 件に辿れる。

書く・読むのは utils/event_log.py。
"""

from __future__ import annotations

import random
import re
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------- 種類（一覧で絞り込む単位）

KIND_ERROR = "error"  # エラー（写真 1 枚の失敗・処理全体の失敗・予期しないエラー）
KIND_WARN = "warn"  # 警告（読めない・書けない など）
KIND_OP = "op"  # 操作（押した・開いた）。経過を辿るためのもの
KIND_INFO = "info"  # 起動・終了・設定の変更など、残しておく出来事

KIND_LABELS = {KIND_ERROR: "エラー", KIND_WARN: "警告", KIND_OP: "操作", KIND_INFO: "記録"}

# 番号の頭の 1 文字。読み上げても取り違えないように種類で分ける
_PREFIX = {KIND_ERROR: "E", KIND_WARN: "W", KIND_OP: "O", KIND_INFO: "I"}

# 番号の末尾に使う文字。0/O・1/I/L・5/S・8/B のように見間違えるものを除く（電話や手書きで伝わるように）
_ALPHABET = "234679ACDEFGHJKMNPQRTUVWXYZ"

SCOPE_ERRORS = "errors"
SCOPE_PROBLEMS = "problems"
SCOPE_ALL = "all"
SCOPES = {
    SCOPE_ERRORS: (KIND_ERROR,),
    SCOPE_PROBLEMS: (KIND_ERROR, KIND_WARN),
    SCOPE_ALL: tuple(KIND_LABELS),
}
SCOPE_LABELS = {SCOPE_ERRORS: "エラーだけ", SCOPE_PROBLEMS: "エラーと警告", SCOPE_ALL: "操作も全部"}

# なぜなぜの状態
STATUS_OPEN = "open"
STATUS_DOING = "doing"
STATUS_DONE = "done"
STATUS_LABELS = {STATUS_OPEN: "未着手", STATUS_DOING: "対策中", STATUS_DONE: "対策済"}

WHY_COUNT = 5  # なぜを書く欄の数（なぜなぜ分析は 5 回が目安）
NOTE_MAX = 400  # 1 つの欄の長さ
MESSAGE_MAX = 500
TRACE_MAX = 8000

# 記録の欄。この順で CSV にも出す（人が読む順）
FIELDS = ("id", "at", "kind", "app", "terminal", "user", "screen", "label", "message", "code", "title", "stage",
          "path", "cause", "where", "run_id", "whys", "remedy", "logger", "version", "trace", "count")


# ---------------------------------------------------------------- 番号

def new_id(kind: str, now: datetime, rng: Optional[random.Random] = None) -> str:
    """出来事の番号。E1016-1253-7KX の形（種類・月日・時分・3 文字）。

    日付と時刻を入れるのは、番号だけ聞いても「いつのことか」が分かるようにするため。
    同じ 1 分に何件あっても、末尾の 3 文字で見分ける（27 × 27 × 27 ≒ 2 万）。
    """
    pick = (rng or random).choice
    tail = "".join(pick(_ALPHABET) for _ in range(3))
    return f"{_PREFIX.get(kind, 'X')}{now:%m%d}-{now:%H%M}-{tail}"


ID_PATTERN = re.compile(r"^[A-Z](\d{2})(\d{2})-\d{4}-[0-9A-Z]{3}$")


def is_id(text: str) -> bool:
    return bool(ID_PATTERN.match(str(text or "").strip().upper()))


def safe_name(name: str) -> str:
    """ファイル名に使える形（PC の名前など）。"""
    return re.sub(r'[\\/:*?"<>|\s]+', "_", str(name or "")).strip("_") or "PC"


# ---------------------------------------------------------------- コードのどこで起きたか

def where_in_code(frames: Sequence[Tuple[str, int, str]], roots: Sequence[str]) -> str:
    """例外の通り道から、このツールのコードの中でいちばん深い所を 1 つ。

    frames は (ファイル, 行, 関数) の並び（浅い → 深い）。Python の中で起きたエラーでも、
    こちらのどの行が呼んだのかが、なぜなぜの 2 段目になる。
    """
    def norm(path: str) -> str:
        return str(path).replace("\\", "/")

    keys = [norm(r).rstrip("/") + "/" for r in roots if r]
    ours = [(f, n, fn) for f, n, fn in frames
            if any(norm(f).startswith(k) for k in keys) and "/site-packages/" not in norm(f)]
    pick = ours[-1] if ours else (frames[-1] if frames else None)
    if pick is None:
        return ""
    path, line, func = pick
    shown = norm(path)
    for key in keys:
        if shown.startswith(key):
            shown = shown[len(key):]
            break
    return f"{shown}:{line} ({func})"


# ---------------------------------------------------------------- 1 件の形

def clip(text: Any, limit: int) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[:limit] + "…"


def make(kind: str, *, at: datetime, id: str = "", **fields: Any) -> Dict[str, Any]:
    """出来事 1 件。欄が欠けていても読めるよう、空で埋める。"""
    record: Dict[str, Any] = {name: "" for name in FIELDS}
    record["whys"] = []
    record.update({"id": id or new_id(kind, at), "at": at.isoformat(timespec="milliseconds"), "kind": kind})
    for name, value in fields.items():
        if name in record and value is not None:
            record[name] = value
    record["message"] = clip(record["message"], MESSAGE_MAX)
    record["trace"] = clip(record["trace"], TRACE_MAX)
    if not isinstance(record["whys"], list):
        record["whys"] = [str(record["whys"])] if record["whys"] else []
    return record


def parse_at(text: Any) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(text))
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- 絞り込み・経過

def select(records: Iterable[dict], *, scope: str = SCOPE_ERRORS, terminal: str = "", text: str = "",
           limit: int = 1000) -> List[dict]:
    """一覧に出すもの。新しい順。"""
    kinds = SCOPES.get(scope, SCOPES[SCOPE_ERRORS])
    needle = (text or "").strip().lower()
    out = []
    for rec in records:
        if rec.get("kind") not in kinds:
            continue
        if terminal and rec.get("terminal") != terminal:
            continue
        if needle and needle not in " ".join(
                str(rec.get(k, "")) for k in ("id", "message", "cause", "label", "screen", "path", "code",
                                              "stage", "where", "run_id")).lower():
            continue
        out.append(rec)
    out.sort(key=lambda r: str(r.get("at", "")), reverse=True)
    return out[:limit]


def timeline(records: Iterable[dict], target: dict, *, before_minutes: int = 30, before_limit: int = 30,
             after_minutes: int = 5, after_limit: int = 5) -> List[dict]:
    """それまでの経過。同じ PC の、その前 30 分（最大 30 件）と、その後 5 分。"""
    at = parse_at(target.get("at", ""))
    if at is None:
        return [target]
    start = at - timedelta(minutes=before_minutes)
    end = at + timedelta(minutes=after_minutes)
    terminal = target.get("terminal") or ""
    before: List[Tuple[datetime, dict]] = []
    after: List[Tuple[datetime, dict]] = []
    for rec in records:
        if rec.get("id") == target.get("id"):
            continue
        if terminal and rec.get("terminal") not in ("", terminal):
            continue
        when = parse_at(rec.get("at", ""))
        if when is None or when < start or when > end:
            continue
        (before if when <= at else after).append((when, rec))
    before.sort(key=lambda p: p[0])
    after.sort(key=lambda p: p[0])
    return [r for _, r in before[-before_limit:]] + [target] + [r for _, r in after[:after_limit]]


def step_text(rec: dict) -> str:
    """経過の 1 行。12:53:01 印刷：印刷する → エラー：[E101] 印刷に失敗 …"""
    at = parse_at(rec.get("at", ""))
    when = at.strftime("%H:%M:%S") if at else ""
    kind = rec.get("kind")
    where = f"{rec['screen']}：" if rec.get("screen") else ""
    if kind == KIND_OP:
        return f"{when} {where}{rec.get('label') or rec.get('message', '')}".strip()
    what = rec.get("label") or ""
    head = f"{where}{what} → " if what else where
    return f"{when} {head}{KIND_LABELS.get(kind, kind)}：{clip(headline(rec), 160)}".strip()


def headline(rec: dict) -> str:
    """一覧の「何と出た」。コードがあれば頭に付ける。"""
    message = str(rec.get("message") or rec.get("cause") or "")
    code = rec.get("code")
    return f"[{code}] {message}" if code and f"[{code}]" not in message else message


def why_hints(rec: dict) -> List[str]:
    """なぜの手がかり（記録から言えることだけ。書くのは人）。"""
    hints = [str(w) for w in (rec.get("whys") or []) if w]
    if rec.get("cause") and not any(str(rec["cause"]) in h for h in hints):
        hints.append(f"直接には {clip(rec['cause'], 160)}")
    if rec.get("where"):
        hints.append(f"コードの場所：{rec['where']}")
    return hints


def detail_lines(target: dict) -> List[Tuple[str, List[Tuple[str, str]]]]:
    """詳しい内容（見出しごとの「項目：値」）。記録から言えることだけ。"""
    at = parse_at(target.get("at", ""))
    facts = [
        ("番号", target.get("id", "")),
        ("いつ", at.strftime("%Y/%m/%d %H:%M:%S") if at else target.get("at", "")),
        ("種類", KIND_LABELS.get(target.get("kind"), target.get("kind", ""))),
        ("どの PC", target.get("terminal", "")),
        ("だれ", target.get("user", "")),
        ("どの画面", target.get("screen", "")),
        ("何をした", target.get("label", "")),
        ("何と出た", target.get("message", "")),
    ]
    cause = [
        ("エラーコード", f"{target.get('code', '')} {target.get('title', '')}".strip()),
        ("例外", target.get("cause", "")),
        ("コードの場所", target.get("where", "")),
        ("記録した所", target.get("logger", "")),
        ("対処の目安", target.get("remedy", "")),
    ]
    state = [
        ("段階", target.get("stage", "")),
        ("写真・フォルダ", target.get("path", "")),
        ("実行 ID", target.get("run_id", "")),
        ("版", target.get("version", "")),
        ("まとめた数", target.get("count", "")),
    ]
    return [(title, [(k, str(v)) for k, v in rows if v])
            for title, rows in (("起きたこと", facts), ("直接の原因", cause), ("そのときの状態", state))]


# ---------------------------------------------------------------- なぜなぜ

def clean_note(text: Any) -> str:
    return str(text or "").strip()[:NOTE_MAX]


def clean_analysis(body: dict) -> Dict[str, Any]:
    """書いてもらったなぜなぜ。欄の数と長さをここで揃える。"""
    whys = [clean_note(w) for w in list(body.get("whys") or [])[:WHY_COUNT]]
    whys += [""] * (WHY_COUNT - len(whys))
    status = body.get("status") if body.get("status") in STATUS_LABELS else STATUS_OPEN
    return {"whys": whys, "measure": clean_note(body.get("measure")), "status": status,
            "by": clean_note(body.get("by"))[:40]}


def is_open_error(rec: dict, note: Optional[dict]) -> bool:
    """まだなぜなぜを済ませていないエラーか。"""
    return rec.get("kind") == KIND_ERROR and (note or {}).get("status") != STATUS_DONE


# ---------------------------------------------------------------- CSV（Excel で開く）

CSV_HEADER = ("番号", "日時", "種類", "PC", "だれ", "画面", "操作", "何と出た", "エラーコード", "分類", "段階",
              "写真・フォルダ", "例外", "コードの場所", "実行ID", "版", "対処の目安",
              *(f"手がかり{i}" for i in range(1, WHY_COUNT + 1)),
              *(f"なぜ{i}" for i in range(1, WHY_COUNT + 1)),
              "対策", "状態", "書いた人", "書いた日時")


def csv_row(rec: dict, analysis: Optional[dict] = None) -> List[str]:
    note = analysis or {}
    whys = (list(note.get("whys") or []) + [""] * WHY_COUNT)[:WHY_COUNT]
    hints = ([str(w) for w in (rec.get("whys") or [])] + [""] * WHY_COUNT)[:WHY_COUNT]
    at = parse_at(rec.get("at", ""))
    return [
        rec.get("id", ""), at.strftime("%Y/%m/%d %H:%M:%S") if at else str(rec.get("at", "")),
        KIND_LABELS.get(rec.get("kind"), str(rec.get("kind", ""))), rec.get("terminal", ""), rec.get("user", ""),
        rec.get("screen", ""), rec.get("label", ""), rec.get("message", ""), rec.get("code", ""),
        rec.get("title", ""), rec.get("stage", ""), rec.get("path", ""), rec.get("cause", ""),
        rec.get("where", ""), rec.get("run_id", ""), rec.get("version", ""), rec.get("remedy", ""),
        *hints, *whys, note.get("measure", ""),
        STATUS_LABELS.get(note.get("status", ""), "") if note else "", note.get("by", ""), note.get("at", ""),
    ]
