"""処理で受け渡すデータの型。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import List


@dataclass
class PhotoFile:
    """処理対象の写真 1 枚。"""

    path: Path
    size: int
    mtime: float
    source_root: Path  # 出力先で元のフォルダ構成を再現するための基準フォルダ
    index: int  # 見つけた順番（代表写真選びで「先に検出したもの」を優先するため）

    @property
    def name(self) -> str:
        return self.path.name

    def relative_path(self) -> Path:
        try:
            return self.path.relative_to(self.source_root)
        except ValueError:
            return Path(self.path.name)


# FileIssue.level の値
ERROR = "エラー"
WARNING = "警告"
SKIPPED = "対象外"


@dataclass
class FileIssue:
    """エラー一覧に表示する 1 件。"""

    path: str
    stage: str  # 読み込み / 重複チェック / 重複の退避 / GPS・EXIF 削除 / 変換
    message: str
    level: str = ERROR
    code: str = ""  # E101 など（ログ・CSV と共通。core/diagnostics.py の一覧を参照）
    whys: List[str] = field(default_factory=list)  # なぜ1〜（原因の連鎖）
    remedy: str = ""  # 対処の目安
    exception: str = ""  # 例外の種類と内容（技術情報）
    run_id: str = ""  # どの実行で起きたか
    time: str = ""  # 発生日時
    symptom: str = ""  # 現象（何をしようとして失敗したか）
    event_id: str = ""  # 出来事の番号（E1016-1253-7KX。画面・ログ・エラーの記録で同じ番号）

    @property
    def number_text(self) -> str:
        """画面のエラーに添える番号（「エラーの記録（なぜなぜ）」でこの番号を探せる）。"""
        return f"番号：{self.event_id}（メニューの「エラーの記録（なぜなぜ）」で探せます）" if self.event_id else ""
