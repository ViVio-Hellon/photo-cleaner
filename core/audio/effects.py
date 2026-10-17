"""音声の加工（音量・ノイズゲート・無音を詰める・フェード・切り取り・分割・結合・左右）。

かける順（いつも同じ）:

    結合 → 左右 → 切り取り → 無音を詰める → ノイズゲート → 音量 → フェード → 分割

しくみ（ファイルを 2 回読む。長い録音でもメモリを使いすぎない）:

  1 回目  約 5 ミリ秒ずつのかたまりで、左右の変換をしてから、いちばん大きい値と音の大きさを測る
  計算    かたまりごとに「残すか」と「倍率」を決める
            残すか … 切り取りの範囲・無音を詰める
            倍率   … ノイズゲート ＋ 音量（小さい声を聞きやすく／ノーマライズ／dB 指定）
                     → 割れないよう抑える（-1 dB を超えない。先読みして少しずつ）
                     → フェード、無音を詰めたつなぎ目は短く絞ってブツッとさせない
  2 回目  残すかたまりに倍率を掛けて書き出す（分割するときは、決めた長さごとに別のファイルへ）

倍率の掛け算・左右の変換は、音の値を大きな整数に詰めてまとめて計算する（core/audio/pcm.py）。
"""

from __future__ import annotations

import logging
import math
import os
import re
import tempfile
from array import array
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from core.audio import boost, mf, pcm, wav
from core.audio.errors import AudioDecodeError, AudioError
from utils.file_utils import check_cancel, unique_path

logger = logging.getLogger(__name__)

# --- 音量
VOL_NONE, VOL_BOOST, VOL_NORMALIZE, VOL_GAIN = "none", "boost", "normalize", "gain"
VOLUME_CHOICES = [(VOL_NONE, "そのまま"), (VOL_BOOST, "小さい声を聞きやすく"), (VOL_NORMALIZE, "ノーマライズ"),
                  (VOL_GAIN, "dB を指定")]
GAIN_RANGE = (-30.0, 30.0)
NORMALIZE_LIMIT_DB = 40.0  # ノーマライズで上げる上限（ほとんど無音の録音で雑音だけが大きくならないように）

# --- 左右
CH_KEEP, CH_MONO, CH_LEFT, CH_RIGHT, CH_SWAP = "keep", "mono", "left", "right", "swap"
CHANNEL_CHOICES = [(CH_KEEP, "そのまま"), (CH_MONO, "モノラルにする（左右を混ぜる）"), (CH_LEFT, "左の音を両耳に"),
                   (CH_RIGHT, "右の音を両耳に"), (CH_SWAP, "左右を入れ替える")]

# --- 無音を詰める
TRIM_NONE, TRIM_ENDS, TRIM_PAUSES = "", "ends", "pauses"
TRIM_CHOICES = [(TRIM_ENDS, "頭と終わりの無音を切る"), (TRIM_PAUSES, "途中の長い沈黙も短くする（1 秒以上 → 0.5 秒）")]
TRIM_MARGIN = 0.2  # 頭と終わりに残す無音
PAUSE_MIN = 1.0  # これより長い沈黙を短くする
PAUSE_KEEP = 0.25  # 沈黙の前後に残す長さ（合わせて 0.5 秒）

# --- ノイズゲート
GATE_CHOICES = [(-10.0, "少し静かに -10 dB"), (-20.0, "静かに -20 dB"), (-40.0, "ほぼ無音に -40 dB")]
GATE_OPEN_EARLY = 0.08  # 声が始まる少し前から開く
GATE_HOLD = 0.3  # 声が終わってもしばらく開いておく（語尾を切らない）
GATE_OPEN_SECONDS = 0.02  # 開く速さ
GATE_CLOSE_SECONDS = 0.15  # 閉じる速さ

FAST_ENV_SECONDS = 0.05  # 無音・ノイズゲートの判定に使う、音の大きさの幅
QUIET_RANGE = (-90.0, -10.0)  # 無音とみなす大きさを手で決めるときの範囲
JOIN_RAMP_BLOCKS = 3  # 無音を詰めたつなぎ目で、前後を絞るかたまりの数
MAX_SEGMENTS = 999

Step = Callable[[float, str], None]


# ---------------------------------------------------------------- 設定

@dataclass
class Effects:
    volume: str = VOL_BOOST
    level: int = boost.DEFAULT_LEVEL  # 小さい声を聞きやすく の強さ
    gain_db: float = 6.0  # dB を指定 のとき
    gate: bool = False
    gate_db: float = -20.0
    trim: str = TRIM_NONE
    fade_in: float = 0.0  # 秒
    fade_out: float = 0.0
    cut_start: Optional[float] = None  # 秒（None は最初から）
    cut_end: Optional[float] = None  # 秒（None は最後まで）
    split_minutes: float = 0.0  # 0 は分けない
    join: bool = False
    channels: str = CH_KEEP
    output: str = boost.SAME
    quiet_db: Optional[float] = None  # 無音とみなす大きさ（dBFS）。None は録音ごとに自動（雑音 + 6 dB）

    def validate(self) -> None:
        if self.volume == VOL_GAIN and not GAIN_RANGE[0] <= self.gain_db <= GAIN_RANGE[1]:
            raise ValueError(f"音量は {GAIN_RANGE[0]:+.0f}〜{GAIN_RANGE[1]:+.0f} dB で指定してください")
        if self.fade_in < 0 or self.fade_out < 0 or self.fade_in > 600 or self.fade_out > 600:
            raise ValueError("フェードの秒数は 0〜600 で指定してください")
        if self.cut_start is not None and self.cut_end is not None and self.cut_end <= self.cut_start:
            raise ValueError("切り取りの終わりは、始まりより後にしてください")
        if self.split_minutes and not 0.5 <= self.split_minutes <= 600:
            raise ValueError("分割は 0.5〜600 分ごとで指定してください")
        if self.quiet_db is not None and not QUIET_RANGE[0] <= self.quiet_db <= QUIET_RANGE[1]:
            raise ValueError(f"無音とみなす大きさは {QUIET_RANGE[0]:.0f}〜{QUIET_RANGE[1]:.0f} dB で指定してください")

    @property
    def cutting(self) -> bool:
        return self.cut_start is not None or self.cut_end is not None

    def is_boost_only(self) -> bool:
        return (self.volume == VOL_BOOST and not self.gate and not self.trim and not self.fade_in
                and not self.fade_out and not self.cutting and not self.split_minutes and not self.join
                and self.channels == CH_KEEP)

    def suffix(self) -> str:
        return boost.SUFFIX if self.is_boost_only() else SUFFIX

    def describe(self) -> str:
        """何をしたか（ログ・CSV・画面に出す）。"""
        parts = []
        if self.join:
            parts.append("結合")
        if self.channels != CH_KEEP:
            parts.append(dict(CHANNEL_CHOICES)[self.channels])
        if self.cutting:
            parts.append(f"切り取り {format_time(self.cut_start or 0)}〜"
                         f"{format_time(self.cut_end) if self.cut_end is not None else '最後'}")
        if self.trim:
            parts.append("無音を詰める（途中も）" if self.trim == TRIM_PAUSES else "頭と終わりの無音を切る")
        if self.gate:
            parts.append(f"ノイズゲート {self.gate_db:.0f} dB")
        if (self.trim or self.gate) and self.quiet_db is not None:
            parts.append(f"無音とみなす大きさ {self.quiet_db:.0f} dB")
        if self.volume == VOL_BOOST:
            parts.append(f"小さい声を聞きやすく（強さ {boost.clamp_level(self.level)}）")
        elif self.volume == VOL_NORMALIZE:
            parts.append("ノーマライズ")
        elif self.volume == VOL_GAIN:
            parts.append(f"音量 {self.gain_db:+.1f} dB")
        if self.fade_in or self.fade_out:
            parts.append(f"フェード（始め {self.fade_in:g} 秒・終わり {self.fade_out:g} 秒）")
        if self.split_minutes:
            parts.append(f"{self.split_minutes:g} 分ごとに分割")
        return "・".join(parts) or "加工なし"

    def for_preview(self) -> "Effects":
        """試しに聴く用（時間を変える加工は外す）。"""
        return Effects(volume=self.volume, level=self.level, gain_db=self.gain_db, gate=self.gate,
                       gate_db=self.gate_db, channels=self.channels, quiet_db=self.quiet_db)


SUFFIX = "_加工"
OUTPUT_NAME = re.compile(r"_(音量アップ|加工)(_\d{2,3})?$")


def is_output_name(stem: str) -> bool:
    """このツールが保存したファイルの名前か（次に探すとき対象にしない）。"""
    return bool(OUTPUT_NAME.search(stem))


def parse_time(text: str) -> Optional[float]:
    """「90」「12:30」「1:02:03」「12:30.5」を秒にする。空なら None。"""
    text = (text or "").strip().replace("：", ":")
    if not text:
        return None
    parts = text.split(":")
    if len(parts) > 3 or not all(re.fullmatch(r"\d+(\.\d+)?", p) for p in parts):
        raise ValueError(f"時間は「12:30」「1:02:03」「90」の形で入力してください（{text}）")
    seconds = 0.0
    for p in parts:
        seconds = seconds * 60 + float(p)
    return seconds


def format_time(seconds: Optional[float]) -> str:
    if seconds is None:
        return ""
    tenths = int(round(max(0.0, seconds) * 10))  # 0.1 秒に丸めてから分ける（4.99 秒 → 0:05.0。繰り上がりを落とさない）
    whole, tenth = divmod(tenths, 10)
    text = f"{whole // 3600}:{whole // 60 % 60:02d}:{whole % 60:02d}" if whole >= 3600 else \
        f"{whole // 60}:{whole % 60:02d}"
    return text + (f".{tenth}" if tenth else "")


def out_channels(source_channels: int, mode: str) -> int:
    if mode == CH_MONO:
        return 1
    if mode in (CH_LEFT, CH_RIGHT, CH_SWAP):
        return 2 if source_channels >= 2 else 1
    return source_channels


def convert(block: bytes, channels: int, mode: str, target: int) -> bytes:
    """左右の変換をして、target チャンネルにする。"""
    if mode == CH_MONO or (mode == CH_KEEP and target == 1 and channels > 1):
        return pcm.mix_mono(block, channels)
    if mode in (CH_LEFT, CH_RIGHT):
        mono = pcm.channel(block, channels, 0 if mode == CH_LEFT or channels == 1 else 1)
        return pcm.to_stereo(mono) if target == 2 else mono
    if mode == CH_SWAP and channels >= 2:
        return pcm.first_two(block, channels, swap=True)
    if channels == target:
        return block
    if channels == 1 and target == 2:
        return pcm.to_stereo(block)
    if channels > 2 and target == 2:
        return pcm.first_two(block, channels)
    raise AudioDecodeError(f"{channels} チャンネルの音を {target} チャンネルにできません")


# ---------------------------------------------------------------- 1 回目：測る

@dataclass
class Stats:
    rate: int
    channels: int  # 左右の変換をしたあとのチャンネル数
    peaks: array = field(default_factory=lambda: array("l"))
    squares: array = field(default_factory=lambda: array("d"))
    frames: array = field(default_factory=lambda: array("l"))
    starts: List[int] = field(default_factory=list)  # ファイルごとの、最初のかたまりの番号（結合のとき）

    @property
    def total_frames(self) -> int:
        return sum(self.frames)

    @property
    def block_seconds(self) -> float:
        return boost.block_frames(self.rate) / self.rate


def _iterate(items: List[boost.AudioInfo], rates: List[Optional[int]], mode: str, target: int):
    """全部のファイルを順に読み、(ファイルの番号, 左右を変換したかたまり, 元の周波数) を返す。"""
    for index, (info, rate_wanted) in enumerate(zip(items, rates)):
        with boost._open(info, rate_wanted) as (rate, channels, chunks):
            size = boost.block_frames(rate) * channels * 2
            for block in boost._blocks(chunks, size):
                yield index, convert(block, channels, mode, target), rate


# ---------------------------------------------------------------- 計算

@dataclass
class Plan:
    keep: List[bool]
    gains: array  # かたまりごとの倍率（1/4096 単位。残さないかたまりは 0）
    gains_db: List[float]
    noise_db: float
    speech_db: float
    active: List[bool]  # 声がある所か
    segment_frames: int  # 分割の長さ（0 は分けない）
    notes: List[str] = field(default_factory=list)
    quiet_db: float = boost.SILENCE_DB  # 無音とみなした大きさ（これ以下を無音・雑音だけの所とした）

    def typical_gain_db(self) -> float:
        picked = [g for g, a, k in zip(self.gains_db, self.active, self.keep) if a and k] or \
            [g for g, k in zip(self.gains_db, self.keep) if k]
        return boost._percentile(picked, 0.5) if picked else 0.0

    @property
    def kept_blocks(self) -> int:
        return sum(self.keep)


def make_plan(peaks: List[int], squares: List[float], frames: List[int], rate: int, effects: Effects) -> Plan:
    """かたまりごとに、残すかと倍率を決める（このモジュールの説明の「計算」）。"""
    n = len(peaks)
    block = boost.block_frames(rate) / rate
    notes: List[str] = []
    times, t = [], 0
    for f in frames:
        times.append(t / rate)
        t += f
    keep = [True] * n
    if effects.cutting:  # 切り取り
        start = effects.cut_start or 0.0
        end = effects.cut_end if effects.cut_end is not None else float("inf")
        keep = [start <= times[k] < end for k in range(n)]
        if not any(keep):
            raise ValueError(f"切り取りの範囲（{effects.describe()}）に音がありません（長さ {format_time(t / rate)}）")

    env = boost.envelope(list(squares), block)
    fast = boost.envelope(list(squares), block, FAST_ENV_SECONDS)
    heard = [e for e, k in zip(fast, keep) if k and e > boost.SILENCE_DB]
    noise = boost._percentile(heard, 0.1)
    quiet_line = effects.quiet_db if effects.quiet_db is not None else max(noise + boost.GATE_DB, boost.SILENCE_DB)
    silent = [e <= quiet_line for e in fast]
    active = [e > noise + boost.SPEECH_ABOVE_NOISE_DB and e > boost.SILENCE_DB for e in env]
    speech_values = [e for e, a, k in zip(env, active, keep) if a and k] or \
        [e for e, k in zip(env, keep) if k and e > boost.SILENCE_DB]
    speech = boost._percentile(speech_values, 0.6)

    joins: List[int] = []  # 無音を詰めたつなぎ目（残す並びの中の位置）
    if effects.trim:
        order = [k for k in range(n) if keep[k]]
        loud = [i for i, k in enumerate(order) if not silent[k]]
        if not loud:
            notes.append("無音だけのため、無音を詰めませんでした")
        else:
            margin = int(TRIM_MARGIN / block)
            first, last = max(0, loud[0] - margin), min(len(order) - 1, loud[-1] + margin)
            removed = set(order[:first]) | set(order[last + 1:])
            if effects.trim == TRIM_PAUSES:
                min_run, keep_run = int(PAUSE_MIN / block), int(PAUSE_KEEP / block)
                i = first
                while i <= last:
                    if silent[order[i]]:
                        j = i
                        while j + 1 <= last and silent[order[j + 1]]:
                            j += 1
                        if j - i + 1 > min_run:
                            removed.update(order[i + keep_run:j + 1 - keep_run])
                        i = j + 1
                    else:
                        i += 1
            for k in removed:
                keep[k] = False
            kept = [k for k in range(n) if keep[k]]
            joins = [i for i in range(1, len(kept)) if kept[i] - kept[i - 1] > 1]
            cut_seconds = len(removed) * block
            if cut_seconds >= 0.05:
                notes.append(f"無音を {format_time(cut_seconds)} 詰めました")

    # 音量（ノイズゲートを掛けたあとの音に対して決める）
    attack = boost.ATTACK_DB_PER_SECOND * block
    release = boost.RELEASE_DB_PER_SECOND * block
    gate_db = [0.0] * n
    if effects.gate:
        gate_db = _gate_curve(silent, block, effects.gate_db)
    if effects.volume == VOL_BOOST:
        volume = boost.boost_curve(env, noise, speech, effects.level)
        for k in range(n - 2, -1, -1):
            volume[k] = min(volume[k], volume[k + 1] + attack)
        for k in range(1, n):
            volume[k] = min(volume[k], volume[k - 1] + release)
    elif effects.volume == VOL_NORMALIZE:
        loudest = max((peaks[k] * 10 ** (gate_db[k] / 20) for k in range(n) if keep[k]), default=0)
        if loudest <= 0:
            volume = [0.0] * n
            notes.append("無音のため、ノーマライズしませんでした")
        else:
            gain = boost.CEILING_DB - 20 * math.log10(loudest / pcm.FULL_SCALE)
            if gain > NORMALIZE_LIMIT_DB:
                notes.append(f"とても小さい録音のため、上げる量を {NORMALIZE_LIMIT_DB:.0f} dB までにしました")
                gain = NORMALIZE_LIMIT_DB
            volume = [gain] * n
    elif effects.volume == VOL_GAIN:
        volume = [float(effects.gain_db)] * n
    else:
        volume = [0.0] * n
    planned = [v + g for v, g in zip(volume, gate_db)]

    # 割れないよう抑える量（先読みして少しずつ下げ、ゆっくり戻す）
    ceiling = pcm.FULL_SCALE * 10 ** (boost.CEILING_DB / 20)
    # 上げない所（倍率 0 dB 以下）は割れないので抑えない。元から -1 dB を超えている所も、元の大きさまでは残す
    reduce = [min(0.0, max(20 * math.log10(ceiling / peaks[k]), min(planned[k], 0.0)) - planned[k])
              if peaks[k] > 0 else 0.0 for k in range(n)]
    for k in range(n - 2, -1, -1):
        reduce[k] = min(reduce[k], reduce[k + 1] + attack)
    for k in range(1, n):
        reduce[k] = min(reduce[k], reduce[k - 1] + release)
    gains_db = [p + r for p, r in zip(planned, reduce)]

    # フェード・つなぎ目（音を小さくするだけなので、割れることはない）
    factor = [1.0] * n
    kept = [k for k in range(n) if keep[k]]
    fade_in, fade_out = int(effects.fade_in / block), int(effects.fade_out / block)
    for i in range(min(fade_in, len(kept))):
        factor[kept[i]] *= (i + 0.5) / fade_in
    for i in range(min(fade_out, len(kept))):
        factor[kept[len(kept) - 1 - i]] *= (i + 0.5) / fade_out
    for j in joins:
        for m in range(JOIN_RAMP_BLOCKS):
            part = (m + 1) / (JOIN_RAMP_BLOCKS + 1)
            if j - 1 - m >= 0:
                factor[kept[j - 1 - m]] *= part
            if j + m < len(kept):
                factor[kept[j + m]] *= part
    gains = array("l", (int(pcm.GAIN_ONE * 10 ** (g / 20) * f) if k else 0
                        for g, f, k in zip(gains_db, factor, keep)))
    segment = int(effects.split_minutes * 60 * rate) if effects.split_minutes else 0
    if segment and sum(frames[k] for k in kept) / segment > MAX_SEGMENTS:
        raise ValueError(f"分割すると {MAX_SEGMENTS} 個を超えます。分割の長さを長くしてください")
    return Plan(keep, gains, gains_db, noise, speech, active, segment, notes, quiet_line)


def _gate_curve(silent: List[bool], block: float, depth: float) -> List[float]:
    """ノイズゲートの倍率（dB）。声の少し前から開き、声が終わってもしばらく開いておく。"""
    n = len(silent)
    early, hold = int(GATE_OPEN_EARLY / block), int(GATE_HOLD / block)
    open_ = [False] * n
    for k in range(n):
        if not silent[k]:
            for j in range(max(0, k - early), min(n, k + hold + 1)):
                open_[j] = True
    curve = [0.0 if o else depth for o in open_]
    up = -depth / max(1.0, GATE_OPEN_SECONDS / block)
    down = -depth / max(1.0, GATE_CLOSE_SECONDS / block)
    for k in range(n - 2, -1, -1):  # 開くのは先回りして（声の頭を切らない）
        curve[k] = max(curve[k], curve[k + 1] - up)
    for k in range(1, n):  # 閉じるのはゆっくり
        curve[k] = max(curve[k], curve[k - 1] - down)
    return curve


# ---------------------------------------------------------------- 処理（1 つの仕事 = 1 ファイル、または結合する全部）

@dataclass
class Output:
    sources: List[Path]
    output: Path
    kind: str
    seconds: float
    before_db: float
    after_db: float
    peak_db: float
    gain_db: float
    effects: str
    part: int = 0  # 分割したときの番号（1〜）
    notes: List[str] = field(default_factory=list)

    @property
    def source(self) -> Path:
        return self.sources[0]


def _decide(items: List[boost.AudioInfo], effects: Effects) -> Tuple[str, int, int, List[Optional[int]], List[str]]:
    """保存の形式・周波数・チャンネル数と、ファイルごとに頼む周波数を決める。"""
    notes: List[str] = []
    first = items[0]
    kind = boost.output_kind(first.format, effects.output)
    channels = out_channels(first.channels, effects.channels)
    if effects.join and effects.channels == CH_KEEP:
        channels = max(out_channels(i.channels, effects.channels) for i in items)
        channels = min(channels, 2) if channels > 1 else 1
    rate = first.rate
    if kind != boost.WAV and not mf.is_available():
        notes.append(f"{kind.upper()} にはこの環境では書き出せないため、WAV で保存しました")
        kind = boost.WAV
    if kind != boost.WAV and channels > 2:
        notes.append(f"{kind.upper()} は 2 チャンネルまでのため、WAV で保存しました")
        kind = boost.WAV
    if kind != boost.WAV and rate not in mf.ENCODER_RATES[kind]:
        if all(i.format != "wav" for i in items):
            rate = 48000 if kind == boost.M4A else 44100  # Windows の音声機能で周波数を変えて読む
        else:
            notes.append(f"{kind.upper()} にできない周波数（{rate:,} Hz）のため、WAV で保存しました")
            kind = boost.WAV
    rates: List[Optional[int]] = []
    for info in items:
        if info.rate == rate:
            rates.append(None)
        elif info.format != "wav":
            rates.append(rate)  # Windows の音声機能で周波数をそろえて読む
        else:
            raise AudioDecodeError(f"{info.path.name} は周波数（{info.rate:,} Hz）がほかと違う（{rate:,} Hz）ため、"
                                   "つなげません。同じ周波数の録音どうしをつないでください")
    return kind, rate, channels, rates, notes


def _measure(items: List[boost.AudioInfo], rates: List[Optional[int]], mode: str, rate: int, channels: int,
             cancel=None, step: Optional[Step] = None, share: float = 0.35) -> Stats:
    """1 回目：全部のファイルを読んで、かたまりごとの大きさを測る。"""
    stats = Stats(rate, channels)
    total = sum(max(0.1, i.seconds) for i in items)
    done, last_index = 0, -1
    every = max(1, int(2.0 / (boost.block_frames(rate) / rate)))
    for count, (index, block, got_rate) in enumerate(_iterate(items, rates, mode, channels)):
        if got_rate != rate:
            raise AudioDecodeError(f"{items[index].path.name} の周波数（{got_rate:,} Hz）がほかと違うため、つなげません")
        if index != last_index:
            stats.starts.append(len(stats.peaks))
            last_index = index
        peak, square = pcm.block_stats(block)
        stats.peaks.append(peak)
        stats.squares.append(square)
        frames = len(block) // (2 * channels)
        stats.frames.append(frames)
        done += frames
        if count % every == 0:
            check_cancel(cancel)
            if step:
                step(share * min(1.0, done / rate / total), f"音の大きさを調べています（{format_time(done / rate)}）")
    if not stats.peaks:
        raise AudioDecodeError("音のデータがありません（0 秒）")
    return stats


def measure(items: List[boost.AudioInfo], effects: Effects, cancel=None, step: Optional[Step] = None,
            share: float = 0.35) -> Tuple[Stats, str, List[Optional[int]], List[str]]:
    """保存の形式などを決めて、1 回目（大きさを測る）をする。(測った結果, 形式, ファイルごとの周波数, お知らせ)。

    波形の表示（gui/waveform_window.py）も、保存と同じこの結果を使う（見たものと保存するものが同じになる）。
    """
    kind, rate, channels, rates, notes = _decide(items, effects)
    try:
        stats = _measure(items, rates, effects.channels, rate, channels, cancel, step, share)
    except AudioError:
        if all(r is None for r in rates) or effects.join:
            raise
        notes.append(f"{kind.upper()} にできない周波数（{items[0].rate:,} Hz）のため、WAV で保存しました")
        kind, rate, rates = boost.WAV, items[0].rate, [None] * len(items)
        stats = _measure(items, rates, effects.channels, rate, channels, cancel, step, share)
    return stats, kind, rates, notes


def process(items: List[boost.AudioInfo], folder: Path, effects: Effects, cancel=None,
            step: Optional[Step] = None) -> List[Output]:
    """加工して folder に保存する（元のファイルは変えない）。結合のときは items を順につなぐ。"""
    effects.validate()
    stats, kind, rates, notes = measure(items, effects, cancel, step)
    plan = make_plan(list(stats.peaks), list(stats.squares), list(stats.frames), stats.rate, effects)
    notes = notes + plan.notes
    check_cancel(cancel)
    total = sum(max(0.1, i.seconds) for i in items)
    return _write(items, rates, stats, plan, kind, Path(folder), effects, notes, cancel, step, total)


def _names(folder: Path, base: str, kind: str, part: int) -> Tuple[Path, Path]:
    ext = boost.OUTPUT_EXTENSIONS[kind]
    final = unique_path(folder / (f"{base}_{part:02d}{ext}" if part else f"{base}{ext}"))
    return final, unique_path(folder / f".~{final.stem}.partial{ext}")  # 書き終えて確かめてから正式な名前にする


class _Segment:
    """書いている途中の 1 ファイル。"""

    def __init__(self, folder: Path, base: str, kind: str, part: int, rate: int, channels: int, notes: List[str]):
        self.folder, self.base, self.part = folder, base, part
        self.rate, self.channels = rate, channels
        self.kind = kind
        self.final, self.temp = _names(folder, base, kind, part)
        self.frames = 0
        self.squares: List[float] = []
        self.peak = 0
        self.pending = bytearray()
        if kind == boost.WAV:
            self.writer = wav.WavWriter(self.temp, rate, channels)
        else:
            try:
                self.writer = mf.Writer(self.temp, kind, rate, channels)
            except AudioError as exc:  # この PC に書き出しの機能が無い・この組み合わせに対応していない
                self._remove_temp()
                notes.append(f"{kind.upper()} に書き出せないため、WAV で保存しました（{exc}）")
                self.kind = boost.WAV
                self.final, self.temp = _names(folder, base, boost.WAV, part)
                self.writer = wav.WavWriter(self.temp, rate, channels)

    def write(self, data: bytes, flush_bytes: int) -> None:
        self.pending += data
        if len(self.pending) >= flush_bytes:
            self.writer.write(bytes(self.pending))
            self.pending.clear()

    def finish(self) -> Path:
        try:
            if self.pending:
                self.writer.write(bytes(self.pending))
                self.pending.clear()
            self.writer.close()
            boost._verify(self.temp, self.kind, self.frames / self.rate)
            if self.final.exists():
                self.final = unique_path(self.final)
            os.rename(self.temp, self.final)
        except BaseException:
            self._remove_temp()
            raise
        return self.final

    def abort(self) -> None:
        try:
            self.writer.abort()
        finally:
            self._remove_temp()

    def _remove_temp(self) -> None:
        try:
            if self.temp.exists():
                self.temp.unlink()  # この処理で作った書きかけだけを片付ける
        except OSError:
            pass


def _write(items, rates, stats: Stats, plan: Plan, kind: str, folder: Path, effects: Effects, notes: List[str],
           cancel, step: Optional[Step], total: float) -> List[Output]:
    folder.mkdir(parents=True, exist_ok=True)
    first = items[0]
    base = first.path.stem + ("_結合" if effects.join and len(items) > 1 else "") + effects.suffix()
    rate, channels = stats.rate, stats.channels
    flush_bytes = int(boost.WRITE_SECONDS * rate) * channels * 2
    split = plan.segment_frames
    outputs: List[Output] = []
    finished: List[Path] = []
    segment: Optional[_Segment] = None
    every = max(1, int(2.0 / stats.block_seconds))
    source_names = [i.path for i in items]

    def close(seg: _Segment) -> None:
        path = seg.finish()
        finished.append(path)
        after = boost._db(sum(seg.squares) / len(seg.squares)) if seg.squares else boost.SILENCE_DB
        peak_db = 20 * math.log10(seg.peak / pcm.FULL_SCALE) if seg.peak else boost.SILENCE_DB
        outputs.append(Output(source_names, path, seg.kind, seg.frames / rate, plan.speech_db, after, peak_db,
                              plan.typical_gain_db(), effects.describe(), seg.part, list(notes)))

    try:
        last = len(plan.gains) - 1
        done = 0
        for k, (index, block, _) in enumerate(_iterate(items, rates, effects.channels, channels)):
            j = min(k, last)
            frames = len(block) // (2 * channels)
            done += frames
            if k % every == 0:
                check_cancel(cancel)
                if step:
                    step(0.35 + 0.6 * min(1.0, done / rate / total), f"加工して保存しています（{format_time(done / rate)}）")
            if k > last or not plan.keep[j]:
                continue
            if segment is None or (split and segment.frames >= split):
                if segment is not None:
                    close(segment)
                segment = _Segment(folder, base, kind, len(outputs) + 1 if split else 0, rate, channels, notes)
                kind = segment.kind
            peak = stats.peaks[j]
            gain = pcm.safe_gain(plan.gains[j], peak)
            segment.write(pcm.apply_gain(block, gain, peak), flush_bytes)
            segment.frames += frames
            segment.peak = max(segment.peak, peak * gain // pcm.GAIN_ONE)
            if plan.active[j]:
                segment.squares.append(stats.squares[j] * (gain / pcm.GAIN_ONE) ** 2)
        if segment is None:
            raise AudioDecodeError("保存する音がありません（すべて切り取られました）")
        if step:
            step(0.97, "保存したファイルを確かめています")
        close(segment)
        segment = None
    except BaseException:
        if segment is not None:
            segment.abort()
        raise
    logger.info("音声を加工しました: %s → %s（%s・話し声 %.1f dB → %.1f dB）", ", ".join(str(p) for p in source_names),
                ", ".join(str(p) for p in finished), effects.describe(), plan.speech_db,
                outputs[0].after_db if outputs else 0.0,
                extra={"event": {"type": "audio_effects", "sources": [str(p) for p in source_names],
                                 "outputs": [str(p) for p in finished], "kind": kind, "effects": asdict(effects),
                                 "noise_db": round(plan.noise_db, 1), "speech_db": round(plan.speech_db, 1),
                                 "notes": notes}})
    return outputs


# ---------------------------------------------------------------- 試しに聴く

PREVIEW_SCAN_SECONDS = 180  # 最初のこの長さから選ぶ
PREVIEW_SECONDS = 15


@dataclass
class Preview:
    original: Path
    processed: Path
    start: float
    seconds: float
    before_db: float
    after_db: float

    @property
    def boosted(self) -> Path:  # 前の呼び名
        return self.processed


def make_preview(info: boost.AudioInfo, effects: Effects, folder: Optional[Path] = None, cancel=None,
                 step: Optional[Step] = None) -> Preview:
    """最初の 3 分から声のある 15 秒を選び、元の音と加工した音を WAV にする（音量・ノイズゲート・左右だけ）。"""
    effects = effects.for_preview()
    with boost._open(info) as (rate, channels, chunks):
        target = out_channels(channels, effects.channels)
        size = boost.block_frames(rate) * channels * 2
        limit = int(PREVIEW_SCAN_SECONDS * rate / boost.block_frames(rate))
        raw: List[bytes] = []
        blocks: List[bytes] = []
        peaks: List[int] = []
        squares: List[float] = []
        frames: List[int] = []
        for k, block in enumerate(boost._blocks(chunks, size)):
            if k >= limit:
                break
            converted = convert(block, channels, effects.channels, target)
            peak, square = pcm.block_stats(converted)
            raw.append(block)
            blocks.append(converted)
            peaks.append(peak)
            squares.append(square)
            frames.append(len(converted) // (2 * target))
            if k % 400 == 0:
                check_cancel(cancel)
                if step:
                    step(min(0.9, k / max(1, limit)), "試しに聴く所を選んでいます")
    if not blocks:
        raise AudioDecodeError("音のデータがありません（0 秒）")
    block_seconds = boost.block_frames(rate) / rate
    plan = make_plan(peaks, squares, frames, rate, effects)
    width = min(len(blocks), int(PREVIEW_SECONDS / block_seconds))
    best, count = 0, sum(plan.active[:width])
    best_count = count
    for start in range(1, len(blocks) - width + 1):  # 声がいちばん多い 15 秒
        count += plan.active[start + width - 1] - plan.active[start - 1]
        if count > best_count:
            best, best_count = start, count
    folder = Path(folder or tempfile.gettempdir())
    original = folder / f"PhotoCleaner_試聴_元_{os.getpid()}.wav"
    processed = folder / f"PhotoCleaner_試聴_後_{os.getpid()}.wav"
    for path in (original, processed):
        if path.exists():
            path.unlink()
    before_sq, after_sq = [], []
    a, b = wav.WavWriter(original, rate, channels), wav.WavWriter(processed, rate, target)
    try:
        for k in range(best, best + width):
            a.write(raw[k])
            gain = pcm.safe_gain(plan.gains[k], peaks[k])
            b.write(pcm.apply_gain(blocks[k], gain, peaks[k]))
            if plan.active[k]:
                before_sq.append(squares[k])
                after_sq.append(squares[k] * (gain / pcm.GAIN_ONE) ** 2)
    finally:
        a.close()
        b.close()
    before = boost._db(sum(before_sq) / len(before_sq)) if before_sq else plan.speech_db
    after = boost._db(sum(after_sq) / len(after_sq)) if after_sq else before
    return Preview(original, processed, best * block_seconds, width * block_seconds, before, after)


# ---------------------------------------------------------------- 波形の位置から再生する

CLIP_READ_LIMIT = 20  # 編集後の再生で、削る所を飛ばしながら読む長さの上限（再生の長さの何倍まで）


def render_clip(items: List[boost.AudioInfo], rates: List[Optional[int]], stats: Stats, plan: Plan, mode: str,
                start_block: int, seconds: float, processed: bool, cancel=None) -> bytes:
    """編集前のかたまり start_block から seconds 秒ぶんの音（16 ビット・stats.channels チャンネル）を作る。

    processed=False … 編集前（左右の変換だけをした音。波形の「編集前」と同じ）
    processed=True  … 編集後（削る所は飛ばし、倍率を掛ける。保存のときと同じ計算）
    ファイルの途中から読む（boost.open_at）ので、長い録音の後ろの方でもすぐに作れる。
    """
    rate, target = stats.rate, stats.channels
    n = len(stats.peaks)
    start_block = max(0, min(start_block, n - 1))
    want = int(seconds * rate) * target * 2
    limit = want * CLIP_READ_LIMIT
    index = max(i for i, s in enumerate(stats.starts) if s <= start_block) if stats.starts else 0
    local = sum(stats.frames[stats.starts[index]:start_block]) if stats.starts else start_block
    out = bytearray()
    read = 0
    k = start_block
    for i in range(index, len(items)):
        with boost.open_at(items[i], local if i == index else 0, rates[i]) as (_, channels, chunks):
            size = boost.block_frames(rate) * channels * 2
            for raw in boost._blocks(chunks, size):
                if k >= n or len(out) >= want or read >= limit:
                    return bytes(out[:want])
                block = convert(raw, channels, mode, target)
                read += len(block)
                if not processed:
                    out += block
                elif plan.keep[k]:
                    peak = stats.peaks[k]
                    out += pcm.apply_gain(block, pcm.safe_gain(plan.gains[k], peak), peak)
                k += 1
                if k % 200 == 0:
                    check_cancel(cancel)
    return bytes(out[:want])


def write_clip(data: bytes, rate: int, channels: int, path: Path) -> Path:
    """再生用の WAV を書く（前のものがあれば置き換える）。"""
    path = Path(path)
    if path.exists():
        path.unlink()
    writer = wav.WavWriter(path, rate, channels)
    try:
        writer.write(data)
    finally:
        writer.close()
    return path
