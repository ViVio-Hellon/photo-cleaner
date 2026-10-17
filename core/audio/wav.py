"""WAV ファイルを少しずつ読み書きする（長い録音でもメモリを使いすぎない）。

読み込み：PCM 8・16・24・32 ビット、浮動小数点 32・64 ビット（WAVE_FORMAT_EXTENSIBLE も）。
         どれも 16 ビットにして渡す。
書き出し：16 ビット PCM。
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Iterator, Optional

from core.audio import pcm
from core.audio.errors import AudioDecodeError, AudioEncodeError

FORMAT_PCM = 1
FORMAT_FLOAT = 3
FORMAT_EXTENSIBLE = 0xFFFE
CHUNK_BYTES = 1 << 20
RATE_RANGE = (1000, 768_000)  # 扱う周波数（壊れたヘッダーのありえない値を信じない）
MAX_CHANNELS = 32
MAX_DATA = 0xFFFFFFFF - 64  # WAV に入る大きさ（4GB 弱）


@dataclass
class WavInfo:
    rate: int
    channels: int
    bits: int
    is_float: bool
    data_offset: int
    data_size: int

    @property
    def frame_bytes(self) -> int:
        return self.channels * self.bits // 8

    @property
    def frames(self) -> int:
        return self.data_size // self.frame_bytes if self.frame_bytes else 0

    @property
    def seconds(self) -> float:
        return self.frames / self.rate if self.rate else 0.0


def is_wav(head: bytes) -> bool:
    return head[:4] == b"RIFF" and head[8:12] == b"WAVE"


def probe(path: Path) -> WavInfo:
    with open(path, "rb") as f:
        return _parse(f, Path(path).stat().st_size)


def _parse(f: BinaryIO, file_size: int) -> WavInfo:
    head = f.read(12)
    if not is_wav(head):
        raise AudioDecodeError("WAV ファイルではありません")
    fmt = None
    while True:
        chunk = f.read(8)
        if len(chunk) < 8:
            raise AudioDecodeError("WAV の中に音のデータがありません")
        cid, size = chunk[:4], struct.unpack("<I", chunk[4:])[0]
        if cid == b"fmt ":
            body = f.read(size)
            if len(body) < 16:
                raise AudioDecodeError("WAV の形式の情報が壊れています")
            tag, channels, rate, _, _, bits = struct.unpack("<HHIIHH", body[:16])
            if tag == FORMAT_EXTENSIBLE and len(body) >= 40:
                tag = struct.unpack("<H", body[24:26])[0]
            if tag not in (FORMAT_PCM, FORMAT_FLOAT):
                raise AudioDecodeError(f"この WAV の種類（形式番号 {tag}）には対応していません")
            if not 1 <= channels <= MAX_CHANNELS or bits not in ((8, 16, 24, 32) if tag == FORMAT_PCM else (32, 64)):
                raise AudioDecodeError(f"この WAV（{bits} ビット・{channels} チャンネル）には対応していません")
            if not RATE_RANGE[0] <= rate <= RATE_RANGE[1]:
                raise AudioDecodeError(f"WAV の周波数（{rate:,} Hz）がありえない値です（壊れている可能性があります）")
            fmt = (rate, channels, bits, tag == FORMAT_FLOAT)
            if size % 2:
                f.read(1)
        elif cid == b"data":
            if fmt is None:
                raise AudioDecodeError("WAV の形式の情報が音のデータより後ろにあります")
            offset = f.tell()
            if size == 0 or size == 0xFFFFFFFF or offset + size > file_size:
                size = file_size - offset  # 録音の途中で切れた WAV も、ある分だけ読む
            return WavInfo(fmt[0], fmt[1], fmt[2], fmt[3], offset, size)
        else:
            f.seek(size + (size % 2), 1)


def read_chunks(path: Path, info: Optional[WavInfo] = None, chunk_bytes: int = CHUNK_BYTES,
                start_frame: int = 0) -> Iterator[bytes]:
    """16 ビットにした音を、少しずつ返す（チャンネルは交互に並ぶ）。start_frame から読む（途中から再生するとき）。"""
    info = info or probe(path)
    frame = info.frame_bytes
    step = max(frame, chunk_bytes - chunk_bytes % frame)
    start_frame = max(0, min(start_frame, info.frames))
    with open(path, "rb") as f:
        f.seek(info.data_offset + start_frame * frame)
        left = info.data_size - info.data_size % frame - start_frame * frame
        while left > 0:
            data = f.read(min(step, left))
            if not data:
                break
            data = data[:len(data) - len(data) % frame]
            left -= len(data)
            yield _to16(data, info)


def _to16(data: bytes, info: WavInfo) -> bytes:
    if info.is_float:
        return pcm.from_float(data, info.bits // 8)
    if info.bits == 16:
        return data
    if info.bits == 8:
        return pcm.from_u8(data)
    if info.bits == 24:
        return pcm.from_s24(data)
    return pcm.from_s32(data)


class WavWriter:
    """16 ビット PCM の WAV を書く。閉じるときに大きさを書き込む。"""

    def __init__(self, path: Path, rate: int, channels: int):
        if not RATE_RANGE[0] <= rate <= RATE_RANGE[1] or not 1 <= channels <= MAX_CHANNELS:
            raise AudioEncodeError(f"この周波数・チャンネル数（{rate:,} Hz・{channels}）では WAV にできません")
        self.path = Path(path)
        self.rate, self.channels = rate, channels
        self.size = 0
        self.f = open(self.path, "xb")
        try:
            self.f.write(self._header(0))
        except BaseException:  # 書きかけを残さない
            self.f.close()
            try:
                self.path.unlink()
            except OSError:
                pass
            raise

    def _header(self, size: int) -> bytes:
        align = self.channels * 2
        return (b"RIFF" + struct.pack("<I", 36 + size) + b"WAVE" + b"fmt " +
                struct.pack("<IHHIIHH", 16, FORMAT_PCM, self.channels, self.rate, self.rate * align, align, 16) +
                b"data" + struct.pack("<I", size))

    def write(self, data: bytes) -> None:
        if self.size + len(data) > MAX_DATA:
            raise AudioEncodeError("WAV にできる大きさ（4GB）を超えます。M4A か MP3 で保存してください")
        self.f.write(data)
        self.size += len(data)

    def close(self) -> None:
        if self.f.closed:
            return
        try:
            self.f.seek(0)
            self.f.write(self._header(self.size))
            self.f.flush()
        finally:
            self.f.close()

    def abort(self) -> None:
        if not self.f.closed:
            self.f.close()
