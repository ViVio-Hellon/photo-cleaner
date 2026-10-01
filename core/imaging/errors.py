"""画像変換で使う例外。"""

from core.errors import PhotoCleanerError


class ConversionError(PhotoCleanerError):
    """画像を変換できない（書き出しに失敗など）。"""


class CodecUnavailableError(ConversionError):
    """その形式を読み書きする機能が、この PC（環境）に無い。"""


class DecodeError(ConversionError):
    """画像を読み込めない。"""


class ImageTooLargeError(ConversionError):
    """変換するには大きすぎる。"""
