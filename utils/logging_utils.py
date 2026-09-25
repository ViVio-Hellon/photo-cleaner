"""ログ出力の設定（標準ライブラリ logging）。"""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

_configured = False


def setup_logging(log_dir: Path, level: int = logging.INFO) -> Path:
    """logs/photo_cleaner.log へ出力する（1MB × 5 世代で自動ローテーション）。"""
    global _configured
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "photo_cleaner.log"
    if _configured:
        return log_file
    root = logging.getLogger()
    root.setLevel(level)
    handler = RotatingFileHandler(log_file, maxBytes=1024 * 1024, backupCount=5, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    root.addHandler(handler)
    _configured = True
    return log_file
