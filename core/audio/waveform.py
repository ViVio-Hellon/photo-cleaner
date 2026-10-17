"""波形の表示に使う数字（画面から独立した計算だけ）。

編集前は 1 回目に測った「かたまり（約 5 ミリ秒）ごとの、いちばん大きい値と 2 乗の平均」をそのまま使う。
編集後は、加工の計画（残すか・倍率）をそれに当てはめて作る。音を書き出し直さないので、加工を変えても
すぐに描き直せる（保存するときと同じ計画なので、見たとおりに保存される）。
"""

from __future__ import annotations

import math
from array import array
from dataclasses import dataclass
from typing import List, Optional, Tuple

from core.audio import boost, pcm

DB_FLOOR = -60.0  # dB の目盛りの下端
GAIN_RANGE_DB = 40.0  # 倍率の線の目盛り（上 +40 dB・下 -40 dB）


@dataclass
class Waveform:
    rate: int
    block_seconds: float
    peaks: array  # 編集前（かたまりごと）
    squares: array
    keep_prefix: array  # keep_prefix[k] = かたまり k より前に残すかたまりの数（長さ n + 1）
    after_index: array  # 編集後の j 番目のかたまりが、編集前の何番目か
    after_peaks: array
    after_squares: array
    gains_db: array  # かたまりごとの実際の倍率（dB。残さない所は NaN。removed() で確かめる）
    quiet_db: float
    noise_db: float
    segment_blocks: int  # 分割の長さ（かたまりの数。0 は分けない）

    def removed(self, k: int) -> bool:
        """かたまり k は削る所か。"""
        g = self.gains_db[max(0, min(k, len(self.gains_db) - 1))]
        return g != g  # NaN

    def gain_at(self, k: int) -> Optional[float]:
        return None if self.removed(k) else self.gains_db[max(0, min(k, len(self.gains_db) - 1))]

    @property
    def blocks(self) -> int:
        return len(self.peaks)

    @property
    def after_blocks(self) -> int:
        return len(self.after_peaks)

    def after_range(self, a: int, b: int) -> Tuple[int, int]:
        """編集前の範囲 [a, b) に当たる、編集後の範囲。"""
        return self.keep_prefix[max(0, min(a, self.blocks))], self.keep_prefix[max(0, min(b, self.blocks))]

    def kept_part(self, a: int, b: int) -> float:
        """編集前の範囲 [a, b) のうち、残す割合。"""
        if b <= a:
            return 1.0
        return (self.keep_prefix[b] - self.keep_prefix[a]) / (b - a)


def build(stats, plan) -> Waveform:
    """測った結果（effects.Stats）と計画（effects.Plan）から、表示する数字を作る。"""
    n = len(stats.peaks)
    prefix = array("l", [0]) * (n + 1)
    after_index, after_peaks, after_squares = array("l"), array("l"), array("d")
    gains_db = array("d", [float("nan")]) * n
    count = 0
    for k in range(n):
        prefix[k] = count
        if plan.keep[k]:
            peak = stats.peaks[k]
            gain = pcm.safe_gain(plan.gains[k], peak) / pcm.GAIN_ONE
            after_index.append(k)
            after_peaks.append(int(peak * gain))
            after_squares.append(stats.squares[k] * gain * gain)
            gains_db[k] = 20 * math.log10(gain) if gain > 0 else -GAIN_RANGE_DB * 2
            count += 1
    prefix[n] = count
    block_seconds = boost.block_frames(stats.rate) / stats.rate
    segment = plan.segment_frames // boost.block_frames(stats.rate) if plan.segment_frames else 0
    return Waveform(stats.rate, block_seconds, stats.peaks, stats.squares, prefix, after_index, after_peaks,
                    after_squares, gains_db, plan.quiet_db, plan.noise_db, segment)


def columns(peaks, squares, a: int, b: int, width: int) -> Tuple[List[int], List[float]]:
    """[a, b) のかたまりを width 列に分け、列ごとの (いちばん大きい値, 2 乗の平均) を返す。"""
    out_peak: List[int] = []
    out_square: List[float] = []
    span = b - a
    if span <= 0 or width <= 0:
        return out_peak, out_square
    for x in range(width):
        lo = a + span * x // width
        hi = max(lo + 1, a + span * (x + 1) // width)
        out_peak.append(max(peaks[lo:hi]))
        out_square.append(sum(squares[lo:hi]) / (hi - lo))
    return out_peak, out_square


def peak_db(value: float) -> float:
    return 20 * math.log10(value / pcm.FULL_SCALE) if value > 0 else DB_FLOOR - 40


def square_db(value: float) -> float:
    return 10 * math.log10(value / (pcm.FULL_SCALE * pcm.FULL_SCALE)) if value > 0 else DB_FLOOR - 40


def height(db: float, scale: str) -> float:
    """大きさ（dBFS）を、真ん中から端までを 1 とした高さにする。scale は "db" か "amp"（振幅）。"""
    if scale == "db":
        return max(0.0, min(1.0, (db - DB_FLOOR) / -DB_FLOOR))
    return max(0.0, min(1.0, 10 ** (db / 20)))


def db_from_height(h: float, scale: str) -> float:
    h = max(1e-6, min(1.0, h))
    if scale == "db":
        return DB_FLOOR + h * -DB_FLOOR
    return 20 * math.log10(h)


def tick_step(seconds: float, labels: int = 8) -> float:
    """目盛りの間隔（秒）。だいたい labels 個になる、きりのよい長さ。"""
    for step in (0.1, 0.2, 0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200):
        if seconds / step <= labels:
            return step
    return 7200.0
