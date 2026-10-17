"""音声の音量を上げる機能のテスト（標準ライブラリだけで作った WAV で確かめる）。"""

import errno
import hashlib
import math
import random
import struct
import tempfile
import unittest
from array import array
from pathlib import Path
from unittest import mock

from core import diagnostics as dg
from core.audio import batch, boost, effects as fx, mf, pcm, wav, waveform as wf
from core.audio.errors import AudioCodecUnavailableError, AudioDecodeError


def tone(seconds=8.0, rate=16000, channels=1, speech_db=-40.0, noise_db=-65.0, seed=1, bang=True):
    """話す（小さい声・大きい声）・黙るをくり返す音。たまに大きな「ドン」も入る。"""
    rng = random.Random(seed)
    amp_s = pcm.FULL_SCALE * 10 ** (speech_db / 20) * math.sqrt(2)
    amp_n = pcm.FULL_SCALE * 10 ** (noise_db / 20)
    values = array("h")
    for i in range(int(seconds * rate)):
        t = i / rate
        v = rng.gauss(0, amp_n)
        if int(t * 2) % 3:  # 話している
            v += amp_s * (1.0 if int(t / 2) % 2 else 0.4) * math.sin(2 * math.pi * 200 * t)
        if bang and i == int(seconds * rate * 0.6):
            v = 30000
        for _ in range(channels):
            values.append(max(-32768, min(32767, int(v))))
    return values


def write_wav(path, values, rate=16000, channels=1):
    w = wav.WavWriter(path, rate, channels)
    w.write(values.tobytes())
    w.close()
    return path


def rms_db(values):
    return 10 * math.log10(max(1e-9, sum(v * v for v in values) / len(values)) / pcm.FULL_SCALE ** 2)


def read_values(path):
    info = wav.probe(path)
    return pcm.to_array(b"".join(wav.read_chunks(path, info)))


class PcmTest(unittest.TestCase):
    def test_gain_matches_simple_calculation_and_never_clips(self):
        rng = random.Random(3)
        for _ in range(200):
            n = rng.choice([1, 2, 7, 160, 999])
            amp = rng.choice([5, 300, 12000, 32767])
            values = array("h", [rng.randint(-amp, amp) for _ in range(n)])
            if rng.random() < 0.2:
                values[0] = -32768
            peak = max(max(values), -min(values))
            gain = rng.randint(0, 60 * pcm.GAIN_ONE)
            out = pcm.to_array(pcm.apply_gain(values.tobytes(), gain, peak))
            safe = pcm.safe_gain(gain, peak)
            self.assertEqual(list(out), [(v * safe + 2048) >> 12 for v in values])
        self.assertEqual(pcm.apply_gain(b"", 9000, 0), b"")

    def test_conversions_to_16_bit(self):
        self.assertEqual(pcm.to_array(pcm.from_u8(bytes([0, 128, 255]))).tolist(), [-32768, 0, 32512])
        s24 = b"".join(struct.pack("<i", v << 8)[:3] for v in (-32768, 0, 1234))
        self.assertEqual(pcm.to_array(pcm.from_s24(s24)).tolist(), [-32768, 0, 1234])
        s32 = b"".join(struct.pack("<i", v << 16) for v in (-32768, 5, 32767))
        self.assertEqual(pcm.to_array(pcm.from_s32(s32)).tolist(), [-32768, 5, 32767])
        f32 = array("f", [-2.0, 0.0, 0.5, 1.5]).tobytes()
        self.assertEqual(pcm.to_array(pcm.from_float(f32, 4)).tolist(), [-32768, 0, 16384, 32767])


class WavTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def raw_wav(self, name, tag, bits, body, channels=1, rate=8000, extensible=False, extra=b""):
        align = channels * bits // 8
        if extensible:
            fmt = struct.pack("<HHIIHH", 0xFFFE, channels, rate, rate * align, align, bits) + \
                struct.pack("<HHI", 22, bits, 0) + struct.pack("<H", tag) + bytes(14)
        else:
            fmt = struct.pack("<HHIIHH", tag, channels, rate, rate * align, align, bits)
        chunks = b"fmt " + struct.pack("<I", len(fmt)) + fmt + extra + b"data" + struct.pack("<I", len(body)) + body
        path = self.dir / name
        path.write_bytes(b"RIFF" + struct.pack("<I", 4 + len(chunks)) + b"WAVE" + chunks)
        return path

    def test_round_trip_and_kinds(self):
        values = tone(1.0)
        path = write_wav(self.dir / "a.wav", values)
        info = wav.probe(path)
        self.assertEqual((info.rate, info.channels, info.bits, info.frames), (16000, 1, 16, len(values)))
        self.assertEqual(read_values(path), values)
        p24 = self.raw_wav("b.wav", 1, 24, b"".join(struct.pack("<i", v << 8)[:3] for v in (100, -200)),
                           extra=b"LIST" + struct.pack("<I", 3) + b"abc\x00")  # 奇数の大きさの付属情報
        self.assertEqual(read_values(p24).tolist(), [100, -200])
        pf = self.raw_wav("c.wav", 3, 32, array("f", [0.25, -0.25]).tobytes(), extensible=True)
        self.assertEqual(read_values(pf).tolist(), [8192, -8192])

    def test_broken_and_unsupported(self):
        bad = self.dir / "bad.wav"
        bad.write_bytes(b"RIFF\x00\x00\x00\x00WAVEjunk")
        with self.assertRaises(AudioDecodeError):
            wav.probe(bad)
        adpcm = self.raw_wav("adpcm.wav", 2, 4, b"\x00" * 10)
        with self.assertRaises(AudioDecodeError):
            wav.probe(adpcm)
        self.assertEqual(dg.classify(AudioDecodeError("x")), "E502")
        self.assertEqual(dg.classify(AudioCodecUnavailableError("x")), "E501")

    def test_cut_off_recording_reads_what_is_there(self):
        values = tone(0.5)
        path = write_wav(self.dir / "cut.wav", values)
        data = path.read_bytes()
        path.write_bytes(data[:-101])  # 録音の途中で切れた（大きさの欄は元のまま）
        self.assertEqual(len(read_values(path)), (len(data) - 101 - 44) // 2)


class DetectTest(unittest.TestCase):
    def test_detect_by_content(self):
        self.assertEqual(boost.detect(b"RIFF\x00\x00\x00\x00WAVEfmt "), "wav")
        self.assertEqual(boost.detect(b"ID3\x04"), "mp3")
        self.assertEqual(boost.detect(bytes([0xFF, 0xFB, 0x90])), "mp3")
        self.assertEqual(boost.detect(bytes([0xFF, 0xF1, 0x50])), "aac")
        self.assertEqual(boost.detect(b"\x00\x00\x00\x20ftypM4A "), "m4a")
        self.assertEqual(boost.detect(b"\x00\x00\x00\x20ftyp3gp4"), "3gp")
        self.assertEqual(boost.detect(bytes.fromhex("3026b2758e66cf11")), "wma")
        self.assertEqual(boost.detect(b"fLaC"), "flac")
        self.assertIsNone(boost.detect(b"\x89PNG\r\n"))
        self.assertEqual(boost.output_kind("wav", boost.SAME), boost.WAV)
        self.assertEqual(boost.output_kind("mp3", boost.SAME), boost.MP3)
        self.assertEqual(boost.output_kind("wma", boost.SAME), boost.M4A)
        self.assertEqual(boost.output_kind("wav", boost.MP3), boost.MP3)


class PlanTest(unittest.TestCase):
    def blocks(self, values, rate=16000):
        size = boost.block_frames(rate) * 2
        data = values.tobytes()
        stats = [pcm.block_stats(data[i:i + size]) for i in range(0, len(data), size)]
        frames = [len(data[i:i + size]) // 2 for i in range(0, len(data), size)]
        return [p for p, _ in stats], [m for _, m in stats], frames

    def test_quiet_voice_is_raised_and_loud_sound_is_limited(self):
        peaks, squares, frames = self.blocks(tone(8.0))
        block = boost.block_frames(16000) / 16000
        last = None
        for level in boost.LEVELS:
            plan = fx.make_plan(peaks, squares, frames, 16000, fx.Effects(level=level))
            ceiling = pcm.FULL_SCALE * 10 ** (boost.CEILING_DB / 20)
            for p, g in zip(peaks, plan.gains):
                self.assertLessEqual(p * g / pcm.GAIN_ONE, max(ceiling + 1, p))  # どこも割れない（元より上げて超えない）
            steps = [b - a for a, b in zip(plan.gains_db, plan.gains_db[1:])]
            self.assertLessEqual(max(steps), 2 * boost.RELEASE_DB_PER_SECOND * block + 1e-6)  # ゆっくり上げる
            self.assertGreaterEqual(min(steps), -2 * boost.ATTACK_DB_PER_SECOND * block - 1e-6)  # 少しずつ下げる
            self.assertGreater(plan.typical_gain_db(), 6)
            if last is not None:
                self.assertGreaterEqual(plan.typical_gain_db(), last)  # 強いほど大きく
            last = plan.typical_gain_db()

    def test_silence_is_left_alone(self):
        plan = fx.make_plan([0] * 50, [0.0] * 50, [80] * 50, 16000, fx.Effects(level=5))
        self.assertEqual(set(plan.gains_db), {0.0})


class BoostFileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.src = write_wav(self.dir / "会議.wav", tone(8.0))
        self.digest = hashlib.sha256(self.src.read_bytes()).hexdigest()

    def tearDown(self):
        self.tmp.cleanup()

    def test_louder_same_length_original_untouched(self):
        info = boost.probe(self.src)
        steps = []
        result = boost.boost_file(info, self.dir / "out", boost.SAME, 3, step=lambda p, t: steps.append(p))
        self.assertEqual(result.output, self.dir / "out" / "会議_音量アップ.wav")
        self.assertEqual(hashlib.sha256(self.src.read_bytes()).hexdigest(), self.digest)  # 元は変えない
        out = read_values(result.output)
        original = read_values(self.src)
        self.assertEqual(len(out), len(original))
        # 割れない：上げた所は -1 dB まで。元から -1 dB を超えていた所（ドンという音）は元の大きさのまま
        ceiling = pcm.FULL_SCALE * 10 ** (boost.CEILING_DB / 20)
        self.assertLessEqual(max(max(out), -min(out)), max(ceiling + 1, max(max(original), -min(original))))
        loud = [k for k, v in enumerate(original) if abs(v) > ceiling]
        self.assertTrue(all(out[k] == original[k] for k in loud))
        self.assertGreater(rms_db(out), rms_db(original) + 10)
        self.assertGreater(result.after_db, result.before_db + 10)
        self.assertEqual(sorted(steps), steps)  # 進み具合は戻らない
        self.assertFalse([p for p in (self.dir / "out").iterdir() if ".partial" in p.name])
        # もう一度：上書きせず、番号を付ける
        again = boost.boost_file(info, self.dir / "out", boost.SAME, 3)
        self.assertNotEqual(again.output, result.output)
        self.assertTrue(result.output.exists())

    def test_quiet_and_loud_voices_come_closer(self):
        info = boost.probe(self.src)
        original = read_values(self.src)
        out = read_values(boost.boost_file(info, self.dir, boost.WAV, 5).output)
        rate = 16000
        quiet, loud = (int(1.1 * rate), int(1.4 * rate)), (int(2.6 * rate), int(2.9 * rate))  # 話している所
        before = rms_db(original[loud[0]:loud[1]]) - rms_db(original[quiet[0]:quiet[1]])
        after = rms_db(out[loud[0]:loud[1]]) - rms_db(out[quiet[0]:quiet[1]])
        self.assertLess(after, before - 4)

    def test_stereo_and_other_formats_fall_back_to_wav_here(self):
        src = write_wav(self.dir / "stereo.wav", tone(2.0, rate=22050, channels=2), rate=22050, channels=2)
        result = boost.boost_file(boost.probe(src), self.dir, boost.M4A, 3)
        if not mf.is_available():
            self.assertEqual(result.kind, boost.WAV)
            self.assertTrue(result.notes)
        self.assertEqual(wav.probe(result.output).channels, 2)

    def test_preview_is_15_seconds_with_voice(self):
        src = write_wav(self.dir / "long.wav", tone(30.0, seed=4))
        preview = boost.make_preview(boost.probe(src), 3, folder=self.dir)
        self.assertAlmostEqual(preview.seconds, fx.PREVIEW_SECONDS, delta=0.1)
        self.assertGreater(rms_db(read_values(preview.boosted)), rms_db(read_values(preview.original)) + 10)
        self.assertGreater(preview.after_db, preview.before_db)

    def test_mp3_needs_windows(self):
        fake = self.dir / "a.mp3"
        fake.write_bytes(b"ID3\x04" + bytes(100))
        if not mf.is_available():
            with self.assertRaises(AudioCodecUnavailableError):
                boost.probe(fake)


class BatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "録音"
        (self.dir / "sub").mkdir(parents=True)
        write_wav(self.dir / "a.wav", tone(2.0))
        write_wav(self.dir / "sub" / "b.wav", tone(2.0, seed=2))
        (self.dir / "メモ.txt").write_text("x")
        (self.dir / "偽物.mp3").write_bytes(b"not audio at all")

    def tearDown(self):
        self.tmp.cleanup()

    def test_collect_and_boost_folder(self):
        found = batch.collect_audio([self.dir])
        self.assertEqual(sorted(i.path.name for i in found.items), ["a.wav", "b.wav"])
        self.assertEqual(found.skipped, 1)
        self.assertEqual([i.code for i in found.issues], [dg.W_NOT_AUDIO])
        out = batch.default_output_dir([self.dir])
        self.assertTrue(out.name.startswith(batch.OUTPUT_PREFIX))
        reports = Path(self.tmp.name) / "logs"
        result = batch.process_many(found.items, fx.Effects(), out, report_dir=reports)
        self.assertEqual(len(result.results), 2)
        self.assertTrue((out / "sub" / "b_音量アップ.wav").exists())  # 元のフォルダ構成のまま
        self.assertTrue(result.report_path.exists())
        # 保存したものは、次に探したときに対象にしない
        again = batch.collect_audio([self.dir])
        self.assertEqual(sorted(i.path.name for i in again.items), ["a.wav", "b.wav"])

    def test_one_broken_file_does_not_stop_the_rest(self):
        broken = self.dir / "壊れた.wav"
        broken.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00")
        found = batch.collect_audio([self.dir])
        self.assertTrue(any(i.code == "E502" for i in found.issues))
        self.assertEqual(len(found.items), 2)


class MenuTest(unittest.TestCase):
    def test_audio_has_its_own_group_on_the_menu(self):
        try:
            import tkinter as tk
            root = tk.Tk()
        except Exception:
            self.skipTest("画面を出せない環境")
        try:
            import config
            from gui import home_window as hw
            root.withdraw()
            home = hw.HomeWindow(root, config.Settings(), Path(tempfile.gettempdir()))
            audio = home.tile_buttons[hw.AUDIO].master
            self.assertNotEqual(audio, home.tile_buttons[hw.PRINT].master)  # 写真の機能とは別の枠
            self.assertEqual(audio.cget("text").strip(), "音声")
            self.assertEqual(home.tile_buttons[hw.AUDIO].cget("text"), "音声の加工")
        finally:
            root.destroy()


def speak_and_pause(seconds=40, rate=16000, talk=4.0, pause=6.0, amp=3000, noise=20, seed=5):
    """talk 秒話して pause 秒黙る、をくり返す音（無音を詰める・ノイズゲート・分割の確かめ用）。"""
    rng = random.Random(seed)
    values = array("h")
    for i in range(int(seconds * rate)):
        t = i / rate
        v = rng.gauss(0, noise)
        if t % (talk + pause) < talk:
            v += amp * math.sin(2 * math.pi * 200 * t)
        values.append(max(-32768, min(32767, int(v))))
    return values


class EffectsTest(unittest.TestCase):
    rate = 16000

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.values = speak_and_pause()
        self.src = write_wav(self.dir / "会議.wav", self.values)
        self.info = boost.probe(self.src)

    def tearDown(self):
        self.tmp.cleanup()

    def run_fx(self, effects, items=None, name="out"):
        return fx.process(items or [self.info], self.dir / name, effects)

    def test_nothing_changes_when_nothing_is_chosen(self):
        out = self.run_fx(fx.Effects(volume=fx.VOL_NONE))[0]
        self.assertEqual(read_values(out.output), self.values)  # 1 つの値も変わらない
        self.assertEqual(out.output.name, "会議_加工.wav")

    def test_gain_normalize_and_limit(self):
        louder = read_values(self.run_fx(fx.Effects(volume=fx.VOL_GAIN, gain_db=6.0), name="g")[0].output)
        self.assertAlmostEqual(rms_db(louder) - rms_db(self.values), 6.0, delta=0.2)
        huge = read_values(self.run_fx(fx.Effects(volume=fx.VOL_GAIN, gain_db=30.0), name="h")[0].output)
        self.assertLessEqual(max(max(huge), -min(huge)), pcm.FULL_SCALE * 10 ** (boost.CEILING_DB / 20) + 1)
        norm = read_values(self.run_fx(fx.Effects(volume=fx.VOL_NORMALIZE), name="n")[0].output)
        peak_db = 20 * math.log10(max(max(norm), -min(norm)) / pcm.FULL_SCALE)
        self.assertAlmostEqual(peak_db, boost.CEILING_DB, delta=0.1)
        with self.assertRaises(ValueError):
            fx.Effects(volume=fx.VOL_GAIN, gain_db=99).validate()

    def test_noise_gate_quiets_pauses_only(self):
        out = read_values(self.run_fx(fx.Effects(volume=fx.VOL_NONE, gate=True, gate_db=-20.0))[0].output)
        r = self.rate
        self.assertLess(rms_db(out[6 * r:8 * r]), rms_db(self.values[6 * r:8 * r]) - 15)  # 黙っている所
        self.assertAlmostEqual(rms_db(out[1 * r:3 * r]), rms_db(self.values[1 * r:3 * r]), delta=0.1)  # 声はそのまま
        self.assertAlmostEqual(rms_db(out[int(0.05 * r):int(0.15 * r)]),
                               rms_db(self.values[int(0.05 * r):int(0.15 * r)]), delta=0.5)  # 声の頭を切らない

    def test_trim_ends_and_pauses(self):
        quiet = array("h", [0] * self.rate * 2) + self.values[:self.rate * 10] + array("h", [0] * self.rate * 3)
        src = write_wav(self.dir / "頭と終わり.wav", quiet)
        ends = self.run_fx(fx.Effects(volume=fx.VOL_NONE, trim=fx.TRIM_ENDS), [boost.probe(src)], "e")[0]
        # 頭の 2 秒と、終わりの 6 秒の沈黙＋3 秒を、余白 0.2 秒ずつ残して切る → 話している 4 秒 ＋ 0.4 秒
        self.assertAlmostEqual(ends.seconds, 4.0 + 2 * fx.TRIM_MARGIN, delta=0.1)
        pauses = self.run_fx(fx.Effects(volume=fx.VOL_NONE, trim=fx.TRIM_PAUSES), name="p")[0]
        # 40 秒 = 4 秒話す × 4 回 ＋ 6 秒の沈黙 × 4（最後は終わりの無音）→ 沈黙は 0.5 秒に
        # 声の始まり・終わりは、大きさを測る幅（0.05 秒）の分だけ広めに残る
        self.assertAlmostEqual(pauses.seconds, 4 * 4.0 + 3 * fx.PAUSE_KEEP * 2 + fx.TRIM_MARGIN, delta=0.3)
        self.assertTrue(any("詰めました" in n for n in pauses.notes))

    def test_cut_fade_and_split(self):
        cut = self.run_fx(fx.Effects(volume=fx.VOL_NONE, cut_start=fx.parse_time("0:12"),
                                     cut_end=fx.parse_time("20.5")), name="c")[0]
        self.assertAlmostEqual(cut.seconds, 8.5, delta=0.01)
        self.assertEqual(read_values(cut.output)[:100], self.values[12 * self.rate:12 * self.rate + 100])
        fade = read_values(self.run_fx(fx.Effects(volume=fx.VOL_NONE, fade_in=1.0), name="f")[0].output)
        r = self.rate
        self.assertLess(rms_db(fade[:r // 10]), rms_db(self.values[:r // 10]) - 15)  # 始めは小さく
        self.assertAlmostEqual(rms_db(fade[2 * r:3 * r]), rms_db(self.values[2 * r:3 * r]), delta=0.1)
        parts = self.run_fx(fx.Effects(volume=fx.VOL_NONE, split_minutes=0.5), name="s")
        self.assertEqual([p.output.name for p in parts], ["会議_加工_01.wav", "会議_加工_02.wav"])
        self.assertEqual([round(p.seconds, 2) for p in parts], [30.0, 10.0])
        self.assertEqual(read_values(parts[0].output) + read_values(parts[1].output), self.values)  # つなげば元どおり
        with self.assertRaises(ValueError):
            fx.parse_time("12分")
        self.assertEqual([fx.format_time(t) for t in (4.99, 59.96, 3600, 12.5, 0)],
                         ["0:05", "1:00", "1:00:00", "0:12.5", "0:00"])

    def test_join_and_channels(self):
        stereo = array("h")
        for v in self.values[:self.rate * 2]:
            stereo.extend((v, v // 2))
        st = boost.probe(write_wav(self.dir / "ステレオ.wav", stereo, channels=2))
        mono = read_values(self.run_fx(fx.Effects(volume=fx.VOL_NONE, channels=fx.CH_MONO), [st], "m")[0].output)
        self.assertEqual(mono[:5].tolist(), [(v + v // 2) >> 1 for v in self.values[:5]])
        swapped = read_values(self.run_fx(fx.Effects(volume=fx.VOL_NONE, channels=fx.CH_SWAP), [st], "w")[0].output)
        self.assertEqual(swapped[:4].tolist(), [stereo[1], stereo[0], stereo[3], stereo[2]])
        left = read_values(self.run_fx(fx.Effects(volume=fx.VOL_NONE, channels=fx.CH_RIGHT), [st], "r")[0].output)
        self.assertEqual(left[:4].tolist(), [stereo[1], stereo[1], stereo[3], stereo[3]])
        joined = self.run_fx(fx.Effects(volume=fx.VOL_NONE, join=True), [self.info, st], "j")
        self.assertEqual(len(joined), 1)
        self.assertEqual(joined[0].output.name, "会議_結合_加工.wav")
        self.assertAlmostEqual(joined[0].seconds, 42.0, delta=0.01)
        self.assertEqual(wav.probe(joined[0].output).channels, 2)  # モノラルは両耳にしてつなぐ
        other = boost.probe(write_wav(self.dir / "8k.wav", array("h", [0] * 8000), rate=8000))
        with self.assertRaises(AudioDecodeError):
            self.run_fx(fx.Effects(join=True), [self.info, other], "x")  # 周波数の違う WAV はつなげない

    def test_batch_join_and_output_names_are_skipped_next_time(self):
        second = write_wav(self.dir / "続き.wav", self.values[:self.rate * 5])
        found = batch.collect_audio([self.dir])
        result = batch.process_many(found.items, fx.Effects(join=True, volume=fx.VOL_NONE), self.dir / "out")
        self.assertEqual((result.jobs, len(result.results)), (1, 1))
        self.assertEqual(sorted(result.results[0].sources), sorted([self.src, second]))
        again = batch.collect_audio([self.dir])
        self.assertEqual(len(again.items), 2)  # 保存した「_結合_加工」は対象にしない
        self.assertTrue(fx.is_output_name("会議_加工_03"))
        self.assertFalse(fx.is_output_name("加工前の会議"))

    def test_preview_uses_volume_and_channels_only(self):
        preview = fx.make_preview(self.info, fx.Effects(volume=fx.VOL_GAIN, gain_db=6.0, trim=fx.TRIM_PAUSES),
                                  folder=self.dir)
        self.assertAlmostEqual(preview.after_db - preview.before_db, 6.0, delta=0.3)


class WaveformTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.values = speak_and_pause()
        self.info = boost.probe(write_wav(self.dir / "会議.wav", self.values))

    def tearDown(self):
        self.tmp.cleanup()

    def plan(self, effects):
        stats, _, _, _ = fx.measure([self.info], effects)
        plan = fx.make_plan(stats.peaks, stats.squares, stats.frames, stats.rate, effects)
        return stats, plan, wf.build(stats, plan)

    def test_after_matches_what_is_saved(self):
        effects = fx.Effects(trim=fx.TRIM_PAUSES, gate=True, fade_in=1.0)
        stats, plan, wave = self.plan(effects)
        out = fx.process([self.info], self.dir / "out", effects)[0]
        # 編集後の長さ・いちばん大きい所が、保存したファイルと同じ（見たとおりに保存される）
        self.assertAlmostEqual(wave.after_blocks * wave.block_seconds, out.seconds, delta=wave.block_seconds)
        saved = read_values(out.output)
        self.assertEqual(max(wave.after_peaks), max(max(saved), -min(saved)))
        self.assertEqual(wave.after_blocks, sum(plan.keep))
        self.assertEqual(wave.keep_prefix[-1], wave.after_blocks)
        removed = [k for k in range(wave.blocks) if not plan.keep[k]]
        self.assertTrue(all(wave.removed(k) for k in removed))
        self.assertFalse(any(wave.removed(k) for k in range(wave.blocks) if plan.keep[k]))
        # 編集前の範囲と編集後の範囲の対応
        j0, j1 = wave.after_range(0, wave.blocks)
        self.assertEqual((j0, j1), (0, wave.after_blocks))
        self.assertEqual(wave.kept_part(0, wave.blocks), wave.after_blocks / wave.blocks)

    def test_columns_and_scales(self):
        peaks, squares = [1, 5, 2, 8, 3, 0], [1.0, 3.0, 5.0, 7.0, 9.0, 11.0]
        cp, cs = wf.columns(peaks, squares, 0, 6, 3)
        self.assertEqual(cp, [5, 8, 3])
        self.assertEqual(cs, [2.0, 6.0, 10.0])
        cp, _ = wf.columns(peaks, squares, 0, 2, 4)  # 拡大したときは同じかたまりをくり返す
        self.assertEqual(cp, [1, 1, 5, 5])
        for scale in ("db", "amp"):
            for db in (-50.0, -20.0, -3.0):
                self.assertAlmostEqual(wf.db_from_height(wf.height(db, scale), scale), db, places=6)
        self.assertEqual(wf.height(-90.0, "db"), 0.0)
        self.assertEqual(wf.tick_step(70, 8), 10)

    def test_manual_quiet_level_changes_what_counts_as_silence(self):
        # 大きい声の 20 秒と、小さい声（ささやき・遠くの声）の 20 秒
        mixed = speak_and_pause(20) + speak_and_pause(20, amp=200, seed=6)
        self.info = boost.probe(write_wav(self.dir / "大小.wav", mixed))
        auto = self.plan(fx.Effects(volume=fx.VOL_NONE, trim=fx.TRIM_PAUSES))[1]
        line = self.plan(fx.Effects(volume=fx.VOL_NONE, trim=fx.TRIM_PAUSES, quiet_db=-38.0))[1]
        self.assertLess(auto.quiet_db, -40)
        self.assertEqual(line.quiet_db, -38.0)
        self.assertLess(sum(line.keep), sum(auto.keep))  # 小さい声も「無音」とみなして、もっと詰める
        everything = self.plan(fx.Effects(volume=fx.VOL_NONE, trim=fx.TRIM_PAUSES, quiet_db=-12.0))[1]
        self.assertTrue(all(everything.keep))  # 全部が無音になるときは詰めない
        self.assertIn("無音だけのため、無音を詰めませんでした", everything.notes)
        with self.assertRaises(ValueError):
            fx.Effects(quiet_db=5.0).validate()


class ClipTest(unittest.TestCase):
    """波形の位置から再生する音（編集前・編集後）が、元の音・保存した音の同じ所と一致する。"""

    rate = 16000

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.values = speak_and_pause()
        self.info = boost.probe(write_wav(self.dir / "会議.wav", self.values))

    def tearDown(self):
        self.tmp.cleanup()

    def prepared(self, effects, items=None):
        items = items or [self.info]
        stats, _, rates, _ = fx.measure(items, effects)
        plan = fx.make_plan(stats.peaks, stats.squares, stats.frames, stats.rate, effects)
        return items, rates, stats, plan

    def test_before_clip_is_the_original_from_that_place(self):
        items, rates, stats, plan = self.prepared(fx.Effects(volume=fx.VOL_NONE))
        bf = boost.block_frames(self.rate)
        k = 1234
        clip = pcm.to_array(fx.render_clip(items, rates, stats, plan, fx.CH_KEEP, k, 2.0, False))
        self.assertEqual(clip, self.values[k * bf:k * bf + 2 * self.rate])

    def test_after_clip_is_what_will_be_saved(self):
        effects = fx.Effects(trim=fx.TRIM_PAUSES, gate=True, fade_in=1.0)
        items, rates, stats, plan = self.prepared(effects)
        saved = read_values(fx.process(items, self.dir / "out", effects)[0].output)
        wave = wf.build(stats, plan)
        bf = boost.block_frames(self.rate)
        for j in (0, 1000, wave.after_blocks - 300):
            k = wave.after_index[j]
            clip = pcm.to_array(fx.render_clip(items, rates, stats, plan, effects.channels, k, 1.0, True))
            self.assertEqual(clip, saved[j * bf:j * bf + len(clip)])
            self.assertEqual(len(clip), min(self.rate, len(saved) - j * bf))

    def test_join_clip_starts_in_the_second_file(self):
        second_values = speak_and_pause(10, seed=8)
        second = boost.probe(write_wav(self.dir / "続き.wav", second_values))
        items, rates, stats, plan = self.prepared(fx.Effects(volume=fx.VOL_NONE, join=True), [self.info, second])
        bf = boost.block_frames(self.rate)
        k = stats.starts[1] + 100  # 2 つ目のファイルの 0.5 秒の所
        clip = pcm.to_array(fx.render_clip(items, rates, stats, plan, fx.CH_KEEP, k, 1.0, False))
        self.assertEqual(clip, second_values[100 * bf:100 * bf + self.rate])
        across = pcm.to_array(fx.render_clip(items, rates, stats, plan, fx.CH_KEEP, stats.starts[1] - 100, 1.0, False))
        self.assertEqual(across, self.values[-100 * bf:] + second_values[:self.rate - 100 * bf])  # つなぎ目をまたぐ


class RobustnessTest(unittest.TestCase):
    """突然死しない・壊さない（点検で見つかったことを、くり返し確かめる）。"""

    rate = 16000

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.values = speak_and_pause(60)
        self.src = write_wav(self.dir / "会議.wav", self.values)
        self.digest = hashlib.sha256(self.src.read_bytes()).hexdigest()
        self.info = boost.probe(self.src)

    def tearDown(self):
        self.tmp.cleanup()

    def files(self, folder):
        return sorted(p.name for p in folder.rglob("*")) if folder.exists() else []

    def test_absurd_header_values_are_refused_and_leave_nothing(self):
        data = bytearray(self.src.read_bytes())
        data[24:28] = struct.pack("<I", 0x7FFFFFFF)  # 周波数がありえない値
        bad = self.dir / "壊れた.wav"
        bad.write_bytes(bytes(data))
        with self.assertRaises(AudioDecodeError):
            wav.probe(bad)
        with self.assertRaises(boost.AudioEncodeError):
            wav.WavWriter(self.dir / "x.wav", 0x7FFFFFFF, 1)
        self.assertFalse((self.dir / "x.wav").exists())

    def test_nan_and_infinity_in_float_wav_do_not_crash(self):
        values = array("f", [0.5, float("nan"), float("inf"), -float("inf"), -0.25])
        self.assertEqual(pcm.to_array(pcm.from_float(values.tobytes(), 4)).tolist(), [16384, 0, 32767, -32768, -8192])

    def test_write_failure_leaves_no_partial_and_keeps_original(self):
        real = wav.WavWriter.write
        count = [0]

        def fail(writer, data, at):
            count[0] += 1
            if count[0] == at:
                raise OSError(errno.ENOSPC, "No space left on device")
            return real(writer, data)
        with mock.patch.object(wav.WavWriter, "write", lambda w, d: fail(w, d, 20)):
            with self.assertRaises(OSError):
                fx.process([self.info], self.dir / "full", fx.Effects(output=boost.WAV))
        self.assertEqual(self.files(self.dir / "full"), [])
        count[0] = 0
        with mock.patch.object(wav.WavWriter, "write", lambda w, d: fail(w, d, 70)):
            with self.assertRaises(OSError):  # 分割の 2 つ目で失敗：1 つ目は完成品のまま、書きかけは残さない
                fx.process([self.info], self.dir / "split", fx.Effects(volume=fx.VOL_NONE, split_minutes=0.5,
                                                                       output=boost.WAV))
        self.assertEqual(self.files(self.dir / "split"), ["会議_加工_01.wav"])
        self.assertEqual(wav.probe(self.dir / "split" / "会議_加工_01.wav").seconds, 30.0)
        self.assertEqual(hashlib.sha256(self.src.read_bytes()).hexdigest(), self.digest)

    def test_cancel_and_failed_check_leave_no_partial(self):
        import threading
        from utils.file_utils import Cancelled
        cancel = threading.Event()
        with self.assertRaises(Cancelled):
            fx.process([self.info], self.dir / "c", fx.Effects(output=boost.WAV), cancel,
                       lambda part, text: cancel.set() if part > 0.6 else None)
        self.assertEqual(self.files(self.dir / "c"), [])
        with mock.patch.object(boost, "_verify", side_effect=boost.AudioEncodeError("長さが合いません")):
            with self.assertRaises(boost.AudioEncodeError):
                fx.process([self.info], self.dir / "v", fx.Effects(output=boost.WAV))
        self.assertEqual(self.files(self.dir / "v"), [])

    def test_leftover_partial_files_are_not_used_as_input(self):
        (self.dir / ".~会議_加工.partial.wav").write_bytes(self.src.read_bytes()[:5000])
        found = batch.collect_audio([self.dir])
        self.assertEqual([i.path.name for i in found.items], ["会議.wav"])
        self.assertIn(dg.S_PARTIAL, [i.code for i in found.issues])

    @unittest.skipUnless(hasattr(__import__("signal"), "SIGKILL"), "強制終了のしかたが違う環境")
    def test_killed_while_writing_never_leaves_a_broken_finished_file(self):
        import signal
        import subprocess
        import sys
        child = ("import sys; sys.path.insert(0, sys.argv[3])\n"
                 "from pathlib import Path\nfrom core.audio import boost, effects as fx\n"
                 "fx.process([boost.probe(Path(sys.argv[1]))], Path(sys.argv[2]), fx.Effects(output=boost.WAV),"
                 " step=lambda p, t: print(round(p, 3), flush=True))\n")
        root = str(Path(__file__).resolve().parent.parent)
        out = self.dir / "killed"
        proc = subprocess.Popen([sys.executable, "-c", child, str(self.src), str(out), root], stdout=subprocess.PIPE,
                                text=True)
        for line in proc.stdout:
            if float(line) >= 0.5:  # 書いている最中
                break
        proc.send_signal(signal.SIGKILL)
        proc.wait()
        proc.stdout.close()
        names = self.files(out)
        self.assertTrue(all(n.startswith(".~") and ".partial" in n for n in names), names)  # 完成品の名前では残らない
        self.assertEqual(hashlib.sha256(self.src.read_bytes()).hexdigest(), self.digest)

    def test_gate_curve_is_the_same_as_the_simple_way(self):
        import random as rnd
        r = rnd.Random(4)
        silent = bytearray(r.random() < 0.7 for _ in range(3000))
        block = 0.005
        got = fx._gate_curve(silent, block, -20.0)
        early, hold = int(fx.GATE_OPEN_EARLY / block), int(fx.GATE_HOLD / block)
        n = len(silent)
        simple = [-20.0] * n
        for k in range(n):
            if not silent[k]:
                for j in range(max(0, k - early), min(n, k + hold + 1)):
                    simple[j] = 0.0
        up, down = 20.0 / max(1.0, fx.GATE_OPEN_SECONDS / block), 20.0 / max(1.0, fx.GATE_CLOSE_SECONDS / block)
        for k in range(n - 2, -1, -1):
            simple[k] = max(simple[k], simple[k + 1] - up)
        for k in range(1, n):
            simple[k] = max(simple[k], simple[k - 1] - down)
        self.assertEqual(list(got), simple)


class WaveformWindowTest(unittest.TestCase):
    def setUp(self):
        try:
            import tkinter as tk
            self.root = tk.Tk()
        except Exception:
            self.skipTest("画面を出せない環境")
        self.root.withdraw()
        self.tmp = tempfile.TemporaryDirectory()
        self.src = write_wav(Path(self.tmp.name) / "会議.wav", speak_and_pause(20))

    def tearDown(self):
        self.root.destroy()
        self.tmp.cleanup()

    def pump(self, until, seconds=20.0):
        import time
        end = time.monotonic() + seconds
        while time.monotonic() < end and not until():
            self.root.update()
            time.sleep(0.02)

    def test_drag_to_cut_and_move_the_quiet_line(self):
        from gui.audio_window import AudioWindow
        from gui.main_window import configure_styles

        configure_styles(self.root)
        window = AudioWindow(self.root, [self.src])
        self.pump(lambda: window.collection is not None)
        window.var_trim_on.set(True)
        window._on_effects_changed()
        window._open_wave()
        wave = window.wave_window
        self.pump(lambda: wave.wave is not None)
        self.assertIsNotNone(wave.wave)
        self.assertTrue(wave.before.find_all() and wave.after_canvas.find_all())  # どちらも描いた
        event = type("E", (), {})
        w = wave._size(wave.before)[0]
        for name, x in (("_on_press", w // 4), ("_on_drag", w // 2), ("_on_release", w // 2)):
            e = event()
            e.x, e.y = x, 5
            getattr(wave, name)(e)
        wave._use_selection()
        self.assertTrue(window.var_cut.get())
        self.assertAlmostEqual(fx.parse_time(window.var_cut_start.get()), 5.0, delta=0.3)
        self.assertAlmostEqual(fx.parse_time(window.var_cut_end.get()), 10.0, delta=0.3)
        # クリック（ドラッグしない）で再生位置。編集後をクリックしても、編集前の同じ所になる
        for name in ("_on_press", "_on_release"):
            e = event()
            e.x, e.y = w // 2, 5
            getattr(wave, name)(e)
        self.assertAlmostEqual(wave.cursor * wave._block_seconds(), 10.0, delta=0.3)
        path, start, length = wave.prepare_clip("before")  # 再生する WAV（Windows 以外でも作るところまでは確かめる）
        self.assertEqual(start, wave.cursor)
        self.assertAlmostEqual(wav.probe(path).seconds, length, delta=0.01)
        self.assertGreater(length, 5.0)
        wave.cursor = 0
        path, start, length = wave.prepare_clip("after")
        self.assertTrue(wave.plan.keep[start])  # 編集後は、残る所から鳴らす
        window.set_quiet_db(-30.0)
        self.assertEqual(window._effects().quiet_db, -30.0)
        self.pump(lambda: wave.wave is not None and wave.wave.quiet_db == -30.0)
        self.assertEqual(wave.wave.quiet_db, -30.0)  # 編集後も描き直した
        window._close()


if __name__ == "__main__":
    unittest.main()
