"""音声の音量を上げる（小さい声を聞きやすくする）。元のファイルは変えず、別のファイルに保存する。

しくみ（ファイルを 2 回読む。長い録音でもメモリを使いすぎない）:

  1 回目  約 5 ミリ秒ずつのかたまりで、いちばん大きい値と、音の大きさ（2 乗の平均）を測る
          → 静かな所（雑音）の大きさ・話し声の大きさを見積もる
  計算    かたまりごとの倍率を決める
            ・全体を、話し声が目標の大きさになるまで持ち上げる（上げすぎない上限つき）
            ・小さい声はもっと、大きい声は控えめに上げて、声の大小をそろえる（強さで度合いが変わる）
            ・雑音だけの所は、話し声より上げない（「サー」という音を大きくしない）
            ・どのかたまりも、いちばん大きい値が -1 dB を超えない倍率にする（割れない。リミッター）
            ・倍率は少しずつ変える（下げるときは先読みして早めに、上げるときはゆっくり。ブツッという音を出さない）
  2 回目  かたまりごとに倍率を掛けて書き出す

強さ（1〜5）で、話し声の目標の大きさ・上げる上限・声の大小をそろえる度合いが変わる。
"""

from __future__ import annotations

import logging
import math
import os
import tempfile
from array import array
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator, List, Optional, Tuple

from core.audio import mf, pcm, wav
from core.audio.errors import AudioCodecUnavailableError, AudioDecodeError, AudioEncodeError, AudioError
from utils.file_utils import check_cancel, unique_path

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


@dataclass
class Plan:
    gains: array  # かたまりごとの倍率（1/4096 単位）
    gains_db: List[float]
    noise_db: float
    speech_db: float
    base_gain_db: float
    active: List[bool]  # 声がある所か

    def typical_gain_db(self) -> float:
        picked = [g for g, a in zip(self.gains_db, self.active) if a] or self.gains_db
        return _percentile(picked, 0.5) if picked else 0.0


def envelope(mean_squares: List[float], block_seconds: float) -> List[float]:
    """音の大きさの移り変わり（約 0.4 秒の幅でならした大きさ・dBFS）。"""
    n = len(mean_squares)
    half = max(1, int(ENV_SECONDS / block_seconds / 2))
    prefix = [0.0]
    for value in mean_squares:
        prefix.append(prefix[-1] + value)
    out = []
    for i in range(n):
        lo, hi = max(0, i - half), min(n, i + half + 1)
        out.append(_db((prefix[hi] - prefix[lo]) / (hi - lo)))
    return out


def plan_gains(peaks: List[int], mean_squares: List[float], block_seconds: float, level: int = DEFAULT_LEVEL) -> Plan:
    """かたまりごとの倍率を決める（このモジュールの説明の「計算」）。"""
    i = clamp_level(level) - 1
    n = len(peaks)
    env = envelope(mean_squares, block_seconds)
    heard = [e for e in env if e > SILENCE_DB]
    noise = _percentile(heard, 0.1)
    active = [e > noise + SPEECH_ABOVE_NOISE_DB and e > SILENCE_DB for e in env]
    speech_values = [e for e, a in zip(env, active) if a] or heard
    speech = _percentile(speech_values, 0.6)
    if not heard or speech <= SILENCE_DB:
        gains_db = [0.0] * n  # 無音
        base = 0.0
    else:
        base = max(0.0, min(_MAX_GAIN_DB[i], _TARGET_DB[i] - speech))
        leveling, max_gain = _LEVELING[i], base + _LEVEL_EXTRA_DB[i]
        gate = noise + GATE_DB
        gains_db = []
        for e in env:
            desired = base + leveling * (speech - max(e, gate))
            if e < gate:  # 雑音だけの所：話し声より上げない（雑音の大きさに近いほど base に近づける）
                fade = max(0.0, (e - noise) / GATE_DB)
                desired = base + (desired - base) * fade
            gains_db.append(max(MIN_GAIN_DB, min(max_gain, desired)))
    ceiling = pcm.FULL_SCALE * 10 ** (CEILING_DB / 20)
    for k in range(n):  # 割れない倍率（リミッター）
        if peaks[k] > 0:
            gains_db[k] = min(gains_db[k], 20 * math.log10(ceiling / peaks[k]))
    attack = ATTACK_DB_PER_SECOND * block_seconds
    release = RELEASE_DB_PER_SECOND * block_seconds
    for k in range(n - 2, -1, -1):  # 下げるときは先読みして早めに（少しずつ）
        gains_db[k] = min(gains_db[k], gains_db[k + 1] + attack)
    for k in range(1, n):  # 上げるときはゆっくり
        gains_db[k] = min(gains_db[k], gains_db[k - 1] + release)
    gains = array("l", (int(pcm.GAIN_ONE * 10 ** (g / 20)) for g in gains_db))
    return Plan(gains, gains_db, noise, speech, base, active)


# ---------------------------------------------------------------- 1 ファイル

@dataclass
class BoostResult:
    source: Path
    output: Path
    kind: str
    seconds: float
    before_db: float  # 話し声の大きさ（前）
    after_db: float  # 話し声の大きさ（後）
    peak_db: float  # いちばん大きい所（後）
    gain_db: float  # 話し声を上げた量（真ん中の値）
    notes: List[str] = field(default_factory=list)


@dataclass
class _Measure:
    peaks: array = field(default_factory=lambda: array("l"))
    squares: array = field(default_factory=lambda: array("d"))
    frames: int = 0


def _measure(info: AudioInfo, rate_wanted: Optional[int], cancel, step: Optional[Step], total: float,
             share: Tuple[float, float]) -> Tuple[_Measure, int, int]:
    measure = _Measure()
    with _open(info, rate_wanted) as (rate, channels, chunks):
        size = block_frames(rate) * channels * 2
        report_every = max(1, int(2.0 * rate / block_frames(rate)))
        for count, block in enumerate(_blocks(chunks, size)):
            peak, square = pcm.block_stats(block)
            measure.peaks.append(peak)
            measure.squares.append(square)
            measure.frames += len(block) // (2 * channels)
            if count % report_every == 0:
                check_cancel(cancel)
                if step:
                    done = measure.frames / rate
                    step(share[0] + (share[1] - share[0]) * min(1.0, done / total if total else 0.0),
                         f"音の大きさを調べています（{_clock(done)}）")
    return measure, rate, channels


def _clock(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds // 3600}:{seconds // 60 % 60:02d}:{seconds % 60:02d}" if seconds >= 3600 else \
        f"{seconds // 60}:{seconds % 60:02d}"


def boost_file(info: AudioInfo, folder: Path, choice: str = SAME, level: int = DEFAULT_LEVEL, cancel=None,
               step: Optional[Step] = None) -> BoostResult:
    """1 ファイルの音量を上げ、folder に「名前_音量アップ.形式」で保存する（元のファイルは変えない）。"""
    notes: List[str] = []
    kind = output_kind(info.format, choice)
    rate_wanted: Optional[int] = None
    if kind != WAV and not mf.is_available():
        notes.append(f"{kind.upper()} にはこの環境では書き出せないため、WAV で保存しました")
        kind = WAV
    if kind != WAV:
        if info.channels > 2:
            notes.append(f"{kind.upper()} は 2 チャンネルまでのため、WAV で保存しました")
            kind = WAV
        elif info.rate not in mf.ENCODER_RATES[kind]:
            if info.format == "wav":
                notes.append(f"{kind.upper()} にできない周波数（{info.rate:,} Hz）のため、WAV で保存しました")
                kind = WAV
            else:
                rate_wanted = 48000 if kind == M4A else 44100  # Windows の音声機能で周波数を変えて読む
    total = info.seconds or 1.0
    try:
        measure, rate, channels = _measure(info, rate_wanted, cancel, step, total, (0.0, 0.35))
    except AudioError:
        if rate_wanted is None:
            raise
        notes.append(f"{kind.upper()} にできない周波数（{info.rate:,} Hz）のため、WAV で保存しました")
        kind, rate_wanted = WAV, None
        measure, rate, channels = _measure(info, None, cancel, step, total, (0.0, 0.35))
    if measure.frames == 0:
        raise AudioDecodeError("音のデータがありません（0 秒）")
    block_seconds = block_frames(rate) / rate
    plan = plan_gains(list(measure.peaks), list(measure.squares), block_seconds, level)
    check_cancel(cancel)

    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)

    def names(kind: str) -> Tuple[Path, Path]:
        ext = OUTPUT_EXTENSIONS[kind]
        final = unique_path(folder / f"{info.path.stem}{SUFFIX}{ext}")
        return final, unique_path(folder / f".~{final.stem}.partial{ext}")  # 書き終えて確かめてから正式な名前にする

    final, temp = names(kind)
    after_squares: List[float] = []
    after_peak = 0
    try:
        if kind == WAV:
            writer = wav.WavWriter(temp, rate, channels)
        else:
            try:
                writer = mf.Writer(temp, kind, rate, channels)
            except AudioError as exc:  # この PC に書き出しの機能が無い・この組み合わせに対応していない
                if temp.exists():
                    temp.unlink()
                notes.append(f"{kind.upper()} に書き出せないため、WAV で保存しました（{exc}）")
                kind = WAV
                final, temp = names(kind)
                writer = wav.WavWriter(temp, rate, channels)
        try:
            pending = bytearray()
            flush_bytes = int(WRITE_SECONDS * rate) * channels * 2
            frames = 0
            with _open(info, rate_wanted) as (rate2, channels2, chunks):
                if (rate2, channels2) != (rate, channels):
                    raise AudioDecodeError("2 回目の読み込みで、音の形式が変わりました")
                size = block_frames(rate) * channels * 2
                report_every = max(1, int(2.0 / block_seconds))
                last = len(plan.gains) - 1
                for k, block in enumerate(_blocks(chunks, size)):
                    j = min(k, last)
                    peak = measure.peaks[j] if k <= last else pcm.block_stats(block)[0]
                    boosted = pcm.apply_gain(block, plan.gains[j], peak)
                    pending += boosted
                    if plan.active[j]:
                        after_squares.append(measure.squares[j] * (pcm.safe_gain(plan.gains[j], peak) / pcm.GAIN_ONE) ** 2)
                    after_peak = max(after_peak, peak * pcm.safe_gain(plan.gains[j], peak) // pcm.GAIN_ONE)
                    frames += len(block) // (2 * channels)
                    if len(pending) >= flush_bytes:
                        writer.write(bytes(pending))
                        pending.clear()
                    if k % report_every == 0:
                        check_cancel(cancel)
                        if step:
                            done = frames / rate
                            step(0.35 + 0.6 * min(1.0, done / total), f"音量を上げて保存しています（{_clock(done)}）")
            if pending:
                writer.write(bytes(pending))
            writer.close()
        except BaseException:
            writer.abort()
            raise
        if step:
            step(0.97, "保存したファイルを確かめています")
        _verify(temp, kind, frames / rate)
        if final.exists():
            final = unique_path(final)
        os.rename(temp, final)
    except BaseException:
        try:
            if temp.exists():
                temp.unlink()  # この処理で作った書きかけだけを片付ける
        except OSError:
            pass
        raise
    after = _db(sum(after_squares) / len(after_squares)) if after_squares else SILENCE_DB
    peak_db = 20 * math.log10(after_peak / pcm.FULL_SCALE) if after_peak else SILENCE_DB
    result = BoostResult(info.path, final, kind, frames / rate, plan.speech_db, after, peak_db, plan.typical_gain_db(),
                         notes)
    logger.info("音量を上げました: %s → %s（強さ %d・話し声 %.1f dB → %.1f dB・最大 %.1f dB・%.1f 秒）", info.path, final,
                level, plan.speech_db, after, peak_db, result.seconds,
                extra={"event": {"type": "audio_boost", "source": str(info.path), "output": str(final), "kind": kind,
                                 "level": level, "noise_db": round(plan.noise_db, 1),
                                 "speech_db": round(plan.speech_db, 1), "after_db": round(after, 1),
                                 "peak_db": round(peak_db, 1), "base_gain_db": round(plan.base_gain_db, 1),
                                 "seconds": round(result.seconds, 2), "notes": notes}})
    return result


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

PREVIEW_SCAN_SECONDS = 180  # 最初のこの長さから選ぶ
PREVIEW_SECONDS = 15


@dataclass
class Preview:
    original: Path
    boosted: Path
    start: float
    seconds: float
    before_db: float
    after_db: float


def make_preview(info: AudioInfo, level: int = DEFAULT_LEVEL, folder: Optional[Path] = None, cancel=None,
                 step: Optional[Step] = None) -> Preview:
    """最初の 3 分から、声のある 15 秒を選び、元の音と音量を上げた音を WAV にする（試しに聴く用）。"""
    with _open(info) as (rate, channels, chunks):
        size = block_frames(rate) * channels * 2
        limit = int(PREVIEW_SCAN_SECONDS * rate / block_frames(rate))
        blocks: List[bytes] = []
        peaks: List[int] = []
        squares: List[float] = []
        for k, block in enumerate(_blocks(chunks, size)):
            if k >= limit:
                break
            peak, square = pcm.block_stats(block)
            blocks.append(block)
            peaks.append(peak)
            squares.append(square)
            if k % 400 == 0:
                check_cancel(cancel)
                if step:
                    step(min(0.9, k / max(1, limit)), "試しに聴く所を選んでいます")
    if not blocks:
        raise AudioDecodeError("音のデータがありません（0 秒）")
    block_seconds = block_frames(rate) / rate
    plan = plan_gains(peaks, squares, block_seconds, level)
    width = min(len(blocks), int(PREVIEW_SECONDS / block_seconds))
    best, count = 0, sum(plan.active[:width])
    best_count = count
    for start in range(1, len(blocks) - width + 1):  # 声がいちばん多い 15 秒
        count += plan.active[start + width - 1] - plan.active[start - 1]
        if count > best_count:
            best, best_count = start, count
    folder = Path(folder or tempfile.gettempdir())
    original = folder / f"PhotoCleaner_試聴_元_{os.getpid()}.wav"
    boosted = folder / f"PhotoCleaner_試聴_後_{os.getpid()}.wav"
    before_sq, after_sq = [], []
    for path in (original, boosted):
        if path.exists():
            path.unlink()
    a, b = wav.WavWriter(original, rate, channels), wav.WavWriter(boosted, rate, channels)
    try:
        for k in range(best, best + width):
            a.write(blocks[k])
            gain = pcm.safe_gain(plan.gains[k], peaks[k])
            b.write(pcm.apply_gain(blocks[k], gain, peaks[k]))
            if plan.active[k]:
                before_sq.append(squares[k])
                after_sq.append(squares[k] * (gain / pcm.GAIN_ONE) ** 2)
    finally:
        a.close()
        b.close()
    before = _db(sum(before_sq) / len(before_sq)) if before_sq else plan.speech_db
    after = _db(sum(after_sq) / len(after_sq)) if after_sq else before
    return Preview(original, boosted, best * block_seconds, width * block_seconds, before, after)
