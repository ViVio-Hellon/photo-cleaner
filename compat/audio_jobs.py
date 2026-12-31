"""音声：指示（JSON）を 1 つ、いまの Python で実行して答え（JSON）を返す。crates/audio/tests/common/mod.rs と同じ形にする。"""
import hashlib, logging, struct, sys, time, types
from array import array
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from core.audio import batch, boost, effects as fx, mf, pcm, wav, waveform as wf
import gui.waveform_window as ww
import gui.audio_window as aw

logging.disable(logging.CRITICAL)


def bits(v):
    return None if v is None else "nan" if v != v else struct.pack(">d", v).hex()


def num(v):
    return v if v is None or isinstance(v, (int, float)) else float("nan") if v == "nan" else struct.unpack(">d", bytes.fromhex(v))[0]


def sha(data):
    return hashlib.sha256(data).hexdigest()


def ints(v):
    return sha(array("q", v).tobytes())


def floats(v):
    return "f:" + sha(b"".join(b"\0\0\0\0\0\0\xf8\x7f" if x != x else struct.pack("<d", x) for x in v))


def hide_dates(d, at, stop):
    """M4A の入れ物に入っている作成日時を 0 にする"""
    while at + 8 <= stop:
        size, kind, body = struct.unpack(">I", d[at:at + 4])[0], bytes(d[at + 4:at + 8]), at + 8
        end = stop if size < 8 else min(stop, at + size)
        if kind in (b"moov", b"trak", b"mdia"):
            hide_dates(d, body, end)
        elif kind in (b"mvhd", b"tkhd", b"mdhd") and end > body + 20:
            n = 16 if d[body] == 1 else 8
            d[body + 4:body + 4 + n] = bytes(n)
        at = end


def file_sha(p):
    d = bytearray(Path(p).read_bytes())
    if Path(p).suffix == ".m4a":
        hide_dates(d, 0, len(d))
    return sha(d)


def effects(j):
    f = dict(j.get("fx") or {})
    for k in ("gain_db", "gate_db", "fade_in", "fade_out", "cut_start", "cut_end", "split_minutes", "quiet_db"):
        if k in f:
            f[k] = num(f[k])
            if isinstance(f[k], int):
                f[k] = float(f[k])
    return fx.Effects(**f)


def run(j, base, work):
    try:
        return answer(j, Path(base), Path(work))
    except Exception as e:
        return {"err": [type(e).__name__, str(e).replace(str(base), "<BASE>").replace(str(work), "<WORK>")]}


def outputs(items, work):
    def rel(p):
        try:
            return p.relative_to(work).as_posix()
        except ValueError:
            return p.as_posix()
    return [[rel(o.output), o.kind, bits(o.seconds), bits(o.before_db), bits(o.after_db), bits(o.peak_db), bits(o.gain_db), o.effects, o.part,
             o.notes, [s.name for s in o.sources], file_sha(o.output)] for o in items]


def names(d):
    return sorted(p.name for p in d.iterdir()) if d.is_dir() else []


def plan_json(p):
    return [sha(bytes(p.keep)), ints(p.gains), floats(p.gains_db), bits(p.noise_db), bits(p.speech_db), sha(bytes(p.active)), p.segment_frames,
            p.notes, bits(p.quiet_db), bits(p.typical_gain_db()), p.kept_blocks]


class Var:
    def __init__(self, v=None): self.v = v
    def get(self): return self.v
    def set(self, v): self.v = v


class Canvas:
    """描いたものを覚えるだけの画面"""
    def __init__(self, w, h): self.w, self.h, self.log = w, h, []
    def winfo_width(self): return self.w + 2
    def winfo_height(self): return self.h + 2 + ww.RULER
    def delete(self, tag): self.log = []
    def create_line(self, *a, **k): self.log.append(("line", a, k))
    def create_text(self, *a, **k): self.log.append(("text", a, k))
    def create_rectangle(self, *a, **k): self.log.append(("rect", a, k))
    def lines(self, color): return [a for kind, a, k in self.log if kind == "line" and k.get("fill") == color]
    def texts(self, color): return [k["text"] for kind, a, k in self.log if kind == "text" and k.get("fill") == color]


class Window:
    """画面を出さずに、波形の窓の関数だけを呼ぶ"""
    def __getattr__(self, name):
        return types.MethodType(getattr(ww.WaveformWindow, name), self)
    def redraw(self): pass


def answer(j, base, work):
    op = j["op"]
    data = bytes.fromhex(j.get("data", ""))
    steps = []
    step = lambda part, text: steps.append(bits(part) + text + "\n")
    items = [boost.probe(base / p) for p in j.get("items", [])]
    if op == "pcm":
        n, f = j.get("n"), j["fn"]
        if f == "stats":
            p, s = pcm.block_stats(data)
            return [p, bits(s)]
        return {"gain": lambda: pcm.apply_gain(data, j["gain"], j["peak"]), "u8": lambda: pcm.from_u8(data), "s24": lambda: pcm.from_s24(data),
                "s32": lambda: pcm.from_s32(data), "f32": lambda: pcm.from_float(data, 4), "f64": lambda: pcm.from_float(data, 8),
                "channel": lambda: pcm.channel(data, n, j["index"]), "mono": lambda: pcm.mix_mono(data, n), "stereo": lambda: pcm.to_stereo(data),
                "two": lambda: pcm.first_two(data, n, j["swap"]), "convert": lambda: fx.convert(data, n, j["mode"], j["target"])}[f]().hex()
    if op == "math":
        import math
        a, b, x = [], [], j["seed"]
        for _ in range(j["n"]):
            x = (x * 6364136223846793005 + 1442695040888963407) & 0xFFFFFFFFFFFFFFFF
            u = (x >> 11) / (1 << 53)
            a.append(math.log10(u * (1.0 if x & 1 == 0 else 40000.0) + 1e-12))
            b.append(10 ** ((u * 240.0 - 120.0) / 20))
            b.append((float(x >> 40) / 4096.0) ** 2)
        return [floats(a), floats(b)]
    if op == "mfread":
        with mf.Reader(base / j["path"], j.get("rate")) as f:
            head = [f.rate, f.channels, bits(f.seconds)]
            if j.get("start") is not None:
                f.seek(j["start"])
            parts = list(f.chunks(j.get("start")))
        out = b"".join(parts)
        return [head, len(out), len(parts), ints([len(p) for p in parts]), sha(out)]
    if op == "mfwrite":
        p = work / j["out"]
        f = mf.Writer(p, j["kind"], j["rate"], j["n"])
        for i in range(0, len(data), j["chunk"]):
            f.write(data[i:i + j["chunk"]])
        f.close()
        return [file_sha(p), bits(mf.probe_seconds(p))]
    if op == "play":
        import winsound
        try:
            winsound.PlaySound(str(base / j["path"]), winsound.SND_FILENAME | winsound.SND_ASYNC)
        finally:
            winsound.PlaySound(None, 0)
        return "ok"
    if op == "detect":
        return boost.detect(data)
    if op == "wav":
        i = wav.probe(base / j["path"])
        out = b"".join(wav.read_chunks(base / j["path"], i, j["chunk"], j["start"]))
        return [i.rate, i.channels, i.bits, i.is_float, i.data_offset, i.data_size, bits(i.seconds), len(out), sha(out)]
    if op == "text":
        e = effects(j)
        out = [e.suffix(), e.is_boost_only(), e.describe()]
        e.validate()
        return out + [e.for_preview().describe()]
    if op == "time":
        t = fx.parse_time(j["text"])
        # 無限大（400 桁の数字など）のとき、format_time は Python では OverflowError。Rust の公開関数は "" を返す
        return None if t is None else [bits(t), "" if t == float("inf") else fx.format_time(t)]
    if op == "format":
        v, n = num(j["v"]), j["n"]
        ch = {1: "モノラル", 2: "ステレオ"}.get(n, f"{n}ch")
        return [fx.format_time(v), aw._clock(v), fx.is_output_name(j["text"]), f"{j['rate'] / 1000:g} kHz・{ch}"]
    if op == "form":
        f = j["form"]
        w = types.SimpleNamespace(var_volume=Var(f["volume"]), var_level=Var(f["level"]), var_gain=Var(f["gain"]), var_gate=Var(f["gate"]),
            var_gate_db=Var(f["gate_db"]), var_trim_on=Var(f["trim_on"]), var_trim=Var(f["trim"]), var_fade=Var(f["fade"]), var_fade_in=Var(f["fade_in"]),
            var_fade_out=Var(f["fade_out"]), var_cut=Var(f["cut"]), var_cut_start=Var(f["cut_start"]), var_cut_end=Var(f["cut_end"]), var_split=Var(f["split"]),
            var_split_minutes=Var(f["split_minutes"]), var_join=Var(f["join"]), var_channels=Var(f["channels"]), var_quiet=Var(f["quiet"]), var_format=Var(f["format"]))
        e = aw.AudioWindow._effects(w)
        return [e.volume, e.level, bits(e.gain_db), e.gate, bits(e.gate_db), e.trim, bits(e.fade_in), bits(e.fade_out), bits(e.cut_start), bits(e.cut_end),
                bits(e.split_minutes), e.join, e.channels, e.output, bits(e.quiet_db), e.describe()]
    if op == "plan":
        return plan_json(fx.make_plan(array("l", j["peaks"]), array("d", map(num, j["squares"])), array("l", j["frames"]), j["rate"], effects(j)))
    if op == "process":
        out = work / j["out"]
        try:
            r = fx.process(items, out, effects(j), None, step)
        except Exception as e:
            return [type(e).__name__, str(e), names(out)]
        return [outputs(r, work), sha("".join(steps).encode()), names(out)]
    if op == "preview":
        out = work / j["out"]
        out.mkdir(parents=True, exist_ok=True)
        p = fx.make_preview(items[0], effects(j), out, None, step)
        return [bits(p.start), bits(p.seconds), bits(p.before_db), bits(p.after_db), file_sha(p.original), file_sha(p.processed), sha("".join(steps).encode())]
    if op == "wave":
        return wave(j, items, work)
    if op == "batch":
        return run_batch(j, work)
    raise KeyError(op)


def wave(j, items, work):
    work.mkdir(parents=True, exist_ok=True)
    e = effects(j)
    s, kind, rates, notes = fx.measure(items, e, share=1.0)
    plan = fx.make_plan(s.peaks, s.squares, s.frames, s.rate, e)
    w = wf.build(s, plan)
    n = w.blocks
    out = [[kind, notes, s.starts, s.total_frames, ints(s.peaks), floats(s.squares), bits(s.block_seconds)], plan_json(plan),
           [ints(w.keep_prefix), ints(w.after_index), ints(w.after_peaks), floats(w.after_squares), floats(w.gains_db), w.segment_blocks, bits(w.quiet_db), bits(w.noise_db)]]
    for q in j.get("views", []):
        at = lambda k: min(int(q[k] * n), n)
        width, h, scale = q["w"], q["h"], q["scale"]
        a, b = min(at("a"), at("b")), max(at("a"), at("b"))
        v = (a, min(max(b, a + 1), n))
        x, y = q["x"] * float(width), q["y"] * float(h)
        half = h / 2 - 2
        g = Window()
        g.__dict__.update(before=Canvas(width, h), after_canvas=Canvas(width, h), wave=w, stats=s, plan=plan, effects=e, view=v, selection=None, drag_quiet=None,
                          drag_mode="", cursor=None, var_scale=Var(scale), var_gain=Var(True), var_hover=Var(), var_info=Var(), message=q["message"], playing=None,
                          stats_key=1, items=items, rates=rates, cancel=None)
        ev = types.SimpleNamespace(x=x, y=y)
        g._draw_before(), g._draw_after()
        bc, ac = g.before, g.after_canvas
        runs = [[r[0], r[2]] for k, r, o in bc.log if k == "rect" and o.get("fill") == ww.REMOVED]
        curves = [floats(p) for p in bc.lines(ww.GAIN)]
        cuts = [[bits(p[0]), t] for p, t in zip(bc.lines("#b03030"), [t for t in bc.texts("#b03030") if t != "削る"])]
        splits = [[bits(p[0]), t] for p, t in zip(ac.lines(ww.SPLIT), ac.texts(ww.SPLIT))]
        c = Canvas(width, h)
        g._ruler(c, v[0] * w.block_seconds, (v[1] - v[0]) * w.block_seconds)
        ruler = [[bits(p[0]), t] for p, t in zip(c.lines("#888888"), c.texts("#555555"))]
        c = Canvas(width, h)
        g._hline(c, w.quiet_db, "x", "")
        hline = floats([p[1] for p in c.lines("x")])
        cp, cs = wf.columns(w.peaks, w.squares, v[0], v[1], width)
        ap, asq = wf.columns(w.after_peaks, w.after_squares, *w.after_range(*v), width)
        bars = floats([t for p, sq in zip(cp, cs) for t in (wf.height(wf.peak_db(p), scale) * half, wf.height(wf.square_db(sq), scale) * half)])

        def moved(f):
            g.view = v
            f()
            r, g.view = list(g.view), v
            return r
        zoom = moved(lambda: g._zoom(q["factor"], int(x) if q["mouse"] else None))
        to = moved(lambda: g._on_scroll("moveto", repr(q["x"])))
        by = moved(lambda: g._on_scroll("scroll", str(q["amount"]), "pages" if q["pages"] else "units"))
        g._draw_before = lambda: None
        g._on_press(ev)
        grabs = g.drag_mode == "quiet"
        g.drag_mode = "quiet"
        g._on_drag(ev)
        drag, g.drag_quiet, g.drag_mode = bits(g.drag_quiet), None, ""
        g._on_motion(ev)
        hover = g.var_hover.get()
        g.wave = None
        g._on_motion(ev)
        hover0 = g.var_hover.get()
        g.wave, g.cursor = w, None
        g._on_after_click(ev)
        click = None if g.cursor is None else [g.cursor, g.var_hover.get()]
        out.append([ints(cp), floats(cs), ints(ap), floats(asq), bars, ruler, hline, runs, curves, cuts, splits, zoom, to, by, grabs, drag, hover, hover0, click])
        g._show_info(plan, e)
        g.cursor = g._block_at(x)
        try:
            start = g._start_block("after")
        except ValueError as exc:
            start = str(exc)

        def position(kind, k):
            if isinstance(k, str):
                return None
            g.playing = (kind, k, 0.0, q["length"])
            real, ww.time = ww.time, types.SimpleNamespace(monotonic=lambda: q["elapsed"])
            try:
                return g._play_position()
            finally:
                ww.time, g.playing = real, None
        pos, before = position("after", start), position("before", v[0])

        def playhead(p, cursor):
            g._play_position, g.cursor = (lambda: p), cursor
            g._draw_playhead()
            r = [bits(l[0][0]) if (l := cv.lines(ww.CURSOR)) else None for cv in (g.before, g.after_canvas)]
            del g._play_position
            return r
        t = lambda k: fx.format_time(k * w.block_seconds)
        out.append([g.var_info.get(), start, pos and list(pos), before and list(before), playhead(pos, None), playhead(before, None), playhead(None, v[0]),
                    f"選んだ範囲：{t(v[0])} 〜 {t(v[1])}（{t(v[1] - v[0])}）"])
    for c in j.get("clips", []):
        k = int(c["at"] * n)
        def one(f):
            try:
                return f()
            except Exception as exc:
                return [type(exc).__name__, str(exc)]
        def clip():
            d = fx.render_clip(items, rates, s, plan, e.channels, k, c["seconds"], c["after"])
            return [len(d), sha(d)]
        def prepare():
            g = Window()
            g.__dict__.update(stats=s, plan=plan, wave=w, cursor=max(0, k), view=(0, n), effects=e, items=items, rates=rates, cancel=None, clip_path=work / "clip.wav")
            g._length = lambda: c["seconds"]
            p, start, length = g.prepare_clip("after" if c["after"] else "before")
            return [start, bits(length), file_sha(p)]
        out += [one(clip), one(prepare)]
    return out


def run_batch(j, work):
    root = work / j["root"]
    clean = lambda s: str(s).replace(str(root), "<ROOT>").replace(repr(str(root)).strip("'"), "<ROOT>").replace("\\\\", "/").replace("\\", "/")
    c = batch.collect_audio([root / s if s else root for s in j["sources"]], j["recursive"])
    issue = lambda i: [clean(i.path), i.stage, clean(i.message), i.level, i.code, [clean(x) for x in i.whys], clean(i.exception), i.symptom]
    out = [[[[clean(i.path), clean(i.root), "" if str(i.relative_folder()) == "." else i.relative_folder().as_posix(), i.info.format, i.info.format_name, i.info.rate,
              i.info.channels, bits(i.info.seconds)] for i in c.items], [issue(i) for i in c.issues], c.folders, c.skipped, bits(float(c.seconds))]]
    progress = []
    r = batch.process_many(c.items, effects(j), root / j["dest"] if j["dest"] else None, None,
                           lambda stage, now, total, text: progress.append(f"{stage}{bits(now)}{total}{text}"), root / "reports", "RUN")
    out.append([outputs(r.results, root), [issue(i) for i in r.issues], r.total, r.jobs, r.cancelled, r.error_count, r.done_jobs, sha("\n".join(progress).encode())])
    for p in (r.report_path, r.why_sheet_path):
        if p is None:
            out.append(None)
            continue
        t = clean(p.read_bytes().decode("utf-8"))
        for i in c.issues + r.issues:
            if i.event_id:
                t = t.replace(i.event_id, "<ID>").replace(i.time, "<TIME>")
        out.append(t)
    return out
