"""処理で受け渡すデータの型。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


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
    stage: str  # 読み込み / 重複チェック / 重複の退避 / GPS・EXIF 削除
    message: str
    level: str = ERROR
