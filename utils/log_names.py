"""ログの置き場所と名前の決まり（日報複合ツール all-tools に合わせる）。

【置き場所】 <ログの出力パス>\\photocleaner\\ の中に書く（出力パスの直下には置かない）。
    出力パスを決めていない・届かないときは、この PC の中の logs\\photocleaner\\ に同じ形で書く。

【名前】 必ず「photocleaner_」で始め、種類（必要なら）・日付（または日時）・PC の名前を入れる。
    PC の名前を必ず入れるので、共有フォルダで何台が書いても同じファイルにならない。
    取り出したファイルだけを見ても、どのツール・どの PC・いつのものか分かる。

    photocleaner\\
    ├─ photocleaner_<PC>_20261019.log                動作の記録（人が読む）
    ├─ photocleaner_記録_<PC>_20261019.jsonl         1 行 1 件の詳しい記録
    ├─ photocleaner_出来事_2026-10-19_<PC>.jsonl     エラー・警告・操作（番号つき。なぜなぜ用）
    ├─ photocleaner_なぜなぜ_<PC>.jsonl              画面で書いたなぜなぜ
    ├─ photocleaner_処理結果_20261019_153025_<PC>.csv など（変換結果・音声加工結果・なぜなぜ分析）
    ├─ 書き出し\\photocleaner_エラーの記録_20261019_153025_<PC>.csv
    └─ （この PC の中だけ）photocleaner_異常終了_<PC>.log・photocleaner_起動中_<PC>.json・
                          photocleaner_起動できなかった_<PC>.log

【前の場所・前の名前】 出力パスの直下・logs の直下に書いていた photo_cleaner_*.log・出来事_*.jsonl など。
    移さない・消さない・もう書かない。ただし画面で読む・探す・古いものを片付けるときは、自分のものを読む。
    出来事_*・なぜなぜ_* は日報（nippou）の前の形と同じ名前なので、1 件ずつ自分のものか見分けて読み、
    片付けでは消さない（ほかのツールの記録が入っているかもしれないため）。

【ほかのツール】 nippou\\ kanban\\ inspection\\ などのフォルダ・ファイルは読まない・消さない。
    フォルダの中は自分の名前のファイルだけを探し、下のフォルダへは入らない。
"""

from __future__ import annotations

import re
from datetime import date, datetime
from pathlib import Path

TOOL_ID = "photocleaner"  # 半角英小文字
PREFIX = TOOL_ID + "_"

KIND_RECORD = "記録"
KIND_EVENT = "出来事"
KIND_NOTE = "なぜなぜ"
KIND_CRASH = "異常終了"
KIND_RUNNING = "起動中"
KIND_STARTUP_FAILED = "起動できなかった"
EXPORT_DIR = "書き出し"

# 処理のたびに作る CSV の種類
REPORT_PROCESS = "処理結果"
REPORT_CONVERT = "変換結果"
REPORT_AUDIO = "音声加工結果"
REPORT_WHY = "なぜなぜ分析"
REPORT_EVENTS = "エラーの記録"
REPORT_KINDS = (REPORT_PROCESS, REPORT_CONVERT, REPORT_AUDIO, REPORT_WHY)

# 前の名前（読むだけ。もう書かない）
LEGACY_LOG_PREFIX = "photo_cleaner_"
LEGACY_EVENT_PREFIX = "出来事_"
LEGACY_NOTE_PREFIX = "なぜなぜ_"
LEGACY_REPORT_PREFIXES = tuple(kind + "_" for kind in REPORT_KINDS)
# 前の名前で書いていた頃の、このツールの版（出来事に「どのツールか」の欄が無かったので、版で見分ける。
# 日報の前の形も同じ名前 出来事_*・なぜなぜ_* で書いていたが、版は 4.x）
LEGACY_VERSIONS = ("0.1.0",)


def tool_dir(base: Path) -> Path:
    """出力パスの中の、このツールのフォルダ。すでにこのツールのフォルダを指していれば、そのまま。"""
    base = Path(base)
    return base if base.name.lower() == TOOL_ID else base / TOOL_ID


def log_file(day: date, tag: str) -> str:
    return f"{PREFIX}{tag}_{day:%Y%m%d}.log"


def record_file(day: date, tag: str) -> str:
    return f"{PREFIX}{KIND_RECORD}_{tag}_{day:%Y%m%d}.jsonl"


def event_file(day: date, tag: str) -> str:
    return f"{PREFIX}{KIND_EVENT}_{day:%Y-%m-%d}_{tag}.jsonl"


def note_file(tag: str) -> str:
    return f"{PREFIX}{KIND_NOTE}_{tag}.jsonl"


def report_file(kind: str, when: datetime, tag: str) -> str:
    return f"{PREFIX}{kind}_{when:%Y%m%d_%H%M%S}_{tag}.csv"


def crash_file(tag: str) -> str:
    return f"{PREFIX}{KIND_CRASH}_{tag}.log"


def running_file(tag: str) -> str:
    return f"{PREFIX}{KIND_RUNNING}_{tag}.json"


def startup_failed_file(tag: str) -> str:
    return f"{PREFIX}{KIND_STARTUP_FAILED}_{tag}.log"


EVENT_GLOB = f"{PREFIX}{KIND_EVENT}_*.jsonl"
NOTE_GLOB = f"{PREFIX}{KIND_NOTE}_*.jsonl"


# ---------------------------------------------------------------- 自分のファイルか（片付けで消してよいか）

def _reports() -> str:
    return "|".join(re.escape(kind) for kind in REPORT_KINDS)


def is_own_file(name: str, tag: str) -> bool:
    """このツールが、この PC で、いまの名前で作ったログ・CSV か（出来事は event_log が日付で片付ける）。"""
    t = re.escape(tag)
    return bool(re.fullmatch(rf"{PREFIX}{t}_\d{{8}}\.log", name)
                or re.fullmatch(rf"{PREFIX}{KIND_RECORD}_{t}_\d{{8}}\.jsonl", name)
                or re.fullmatch(rf"{PREFIX}(?:{_reports()})_\d{{8}}_\d{{6}}_{t}(?:_\d+)?\.csv", name))


def is_own_legacy_file(name: str, tag: str, this_pc_only_folder: bool) -> bool:
    """前の名前で作った、このツールの、この PC のログ・CSV か。

    PC の名前が入る前の名前（photo_cleaner_20261001.log など）は、どの PC が書いたか分からないので、
    この PC の中のフォルダ（this_pc_only_folder）のときだけ自分のものとみなす。
    出来事_*・なぜなぜ_* は日報の前の形と同じ名前なので、ここでは自分のものとみなさない（消さない）。
    """
    t = re.escape(tag)
    legacy_log = re.escape(LEGACY_LOG_PREFIX)
    if re.fullmatch(rf"{legacy_log}\d{{8}}_{t}\.(?:log|jsonl)", name):
        return True
    if re.fullmatch(rf"(?:{_reports()})_\d{{8}}_\d{{6}}_{t}(?:_\d+)?\.csv", name):
        return True
    if this_pc_only_folder:
        return bool(re.fullmatch(rf"{legacy_log}\d{{8}}\.(?:log|jsonl)", name)
                    or re.fullmatch(rf"(?:{_reports()})_\d{{8}}_\d{{6}}(?:_\d+)?\.csv", name))
    return False


def event_file_day(name: str, legacy: bool = False) -> "date | None":
    """出来事のファイル名の日付（いまの名前・前の名前）。合わなければ None。"""
    prefix = re.escape(LEGACY_EVENT_PREFIX if legacy else f"{PREFIX}{KIND_EVENT}_")
    m = re.match(rf"{prefix}(\d{{4}}-\d{{2}}-\d{{2}})_.+\.jsonl$", name)
    if not m:
        return None
    try:
        return date.fromisoformat(m.group(1))
    except ValueError:
        return None
