"""Photo Cleaner で使う例外クラス。

メッセージはそのまま画面・レポートに表示するため日本語で記述する。
"""


class PhotoCleanerError(Exception):
    """Photo Cleaner の処理で発生するエラーの基底クラス。"""


class UnsupportedFormatError(PhotoCleanerError):
    """対応していないファイル形式。"""


class CorruptImageError(PhotoCleanerError):
    """画像ファイルの構造が壊れている、または読み取れない。"""


class MetadataWriteError(PhotoCleanerError):
    """メタデータ（GPS / EXIF）を安全に書き換えられない。"""


class VerificationError(PhotoCleanerError):
    """処理後の検証に失敗した（処理失敗として扱う）。"""


class FileChangedError(PhotoCleanerError):
    """読み込み後にファイルが変更・移動・削除された。"""
