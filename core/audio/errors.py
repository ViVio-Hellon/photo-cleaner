"""音声の処理で使う例外。"""

from core.errors import PhotoCleanerError


class AudioError(PhotoCleanerError):
    """音声を処理できない。"""


class AudioCodecUnavailableError(AudioError):
    """その形式を読み書きする機能が、この PC（環境）に無い。"""


class AudioDecodeError(AudioError):
    """音声を読み込めない（壊れている・対応していない種類）。"""


class AudioEncodeError(AudioError):
    """音声を書き出せない。"""
