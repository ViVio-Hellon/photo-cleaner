"""画像形式ごとのメタデータ構造解析（Python 標準ライブラリのみ）。

- exif.py : TIFF/EXIF 構造（JPEG / HEIC / PNG 共通）
- xmp.py  : XMP（XML 形式のメタデータ）
- jpeg.py : JPEG のセグメント解析
- heif.py : HEIC / HEIF（ISOBMFF ボックス）解析
- png.py  : PNG のチャンク解析と再構築

JPEG / HEIC は「ファイル長を変えずに、メタデータ部分だけを上書きする」
方式を採るため、画像データ本体やファイル内のオフセットは一切変わらない。
"""
