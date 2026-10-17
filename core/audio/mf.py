"""Windows の音声機能（Media Foundation）を ctypes で使う。

読み込み：MP3・M4A（AAC）・AAC・WMA・FLAC・3GP・WAV など、Windows が読める音声（16 ビット PCM にして受け取る）
書き出し：M4A（AAC）・MP3

COM（Windows の部品の呼び出し方）を ctypes で直接使っている（画像の core/imaging/wic.py と同じ作り）。
呼び出しに失敗したときは HRESULT（Windows のエラー番号）をそのままログに残し、分かるものは日本語の説明に置き換える。
"""

from __future__ import annotations

import ctypes
import logging
import sys
import uuid
from pathlib import Path
from typing import Iterator, List, Optional

from core.audio.errors import AudioCodecUnavailableError, AudioDecodeError, AudioEncodeError, AudioError

logger = logging.getLogger(__name__)

MF_VERSION = 0x00020070
MFSTARTUP_FULL = 0
FIRST_AUDIO_STREAM = 0xFFFFFFFD
ALL_STREAMS = 0xFFFFFFFE
MEDIASOURCE = 0xFFFFFFFF
READERF_ERROR = 0x1
READERF_ENDOFSTREAM = 0x2

# --- GUID
MF_MT_MAJOR_TYPE = "48eba18e-f8c9-4687-bf11-0a74c9f96a8f"
MF_MT_SUBTYPE = "f7e34c9a-42e8-4714-b74b-cb29d72c35e5"
MF_MT_AUDIO_NUM_CHANNELS = "37e48bf5-645e-4c5b-89de-ada9e29b696a"
MF_MT_AUDIO_SAMPLES_PER_SECOND = "5faeeae7-0290-4c31-9e8a-c534f68d9dba"
MF_MT_AUDIO_BITS_PER_SAMPLE = "f2deb57f-40fa-4764-aa33-ed4f2d1ff669"
MF_MT_AUDIO_BLOCK_ALIGNMENT = "322de230-9eeb-43bd-ab7a-ff412251541d"
MF_MT_AUDIO_AVG_BYTES_PER_SECOND = "1aab75c8-cfef-451c-ab95-ac034b8e1731"
MF_MT_ALL_SAMPLES_INDEPENDENT = "c9173739-5e56-461c-b713-46fb995cb95f"
MF_PD_DURATION = "6c990d33-bb8e-477a-8598-0d5d96fcd88a"
MFMediaType_Audio = "73647561-0000-0010-8000-00aa00389b71"
MFAudioFormat_PCM = "00000001-0000-0010-8000-00aa00389b71"
MFAudioFormat_AAC = "00001610-0000-0010-8000-00aa00389b71"
MFAudioFormat_MP3 = "00000055-0000-0010-8000-00aa00389b71"
SUBTYPES = {"m4a": MFAudioFormat_AAC, "mp3": MFAudioFormat_MP3}

# 書き出しで使える周波数（Windows の AAC・MP3 の書き出し機能が受け付けるもの）
ENCODER_RATES = {"m4a": (44100, 48000), "mp3": (32000, 44100, 48000, 16000, 22050, 24000)}
BITRATE_BYTES = {"m4a": 16000, "mp3": 16000}  # 1 秒あたりのバイト数（128kbps。話し声には十分）

HRESULT_TEXT = {
    0xC00D36C4: "この形式の音声を読む Windows の機能がありません",
    0xC00D5212: "この形式を扱う Windows の機能（コーデック）が見つかりません",
    0xC00D36B4: "この組み合わせ（周波数・チャンネル数）には対応していません",
    0xC00D36E5: "この操作には対応していません",
    0xC00D36B2: "音声の機能の呼び出し方が正しくありません",
    0xC00D3E85: "この形式では書き出せません（保存の形式を変えてください）",
    0x8007000E: "メモリが足りません",
    0x80070002: "ファイルが見つかりません",
    0x80070003: "フォルダが見つかりません",
    0x80070005: "アクセスが拒否されました",
    0x80070020: "ファイルが他のアプリで使用中です",
    0x80070070: "保存先の空き容量が不足しています",
}
_CODEC_MISSING = {0xC00D36C4, 0xC00D5212}


class MfError(AudioError):
    def __init__(self, action: str, hresult: int, kind=AudioDecodeError):
        self.hresult = hresult & 0xFFFFFFFF
        self.action = action
        text = HRESULT_TEXT.get(self.hresult, "Windows の音声機能でエラーが起きました")
        super().__init__(f"{text}（{action}・HRESULT 0x{self.hresult:08X}）")


def is_available() -> bool:
    return sys.platform.startswith("win")


def _error(action: str, hr: int, writing: bool = False) -> AudioError:
    code = hr & 0xFFFFFFFF
    base = MfError(action, hr)
    if code in _CODEC_MISSING:
        error: AudioError = AudioCodecUnavailableError(str(base))
    elif writing:
        error = AudioEncodeError(str(base))
    else:
        error = AudioDecodeError(str(base))
    error.hresult = code  # type: ignore[attr-defined]
    return error


def _guid(text: str):
    return ctypes.create_string_buffer(uuid.UUID(text).bytes_le, 16)


class _Com:
    """COM の部品 1 つ。vtable（関数の並び）の番号で関数を呼ぶ。"""

    def __init__(self, ptr: int, name: str, writing: bool = False):
        self.ptr = ptr
        self.name = name
        self.writing = writing

    def call(self, index: int, action: str, argtypes: list, *args) -> None:
        vtable = ctypes.cast(self.ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        function = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *argtypes)(vtable[index])
        hr = function(self.ptr, *args)
        if hr < 0:
            raise _error(f"{self.name}.{action}", hr, self.writing)

    def release(self) -> None:
        if self.ptr:
            vtable = ctypes.cast(self.ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
            ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])(self.ptr)
            self.ptr = 0

    # --- IMFAttributes（IMFMediaType・IMFSample も同じ並び）
    def get_uint32(self, key: str) -> int:
        value = ctypes.c_uint32()
        self.call(7, "GetUINT32", [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)], _guid(key), ctypes.byref(value))
        return value.value

    def set_uint32(self, key: str, value: int) -> None:
        self.call(21, "SetUINT32", [ctypes.c_void_p, ctypes.c_uint32], _guid(key), value)

    def set_guid(self, key: str, value: str) -> None:
        self.call(24, "SetGUID", [ctypes.c_void_p, ctypes.c_void_p], _guid(key), _guid(value))


class _Session:
    """COM と Media Foundation の準備と後片付け。"""

    def __init__(self) -> None:
        from ctypes import wintypes

        self.ole32 = ctypes.WinDLL("ole32")
        try:
            self.mfplat = ctypes.WinDLL("mfplat")
            self.mfreadwrite = ctypes.WinDLL("mfreadwrite")
        except OSError as exc:  # Windows の N エディションなど（Media Feature Pack が無い）
            raise AudioCodecUnavailableError(
                "Windows の音声機能（Media Foundation）が見つかりません。"
                "Windows の N エディションでは「メディア機能パック」を入れてください") from exc
        self.ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        self.ole32.CoInitializeEx.restype = ctypes.c_long
        self.mfplat.MFStartup.argtypes = [ctypes.c_ulong, wintypes.DWORD]
        self.mfplat.MFStartup.restype = ctypes.c_long
        self.mfplat.MFShutdown.restype = ctypes.c_long
        for name in ("MFCreateMediaType", "MFCreateSample"):
            getattr(self.mfplat, name).argtypes = [ctypes.POINTER(ctypes.c_void_p)]
            getattr(self.mfplat, name).restype = ctypes.c_long
        self.mfplat.MFCreateMemoryBuffer.argtypes = [wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
        self.mfplat.MFCreateMemoryBuffer.restype = ctypes.c_long
        self.mfreadwrite.MFCreateSourceReaderFromURL.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p,
                                                                 ctypes.POINTER(ctypes.c_void_p)]
        self.mfreadwrite.MFCreateSourceReaderFromURL.restype = ctypes.c_long
        self.mfreadwrite.MFCreateSinkWriterFromURL.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_void_p,
                                                               ctypes.POINTER(ctypes.c_void_p)]
        self.mfreadwrite.MFCreateSinkWriterFromURL.restype = ctypes.c_long
        self.objects: List[_Com] = []
        hr = self.ole32.CoInitializeEx(None, 0x2)
        self.uninit = hr >= 0
        hr = self.mfplat.MFStartup(MF_VERSION, MFSTARTUP_FULL)
        if hr < 0:
            self._uninit_com()
            raise _error("MFStartup", hr)

    def keep(self, ptr: int, name: str, writing: bool = False) -> _Com:
        obj = _Com(ptr, name, writing)
        self.objects.append(obj)
        return obj

    def create(self, function: str, name: str, writing: bool = False) -> _Com:
        ptr = ctypes.c_void_p()
        hr = getattr(self.mfplat, function)(ctypes.byref(ptr))
        if hr < 0 or not ptr.value:
            raise _error(function, hr, writing)
        return self.keep(ptr.value, name, writing)

    def close(self) -> None:
        for obj in reversed(self.objects):
            try:
                obj.release()
            except Exception:
                pass
        self.objects.clear()
        try:
            self.mfplat.MFShutdown()
        finally:
            self._uninit_com()

    def _uninit_com(self) -> None:
        if self.uninit:
            self.ole32.CoUninitialize()
            self.uninit = False


class PROPVARIANT(ctypes.Structure):
    _fields_ = [("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort), ("r2", ctypes.c_ushort), ("r3", ctypes.c_ushort),
                ("value", ctypes.c_ulonglong), ("extra", ctypes.c_void_p)]


class Reader:
    """音声を 16 ビット PCM で少しずつ読む。with で使う（閉じると Windows の部品を片付ける）。"""

    def __init__(self, path: Path, rate: Optional[int] = None):
        self.session = _Session()
        try:
            self._open(Path(path), rate)
        except BaseException:
            self.session.close()
            raise

    def _open(self, path: Path, rate: Optional[int]) -> None:
        session = self.session
        ptr = ctypes.c_void_p()
        hr = session.mfreadwrite.MFCreateSourceReaderFromURL(str(path), None, ctypes.byref(ptr))
        if hr < 0 or not ptr.value:
            raise _error("MFCreateSourceReaderFromURL", hr)
        self.reader = session.keep(ptr.value, "SourceReader")
        self.reader.call(4, "SetStreamSelection", [ctypes.c_uint32, ctypes.c_int], ALL_STREAMS, 0)
        self.reader.call(4, "SetStreamSelection", [ctypes.c_uint32, ctypes.c_int], FIRST_AUDIO_STREAM, 1)
        wanted = session.create("MFCreateMediaType", "MediaType")
        wanted.set_guid(MF_MT_MAJOR_TYPE, MFMediaType_Audio)
        wanted.set_guid(MF_MT_SUBTYPE, MFAudioFormat_PCM)
        wanted.set_uint32(MF_MT_AUDIO_BITS_PER_SAMPLE, 16)
        if rate:
            wanted.set_uint32(MF_MT_AUDIO_SAMPLES_PER_SECOND, rate)
        self.reader.call(7, "SetCurrentMediaType", [ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p],
                         FIRST_AUDIO_STREAM, None, wanted.ptr)
        current = ctypes.c_void_p()
        self.reader.call(6, "GetCurrentMediaType", [ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)],
                         FIRST_AUDIO_STREAM, ctypes.byref(current))
        media = session.keep(current.value, "MediaType")
        self.rate = media.get_uint32(MF_MT_AUDIO_SAMPLES_PER_SECOND)
        self.channels = media.get_uint32(MF_MT_AUDIO_NUM_CHANNELS)
        if media.get_uint32(MF_MT_AUDIO_BITS_PER_SAMPLE) != 16 or not self.rate or not self.channels:
            raise AudioDecodeError("音声を 16 ビットで読み込めません")
        self.seconds = self._duration()

    def _duration(self) -> float:
        value = PROPVARIANT()
        try:
            self.reader.call(12, "GetPresentationAttribute", [ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p],
                             MEDIASOURCE, _guid(MF_PD_DURATION), ctypes.byref(value))
        except AudioError:
            return 0.0
        return value.value / 10_000_000 if value.vt == 21 else 0.0  # VT_UI8・100 ナノ秒単位

    def seek(self, seconds: float) -> None:
        """読む位置を、seconds 秒の所に移す（途中から再生するとき）。"""
        position = PROPVARIANT()
        position.vt = 20  # VT_I8
        position.value = max(0, int(seconds * 10_000_000))  # 100 ナノ秒単位
        self.reader.call(8, "SetCurrentPosition", [ctypes.c_void_p, ctypes.c_void_p],
                         ctypes.create_string_buffer(16), ctypes.byref(position))  # GUID_NULL（時間で指定）

    def chunks(self, start_seconds: Optional[float] = None) -> Iterator[bytes]:
        """16 ビットの音を、少しずつ返す（チャンネルは交互に並ぶ）。

        start_seconds を渡すと、それより前の分は捨てる（seek は少し手前から読み始めることがあるため）。
        """
        frame = 2 * self.channels
        while True:
            index, flags, stamp, sample = ctypes.c_uint32(), ctypes.c_uint32(), ctypes.c_longlong(), ctypes.c_void_p()
            self.reader.call(9, "ReadSample", [ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
                                               ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_longlong),
                                               ctypes.POINTER(ctypes.c_void_p)],
                             FIRST_AUDIO_STREAM, 0, ctypes.byref(index), ctypes.byref(flags), ctypes.byref(stamp),
                             ctypes.byref(sample))
            if flags.value & READERF_ERROR:
                raise AudioDecodeError("音声の読み込みの途中でエラーが起きました（壊れている可能性があります）")
            if sample.value:
                data = _sample_bytes(_Com(sample.value, "Sample"))
                if start_seconds is not None:
                    early = int((start_seconds - stamp.value / 10_000_000) * self.rate)
                    if early > 0:
                        data = data[min(len(data), early * frame):]
                    if data:
                        start_seconds = None
                if data:
                    yield data
            if flags.value & READERF_ENDOFSTREAM:
                return

    def close(self) -> None:
        self.session.close()

    def __enter__(self) -> "Reader":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def _sample_bytes(sample: _Com) -> bytes:
    buffer = _Com(0, "MediaBuffer")
    try:
        ptr = ctypes.c_void_p()
        sample.call(41, "ConvertToContiguousBuffer", [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(ptr))
        buffer.ptr = ptr.value or 0
        data, max_len, cur_len = ctypes.c_void_p(), ctypes.c_uint32(), ctypes.c_uint32()
        buffer.call(3, "Lock", [ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint32),
                                ctypes.POINTER(ctypes.c_uint32)], ctypes.byref(data), ctypes.byref(max_len),
                    ctypes.byref(cur_len))
        try:
            return ctypes.string_at(data.value, cur_len.value) if cur_len.value else b""
        finally:
            buffer.call(4, "Unlock", [])
    finally:
        buffer.release()
        sample.release()


class Writer:
    """16 ビット PCM を受け取り、M4A（AAC）か MP3 に書く。close() で書き終える。"""

    def __init__(self, path: Path, kind: str, rate: int, channels: int):
        if kind not in SUBTYPES:
            raise AudioEncodeError(f"この形式では書き出せません: {kind}")
        if rate not in ENCODER_RATES[kind]:
            raise AudioEncodeError(f"{kind.upper()} にできない周波数です（{rate:,} Hz）")
        if channels not in (1, 2):
            raise AudioEncodeError(f"{kind.upper()} にできないチャンネル数です（{channels}）")
        self.rate, self.channels = rate, channels
        self.frames = 0
        self.session = _Session()
        try:
            self._open(Path(path), kind)
        except BaseException:
            self.session.close()
            raise

    def _open(self, path: Path, kind: str) -> None:
        session = self.session
        ptr = ctypes.c_void_p()
        hr = session.mfreadwrite.MFCreateSinkWriterFromURL(str(path), None, None, ctypes.byref(ptr))
        if hr < 0 or not ptr.value:
            raise _error("MFCreateSinkWriterFromURL", hr, writing=True)
        self.writer = session.keep(ptr.value, "SinkWriter", writing=True)
        out = session.create("MFCreateMediaType", "MediaType", writing=True)
        out.set_guid(MF_MT_MAJOR_TYPE, MFMediaType_Audio)
        out.set_guid(MF_MT_SUBTYPE, SUBTYPES[kind])
        out.set_uint32(MF_MT_AUDIO_SAMPLES_PER_SECOND, self.rate)
        out.set_uint32(MF_MT_AUDIO_NUM_CHANNELS, self.channels)
        out.set_uint32(MF_MT_AUDIO_AVG_BYTES_PER_SECOND, BITRATE_BYTES[kind])
        if kind == "m4a":
            out.set_uint32(MF_MT_AUDIO_BITS_PER_SAMPLE, 16)
        index = ctypes.c_uint32()
        self.writer.call(3, "AddStream", [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)], out.ptr,
                         ctypes.byref(index))
        self.index = index.value
        inp = session.create("MFCreateMediaType", "MediaType", writing=True)
        inp.set_guid(MF_MT_MAJOR_TYPE, MFMediaType_Audio)
        inp.set_guid(MF_MT_SUBTYPE, MFAudioFormat_PCM)
        inp.set_uint32(MF_MT_AUDIO_BITS_PER_SAMPLE, 16)
        inp.set_uint32(MF_MT_AUDIO_SAMPLES_PER_SECOND, self.rate)
        inp.set_uint32(MF_MT_AUDIO_NUM_CHANNELS, self.channels)
        inp.set_uint32(MF_MT_AUDIO_BLOCK_ALIGNMENT, 2 * self.channels)
        inp.set_uint32(MF_MT_AUDIO_AVG_BYTES_PER_SECOND, 2 * self.channels * self.rate)
        inp.set_uint32(MF_MT_ALL_SAMPLES_INDEPENDENT, 1)
        self.writer.call(4, "SetInputMediaType", [ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p], self.index,
                         inp.ptr, None)
        self.writer.call(5, "BeginWriting", [])

    def write(self, data: bytes) -> None:
        if not data:
            return
        session = self.session
        buffer = _Com(0, "MediaBuffer", True)
        sample = _Com(0, "Sample", True)
        try:
            ptr = ctypes.c_void_p()
            hr = session.mfplat.MFCreateMemoryBuffer(len(data), ctypes.byref(ptr))
            if hr < 0 or not ptr.value:
                raise _error("MFCreateMemoryBuffer", hr, writing=True)
            buffer.ptr = ptr.value
            target = ctypes.c_void_p()
            buffer.call(3, "Lock", [ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p, ctypes.c_void_p],
                        ctypes.byref(target), None, None)
            try:
                ctypes.memmove(target.value, data, len(data))
            finally:
                buffer.call(4, "Unlock", [])
            buffer.call(6, "SetCurrentLength", [ctypes.c_uint32], len(data))
            ptr = ctypes.c_void_p()
            hr = session.mfplat.MFCreateSample(ctypes.byref(ptr))
            if hr < 0 or not ptr.value:
                raise _error("MFCreateSample", hr, writing=True)
            sample.ptr = ptr.value
            sample.call(42, "AddBuffer", [ctypes.c_void_p], buffer.ptr)
            frames = len(data) // (2 * self.channels)
            start = self.frames * 10_000_000 // self.rate
            end = (self.frames + frames) * 10_000_000 // self.rate
            sample.call(36, "SetSampleTime", [ctypes.c_longlong], start)
            sample.call(38, "SetSampleDuration", [ctypes.c_longlong], end - start)
            self.writer.call(6, "WriteSample", [ctypes.c_uint32, ctypes.c_void_p], self.index, sample.ptr)
            self.frames += frames
        finally:
            sample.release()
            buffer.release()

    def close(self) -> None:
        """書き終える（ファイルの最後の情報を書く）。"""
        try:
            self.writer.call(11, "Finalize", [])
        finally:
            self.session.close()

    def abort(self) -> None:
        self.session.close()


def probe_seconds(path: Path) -> Optional[float]:
    """音声の長さ（秒）。読めなければ None。書き出したファイルの確かめにも使う。"""
    try:
        with Reader(path) as reader:
            return reader.seconds
    except AudioError:
        return None
