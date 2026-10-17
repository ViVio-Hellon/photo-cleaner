"""音声の共通部分（形式の見分け・読み込み・大きさの測り方）と、「小さい声を聞きやすく」の倍率の決め方。

加工の全体（切り取り・無音を詰める・ノイズゲート・音量・フェード・分割・結合・左右）は core/audio/effects.py。

「小さい声を聞きやすく」（強さ 1〜5）:
  ・全体を、話し声が目標の大きさになるまで持ち上げる（上げすぎない上限つき）
  ・小さい声はもっと、大きい声は控えめに上げて、声の大小をそろえる（強さで度合いが変わる）
  ・雑音だけの所は、話し声より上げない（「サー」という音を大きくしない）
  割れないよう抑える（リミッター）・倍率を少しずつ変えるのは effects.py で、どの加工にも共通にしている。
"""

from __future__ import annotations

import logging
import math
from array import array
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator, List, Optional, Tuple

from core.audio import mf, pcm, wav
from core.audio.errors import AudioCodecUnavailableError, AudioDecodeError, AudioEncodeError

logger = logging.getLogger(__name__)

LEVELS = (1, 2, 3, 4, 5)
DEFAULT_LEVEL = 3
LEVEL_NAMES = {1: "とても弱く", 2: "弱く", 3: "ふつう", 4: "強めに", 5: "とても強く"}

_TARGET_DB = (-24.0, -21.0, -18.0, -16.0, -14.0)  # 話し声の目標の大きさ（dBFS・2 乗平均）
_MAX_GAIN_DB = (12.0, 18.0, 24.0, 30.0, 36.0)  # 全体を上げる上限
_LEVELING = (0.3, 0.45, 0.6, 0.75, 0.9)  # 声の大小をそろえる度合い（1 なら全部を目標の大きさに）
_LEVEL_EXTRA_DB = (4.0, 6.0, 9.0, 12.0, 15.0)  # 小さい声を、全体よりさらに上げる上限
MIN_GAIN_DB = -12.0  # 大きすぎる所を下げる下限
CEILING_DB = -1.0  # いちばん大きい値の上限（割れないように少し余裕）
ENV_SECONDS = 0.4  # 音の大きさを測る幅（声の大きさの移り変わりに合わせる）
ATTACK_DB_PER_SECOND = 600.0  # 倍率を下げる速さ（先読みして、この速さで下げておく）
RELEASE_DB_PER_SECOND = 40.0  # 倍率を上げる速さ（ゆっくり戻す）
GATE_DB = 6.0  # 雑音の大きさ + これ以下は「雑音だけの所」とみなす
SPEECH_ABOVE_NOISE_DB = 10.0  # 雑音より これ以上大きい所を「声がある所」とみなす
WRITE_SECONDS = 0.5  # 書き出しを、この長さずつまとめる
SILENCE_DB = -80.0

INPUT_EXTENSIONS = {".wav", ".wave", ".mp3", ".m4a", ".aac", ".wma", ".flac", ".3gp", ".3gpp"}
FORMAT_NAMES = {"wav": "WAV", "mp3": "MP3", "m4a": "M4A", "aac": "AAC", "wma": "WMA", "flac": "FLAC", "3gp": "3GP"}
OUTPUT_EXTENSIONS = {"wav": ".wav", "m4a": ".m4a", "mp3": ".mp3"}
SAME, M4A, MP3, WAV = "same", "m4a", "mp3", "wav"
OUTPUT_CHOICES = [(SAME, "元と同じ形式"), (M4A, "M4A"), (MP3, "MP3"), (WAV, "WAV")]
SUFFIX = "_音量アップ"

Step = Callable[[float, str], None]


def clamp_level(level: int) -> int:
    return max(1, min(5, int(level)))


# ---------------------------------------------------------------- 形式

def detect(head: bytes) -> Optional[str]:
    """ファイルの先頭から音声の形式を見分ける（拡張子は信用しない）。"""
    if wav.is_wav(head):
        return "wav"
    if head[:3] == b"ID3" or (len(head) > 1 and head[0] == 0xFF and head[1] & 0xE6 in (0xE2, 0xE4, 0xE6)):
        return "mp3"
    if len(head) > 1 and head[0] == 0xFF and head[1] & 0xF6 == 0xF0:
        return "aac"
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        return "3gp" if brand.startswith(b"3g") else "m4a"
    if head[:4] == bytes.fromhex("3026b275"):
        return "wma"
    if head[:4] == b"fLaC":
        return "flac"
    return None


def output_kind(source_format: str, choice: str) -> str:
    if choice != SAME:
        return choice
    if source_format in ("wav", "flac"):
        return WAV  # 音を劣化させない形式のまま
    if source_format == "mp3":
        return MP3
    return M4A


@dataclass
class AudioInfo:
    path: Path
    format: str
    rate: int = 0
    channels: int = 0
    seconds: float = 0.0

    @property
    def format_name(self) -> str:
        return FORMAT_NAMES.get(self.format, self.format.upper())


def probe(path: Path, fmt: Optional[str] = None) -> AudioInfo:
    path = Path(path)
    if fmt is None:
        with open(path, "rb") as f:
            fmt = detect(f.read(64))
        if fmt is None:
            raise AudioDecodeError("音声ファイルではありません（中身を判別できません）")
    if fmt == "wav":
        info = wav.probe(path)
        return AudioInfo(path, fmt, info.rate, info.channels, info.seconds)
    if not mf.is_available():
        raise AudioCodecUnavailableError(f"{FORMAT_NAMES.get(fmt, fmt)} は Windows の音声機能で読みます（この環境では読めません）")
    with mf.Reader(path) as reader:
        return AudioInfo(path, fmt, reader.rate, reader.channels, reader.seconds)


@contextmanager
def _open(info: AudioInfo, rate: Optional[int] = None) -> Iterator[Tuple[int, int, Iterator[bytes]]]:
    """(周波数, チャンネル数, 16 ビットの音のかたまり) を返す。"""
    if info.format == "wav":
        meta = wav.probe(info.path)
        yield meta.rate, meta.channels, wav.read_chunks(info.path, meta)
        return
    reader = mf.Reader(info.path, rate)
    try:
        yield reader.rate, reader.channels, reader.chunks()
    finally:
        reader.close()


@contextmanager
def open_at(info: AudioInfo, start_frame: int, rate: Optional[int] = None) -> Iterator[Tuple[int, int, Iterator[bytes]]]:
    """_open と同じだが、start_frame（読み込む周波数での位置）から読む。WAV は位置へ直接、
    ほかは Windows の音声機能で頭出しする（頭出しできなければ、最初から読んで捨てる）。"""
    if info.format == "wav":
        meta = wav.probe(info.path)
        yield meta.rate, meta.channels, wav.read_chunks(info.path, meta, start_frame=start_frame)
        return
    reader = mf.Reader(info.path, rate)
    try:
        seconds = start_frame / reader.rate
        try:
            reader.seek(seconds)
            chunks = reader.chunks(seconds)
        except Exception:
            chunks = _skip(reader.chunks(), start_frame * 2 * reader.channels)
        yield reader.rate, reader.channels, chunks
    finally:
        reader.close()


def _skip(chunks: Iterator[bytes], skip_bytes: int) -> Iterator[bytes]:
    for chunk in chunks:
        if skip_bytes >= len(chunk):
            skip_bytes -= len(chunk)
            continue
        yield chunk[skip_bytes:]
        skip_bytes = 0


def _blocks(chunks: Iterator[bytes], size: int) -> Iterator[bytes]:
    """好きな大きさで届く音を、決まった大きさ（最後だけ短い）のかたまりにする。"""
    rest = b""
    for chunk in chunks:
        data = rest + chunk if rest else chunk
        end = len(data) - len(data) % size
        view = memoryview(data)
        for offset in range(0, end, size):
            yield bytes(view[offset:offset + size])
        rest = bytes(view[end:])
    if rest:
        yield rest


def block_frames(rate: int) -> int:
    """かたまり 1 つの長さ（約 5 ミリ秒）。"""
    return max(32, rate // 200)


# ---------------------------------------------------------------- 倍率の計算

def _db(mean_square: float) -> float:
    return 10.0 * math.log10(mean_square / (pcm.FULL_SCALE * pcm.FULL_SCALE)) if mean_square > 0 else SILENCE_DB - 40


def _percentile(values: List[float], part: float) -> float:
    if not values:
        return SILENCE_DB
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, int(round(part * (len(ordered) - 1)))))]


def envelope(mean_squares, block_seconds: float, seconds: float = ENV_SECONDS) -> "array":
    """音の大きさの移り変わり（seconds の幅でならした大きさ・dBFS）。array で返す（長い録音でもメモリを抑える）。"""
    n = len(mean_squares)
    half = max(1, int(seconds / block_seconds / 2))
    prefix = array("d", [0.0]) * (n + 1)
    total = 0.0
    for i in range(n):
        total += mean_squares[i]
        prefix[i + 1] = total
    out = array("d", [0.0]) * n
    for i in range(n):
        lo, hi = max(0, i - half), min(n, i + half + 1)
        out[i] = _db((prefix[hi] - prefix[lo]) / (hi - lo))
    return out


def boost_curve(env, noise: float, speech: float, level: int = DEFAULT_LEVEL) -> "array":
    """「小さい声を聞きやすく」の、かたまりごとの倍率（dB。割れないよう抑える前）。"""
    i = clamp_level(level) - 1
    if speech <= SILENCE_DB:
        return array("d", [0.0]) * len(env)  # 無音
    base = max(0.0, min(_MAX_GAIN_DB[i], _TARGET_DB[i] - speech))
    leveling, max_gain = _LEVELING[i], base + _LEVEL_EXTRA_DB[i]
    gate = noise + GATE_DB
    out = array("d", [0.0]) * len(env)
    for k in range(len(env)):
        e = env[k]
        desired = base + leveling * (speech - max(e, gate))
        if e < gate:  # 雑音だけの所：話し声より上げない（雑音の大きさに近いほど base に近づける）
            fade = max(0.0, (e - noise) / GATE_DB)
            desired = base + (desired - base) * fade
        out[k] = max(MIN_GAIN_DB, min(max_gain, desired))
    return out


# ---------------------------------------------------------------- 1 ファイル（「小さい声を聞きやすく」だけ）

def boost_file(info: AudioInfo, folder: Path, choice: str = SAME, level: int = DEFAULT_LEVEL, cancel=None,
               step: Optional[Step] = None):
    """1 ファイルの音量を上げ、folder に「名前_音量アップ.形式」で保存する（元のファイルは変えない）。"""
    from core.audio import effects

    return effects.process([info], folder, effects.Effects(volume=effects.VOL_BOOST, level=level, output=choice),
                           cancel, step)[0]


def _verify(path: Path, kind: str, seconds: float) -> None:
    """書き出したファイルを開き直して、長さが合っているか確かめる（失敗を成功扱いにしない）。"""
    if kind == WAV:
        info = wav.probe(path)
        if abs(info.seconds - seconds) > 0.01:
            raise AudioEncodeError("保存した WAV の長さが合いません")
        return
    written = mf.probe_seconds(path)
    if written is None:
        raise AudioEncodeError("保存したファイルを開けません（書き出しに失敗した可能性があります）")
    if seconds > 0 and abs(written - seconds) > max(0.5, seconds * 0.01):
        raise AudioEncodeError(f"保存したファイルの長さが合いません（{written:.1f} 秒・元は {seconds:.1f} 秒）")


# ---------------------------------------------------------------- 試しに聴く

def make_preview(info: AudioInfo, level: int = DEFAULT_LEVEL, folder: Optional[Path] = None, cancel=None,
                 step: Optional[Step] = None):
    """「小さい声を聞きやすく」の試聴（effects.make_preview）。"""
    from core.audio import effects

    return effects.make_preview(info, effects.Effects(volume=effects.VOL_BOOST, level=level), folder, cancel, step)
