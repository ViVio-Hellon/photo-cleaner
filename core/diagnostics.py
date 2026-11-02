"""エラーの後追い（なぜなぜ分析）のための診断。

例外を、次の情報にまとめる。
    コード    … E101 のような番号（ログ・CSV・画面で同じ番号を使う）
    現象      … 何に失敗したか（呼び出し側が渡す）
    なぜ1〜5  … 直接の原因 → 例外の連鎖をたどった技術的な原因 → よくある原因
    対処の目安
    技術情報  … 例外の種類・OS のエラー番号・ファイル名・トレースバック

なぜ 1〜5 のうち埋まらない分は、人が記入する欄として空けておく。
"""

from __future__ import annotations

import csv
import errno
import logging
import traceback
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union

from core.models import ERROR, SKIPPED, WARNING, FileIssue
from core.errors import (CorruptImageError, FileChangedError, MetadataWriteError, PhotoCleanerError,
                         UnsupportedFormatError, VerificationError)

MAX_WHYS = 5

# 警告・対象外のコード（エラーではないが、後から集計できるように番号を付ける）
W_EXTENSION_MISMATCH = "W301"  # 拡張子と中身の形式が違う
W_METADATA_PARTIAL = "W302"  # メタデータの一部を読めない
W_EMPTY_FILE = "W303"  # 0 バイトのファイル
W_NOT_AN_IMAGE = "W304"  # 拡張子は画像だが、中身が画像ではない
W_NOT_AUDIO = "W305"  # 拡張子は音声だが、中身が音声ではない
S_UNSUPPORTED = "S001"  # 対象外の形式
S_APPLEDOUBLE = "S002"  # macOS の付随ファイル
S_PARTIAL = "S003"  # このツールの書きかけの一時ファイル（強制終了などで残ったもの）

# コード → (見出し, よくある原因, 対処の目安)
CATALOG: Dict[str, Tuple[str, List[str], str]] = {
    "E101": ("ファイルが他のアプリで使用中",
             ["写真アプリ・画像ビューア・OneDrive などの同期ソフト・ウイルス対策ソフトがファイルを開いていた"],
             "開いているアプリや同期を止めてから、もう一度処理してください。"),
    "E102": ("アクセス権限がない",
             ["読み取り専用のファイル・フォルダ、または管理者権限が必要な場所だった",
              "ネットワークドライブや外付けドライブの書き込みが禁止されていた"],
             "ファイルのプロパティで読み取り専用を外すか、書き込める場所で処理してください。"),
    "E103": ("ファイル・フォルダが見つからない",
             ["読み込みの後に、ファイルが移動・削除・名前変更された", "外付けドライブやネットワークが切断された"],
             "ファイルの場所を確認して、もう一度読み込んでください。"),
    "E104": ("保存先の空き容量が不足",
             ["保存先ドライブの空き容量が、写真のコピーに必要な量より少なかった"],
             "不要なファイルを削除するか、空き容量の多いドライブを出力先にしてください。"),
    "E105": ("同名のファイルが既にある",
             ["移動先・保存先に同じ名前のファイルが、処理の直前に作られた"],
             "上書きを避けて中止しています。もう一度処理すると、別の名前で保存します。"),
    "E106": ("ファイルのパスが長すぎる",
             ["フォルダの階層が深い、またはファイル名が長く、Windows のパスの長さの上限を超えた"],
             "写真を浅い階層のフォルダへ移すか、ファイル名を短くしてください。"),
    "E107": ("別のドライブへは移動できない",
             ["「重複」フォルダが別のドライブを指していた（ジャンクションなど）"],
             "「重複」フォルダを通常のフォルダにしてください。"),
    "E199": ("ファイル操作に失敗",
             ["ディスクやネットワークの一時的な不調", "セキュリティソフトによる妨害"],
             "技術情報の OS のエラー番号を確認してください。"),
    "E201": ("読み込み後にファイルが変更された",
             ["読み込みから処理開始までの間に、他のアプリや同期ソフトが写真を書き換えた"],
             "「再読み込み」してから処理し直してください。"),
    "E301": ("対応していない形式",
             ["拡張子は写真だが、中身が JPEG / HEIC / PNG ではなかった", "HEIF の連続画像など、対象外の種類だった"],
             "このファイルは対象外です。必要なら別のソフトで変換してください。"),
    "E302": ("画像が壊れている可能性",
             ["コピーや転送の途中で切れた", "保存したソフトが規格外の書き方をしていた", "ディスクの不良"],
             "元の場所（iPhone など）からもう一度コピーしてください。"),
    "E303": ("メタデータを安全に書き換えられない",
             ["中身を確認できないメタデータ（壊れた埋め込み画像など）が含まれていた"],
             "写真は変更していません。このファイルの GPS は別の方法で確認してください。"),
    "E304": ("処理後の検証に失敗",
             ["書き換え後の確認で、GPS が残っている・GPS 以外の情報が変わる、などを見つけた"],
             "写真は保存していません。ファイルの構造が特殊な可能性があります。ログを添えて相談してください。"),
    "E401": ("この PC では変換できない",
             ["その形式を読み書きする Windows の機能（コーデック）が入っていない",
              "Windows 以外の環境で、Windows の機能が必要な形式を指定した"],
             "HEIC は「HEIF 画像拡張機能」、WebP は「WebP 画像拡張機能」を Microsoft Store から入れてください。"),
    "E402": ("画像を読み込めない（変換）",
             ["画像が壊れている", "対応していない種類（アニメーション・特殊な色形式など）"],
             "別の画像で試すか、元の画像を開けるか確認してください。"),
    "E403": ("画像を書き出せない（変換）",
             ["指定したサイズや形式で保存できなかった"],
             "サイズや形式を変えて試してください。"),
    "E404": ("画像が大きすぎる",
             ["変換に必要なメモリが多すぎる大きさだった"],
             "小さいサイズを指定してください。"),
    "E501": ("この PC では、この音声を扱えない",
             ["その形式を読み書きする Windows の機能（コーデック）が入っていない",
              "Windows の N エディションで、メディア機能パックが入っていない",
              "Windows 以外の環境で、WAV 以外の音声を指定した"],
             "WAV で保存するか、Windows の「メディア機能パック」を入れてください（N エディションの場合）。"),
    "E502": ("音声を読み込めない",
             ["音声が壊れている・途中で切れている", "対応していない種類（DRM で保護された音楽など）"],
             "その音声が音楽アプリなどで再生できるか確かめてください。"),
    "E503": ("音声を書き出せない",
             ["保存の形式が、その音声の周波数・チャンネル数に対応していない",
              "書き出したファイルを開き直したら、長さが合わなかった"],
             "保存の形式を WAV にして試してください。"),
    "E901": ("メモリ不足",
             ["大きな画像を扱ったため、メモリが足りなくなった", "他のアプリがメモリを多く使っていた"],
             "他のアプリを閉じてから、もう一度処理してください。"),
    "E999": ("予期しないエラー",
             ["プログラムの不具合の可能性が高い"],
             "ログフォルダ（photocleaner）の photocleaner_PC名_日付.log と photocleaner_記録_PC名_日付.jsonl を"
             "添えて報告してください。"),
}

_WIN_ACCESS_DENIED = 5
_WIN_SHARING_VIOLATION = 32
_WIN_LOCK_VIOLATION = 33
_WIN_DISK_FULL = 112
_WIN_NOT_SAME_DEVICE = 17
_WIN_PATH_TOO_LONG = 206


def classify(exc: BaseException) -> str:
    """例外をエラーコードに分類する。"""
    from core.audio.errors import AudioCodecUnavailableError, AudioDecodeError, AudioEncodeError, AudioError
    from core.imaging.errors import (CodecUnavailableError, ConversionError, DecodeError,
                                     ImageTooLargeError)

    if isinstance(exc, AudioCodecUnavailableError):
        return "E501"
    if isinstance(exc, AudioDecodeError):
        return "E502"
    if isinstance(exc, AudioEncodeError):
        return "E503"
    if isinstance(exc, AudioError):
        return "E502"

    if isinstance(exc, CodecUnavailableError):
        return "E401"
    if isinstance(exc, DecodeError):
        return "E402"
    if isinstance(exc, ImageTooLargeError):
        return "E404"
    if isinstance(exc, ConversionError):
        return "E403"
    if isinstance(exc, FileChangedError):
        return "E201"
    if isinstance(exc, UnsupportedFormatError):
        return "E301"
    if isinstance(exc, CorruptImageError):
        return "E302"
    if isinstance(exc, MetadataWriteError):
        return "E303"
    if isinstance(exc, VerificationError):
        return "E304"
    if isinstance(exc, MemoryError):
        return "E901"
    if isinstance(exc, OSError):
        winerror = getattr(exc, "winerror", None)
        if winerror in (_WIN_SHARING_VIOLATION, _WIN_LOCK_VIOLATION):
            return "E101"
        if winerror == _WIN_DISK_FULL or exc.errno == errno.ENOSPC:
            return "E104"
        if winerror == _WIN_NOT_SAME_DEVICE or exc.errno == errno.EXDEV:
            return "E107"
        if winerror == _WIN_PATH_TOO_LONG or exc.errno == errno.ENAMETOOLONG:
            return "E106"
        if isinstance(exc, FileExistsError):
            return "E105"
        if isinstance(exc, FileNotFoundError):
            return "E103"
        if isinstance(exc, PermissionError) or winerror == _WIN_ACCESS_DENIED:
            return "E102"
        return "E199"
    if isinstance(exc, PhotoCleanerError):
        return "E302"
    return "E999"


def _os_detail(exc: BaseException) -> str:
    if not isinstance(exc, OSError):
        return ""
    parts = []
    if getattr(exc, "winerror", None) is not None:
        parts.append(f"WinError {exc.winerror}")
    if exc.errno is not None:
        parts.append(f"errno {exc.errno}")
    if exc.strerror:
        parts.append(str(exc.strerror))
    return "（" + "・".join(parts) + "）" if parts else ""


def _chain(exc: BaseException) -> List[BaseException]:
    """例外の連鎖（raise ... from ... や、処理中に起きた別の例外）を、外側から順に返す。"""
    result = []
    seen = set()
    current: Optional[BaseException] = exc
    while current is not None and id(current) not in seen and len(result) < 8:
        seen.add(id(current))
        result.append(current)
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
    return result


@dataclass
class Diagnosis:
    code: str
    title: str
    message: str  # 画面に出す 1 行の説明
    whys: List[str] = field(default_factory=list)
    remedy: str = ""
    exception: str = ""
    technical: Dict[str, object] = field(default_factory=dict)

    def as_event(self) -> Dict[str, object]:
        return {"code": self.code, "title": self.title, "message": self.message, "whys": self.whys,
                "remedy": self.remedy, "exception": self.exception, "technical": self.technical}


def diagnose(exc: BaseException) -> Diagnosis:
    from utils.file_utils import describe_error

    code = classify(exc)
    title, causes, remedy = CATALOG.get(code, CATALOG["E999"])
    chain = _chain(exc)
    whys: List[str] = []
    for item in chain:
        text = describe_error(item) + _os_detail(item)
        if text not in whys:
            whys.append(text)
    for cause in causes:
        whys.append(f"（考えられる原因）{cause}")
    technical: Dict[str, object] = {
        "type": f"{type(exc).__module__}.{type(exc).__name__}",
        "text": str(exc),
        "chain": [f"{type(e).__name__}: {e}" for e in chain],
        "traceback": "".join(traceback.format_exception(type(exc), exc, exc.__traceback__, limit=30)),
    }
    if isinstance(exc, OSError):
        technical.update({"errno": exc.errno, "winerror": getattr(exc, "winerror", None),
                          "strerror": exc.strerror, "filename": exc.filename, "filename2": exc.filename2})
    return Diagnosis(code=code, title=title, message=describe_error(exc), whys=whys[:MAX_WHYS],
                     remedy=remedy, exception=f"{type(exc).__name__}: {exc}", technical=technical)


def record_failure(logger: logging.Logger, path: Union[str, Path], stage: str, exc: BaseException,
                   symptom: str = "", level: str = ERROR, context: Optional[dict] = None) -> FileIssue:
    """1 件の失敗を、ログ（なぜなぜ分析用の詳細つき）に残し、エラー一覧の 1 行を返す。"""
    from utils.logging_utils import current_run_id

    diag = diagnose(exc)
    message = f"{symptom}（{diag.message}）" if symptom else diag.message
    whys = ([diag.message] + [w for w in diag.whys if w != diag.message]) if symptom else list(diag.whys)
    issue = FileIssue(str(path), stage, message, level, code=diag.code, whys=whys[:MAX_WHYS],
                      remedy=diag.remedy, exception=diag.exception, run_id=current_run_id(),
                      time=datetime.now().isoformat(timespec="seconds"),
                      symptom=f"{stage}に失敗" + (f"（{symptom}）" if symptom else ""))
    # 出来事として残し（番号を付ける）、画面・ログ・CSV に同じ番号を出す
    issue.event_id = _event(issue, exc, logger.name, diag.title)
    event = {"type": "file_failed", "stage": stage, "path": str(path), "symptom": issue.symptom,
             **diag.as_event(), "whys": issue.whys, "context": context or {}}
    unexpected = diag.code == "E999"
    logger.log(logging.ERROR if level == ERROR else logging.WARNING,
               "[%s] %sに失敗: %s — %s ／ なぜ: %s ／ 番号 %s", diag.code, stage, path, message,
               " → ".join(issue.whys), issue.event_id,
               exc_info=(type(exc), exc, exc.__traceback__) if unexpected else None,
               extra={"event": event, "event_id": issue.event_id})
    return issue


def _event(issue: FileIssue, exc: Optional[BaseException], logger_name: str, title: str = "") -> str:
    """エラー・警告を出来事として残し、その番号を返す（記録できなくても処理は止めない）。"""
    from utils import event_log, event_rules

    try:
        kind = event_rules.KIND_ERROR if issue.level == ERROR else event_rules.KIND_WARN
        record = event_log.failure(issue.message, exc, kind=kind, label=issue.symptom or issue.stage,
                                   code=issue.code, title=title or CATALOG.get(issue.code, ("",))[0],
                                   stage=issue.stage, path=issue.path, whys=list(issue.whys),
                                   remedy=issue.remedy, logger=logger_name)
        return str(record.get("id", ""))
    except Exception:
        return ""


def record_notice(logger: logging.Logger, path: Union[str, Path], stage: str, message: str,
                  level: str, code: str) -> FileIssue:
    """警告・対象外を記録する（対象外は「詳細」ログのときだけ書く）。"""
    from utils.logging_utils import current_run_id

    issue = FileIssue(str(path), stage, message, level, code=code, run_id=current_run_id(),
                      time=datetime.now().isoformat(timespec="seconds"))
    if level != SKIPPED:  # 対象外は出来事にしない（数が多く、なぜなぜの対象でもない）
        issue.event_id = _event(issue, None, logger.name)
    logger.log(logging.DEBUG if level == SKIPPED else logging.WARNING if level == WARNING else logging.ERROR,
               "[%s] %s: %s — %s", code, stage, path, message,
               extra={"event": {"type": "file_notice", "stage": stage, "path": str(path), "code": code,
                                "level": level, "message": message}, "event_id": issue.event_id or None})
    return issue


WHY_SHEET_COLUMNS = ["No", "番号", "発生日時", "実行ID", "段階", "ファイル", "エラーコード", "分類", "現象",
                     "なぜ1", "なぜ2", "なぜ3", "なぜ4", "なぜ5", "対処の目安", "真の原因（記入）", "再発防止策（記入）",
                     "技術情報"]


def write_why_sheet(issues: List[FileIssue], folder: Path, run_id: str = "") -> Path:
    """エラーを「なぜなぜ分析シート」（Excel で開ける CSV）に書き出す。

    なぜ1〜5 には分かっている範囲の原因を入れ、残りと「真の原因」「再発防止策」は人が記入する。
    """
    from utils import log_names
    from utils.file_utils import unique_path
    from utils.logging_utils import terminal_tag

    folder.mkdir(parents=True, exist_ok=True)
    path = unique_path(folder / log_names.report_file(log_names.REPORT_WHY, datetime.now(), terminal_tag()))
    errors = [i for i in issues if i.level == ERROR]
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(WHY_SHEET_COLUMNS)
        for number, issue in enumerate(errors, start=1):
            whys = (list(issue.whys) + [""] * MAX_WHYS)[:MAX_WHYS]
            title = CATALOG.get(issue.code, ("",))[0]
            writer.writerow([number, issue.event_id, issue.time, issue.run_id or run_id, issue.stage, issue.path, issue.code, title,
                             issue.symptom or f"{issue.stage}に失敗", *whys, issue.remedy, "", "",
                             issue.exception])
    logging.getLogger(__name__).info("なぜなぜ分析シートを保存しました: %s（%d 件）", path, len(errors))
    return path
