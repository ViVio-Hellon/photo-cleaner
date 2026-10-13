"""画像 1 枚の形式変換・サイズ変更（JPG / JPEG / GIF / PNG / WebP へ）。

流れ:
    1. 元の画像を調べる（形式・大きさ・向き）
    2. 読み込みながら、向きを直す → 切り抜く → 拡大縮小する
       （Windows では Windows の画像機能、それ以外では標準ライブラリで行う）
    3. 余白を付ける（比率を合わせる方法で「余白」を選んだとき）
    4. 書き出す（JPEG・PNG・GIF は Windows の機能、WebP は自前の書き出し）
    5. 書き出したファイルの形式と大きさを確かめてから保存する

元の画像は読むだけで、書き換えない。同じ名前のファイルがあれば番号を付け、上書きしない。
変換後の画像には EXIF（撮影日時・GPS など）を入れない。
"""

from __future__ import annotations

import logging
import struct
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from core.imaging import geometry, gif_codec, png_codec, raster as rs, webp_codec, wic
from core.imaging.errors import CodecUnavailableError, ConversionError, DecodeError
from core.metadata_cleaner import inspect_file
from utils.file_utils import unique_path, write_new_file

logger = logging.getLogger(__name__)

# 変換後の形式（画面の表示名, 中身の形式, 拡張子）
OUTPUT_FORMATS = {
    "jpg": ("JPG", "jpeg", ".jpg"),
    "jpeg": ("JPEG", "jpeg", ".jpeg"),
    "gif": ("GIF", "gif", ".gif"),
    "png": ("PNG", "png", ".png"),
    "webp": ("WebP（可逆）", "webp", ".webp"),
}
INPUT_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif", ".bmp", ".tif", ".tiff"}

ProgressCallback = Callable[[str, int, int, str], None]


@dataclass
class SourceInfo:
    path: Path
    format: str  # jpeg / png / gif / webp / heif / bmp / tiff
    width: int  # 向きを直した後の大きさ（見た目どおり）
    height: int
    orientation: int = 1  # EXIF の向き（1〜8）。HEIF は irot から換算
    stored_size: Tuple[int, int] = (0, 0)  # ファイルに記録された（向きを直す前の）大きさ
    rotation: int = 0  # HEIF の irot
    file_size: int = 0
    taken: Optional[str] = None  # 撮影日時（EXIF。無ければ None）

    @property
    def format_name(self) -> str:
        return {"jpeg": "JPEG", "png": "PNG", "gif": "GIF", "webp": "WebP", "heif": "HEIC/HEIF", "bmp": "BMP",
                "tiff": "TIFF"}.get(self.format, self.format)


@dataclass
class ResizeSpec:
    width: int
    height: int
    fit: str = geometry.FIT_CROP


@dataclass
class ConvertRequest:
    source: Path
    target: str  # OUTPUT_FORMATS のキー
    output_dir: Optional[Path] = None  # 省略時は元の画像と同じフォルダ
    quality: int = 90  # JPEG の画質（1〜100）
    resize: Optional[ResizeSpec] = None


@dataclass
class ConvertResult:
    source: Path
    output: Path
    width: int
    height: int
    size_bytes: int
    engine: str
    seconds: float
    notes: List[str] = field(default_factory=list)


# ---------------------------------------------------------------- 元の画像を調べる

def detect(head: bytes) -> Optional[str]:
    if head[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if head[:8] == png_codec.SIGNATURE:
        return "png"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[4:8] == b"ftyp":
        return "heif"
    if head[:2] == b"BM":
        return "bmp"
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return "tiff"
    return None


def _rotation_to_orientation(rotation: int) -> int:
    """HEIF の irot（反時計回り）を、EXIF の向きの番号に換算する。"""
    return {0: 1, 1: 8, 2: 3, 3: 6}.get(rotation, 1)


def probe(path: Path) -> SourceInfo:
    path = Path(path)
    with open(path, "rb") as f:
        head = f.read(64)
    fmt = detect(head)
    size = path.stat().st_size
    if fmt is None:
        raise DecodeError("画像の形式を判別できません（JPG / PNG / GIF / WebP / HEIC / BMP / TIFF に対応）")
    orientation, rotation, stored, taken = 1, 0, (0, 0), None
    if fmt in ("jpeg", "png", "heif"):
        info = inspect_file(path)
        stored = (info.width or 0, info.height or 0)
        taken = info.taken
        if fmt == "heif":
            rotation = info.rotation
            orientation = _rotation_to_orientation(rotation)
        else:
            orientation = info.orientation or 1
    elif fmt == "gif":
        stored = gif_codec.read_size(head) or (0, 0)
    elif fmt == "webp":
        with open(path, "rb") as f:
            stored = webp_codec.read_size(f.read(64)) or (0, 0)
    elif fmt == "bmp" and len(head) >= 26:
        w, h = struct.unpack("<ii", head[18:26])
        stored = (abs(w), abs(h))
    if not all(stored) and wic.is_available():
        stored = wic.decode_size(str(path))
    if not all(stored):
        raise CodecUnavailableError(f"この環境では {fmt.upper()} の大きさを読み取れません")
    width, height = rs.oriented_size(stored[0], stored[1], orientation)
    return SourceInfo(path, fmt, width, height, orientation, stored, rotation, size, taken)


# ---------------------------------------------------------------- 変換

def output_path(request: ConvertRequest, size: Tuple[int, int]) -> Path:
    _, _, ext = OUTPUT_FORMATS[request.target]
    folder = Path(request.output_dir) if request.output_dir else request.source.parent
    stem = request.source.stem
    if request.resize is not None:
        stem += f"_{size[0]}x{size[1]}"
    target = folder / f"{stem}{ext}"
    if target.resolve() == request.source.resolve():
        target = folder / f"{stem}_変換{ext}"
    return unique_path(target)


def _decode_with_wic(info: SourceInfo, plan: geometry.Plan, notes: List[str],
                     extra: Tuple[str, ...] = ()) -> rs.Raster:
    steps = rs.ORIENTATION_STEPS.get(info.orientation, ())
    if info.format == "heif" and info.rotation in (1, 3):
        # Windows の HEIF 読み込みが回転を済ませているか、大きさで見分ける
        decoded = wic.decode_size(str(info.path))
        if decoded != tuple(info.stored_size):
            steps = ()
            notes.append("HEIC の回転は Windows の読み込みで反映済み")
    elif info.format == "heif" and info.rotation == 2:
        steps = ()  # 180 度は大きさで見分けられないため、Windows の読み込みに任せる
        notes.append("HEIC の 180 度回転は Windows の読み込みに任せました（向きが違う場合はログを添えて相談してください）")
    return wic.decode(str(info.path), tuple(steps) + tuple(extra), plan.crop, plan.scaled)


def _decode_pure(info: SourceInfo, plan: geometry.Plan, extra: Tuple[str, ...] = ()) -> rs.Raster:
    data = info.path.read_bytes()
    if info.format == "png":
        image = png_codec.decode_png(data)
    elif info.format == "gif":
        image = gif_codec.decode_gif(data)
    else:
        raise CodecUnavailableError(f"この環境では {info.format_name} を読み込めません（Windows では読み込めます）")
    image = rs.apply_orientation(image, info.orientation)
    for step in extra:
        image = rs.OPERATIONS[step](image)
    if plan.needs_crop:
        image = rs.crop(image, *plan.crop)
    if plan.needs_scale:
        image = rs.resize(image, *plan.scaled)
    return image


def _encode(image: rs.Raster, kind: str, quality: int, progress: Optional[ProgressCallback]) -> Tuple[bytes, str]:
    if kind == "webp":
        def webp_progress(done: int, total: int) -> None:
            if progress:
                progress("encode", done, total, "WebP に書き出しています")
        return webp_codec.encode_webp(image, webp_progress), "標準ライブラリ（WebP 可逆）"
    if wic.is_available():
        return wic.encode(image, kind, quality), "Windows の画像機能"
    if kind == "png":
        return png_codec.encode_png(image), "標準ライブラリ"
    if kind == "gif":
        return gif_codec.encode_gif(image), "標準ライブラリ（決まった 252 色）"
    raise CodecUnavailableError("この環境では JPEG に書き出せません（Windows では書き出せます）")


def read_output_size(kind: str, data: bytes) -> Optional[Tuple[int, int]]:
    """書き出したファイルの形式と大きさを、ファイルの先頭から確かめる。"""
    if kind == "png":
        return png_codec.read_size(data)
    if kind == "gif":
        return gif_codec.read_size(data)
    if kind == "webp":
        return webp_codec.read_size(data)
    if kind == "jpeg":
        from core.formats import jpeg
        from core.formats.base import BytesSource

        try:
            layout = jpeg.parse(BytesSource(data))
        except Exception:
            return None
        return (layout.width, layout.height) if layout.width else None
    return None


def convert(request: ConvertRequest, progress: Optional[ProgressCallback] = None) -> ConvertResult:
    started = time.monotonic()
    if request.target not in OUTPUT_FORMATS:
        raise ConversionError(f"変換後の形式が不正です: {request.target}")
    label, kind, _ = OUTPUT_FORMATS[request.target]
    info = probe(request.source)
    target = (request.resize.width, request.resize.height) if request.resize else None
    plan = geometry.plan((info.width, info.height), target, request.resize.fit if request.resize else "crop")
    logger.info("変換開始: %s（%s %d×%d・向き %d）→ %s %s", request.source, info.format_name, info.width, info.height,
                info.orientation, label, f"{plan.canvas[0]}×{plan.canvas[1]}",
                extra={"event": {"type": "convert_start", "source": str(request.source), "format": info.format,
                                 "size": [info.width, info.height], "stored_size": list(info.stored_size),
                                 "orientation": info.orientation, "rotation": info.rotation, "target": request.target,
                                 "quality": request.quality, "plan": plan.__dict__}})
    notes: List[str] = []
    if progress:
        progress("decode", 0, 1, f"{request.source.name} を読み込んでいます")
    image = _decode_with_wic(info, plan, notes) if wic.is_available() else _decode_pure(info, plan)
    if (image.width, image.height) != tuple(plan.scaled):
        raise ConversionError(f"読み込んだ画像の大きさが想定と違います（{image.width}×{image.height}）")
    if plan.needs_pad:
        image = rs.pad(image, plan.canvas[0], plan.canvas[1], *plan.offset)
    if kind in ("jpeg", "gif") and not image.is_opaque():
        image = rs.flatten(image)
        notes.append("透明な部分は白にしました")
    if progress:
        progress("encode", 0, 1, f"{label} に書き出しています")
    data, engine = _encode(image, kind, request.quality, progress)
    size = read_output_size(kind, data)
    if size != (image.width, image.height):
        raise ConversionError(f"書き出した画像を確認できません（形式または大きさが違います: {size}）")
    dest = output_path(request, plan.canvas)
    dest.parent.mkdir(parents=True, exist_ok=True)
    st = request.source.stat()
    write_new_file(dest, data, times=(st.st_atime, st.st_mtime))
    result = ConvertResult(request.source, dest, image.width, image.height, len(data), engine,
                           time.monotonic() - started, notes)
    logger.info("変換終了: %s（%d×%d・%d バイト・%s・%.1f 秒）", dest, image.width, image.height, len(data), engine,
                result.seconds, extra={"event": {"type": "convert_end", "output": str(dest),
                                                 "size": [image.width, image.height], "bytes": len(data),
                                                 "engine": engine, "notes": notes}})
    return result


# ---------------------------------------------------------------- 枠に合わせて読み込む（印刷・プレビュー用）

def load_fitted(info: SourceInfo, box: Tuple[int, int], fit: str = geometry.FIT_PAD,
                rotate: bool = False) -> rs.Raster:
    """写真を box（幅, 高さ）の枠に合わせた大きさで読み込む。

    fit=FIT_PAD  … 写真全体が枠に収まる大きさ（枠より小さくなる側がある）
    fit=FIT_CROP … 枠いっぱい（はみ出す部分は中央を残して切る）
    rotate=True  … 時計回りに 90 度回してから合わせる（横長の写真を縦長の枠に入れるときなど）
    """
    source = (info.height, info.width) if rotate else (info.width, info.height)
    p = geometry.plan(source, (max(1, box[0]), max(1, box[1])), fit)
    if fit == geometry.FIT_PAD:  # 余白は付けない（紙の白がそのまま余白になる）
        p = geometry.Plan(p.crop, p.scaled, p.scaled, (0, 0), p.source)
    extra = ("rot90",) if rotate else ()
    if wic.is_available():
        image = _decode_with_wic(info, p, [], extra)
    else:
        image = _decode_pure(info, p, extra)
    if not image.is_opaque():
        image = rs.flatten(image)
    return image
