"""Windows の音声機能（Media Foundation）・再生・C の数学関数：Python 版と Rust 版を突き合わせる（Windows の Actions で流す）。

  cargo build --release -p pc-audio --example audio_compare
  python compat/mf_compare.py [audio_compare.exe の場所]     （Python 3.12 以上）

合成した音だけを使う。
  1. WAV から M4A・MP3 を書く（Python で 2 回、Rust で 1 回）。ファイルのバイト（M4A の作成日時は除く）と、復号した音を比べる
  2. Python が書いた M4A・MP3・WAV と、壊したものを、両方で読む・頭出しする・加工する・試聴を作る・途中から再生する音を作る
違えば終了コード 1。音声の機能が動いていない（1 件も書けない）ときは 2。
"""
import array, json, math, os, random, shutil, subprocess, sys, tempfile
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent))
import audio_jobs as jobs
from core.audio import mf, wav

if sys.version_info < (3, 12): sys.exit("Python 3.12 以上で動かしてください（sum() の補正が違う）")
if not mf.is_available(): sys.exit("Windows で動かしてください")
if sys.argv[1:2] == ["--answer"]:  # 別のプロセスの Python（2 回目の答え）
    _, _, base_, work_, jobs_, out_ = sys.argv
    Path(out_).write_text("".join(json.dumps(jobs.run(json.loads(x), Path(base_), Path(work_))) + "\n" for x in Path(jobs_).read_text(encoding="utf-8").splitlines()), encoding="utf-8")
    sys.exit(0)
exe = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else "target/release/examples/audio_compare.exe")
top = Path(tempfile.mkdtemp(prefix="pc-mf-")).resolve()
base = top / "in"
base.mkdir()
r = random.Random(8)
KINDS = {"m4a": (44100, 48000), "mp3": (32000, 44100, 48000, 16000, 22050, 24000)}


def voice(name, rate, channels, seconds):
    """話す・黙るをくり返す音の WAV"""
    v = array.array("h")
    for i in range(int(rate * seconds)):
        t = i / rate
        for c in range(channels):
            v.append(max(-32768, min(32767, int(r.gauss(0, 25) + (4000 * (0.3 if int(t / 3) % 2 else 1) * math.sin(6.2832 * (180 + 90 * c) * t) if t % 2.5 < 1.6 else 0)))))
    w = wav.WavWriter(base / name, rate, channels)
    w.write(v.tobytes())
    w.close()
    return name


def python(todo, folder):
    work = top / folder
    work.mkdir()
    return [json.loads(json.dumps(jobs.run(j, base, work))) for j in todo]


def rust(todo, folder, tool=None):
    work = top / folder
    work.mkdir()
    (top / f"{folder}.jobs").write_text("".join(json.dumps(j) + "\n" for j in todo), encoding="utf-8")
    subprocess.run([*(tool or [exe]), str(base), str(work), str(top / f"{folder}.jobs"), str(top / f"{folder}.out")], check=True)
    return [json.loads(x) for x in (top / f"{folder}.out").read_text(encoding="utf-8").splitlines()]


def name_of(j):
    e = " ".join(f"{k}={v}" for k, v in j.get("fx", {}).items())
    what = j.get("path") or ",".join(j.get("items", [])) or j.get("out", "")
    return f"{what} {j.get('kind', '')} {j.get('rate', '') or ''} {'' if j.get('start') is None else '頭出し ' + str(j['start'])} {e}".strip()


def without_bytes(j, a):
    """ファイルのバイトのハッシュだけを除いた答え"""
    if j["op"] == "mfwrite" and isinstance(a, list): return a[1:]
    if j["op"] == "process" and isinstance(a, list) and isinstance(a[0], list): return [[o[:-1] for o in a[0]], *a[1:]]
    return a


bad, table = 0, {}
def row(group, name, same, note=""):
    global bad
    t = table.setdefault(group, [0, 0, 0])
    t[0] += 1
    t[1] += not same
    t[2] += bool(note)
    if not same:
        bad += 1
        print("違い:", group, name, note)


def show(p, q):
    if bad <= 12: print("   Python:", str(p)[:700], "\n   Rust  :", str(q)[:700])


# ---------------------------------------------------------------- 1. 書く
print("音を作っています…", flush=True)
sources = [voice(f"s{rate}_{n}.wav", rate, n, 7) for rate in (8000, 11025, 16000, 22050, 44100, 48000) for n in (1, 2)]
write = []
for kind, rates in KINDS.items():
    for rate in rates + (8000, 96000):  # 後ろの 2 つは、書けない周波数のエラー
        for n in (1, 2, 3):
            data = array.array("h", [max(-32768, min(32767, int(r.gauss(0, 300) + 6000 * math.sin(i / 20)))) for i in range(rate // 2 * n)]).tobytes().hex()
            write.append({"op": "mfwrite", "out": f"w{kind}{rate}_{n}.{kind}", "kind": kind, "rate": rate, "n": n, "chunk": r.choice([2 * n * 500, 2 * n * 24000, 2 * n * 7]), "data": data})
write += [{"op": "mfwrite", "out": "無いフォルダ/a.m4a", "kind": "m4a", "rate": 48000, "n": 1, "chunk": 100, "data": "00" * 200},
          {"op": "mfwrite", "out": "空.m4a", "kind": "m4a", "rate": 48000, "n": 1, "chunk": 100, "data": ""},
          {"op": "mfwrite", "out": "空.mp3", "kind": "mp3", "rate": 48000, "n": 1, "chunk": 100, "data": ""}]
FX = [{"volume": "none"}, {}, {"volume": "normalize", "channels": "mono"}, {"trim": "pauses", "gate": True, "fade_in": 1.0, "fade_out": 0.5},
      {"volume": "gain", "gain_db": 9.0, "cut_start": 1.3, "cut_end": 5.2, "channels": "swap"}]
for i, (s, kind) in enumerate((s, k) for s in sources for k in KINDS):
    for e in (FX[0], FX[1 + i % 4]):
        write.append({"op": "process", "items": [s], "fx": {**e, "output": kind}, "out": f"p{len(write)}"})
long = voice("長い.wav", 16000, 1, 65)
for kind in KINDS:
    write.append({"op": "process", "items": [long], "fx": {"split_minutes": 0.5, "output": kind}, "out": f"split_{kind}"})
    write.append({"op": "process", "items": ["s44100_1.wav", "s44100_2.wav"], "fx": {"join": True, "output": kind}, "out": f"join_{kind}"})
print("Python で書いています…", flush=True)
p1, p2 = python(write, "py1"), rust(write, "py2", [sys.executable, __file__, "--answer"])
print("Rust で書いています…", flush=True)
q1 = rust(write, "rs")
made, unstable = [], 0


def boxes(d, at=0, stop=None, up=""):
    stop = len(d) if stop is None else stop
    while at + 8 <= stop:
        size, kind = int.from_bytes(d[at:at + 4], "big"), d[at + 4:at + 8].decode("latin1")
        end = stop if size < 8 else min(stop, at + size)
        yield up + kind, at, end
        if kind in ("moov", "trak", "mdia", "minf", "stbl", "udta"): yield from boxes(d, at + 8, end, up + kind + "/")
        at = end


def explain(name):
    """M4A の、どの部分のバイトが違うか"""
    d = {k: (top / k / name).read_bytes() for k in ("py1", "py2", "rs")}
    print("   長さ", {k: len(v) for k, v in d.items()})
    for other in ("py2", "rs"):
        x, y = d["py1"], d[other]
        diff = [i for i, (m, n) in enumerate(zip(x, y)) if m != n]
        where = {}
        for i in diff:
            box = [b for b in boxes(x) if b[1] <= i < b[2]][-1]
            where.setdefault(box[0], []).append((i - box[1], x[i], y[i]))
        print(f"   py1 と {other}: 違うバイト {len(diff)}", {k: (len(v), v[:24]) for k, v in where.items()})


explained = 0


def pcm_of(path):
    return jobs.run({"op": "mfread", "path": path}, top, top)


for j, a, a2, b in zip(write, p1, p2, q1):
    note = ""
    same = a == b
    if not same and without_bytes(j, a) == without_bytes(j, b) and a != a2:  # Python どうしでもバイトが変わる
        same, note, unstable = True, "Python を 2 回流してもバイトが変わる（復号した音で比べる）", unstable + 1
    row("書き出し", name_of(j), same, note)
    if not same: show(a, b)
    if a != b and j["op"] == "mfwrite" and j["kind"] == "m4a" and explained < 3 and isinstance(a, list): explained += 1; explain(j["out"])
for p in sorted((top / "py1").rglob("*")):
    if p.suffix not in (".m4a", ".mp3"): continue
    rel = p.relative_to(top / "py1")
    if not (top / "rs" / rel).exists():
        row("書いたファイルの復号", str(rel), False, "Rust の側に無い")
        continue
    a, b = pcm_of(Path("py1") / rel), pcm_of(Path("rs") / rel)
    row("書いたファイルの復号", str(rel), a == b)
    if a != b: show(a, b)
    if isinstance(a, list): made.append(rel)
if not made or not {".m4a", ".mp3"} <= {m.suffix for m in made}:
    print("M4A・MP3 を 1 件も書けませんでした。比べられていません（Windows Server は Install-WindowsFeature Server-Media-Foundation が要ります）", p1[0])
    sys.exit(2)

# ---------------------------------------------------------------- 2. 読む・加工する
names = []
for i, rel in enumerate(made):
    names.append(f"m{i}{rel.suffix}")
    shutil.copy(top / "py1" / rel, base / names[-1])
for i, n in enumerate(r.sample(names, 24)):  # 途中で切れた・中が壊れた
    d = bytearray((base / n).read_bytes())
    if i % 2: del d[r.randrange(len(d)):]
    else:
        for _ in range(20): d[r.randrange(len(d))] = r.randrange(256)
    (base / f"x{i}{Path(n).suffix}").write_bytes(d)
broken = sorted(p.name for p in base.glob("x*"))
(base / "偽物.mp3").write_bytes(b"ID3\4" + bytes(3000))
(base / "偽物.m4a").write_bytes(b"\0\0\0\x20ftypM4A " + bytes(3000))
(base / "空.mp3").write_bytes(b"")
read = [{"op": "mfread", "path": n} for n in names + broken + sources + ["偽物.mp3", "偽物.m4a", "空.mp3", "無い.m4a"]]
for n in names + sources[:4]:
    read += [{"op": "mfread", "path": n, "start": s} for s in (0.0, r.uniform(0, 1), r.uniform(1, 7), 1000.0)]
    read.append({"op": "mfread", "path": n, "rate": r.choice([8000, 16000, 44100, 48000])})
for i, n in enumerate(names + broken + ["偽物.mp3", "偽物.m4a", "空.mp3"]):
    for e in (FX[0], FX[1 + i % 4]):
        read.append({"op": "process", "items": [n], "fx": {**e, "output": "wav"}, "out": f"a{len(read)}"})
    read.append({"op": "preview", "items": [n], "fx": FX[1 + i % 4], "out": f"v{i}"})
    if not n.startswith("x"):
        read.append({"op": "wave", "items": [n], "fx": FX[i % 5], "clips": [{"at": r.random(), "seconds": 1.5, "after": k == 1} for k in range(3)]})
for i in range(20):  # 種類の違うものをつなぐ（周波数をそろえるのも Windows の機能）
    items = r.sample(names + sources, r.randint(2, 4))
    read.append({"op": "process", "items": items, "fx": {"join": True, "volume": "none", "output": "wav"}, "out": f"j{i}"})
    read.append({"op": "wave", "items": items, "fx": {"join": True}, "clips": [{"at": r.random(), "seconds": 2.0, "after": False}]})
read += [{"op": "play", "path": "s8000_1.wav"}, {"op": "play", "path": "無い.wav"}] + [{"op": "math", "seed": r.getrandbits(60), "n": 1_000_000} for _ in range(3)]
print("Python で読んでいます…", flush=True)
p = python(read, "py3")
print("Rust で読んでいます…", flush=True)
q = rust(read, "rs3")
LABEL = {"mfread": "読み込み・頭出し", "process": "加工して WAV へ", "preview": "試しに聴く", "wave": "波形・途中からの再生", "play": "再生と停止", "math": "log10・pow"}
for j, a, b in zip(read, p, q):
    row(LABEL[j["op"]], name_of(j), a == b)
    if a != b: show(a, b)

print(f"\n{'':24}{'件数':>6}{'違い':>6}")
for k, (n, d, note) in table.items(): print(f"{k:24}{n:>6}{d:>6}" + (f"  うち {note} 件は、Python どうしでもバイトが違うので復号した音で比べた" if note else ""))
failed = [a for a in p1 + p if isinstance(a, dict) or (isinstance(a, list) and a and isinstance(a[0], str) and a[0].endswith("Error"))]
print(f"エラーになった件（文も比べた）{len(failed)} 件")
print("再生:", p[[j["op"] for j in read].index("play")])
print(f"合計 {sum(t[0] for t in table.values()):,} 件・違い {bad} 件")
if not bad: shutil.rmtree(top, ignore_errors=True)
sys.exit(1 if bad else 0)
