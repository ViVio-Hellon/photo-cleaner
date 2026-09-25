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
from typing import List

APP_NAME = "Photo Cleaner"
APP_VERSION = "0.1.0"

logger = logging.getLogger(__name__)


def app_dir() -> Path:
    """アプリのフォルダ（EXE 化した場合は EXE のあるフォルダ）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def writable_dir(name: str) -> Path:
    """ログなどを書き込むフォルダ。アプリのフォルダに書けなければユーザーフォルダを使う。"""
    preferred = app_dir() / name
    try:
        preferred.mkdir(parents=True, exist_ok=True)
        probe = preferred / ".write_test"
        probe.write_bytes(b"")
        probe.unlink()
        return preferred
    except OSError:
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share")
        fallback = base / "PhotoCleaner" / name
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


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
    log_folder: str = "logs"

    @property
    def extensions(self) -> set:
        return {e.lower() if e.startswith(".") else "." + e.lower() for e in self.supported_extensions}


def settings_path() -> Path:
    return app_dir() / "config" / "settings.json"


def load_settings() -> Settings:
    settings = Settings()
    path = settings_path()
    if not path.exists():
        return settings
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("settings.json を読み込めないため既定値で起動します: %s", exc)
        return settings
    options = raw.get("default_options", {}) if isinstance(raw, dict) else {}
    values = dict(raw) if isinstance(raw, dict) else {}
    values.update(options if isinstance(options, dict) else {})
    for name in Settings.__dataclass_fields__:
        if name in values:
            default = getattr(settings, name)
            value = values[name]
            if isinstance(default, bool) and isinstance(value, bool):
                setattr(settings, name, value)
            elif isinstance(default, int) and not isinstance(default, bool) and isinstance(value, int):
                setattr(settings, name, value)
            elif isinstance(default, str) and isinstance(value, str) and value.strip():
                setattr(settings, name, value.strip())
            elif isinstance(default, list) and isinstance(value, list) and value:
                setattr(settings, name, [str(v) for v in value])
            else:
                logger.warning("settings.json の %s の値が不正なため既定値を使います", name)
    return settings
