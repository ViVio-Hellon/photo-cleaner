"""アプリ全体の設定。

既定値はこのファイルに持ち、config/settings.json があれば上書きする。
settings.json が壊れていても、既定値で起動できるようにしている。
"""

from __future__ import annotations

import json
import logging
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, List

APP_NAME = "Photo Cleaner"
APP_VERSION = "0.2.0"  # 変えたら上げる（ログ・メニューで、どの版が動いているか分かるように）

logger = logging.getLogger(__name__)

# 設定の読み込みで見つかった問題（ログの準備ができてから記録する）
LOAD_WARNINGS: List[str] = []
LOG_LEVELS = ("標準", "詳細")
LEGACY_LOG_KEY = "log_folder"  # ログの出力パスの前の名前（読むだけ。保存するときは log_dir にして消す）


def app_dir() -> Path:
    """アプリのフォルダ（EXE 化した場合は EXE のあるフォルダ）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


@dataclass
class Settings:
    supported_extensions: List[str] = field(
        default_factory=lambda: [".jpg", ".jpeg", ".heic", ".heif", ".png"])
    duplicate_folder_name: str = "重複"
    output_folder_prefix: str = "PhotoCleaner_出力"
    organize_duplicates: bool = True
    remove_gps: bool = True
    remove_exif: bool = False
    include_subfolders: bool = False
    hash_chunk_size_kb: int = 1024
    # ログの出力パス（日報複合ツールと同じ「log_dir」）。この中の photocleaner フォルダに書く。
    # 空ならこの端末の logs。相対パスはアプリのフォルダから。%LOCALAPPDATA% や ~、\\サーバー\共有 も使える
    log_dir: str = ""
    log_level: str = "標準"  # 標準 / 詳細（詳細は 1 枚ごとの解析結果も記録する）
    log_keep_days: int = 90  # これより古いログ・レポートは起動時に削除（0 なら削除しない）

    @property
    def extensions(self) -> set:
        return {e.lower() if e.startswith(".") else "." + e.lower() for e in self.supported_extensions}


def settings_path() -> Path:
    return app_dir() / "config" / "settings.json"


def load_settings() -> Settings:
    LOAD_WARNINGS.clear()
    settings = Settings()
    path = settings_path()
    if not path.exists():
        return settings
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        LOAD_WARNINGS.append(f"settings.json を読み込めないため既定値で起動します: {exc}")
        return settings
    options = raw.get("default_options", {}) if isinstance(raw, dict) else {}
    values = dict(raw) if isinstance(raw, dict) else {}
    values.update(options if isinstance(options, dict) else {})
    if "log_dir" not in values and isinstance(values.get(LEGACY_LOG_KEY), str):
        # 前の名前「log_folder」（既定の "logs" は、この端末の logs と同じ意味）
        legacy = values[LEGACY_LOG_KEY].strip()
        values["log_dir"] = "" if legacy.strip("\\/ ").lower() in ("", "logs") else legacy
    for name in Settings.__dataclass_fields__:
        if name in values:
            default = getattr(settings, name)
            value = values[name]
            if name == "log_dir" and isinstance(value, str):
                settings.log_dir = value.strip().strip('"')  # 空でもよい（この端末の logs）
            elif isinstance(default, bool) and isinstance(value, bool):
                setattr(settings, name, value)
            elif isinstance(default, int) and not isinstance(default, bool) and isinstance(value, int):
                setattr(settings, name, value)
            elif isinstance(default, str) and isinstance(value, str) and value.strip():
                setattr(settings, name, value.strip())
            elif isinstance(default, list) and isinstance(value, list) and value:
                setattr(settings, name, [str(v) for v in value])
            else:
                LOAD_WARNINGS.append(f"settings.json の {name} の値が不正なため既定値を使います")
    if settings.log_level not in LOG_LEVELS:
        LOAD_WARNINGS.append(f"settings.json の log_level は {' / '.join(LOG_LEVELS)} のどれかにしてください")
        settings.log_level = "標準"
    return settings


def save_settings(updates: dict, remove: Iterable[str] = ()) -> None:
    """settings.json の一部の項目だけを書き換える（他の項目や並びはそのまま残す）。remove の項目は消す。"""
    path = settings_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        if not isinstance(raw, dict):
            raw = {}
    except (OSError, ValueError):
        raw = {}
    raw.update(updates)
    for key in remove:
        raw.pop(key, None)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
