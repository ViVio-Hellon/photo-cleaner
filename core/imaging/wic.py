"""Windows の画像機能（WIC：Windows Imaging Component）を ctypes で使う。

読み込み：JPEG・PNG・GIF・BMP・TIFF・HEIC（HEIF 画像拡張機能が必要）・WebP（WebP 画像拡張機能が必要）
書き出し：JPEG・PNG・GIF
拡大縮小・回転・切り抜きも、Windows の高画質な処理で行う。

COM（Windows の部品の呼び出し方）を ctypes で直接使っている。
呼び出しに失敗したときは HRESULT（Windows のエラー番号）をそのままログに残し、
分かるものは日本語の説明に置き換える。
"""

from __future__ import annotations

import ctypes
import logging
import sys
import uuid
from typing import Callable, List, Optional, Tuple

from core.imaging.errors import CodecUnavailableError, ConversionError, DecodeError, ImageTooLargeError
from core.imaging.raster import Raster, check_size, to_bgr

logger = logging.getLogger(__name__)

# --- GUID
CLSID_WICImagingFactory = "cacaf262-9370-4615-a13b-9f5539da4c0a"
IID_IWICImagingFactory = "ec5ec8a9-c395-4314-9c77-54d7a935ff70"
PIXEL_32BPP_BGRA = "6fddc324-4e03-4bfe-b185-3d77768dc90f"
PIXEL_32BPP_PBGRA = "6fddc324-4e03-4bfe-b185-3d77768dc910"
PIXEL_24BPP_BGR = "6fddc324-4e03-4bfe-b185-3d77768dc90c"
PIXEL_8BPP_INDEXED = "6fddc324-4e03-4bfe-b185-3d77768dc904"
CONTAINERS = {
    "jpeg": "19e4a5aa-5662-4fc5-a0c0-1758028e1057",
    "png": "1b7cfaf4-713f-473c-bbcd-6137425faeaf",
    "gif": "1f8a5601-7d4d-4cbd-9c82-1bc8d4eeb9a5",
}

# --- 定数
GENERIC_READ = 0x80000000
WIC_DECODE_ON_DEMAND = 0
WIC_ENCODER_NO_CACHE = 2
WIC_INTERPOLATION_FANT = 3
WIC_INTERPOLATION_HQ_CUBIC = 4
WIC_DITHER_NONE = 0
WIC_DITHER_ERROR_DIFFUSION = 8
WIC_PALETTE_CUSTOM = 0
TRANSFORM = {"rot90": 1, "rot180": 2, "rot270": 3, "flip_h": 8, "flip_v": 16}

# よくある HRESULT と説明（ログには番号も残す）
HRESULT_TEXT = {
    0x88982F50: "この形式を扱う Windows の機能（コーデック）が見つかりません",
    0x88982F07: "画像の形式を判別できません（対応する機能が入っていない可能性）",
    0x88982F60: "画像のヘッダーが壊れています",
    0x88982F61: "画像のデータが壊れています",
    0x88982F81: "画像のデータが途中で終わっています",
    0x88982F04: "この操作には対応していません",
    0x88982F0C: "パレットがありません",
    0x8007000E: "メモリが足りません",
    0x80070002: "ファイルが見つかりません",
    0x80070005: "アクセスが拒否されました",
    0x80070020: "ファイルが他のアプリで使用中です",
    0xC00D5212: "動画の機能（HEVC ビデオ拡張機能）が見つかりません",
}
_CODEC_MISSING = {0x88982F50, 0x88982F07, 0xC00D5212}


class WicError(ConversionError):
    def __init__(self, action: str, hresult: int):
        self.hresult = hresult & 0xFFFFFFFF
        self.action = action
        text = HRESULT_TEXT.get(self.hresult, "Windows の画像機能でエラーが起きました")
        super().__init__(f"{text}（{action}・HRESULT 0x{self.hresult:08X}）")


def is_available() -> bool:
    return sys.platform.startswith("win")


def _guid(text: str):
    return ctypes.create_string_buffer(uuid.UUID(text).bytes_le, 16)


class _Com:
    """COM の部品 1 つ。vtable（関数の並び）の番号で関数を呼ぶ。"""

    def __init__(self, ptr: int, name: str):
        self.ptr = ptr
        self.name = name

    def call(self, index: int, action: str, argtypes: list, *args) -> None:
        vtable = ctypes.cast(self.ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        function = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *argtypes)(vtable[index])
        hr = function(self.ptr, *args)
        if hr < 0:
            raise WicError(f"{self.name}.{action}", hr)

    def release(self) -> None:
        if self.ptr:
            vtable = ctypes.cast(self.ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
            ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])(self.ptr)
            self.ptr = 0


class _Session:
    """COM の準備と後片付け。作った部品はすべてここで解放する。"""

    def __init__(self) -> None:
        from ctypes import wintypes

        self.wintypes = wintypes
        self.ole32 = ctypes.WinDLL("ole32")
        self.kernel32 = ctypes.WinDLL("kernel32")
        self.ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        self.ole32.CoInitializeEx.restype = ctypes.c_long
        self.ole32.CoCreateInstance.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                                                ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        self.ole32.CoCreateInstance.restype = ctypes.c_long
        self.ole32.CreateStreamOnHGlobal.argtypes = [ctypes.c_void_p, wintypes.BOOL,
                                                     ctypes.POINTER(ctypes.c_void_p)]
        self.ole32.CreateStreamOnHGlobal.restype = ctypes.c_long
        self.ole32.GetHGlobalFromStream.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        self.ole32.GetHGlobalFromStream.restype = ctypes.c_long
        self.kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        self.kernel32.GlobalLock.restype = ctypes.c_void_p
        self.kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        self.objects: List[_Com] = []
        hr = self.ole32.CoInitializeEx(None, 0x2)
        self.uninit = hr >= 0  # S_OK / S_FALSE のときだけ後で CoUninitialize する
        factory = ctypes.c_void_p()
        hr = self.ole32.CoCreateInstance(_guid(CLSID_WICImagingFactory), None, 1,
                                         _guid(IID_IWICImagingFactory), ctypes.byref(factory))
        if hr < 0 or not factory.value:
            raise WicError("CoCreateInstance(WICImagingFactory)", hr)
        self.factory = self.keep(factory.value, "ImagingFactory")

    def keep(self, ptr: int, name: str) -> _Com:
        obj = _Com(ptr, name)
        self.objects.append(obj)
        return obj

    def create(self, index: int, name: str, extra_args: list = None, extra_types: list = None) -> _Com:
        out = ctypes.c_void_p()
        self.factory.call(index, f"Create{name}", (extra_types or []) + [ctypes.POINTER(ctypes.c_void_p)],
                          *((extra_args or []) + [ctypes.byref(out)]))
        return self.keep(out.value, name)

    def close(self) -> None:
        for obj in reversed(self.objects):
            try:
                obj.release()
            except Exception:  # 後片付けの失敗は記録だけ
                logger.debug("COM の解放に失敗: %s", obj.name, exc_info=True)
        self.objects = []
        if self.uninit:
            self.ole32.CoUninitialize()


# ---------------------------------------------------------------- 読み込み

def _source_size(source: _Com) -> Tuple[int, int]:
    w, h = ctypes.c_uint(), ctypes.c_uint()
    source.call(3, "GetSize", [ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint)],
                ctypes.byref(w), ctypes.byref(h))
    return w.value, h.value


class WICRect(ctypes.Structure):
    _fields_ = [("X", ctypes.c_int), ("Y", ctypes.c_int), ("Width", ctypes.c_int), ("Height", ctypes.c_int)]


def _convert(session: _Session, source: _Com, pixel_format: str, palette: Optional[_Com] = None,
             dither: int = WIC_DITHER_NONE) -> _Com:
    converter = session.create(10, "FormatConverter")
    converter.call(8, "Initialize",
                   [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_double, ctypes.c_int],
                   source.ptr, _guid(pixel_format), dither, palette.ptr if palette else None, 0.0,
                   WIC_PALETTE_CUSTOM)
    return converter


def decode_size(path: str) -> Tuple[int, int]:
    """画像の大きさだけを読む（向きの補正前）。"""
    session = _Session()
    try:
        frame = _open_frame(session, path)
        return _source_size(frame)
    finally:
        session.close()


def _open_frame(session: _Session, path: str) -> _Com:
    decoder = session.create(3, "Decoder", [path, None, GENERIC_READ, WIC_DECODE_ON_DEMAND],
                             [ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int])
    frame = ctypes.c_void_p()
    decoder.call(13, "GetFrame", [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)], 0, ctypes.byref(frame))
    return session.keep(frame.value, "FrameDecode")


def decode(path: str, steps: Tuple[str, ...] = (), crop: Optional[Tuple[int, int, int, int]] = None,
           scaled: Optional[Tuple[int, int]] = None,
           size_check: Optional[Callable[[int, int], None]] = None) -> Raster:
    """画像を読み込み、向きの補正 → 切り抜き → 拡大縮小 をして、BGRA の画素で返す。

    steps   … raster.ORIENTATION_STEPS の操作（"rot90" など）
    crop    … 向きを直した後の画像から使う範囲 (x, y, 幅, 高さ)
    scaled  … 拡大縮小後の大きさ
    """
    session = _Session()
    try:
        try:
            source = _open_frame(session, path)
        except WicError as exc:
            if exc.hresult in _CODEC_MISSING:
                raise CodecUnavailableError(str(exc)) from exc
            raise DecodeError(str(exc)) from exc
        for step in steps:
            rotator = session.create(13, "FlipRotator")
            rotator.call(8, "Initialize", [ctypes.c_void_p, ctypes.c_int], source.ptr, TRANSFORM[step])
            source = rotator
        if crop is not None:
            width, height = _source_size(source)
            if tuple(crop) != (0, 0, width, height):
                clipper = session.create(12, "BitmapClipper")
                rect = WICRect(*crop)
                clipper.call(8, "Initialize", [ctypes.c_void_p, ctypes.POINTER(WICRect)], source.ptr,
                             ctypes.byref(rect))
                source = clipper
        if scaled is not None and tuple(scaled) != _source_size(source):
            # 透明度のある画像で縁が黒ずまないよう、透明度を掛けた形式で拡大縮小する
            source = _convert(session, source, PIXEL_32BPP_PBGRA)
            scaler = session.create(11, "BitmapScaler")
            try:
                scaler.call(8, "Initialize", [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_int],
                            source.ptr, scaled[0], scaled[1], WIC_INTERPOLATION_HQ_CUBIC)
            except WicError:
                scaler = session.create(11, "BitmapScaler")  # 古い Windows では高画質バイキュービックが無い
                scaler.call(8, "Initialize", [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_int],
                            source.ptr, scaled[0], scaled[1], WIC_INTERPOLATION_FANT)
            source = scaler
        source = _convert(session, source, PIXEL_32BPP_BGRA)
        width, height = _source_size(source)
        check_size(width, height)
        if size_check:
            size_check(width, height)
        stride = width * 4
        try:
            buffer = ctypes.create_string_buffer(stride * height)
        except MemoryError:
            raise ImageTooLargeError(f"画像が大きすぎてメモリに読み込めません（{width:,} × {height:,}）")
        try:
            source.call(7, "CopyPixels", [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p],
                        None, stride, stride * height, buffer)
        except WicError as exc:
            if exc.hresult in _CODEC_MISSING:
                raise CodecUnavailableError(str(exc)) from exc
            raise DecodeError(str(exc)) from exc
        return Raster(width, height, buffer.raw)
    finally:
        session.close()


# ---------------------------------------------------------------- 書き出し

class PROPBAG2(ctypes.Structure):
    _fields_ = [("dwType", ctypes.c_ulong), ("vt", ctypes.c_ushort), ("cfType", ctypes.c_ushort),
                ("dwHint", ctypes.c_ulong), ("pstrName", ctypes.c_wchar_p), ("clsid", ctypes.c_byte * 16)]


class _VariantValue(ctypes.Union):
    _fields_ = [("fltVal", ctypes.c_float), ("dblVal", ctypes.c_double), ("ptr", ctypes.c_void_p),
                ("pad", ctypes.c_byte * 16)]


class VARIANT(ctypes.Structure):
    _fields_ = [("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort), ("r2", ctypes.c_ushort), ("r3", ctypes.c_ushort),
                ("value", _VariantValue)]


VT_R4 = 4


def encode(raster: Raster, fmt: str, quality: int = 90) -> bytes:
    """JPEG・PNG・GIF に書き出し、ファイルの中身（バイト列）を返す。"""
    if fmt not in CONTAINERS:
        raise CodecUnavailableError(f"{fmt} は Windows の機能では書き出せません")
    session = _Session()
    stream_ptr = ctypes.c_void_p()
    try:
        hr = session.ole32.CreateStreamOnHGlobal(None, True, ctypes.byref(stream_ptr))
        if hr < 0:
            raise WicError("CreateStreamOnHGlobal", hr)
        stream = session.keep(stream_ptr.value, "Stream")
        encoder = session.create(8, "Encoder", [_guid(CONTAINERS[fmt]), None], [ctypes.c_void_p, ctypes.c_void_p])
        encoder.call(3, "Initialize", [ctypes.c_void_p, ctypes.c_int], stream.ptr, WIC_ENCODER_NO_CACHE)
        frame_ptr, bag_ptr = ctypes.c_void_p(), ctypes.c_void_p()
        encoder.call(10, "CreateNewFrame", [ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p)],
                     ctypes.byref(frame_ptr), ctypes.byref(bag_ptr))
        frame = session.keep(frame_ptr.value, "FrameEncode")
        bag = session.keep(bag_ptr.value, "PropertyBag2") if bag_ptr.value else None
        if fmt == "jpeg" and bag is not None:
            option = PROPBAG2(pstrName="ImageQuality")
            value = VARIANT(vt=VT_R4)
            value.value.fltVal = max(0.01, min(1.0, quality / 100.0))
            bag.call(4, "Write(ImageQuality)", [ctypes.c_ulong, ctypes.POINTER(PROPBAG2), ctypes.POINTER(VARIANT)],
                     1, ctypes.byref(option), ctypes.byref(value))
        frame.call(3, "Initialize", [ctypes.c_void_p], bag.ptr if bag else None)
        frame.call(4, "SetSize", [ctypes.c_uint, ctypes.c_uint], raster.width, raster.height)
        frame.call(5, "SetResolution", [ctypes.c_double, ctypes.c_double], 72.0, 72.0)

        if fmt == "gif":
            _write_indexed(session, encoder, frame, raster)
        else:
            if fmt == "jpeg" or raster.is_opaque():
                pixel_format, data, stride = PIXEL_24BPP_BGR, to_bgr(raster), raster.width * 3
            else:
                pixel_format, data, stride = PIXEL_32BPP_BGRA, raster.data, raster.width * 4
            requested = _guid(pixel_format)
            frame.call(6, "SetPixelFormat", [ctypes.c_void_p], requested)
            if requested.raw != _guid(pixel_format).raw:
                raise ConversionError("Windows の機能が、この色の形式での書き出しに対応していません")
            buffer = ctypes.create_string_buffer(data, len(data))
            frame.call(10, "WritePixels", [ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p],
                       raster.height, stride, len(data), buffer)
        frame.call(12, "Commit", [])
        encoder.call(11, "Commit", [])
        return _stream_bytes(session, stream)
    finally:
        session.close()


def _write_indexed(session: _Session, encoder: _Com, frame: _Com, raster: Raster) -> None:
    """GIF：Windows に 256 色を選ばせ、ディザをかけて書き出す。"""
    data = ctypes.create_string_buffer(raster.data, len(raster.data))
    bitmap = ctypes.c_void_p()
    session.factory.call(20, "CreateBitmapFromMemory",
                         [ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint,
                          ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                         raster.width, raster.height, _guid(PIXEL_32BPP_BGRA), raster.width * 4, len(raster.data),
                         data, ctypes.byref(bitmap))
    source = session.keep(bitmap.value, "Bitmap")
    palette = session.create(9, "Palette")
    palette.call(5, "InitializeFromBitmap", [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int], source.ptr, 256, 0)
    indexed = _convert(session, source, PIXEL_8BPP_INDEXED, palette, WIC_DITHER_ERROR_DIFFUSION)
    try:
        encoder.call(7, "SetPalette", [ctypes.c_void_p], palette.ptr)  # 全体の色表（対応しない場合もある）
    except WicError:
        pass
    frame.call(8, "SetPalette", [ctypes.c_void_p], palette.ptr)
    requested = _guid(PIXEL_8BPP_INDEXED)
    frame.call(6, "SetPixelFormat", [ctypes.c_void_p], requested)
    frame.call(11, "WriteSource", [ctypes.c_void_p, ctypes.c_void_p], indexed.ptr, None)


def _stream_bytes(session: _Session, stream: _Com) -> bytes:
    size = ctypes.c_ulonglong()
    stream.call(5, "Seek", [ctypes.c_longlong, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulonglong)],
                0, 2, ctypes.byref(size))  # 末尾へ移動して、大きさを知る
    hglobal = ctypes.c_void_p()
    hr = session.ole32.GetHGlobalFromStream(stream.ptr, ctypes.byref(hglobal))
    if hr < 0:
        raise WicError("GetHGlobalFromStream", hr)
    pointer = session.kernel32.GlobalLock(hglobal)
    if not pointer:
        raise ConversionError("書き出した画像のメモリを読めません")
    try:
        return ctypes.string_at(pointer, size.value)
    finally:
        session.kernel32.GlobalUnlock(hglobal)
