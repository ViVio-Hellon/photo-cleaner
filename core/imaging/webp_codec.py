"""WebP（可逆圧縮 = VP8L）の書き出し。標準ライブラリだけで作る。

Windows には WebP を書き出す機能が無いため、自前で作っている。
非可逆（画質を下げて小さくする）WebP は作れない。画質は元のまま（劣化なし）だが、
写真ではファイルが大きくなりやすい。

使っている手順（WebP の仕様で決められた変換）:
  1. 緑を引く変換（赤・青から緑を引く）
  2. 予測変換（上か左の画素との差にする。画像ごとに小さくなる方を選ぶ）
  3. ハフマン符号で詰める
Python で速く動かすため、差の計算は大きな整数でまとめて行い、
符号への置き換えは str.translate（C で動く）でまとめて行う。
"""

from __future__ import annotations

import heapq
import math
import struct
from collections import Counter
from typing import Callable, Dict, List, Optional, Sequence

from core.imaging.errors import ImageTooLargeError
from core.imaging.raster import Raster, sub_bytes

MAX_SIDE = 16_384
_CODE_LENGTH_ORDER = [17, 18, 0, 1, 2, 3, 4, 5, 16, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15]
_GREEN_ALPHABET = 256 + 24  # リテラル 256 ＋ 長さの接頭辞 24（色キャッシュなし）
_CHUNK_PIXELS = 1 << 16

ProgressCallback = Callable[[int, int], None]


class _BitSink:
    """ビットを、出す順番の '0' '1' の文字列として受け取り、まとめてバイトにする。

    WebP は下位ビットから順に詰める。出す順の文字列 s を逆順にして 2 進数として読むと、
    s[0] が最下位ビットの整数になり、リトルエンディアンでバイトにすればそのまま詰めた形になる。
    """

    def __init__(self) -> None:
        self.out = bytearray()
        self.pending: List[str] = []
        self.pending_len = 0

    def bits(self, value: int, count: int) -> None:
        if count:
            self.add(format(value, f"0{count}b")[::-1])

    def add(self, text: str) -> None:
        if not text:
            return
        self.pending.append(text)
        self.pending_len += len(text)
        if self.pending_len >= 1 << 22:
            self._flush(final=False)

    def _flush(self, final: bool) -> None:
        text = "".join(self.pending)
        usable = len(text) if final else len(text) - len(text) % 8
        if final and usable % 8:
            text += "0" * (8 - usable % 8)
            usable = len(text)
        if usable:
            self.out += int(text[:usable][::-1], 2).to_bytes(usable // 8, "little")
        rest = text[usable:]
        self.pending = [rest] if rest else []
        self.pending_len = len(rest)

    def finish(self) -> bytes:
        self._flush(final=True)
        return bytes(self.out)


# ---------------------------------------------------------------- ハフマン符号

def code_lengths(counts: Dict[int, int], alphabet: int, limit: int) -> List[int]:
    """出現回数から符号の長さを求める（limit ビット以下）。"""
    lengths = [0] * alphabet
    used = {s: c for s, c in counts.items() if c > 0}
    if not used:
        return lengths
    if len(used) == 1:
        lengths[next(iter(used))] = 1
        return lengths
    scaled = dict(used)
    while True:
        heap = [(c, i, (s,)) for i, (s, c) in enumerate(sorted(scaled.items()))]
        heapq.heapify(heap)
        depth = dict.fromkeys(scaled, 0)
        order = len(heap)
        while len(heap) > 1:
            c1, _, g1 = heapq.heappop(heap)
            c2, _, g2 = heapq.heappop(heap)
            for s in g1 + g2:
                depth[s] += 1
            heapq.heappush(heap, (c1 + c2, order, g1 + g2))
            order += 1
        if max(depth.values()) <= limit:
            for s, d in depth.items():
                lengths[s] = d
            return lengths
        scaled = {s: max(1, c >> 1) for s, c in scaled.items()}  # 偏りを弱めて作り直す


def canonical_codes(lengths: Sequence[int]) -> List[str]:
    """符号の長さから、各記号の符号（出す順の '0' '1' の文字列）を作る。

    使う記号が 1 つだけのときは、0 ビット（何も出さない）になる決まり。
    """
    used = [s for s, n in enumerate(lengths) if n]
    codes = [""] * len(lengths)
    if len(used) <= 1:
        return codes
    max_len = max(lengths)
    bl_count = [0] * (max_len + 1)
    for n in lengths:
        if n:
            bl_count[n] += 1
    next_code = [0] * (max_len + 2)
    code = 0
    for bits in range(1, max_len + 1):
        code = (code + bl_count[bits - 1]) << 1
        next_code[bits] = code
    for s in range(len(lengths)):
        n = lengths[s]
        if n:
            codes[s] = format(next_code[n], f"0{n}b")  # 上位ビットから出す
            next_code[n] += 1
    return codes


def _write_prefix_code(sink: _BitSink, counts: Dict[int, int], alphabet: int) -> List[str]:
    """1 つの符号を書き、各記号の符号を返す。"""
    used = sorted(s for s, c in counts.items() if c > 0) or [0]
    if len(used) <= 2 and used[-1] < 256:
        # 簡易形式：記号が 1 つか 2 つ
        sink.bits(1, 1)
        sink.bits(len(used) - 1, 1)
        if used[0] <= 1:
            sink.bits(0, 1)
            sink.bits(used[0], 1)
        else:
            sink.bits(1, 1)
            sink.bits(used[0], 8)
        if len(used) == 2:
            sink.bits(used[1], 8)
        lengths = [0] * alphabet
        for s in used:
            lengths[s] = 1
        return canonical_codes(lengths)

    lengths = code_lengths(counts, alphabet, 15)
    sink.bits(0, 1)  # 通常形式
    tokens = _run_length(lengths)
    token_counts = Counter(t for t, _, _ in tokens)
    cl_lengths = code_lengths(token_counts, 19, 7)
    cl_codes = canonical_codes(cl_lengths)
    count = 19
    while count > 4 and cl_lengths[_CODE_LENGTH_ORDER[count - 1]] == 0:
        count -= 1
    sink.bits(count - 4, 4)
    for i in range(count):
        sink.bits(cl_lengths[_CODE_LENGTH_ORDER[i]], 3)
    sink.bits(0, 1)  # すべての記号の長さを書く
    for token, extra, extra_bits in tokens:
        sink.add(cl_codes[token])
        sink.bits(extra, extra_bits)
    return canonical_codes(lengths)


def _run_length(lengths: List[int]):
    """符号の長さの並びを、繰り返しの記号（16・17・18）を使って短くする。"""
    tokens = []
    i, n = 0, len(lengths)
    previous = None  # まだ 0 以外の長さを出していない
    while i < n:
        value = lengths[i]
        run = 1
        while i + run < n and lengths[i + run] == value:
            run += 1
        if value == 0:
            left = run
            while left >= 11:
                take = min(left, 138)
                tokens.append((18, take - 11, 7))
                left -= take
            if left >= 3:
                tokens.append((17, left - 3, 3))
                left = 0
            tokens.extend((0, 0, 0) for _ in range(left))
        else:
            left = run
            if previous != value:
                tokens.append((value, 0, 0))
                left -= 1
                previous = value
            while left >= 3:
                take = min(left, 6)
                tokens.append((16, take - 3, 2))
                left -= take
            tokens.extend((value, 0, 0) for _ in range(left))
        i += run
    return tokens


# ---------------------------------------------------------------- 変換（緑を引く・予測）

def subtract_green(data: bytes) -> bytes:
    out = bytearray(data)
    green = data[1::4]
    out[0::4] = sub_bytes(data[0::4], green)
    out[2::4] = sub_bytes(data[2::4], green)
    return bytes(out)


_BLACK = b"\x00\x00\x00\xff"  # 左上の画素の予測値（不透明な黒 0xff000000）


def predict(data: bytes, width: int, height: int, mode: int) -> bytes:
    """予測変換の差（残差）を求める。mode 1 = 左、mode 2 = 上。

    仕様の決まり：左上は不透明な黒、1 行目は左、1 列目は上から予測する。
    """
    stride = width * 4
    if mode == 2:
        residual = bytearray(sub_bytes(data, bytes(stride) + data[:-stride]))
    else:
        residual = bytearray(sub_bytes(data, _BLACK + data[:-4]))
        for y in range(1, height):  # 1 列目は上から
            p = y * stride
            residual[p:p + 4] = sub_bytes(data[p:p + 4], data[p - stride:p - stride + 4])
    first = data[:stride]
    residual[:stride] = sub_bytes(first, _BLACK + first[:-4])
    return bytes(residual)


def _entropy(sample: bytes) -> float:
    total = len(sample)
    if not total:
        return 0.0
    return -sum(c * math.log2(c / total) for c in Counter(sample).values())


# ---------------------------------------------------------------- 書き出し

def encode_webp(raster: Raster, progress: Optional[ProgressCallback] = None) -> bytes:
    w, h = raster.width, raster.height
    if w > MAX_SIDE or h > MAX_SIDE:
        raise ImageTooLargeError(f"WebP にできるのは縦横 {MAX_SIDE:,} ピクセルまでです（{w:,} × {h:,}）")
    data = subtract_green(raster.data)
    candidates = {mode: predict(data, w, h, mode) for mode in (1, 2)}
    step = max(1, len(data) // 400_000) * 4 + 1  # 見積もりは一部の画素だけで行う
    scores = {m: _entropy(residual[::step]) for m, residual in candidates.items()}
    mode = min(scores, key=scores.get)
    residual = candidates.pop(mode)
    candidates.clear()

    sink = _BitSink()
    sink.bits(0x2F, 8)
    sink.bits(w - 1, 14)
    sink.bits(h - 1, 14)
    sink.bits(0 if raster.is_opaque() else 1, 1)
    sink.bits(0, 3)
    # 変換 1：緑を引く
    sink.bits(1, 1)
    sink.bits(2, 2)
    # 変換 2：予測（512 画素四方のブロックすべてで同じ予測方法を使う）
    sink.bits(1, 1)
    sink.bits(0, 2)
    size_bits = 9
    sink.bits(size_bits - 2, 3)
    blocks = (-(-w // (1 << size_bits))) * (-(-h // (1 << size_bits)))
    _write_constant_image(sink, green=mode, count=blocks)
    sink.bits(0, 1)  # 変換はここまで

    # 本体の画像
    sink.bits(0, 1)  # 色キャッシュなし
    sink.bits(0, 1)  # 符号は画像全体で 1 組
    channels = {"g": residual[1::4], "r": residual[2::4], "b": residual[0::4], "a": residual[3::4]}
    codes = {
        "g": _write_prefix_code(sink, Counter(channels["g"]), _GREEN_ALPHABET),
        "r": _write_prefix_code(sink, Counter(channels["r"]), 256),
        "b": _write_prefix_code(sink, Counter(channels["b"]), 256),
        "a": _write_prefix_code(sink, Counter(channels["a"]), 256),
    }
    _write_prefix_code(sink, {0: 1}, 40)  # 距離（使わない）
    table = [codes["g"][v] for v in range(256)] + [codes["r"][v] for v in range(256)] + \
            [codes["b"][v] for v in range(256)] + [codes["a"][v] for v in range(256)]
    total = w * h
    for start in range(0, total, _CHUNK_PIXELS):
        end = min(total, start + _CHUNK_PIXELS)
        n = end - start
        # 1 画素 = 緑・赤・青・透明度の 4 文字。文字の番号 = 種類 × 256 + 値
        buf = bytearray(n * 8)
        buf[0::8] = channels["g"][start:end]
        buf[2::8] = channels["r"][start:end]
        buf[3::8] = b"\x01" * n
        buf[4::8] = channels["b"][start:end]
        buf[5::8] = b"\x02" * n
        buf[6::8] = channels["a"][start:end]
        buf[7::8] = b"\x03" * n
        sink.add(buf.decode("utf-16-le").translate(table))
        if progress:
            progress(end, total)
    payload = sink.finish()
    chunk = b"VP8L" + struct.pack("<I", len(payload)) + payload + (b"\x00" if len(payload) % 2 else b"")
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


def _write_constant_image(sink: _BitSink, green: int, count: int) -> None:
    """すべての画素が同じ値の小さな画像（予測方法の一覧）を書く。符号は 0 ビットになる。"""
    sink.bits(0, 1)  # 色キャッシュなし
    for value, alphabet in ((green, _GREEN_ALPHABET), (0, 256), (0, 256), (0, 256), (0, 40)):
        _write_prefix_code(sink, {value: count}, alphabet)


def read_size(data: bytes):
    """WebP の大きさ（幅, 高さ）を読む（VP8L / VP8 / VP8X）。"""
    if len(data) < 30 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None
    kind = data[12:16]
    if kind == b"VP8L" and data[20] == 0x2F:
        bits = int.from_bytes(data[21:25], "little")
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    if kind == b"VP8X":
        return int.from_bytes(data[24:27], "little") + 1, int.from_bytes(data[27:30], "little") + 1
    if kind == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
        return struct.unpack("<H", data[26:28])[0] & 0x3FFF, struct.unpack("<H", data[28:30])[0] & 0x3FFF
    return None
