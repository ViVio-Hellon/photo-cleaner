"""音声：Python と Rust を直に大量に比べる。

  cargo build --release -p pc-audio --example audio_compare
  python3.12 compat/audio_compare.py <audio_compare の場所> [件数の倍率] [種]

違いが 1 件でもあれば終了コード 1。
"""
import json, math, multiprocessing, os, random, shutil, struct, subprocess, sys, tempfile
from array import array
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import audio_jobs as jobs
from core.audio import boost, effects as fx

assert sys.version_info >= (3, 12), "sum() の補正があるのは 3.12 から"
# M4A・MP3 の書き出しは mf_compare.py で比べる（Windows では、ここでは WAV だけにする）
OUTPUTS = ["same", "wav"] if os.name == "nt" else ["same", "m4a", "mp3", "wav"]
BLOCK_TAGS = {8: 1, 16: 1, 24: 1, 32: 1, "f32": 3, "f64": 3}


def signal(r, frames, rate, channels):
    """話す・黙る・雑音・大きな音がまざった音（-1〜1）"""
    amp, noise = 10 ** r.uniform(-3, 0.1), 10 ** r.uniform(-5, -1.5) * r.choice([0, 1, 1])
    talk, pause, freq = r.uniform(0.1, 3), r.uniform(0.05, 4), r.uniform(50, 400)
    out, same = [], r.random() < 0.3
    for i in range(frames):
        t = i / rate
        v = amp * math.sin(2 * math.pi * freq * t) * (0.3 if int(t / 3) % 2 else 1) if t % (talk + pause) < talk else 0.0
        for c in range(channels):
            if not c or not same:
                x = v * (1 - 0.3 * c) + r.uniform(-noise, noise)
            out.append(x)
    for _ in range(r.randrange(3)):
        if out:
            out[r.randrange(len(out))] = r.choice([1.0, -1.0, 0.99, 2.0])
    return out


def make_wav(r, path, rate=None, channels=None, seconds=None, kind=None):
    rate = rate or r.choice([1000, 1000, 1000, 2000, 4000, 8000, 11025, 16000, 22050, 44100, 48000, 96000])
    channels = channels or r.choice([1, 1, 1, 2, 2, 2, 3, 4, 6])
    kind = kind or r.choice([8, 16, 16, 16, 16, 24, 32, "f32", "f64"])
    limit = 40000 / (rate * channels)
    seconds = min(limit, r.choice([0, 0.001, 0.03, 0.5, 2, 8, 25, 40])) if seconds is None else seconds
    v = signal(r, int(seconds * rate), rate, channels)
    clip = lambda x, m: max(-m - 1, min(m, int(x * m)))
    if kind == 8:
        body = bytes(clip(x, 127) + 128 for x in v)
    elif kind == 16:
        body = array("h", [clip(x, 32767) for x in v]).tobytes()
    elif kind == 24:
        body = b"".join(struct.pack("<i", clip(x, 0x7FFFFF))[:3] for x in v)
    elif kind == 32:
        body = array("i", [clip(x, 0x7FFFFFFF) for x in v]).tobytes()
    else:
        if r.random() < 0.3:
            for _ in range(10):
                if v:
                    v[r.randrange(len(v))] = r.choice([float("nan"), float("inf"), -float("inf"), 1e30, -0.0, 0.5 / 32767, 1.5 / 32767])
        body = array("f" if kind == "f32" else "d", v).tobytes()
    bits, tag = (int(str(kind).strip("f"))), BLOCK_TAGS[kind]
    align = channels * bits // 8
    fmt = struct.pack("<HHIIHH", tag, channels, rate, rate * align, align, bits)
    if r.random() < 0.2:
        fmt = struct.pack("<H", 0xFFFE) + fmt[2:] + struct.pack("<HHIH", 22, bits, 0, tag) + bytes(14)
    extra = b"LIST" + struct.pack("<I", 3) + b"abc\0" if r.random() < 0.2 else b""
    size = r.choice([len(body)] * 8 + [0, 0xFFFFFFFF, len(body) + 1000])
    tail = b"id3 " + struct.pack("<I", 4) + b"tail" if r.random() < 0.1 else b""
    data = b"RIFF" + struct.pack("<I", 36 + len(body)) + b"WAVEfmt " + struct.pack("<I", len(fmt)) + fmt + extra + b"data" + struct.pack("<I", size) + body + tail
    path.write_bytes(data)
    return path


def break_wav(r, src, dst):
    d = bytearray(src.read_bytes())
    for _ in range(r.randint(1, 3)):
        how = r.randrange(5)
        if how == 0:
            del d[r.randrange(len(d) + 1):]
        elif how == 1 and d:
            for _ in range(r.randint(1, 4)):
                d[r.randrange(min(len(d), 60))] = r.randrange(256)
        elif how == 2:
            i = r.randrange(min(len(d), 60) + 1)
            d[i:i] = r.randbytes(r.randint(1, 9))
        elif how == 3 and len(d) > 48:
            i = r.choice([4, 16, 20, 22, 24, 34, 40])
            d[i:i + 4] = struct.pack("<I", r.choice([0, 1, 2, 3, 16, 24, 40, 0xFFFE, 999, 1000, 768000, 768001, 0xFFFFFFFF, r.getrandbits(32)]))
        elif len(d) > 50:
            i = r.randrange(12, 50)
            del d[i:i + r.randint(1, 8)]
    dst.write_bytes(d)
    return dst


def effects(r, join=None):
    e = {"volume": r.choice(["none", "boost", "boost", "normalize", "gain"]), "level": r.choice([1, 2, 3, 4, 5, 0, 9])}
    if r.random() < 0.5: e["gain_db"] = r.choice([-30.0, 30.0, 0.0, 6.0, r.uniform(-30, 30), r.uniform(-60, 60)])
    if r.random() < 0.4: e.update(gate=True, gate_db=r.choice([-10.0, -20.0, -40.0]))
    if r.random() < 0.5: e["trim"] = r.choice(["ends", "pauses", "pauses"])
    if r.random() < 0.3: e["fade_in"] = r.choice([0.5, 1.0, 3.0, 100.0, r.uniform(0, 5), -1.0 if r.random() < 0.1 else 0.0])
    if r.random() < 0.3: e["fade_out"] = r.choice([0.5, 2.0, r.uniform(0, 5), 601.0 if r.random() < 0.1 else 0.0])
    if r.random() < 0.25: e["cut_start"] = r.choice([0.0, 1.0, r.uniform(0, 10), 1000.0 if r.random() < 0.2 else 0.1])
    if r.random() < 0.25: e["cut_end"] = r.choice([5.0, r.uniform(0, 30), 1000.0])
    if r.random() < 0.2: e["split_minutes"] = r.choice([0.5, 0.5, r.uniform(0.5, 1), 0.1 if r.random() < 0.2 else 0.6])
    if join if join is not None else r.random() < 0.1: e["join"] = True
    if r.random() < 0.5: e["channels"] = r.choice(["mono", "left", "right", "swap"])
    if r.random() < 0.5: e["output"] = r.choice(OUTPUTS)
    if r.random() < 0.2: e["quiet_db"] = r.choice([-90.0, -10.0, -38.0, r.uniform(-90, -10), -5.0 if r.random() < 0.2 else -50.0])
    return e


ODD = ["nan", "7ff0000000000000", "fff0000000000000"]


def pcm_job(r):
    f = r.choice(["gain"] * 4 + ["u8", "s24", "s32", "f32", "f64", "channel", "mono", "stereo", "two", "convert", "convert", "stats", "stats"])
    n = r.choice([0, 1, 2, 7, 160, 999])
    j = {"op": "pcm", "fn": f}
    if f in ("f32", "f64"):
        v = [r.choice([float("nan"), float("inf"), -float("inf"), 1.0, -1.0, 0.9999999, -0.0, (r.randrange(-32767, 32767) + 0.5) / 32767, r.uniform(-1.2, 1.2)]) for _ in range(n)]
        d = array("f" if f == "f32" else "d", v).tobytes() + bytes(r.randrange(4))
    elif f in ("gain", "stats"):
        amp = r.choice([0, 1, 5, 300, 12000, 32767])
        v = [r.randint(-amp, amp) for _ in range(n)]
        if v and r.random() < 0.2: v[0] = -32768
        peak = max(max(v), -min(v)) if v else 0
        if r.random() < 0.3: peak = r.choice([0, 1, 100, 32768, peak // 2])  # 途中から読んで、測った値と合わないとき
        d = array("h", v).tobytes()
        j.update(gain=r.choice([0, 4096, 4095, 4097, r.randint(0, 60 * 4096), r.randint(0, 9000)]), peak=peak)
    else:
        c = r.choice([1, 2, 2, 3, 5]) if f != "two" else r.choice([2, 3, 5])
        d = r.randbytes(n * c * 2 if f != "u8" else n)
        j.update(n=c, index=r.randrange(c) if c > 1 else 0, swap=r.random() < 0.5, mode=r.choice(["keep", "mono", "left", "right", "swap"]), target=r.choice([1, 2, 3]))
    return {**j, "data": d.hex()}


def plan_job(r):
    rate = r.choice([1000, 8000, 16000, 44100, 48000])
    n = r.choice([1, 2, 50, 700, 3000])
    peaks, squares, level = [], [], 0.0
    for _ in range(n):
        if r.random() < 0.03: level = r.choice([0, 1, 5, 40, 800, 6000, 32768])
        p = int(level * r.uniform(0.5, 1))
        peaks.append(p)
        squares.append(p * p * r.uniform(0.1, 0.6))
    e = effects(r)
    if r.random() < 0.03: e[r.choice(["fade_in", "fade_out"])] = "nan"
    if r.random() < 0.03: e[r.choice(["cut_start", "cut_end"])] = "7ff0000000000000"
    return {"op": "plan", "rate": rate, "peaks": peaks, "squares": squares, "frames": [boost.block_frames(rate)] * (n - 1) + [r.randint(1, 32)], "fx": e}


def text_job(r):
    k = r.randrange(5)
    if k == 0:
        e = effects(r)
        for key in ("gain_db", "gate_db", "fade_in", "fade_out", "cut_start", "cut_end", "split_minutes", "quiet_db"):
            if r.random() < 0.3: e[key] = r.choice([0.0, 0.5, -0.5, 1.5, 2.5, 0.05, 1e-5, 123456.7, 1e7, -0.04, r.uniform(-100, 700), r.choice(ODD)])
        return {"op": "text", "fx": e}
    if k == 1:
        piece = lambda: r.choice(["0", "12", "59.96", "1.5", "０９", "٣", "7.", ".5", "", " 3", "a", "1e3", "12" * 5, "9" * (400 if r.random() < 0.1 else 3), "²", "1.2.3", "-1"])
        t = r.choice([":", ":", "：", "分"]).join(piece() for _ in range(r.randint(1, 4)))
        return {"op": "time", "text": r.choice(["", " ", "\u3000", "\x1f"]) + t + r.choice(["", "\n", " "])}
    if k == 2:
        s = r.choice(["会議", "", "加工", "x_音量アップ"]) + r.choice(["_加工", "_音量アップ", "加工", "_加工_", ""]) + r.choice(["", "_1", "_02", "_123", "_1234", "_０３", "\n", "_12\n", "x"])
        return {"op": "format", "v": r.choice([0.0, 0.05, 4.95, 59.96, 3599.95, 3600.0, 0.25, 0.35, r.uniform(0, 1e5)]), "text": s, "rate": r.choice([8000, 44100, 11025, 22050, 48000, 96000, 1234567]), "n": r.randint(1, 7)}
    n = lambda: r.choice(["6", "-6.5", "＋3", "－3", "−3", "", " ", "abc", "1_0", "1__0", "_1", "1_", "nan", "inf", "-Infinity", "１２", ".5", "5.", ".", "1e2", "1e", "+", "0x10", " 7 ", "0.5", "600", "-20", "+-3", "1,5"])
    return {"op": "form", "form": {"volume": r.choice(["none", "boost", "gain", "gain"]), "level": r.randint(1, 5), "gain": n(), "gate": r.random() < 0.5, "gate_db": r.choice(fx.GATE_CHOICES)[1],
            "trim_on": r.random() < 0.5, "trim": r.choice(fx.TRIM_CHOICES)[1], "fade": r.random() < 0.4, "fade_in": n(), "fade_out": n(), "cut": r.random() < 0.3,
            "cut_start": r.choice(["", "1:00", "5", "x"]), "cut_end": r.choice(["", "2:00", "6", "0"]), "split": r.random() < 0.3, "split_minutes": n(), "join": r.random() < 0.3,
            "channels": r.choice(fx.CHANNEL_CHOICES)[1], "quiet": r.choice(["", "", " ", n()]), "format": r.choice(["same", "m4a", "mp3", "wav"])}}


def view(r):
    return {"a": r.choice([0.0, r.random()]), "b": r.choice([1.0, r.random()]), "w": r.choice([50, 333, 900]), "h": r.choice([60, 220, 301]), "scale": r.choice(["db", "amp"]),
            "x": r.uniform(0, 1), "y": r.uniform(0, 1), "factor": r.choice([2.0, 0.5, 0.8, 1.25]), "mouse": r.random() < 0.5, "amount": r.randint(-3, 3), "pages": r.random() < 0.5,
            "elapsed": r.uniform(0, 5), "length": r.choice([1.0, 10.0]), "message": r.choice(["", "", "⚠ 変"])}


def item_set(r, d, i):
    """1 件か、つなぐ何件か"""
    if r.random() < 0.7:
        return [make_wav(r, d / f"{i}.wav").name], None
    rate = r.choice([1000, 8000, 16000])
    n = r.randint(1, 3)
    return [make_wav(r, d / f"{i}_{k}.wav", rate if r.random() < 0.95 else None).name for k in range(n)], True


def build(r, count, base, work_a, work_b):
    out = []
    for _ in range(int(1500 * count)): out.append(pcm_job(r))
    for _ in range(int(900 * count)): out.append(text_job(r))
    for _ in range(int(400 * count)): out.append(plan_job(r))
    for _ in range(int(300 * count)):
        d = r.choice([b"RIFF\0\0\0\0WAVE", b"ID3\4", b"\0\0\0\x20ftypM4A ", b"\0\0\0\x20ftyp3gp4", bytes.fromhex("3026b2758e66"), b"fLaC", bytes([0xFF, r.randrange(256), 1]), b"\xff", b""])
        out.append({"op": "detect", "data": (d[:r.randint(0, 20)] if r.random() < 0.3 else d).hex()})
    out.append({"op": "math", "seed": r.getrandbits(60), "n": 200000})
    for i in range(int(900 * count)):
        p = make_wav(r, base / f"w{i}.wav")
        if r.random() < 0.6: p = break_wav(r, p, base / f"b{i}.wav")
        out.append({"op": "wav", "path": p.name, "chunk": r.choice([1 << 20, 1, 100, 4097]), "start": r.choice([0, 0, 1, 500, 10 ** 9, -5])})
    for i in range(int(600 * count)):
        items, join = item_set(r, base, f"p{i}")
        if r.random() < 0.1: items[0] = break_wav(r, base / items[0], base / f"pb{i}.wav").name
        out.append({"op": "process", "items": items, "fx": effects(r, join), "out": f"p{i}"})
    for i in range(int(250 * count)):
        out.append({"op": "preview", "items": [make_wav(r, base / f"v{i}.wav").name], "fx": effects(r), "out": f"v{i}"})
    for i in range(int(500 * count)):
        items, join = item_set(r, base, f"c{i}")
        out.append({"op": "wave", "items": items, "fx": effects(r, join), "views": [view(r) for _ in range(2)],
                    "clips": [{"at": r.uniform(-0.1, 1.1), "seconds": r.choice([0.01, 1.0, 10.0, 0.0]), "after": r.random() < 0.6} for _ in range(3)]})
    words = ["録音10", "録音2", "録音２", "会議_加工", "会議_音量アップ_02", "._a", ".~x.partial", "A", "a", "Straße", "メモ", "①会議"]
    for i in range(int(150 * count)):
        root = work_a / f"batch{i}"
        for sub in ["", "sub", "sub/深い", "PhotoCleaner_音声加工_x", "s10", "s9"][:r.randint(1, 6)]:
            (root / sub).mkdir(parents=True, exist_ok=True)
            for _ in range(r.randint(0, 3)):
                p = root / sub / (r.choice(words) + r.choice([".wav", ".WAV", ".wave", ".txt", ".mp3", ".m4a", ""]))
                if p.exists(): continue
                make_wav(r, p, r.choice([1000, 1000, 1000, 2000]), r.choice([1, 2]), r.choice([0, 0.5, 3, 12]))
                if r.random() < 0.25: break_wav(r, p, p)
        if r.random() < 0.03: (root / "②").mkdir(exist_ok=True)
        if os.name != "nt" and r.random() < 0.1: os.symlink(root / "nowhere", root / "link.wav")
        if r.random() < 0.05: (root / "out").write_bytes(b"x")
        shutil.copytree(root, work_b / f"batch{i}", symlinks=True)
        files = [str(p.relative_to(root)) for p in sorted(root.rglob("*")) if p.is_file()]
        out.append({"op": "batch", "root": f"batch{i}", "sources": r.choice([[""], [""], ["sub", ""], files[:4], ["無い.wav", ""]]) or [""], "recursive": r.random() < 0.8,
                    "fx": effects(r), "dest": r.choice(["", "out", "out/a"])})
    return out


def python_answer(a):
    j, base, work = a
    return json.loads(json.dumps(jobs.run(j, base, work)))


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    exe, count, seed = sys.argv[1], float(sys.argv[2]) if len(sys.argv) > 2 else 1.0, int(sys.argv[3]) if len(sys.argv) > 3 else 1
    top = Path(tempfile.mkdtemp(prefix="pc-audio-")).resolve()
    base, a, b = top / "in", top / "python", top / "rust"
    for d in (base, a, b): d.mkdir()
    todo = build(random.Random(seed), count, base, a, b)
    (top / "jobs.jsonl").write_text("".join(json.dumps(j) + "\n" for j in todo), encoding="utf-8")
    subprocess.run([exe, str(base), str(b), str(top / "jobs.jsonl"), str(top / "rust.jsonl")], check=True)
    rust = [json.loads(x) for x in (top / "rust.jsonl").read_text(encoding="utf-8").splitlines()]
    with multiprocessing.Pool() as pool:
        python = pool.map(python_answer, [(j, str(base), str(a / str(i) if j["op"] == "wave" else a)) for i, j in enumerate(todo)], chunksize=8)
    bad, table, errors = 0, {}, {}
    for j, p, q in zip(todo, python, rust):
        t = table.setdefault(j["op"], [0, 0])
        t[0] += 1
        if "err" in (p if isinstance(p, dict) else {}): errors[p["err"][0]] = errors.get(p["err"][0], 0) + 1
        if p != q:
            t[1] += 1
            bad += 1
            if bad <= 8:
                parts = [(n, x, y) for n, (x, y) in enumerate(zip(p, q)) if x != y] if isinstance(p, list) and isinstance(q, list) else [("", p, q)]
                print("違い:", str({k: v for k, v in j.items() if k not in ("data", "peaks", "squares", "frames")})[:600])
                for n, x, y in parts[:3]: print("  ", n, "\n   Python:", str(x)[:700], "\n   Rust  :", str(y)[:700])
    for op, (n, d) in table.items(): print(f"{op:8} {n:6,} 件  違い {d}")
    print("エラーになった件（Python 側の種類）:", errors)
    print(f"合計 {len(todo):,} 件・違い {bad} 件")
    if not bad: shutil.rmtree(top)
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
