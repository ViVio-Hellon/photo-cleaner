"""土台の見本：いまの Python の答えを JSON に固める（crates/base/tests/golden/base.json）。"""
import json, random, sys, os, math
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from datetime import date, datetime
from pathlib import Path
from utils import event_rules as r, log_names as n, file_utils as fu
from core import diagnostics as d
from core import errors as ce
from core.audio import errors as ae
from core.imaging import errors as ie
import csv, io
rng = random.Random(7)
out = {}
vals = [0.0, 1.0, -2.5, 1e15, 1e16, 1.5e-5, 0.0001, 123456.789, 1/3, 1e-7, 1e22, 1024.0] + [rng.uniform(-1e6, 1e6) for _ in range(50)] + [rng.random()*10**rng.randint(-9, 20) for _ in range(50)]
out["floats"] = [[v, repr(v), f"{v:,.1f}", f"{v:,.0f}", f"{v:g}", f"{v:.1f}"] for v in vals]
words = ["", "印刷", "a,b", 'c"d', "改行\nあり", "E:\\写真\\IMG 1.jpg", "[E101] ファイルが他のアプリで使用中です", "x" * 450, "\t", "'q'"]
recs = []
for i in range(60):
    at = datetime(2026, 10, 1 + i % 3, 9 + i % 3, (i * 7) % 60, i % 60, 123000 * (i % 8))
    f = {k: rng.choice(words) for k in ("terminal", "user", "screen", "label", "message", "code", "title", "stage", "path", "cause", "where", "run_id", "remedy", "logger", "version", "trace", "count")}
    f["terminal"] = rng.choice(["PC1", "PC2", ""]); f["code"] = rng.choice(["", "E101", "E999"]); f["whys"] = rng.choice([[], ["なぜA"], ["1", "2", "3", "4", "5", "6"], "文字だけ"])
    recs.append(r.make(rng.choice(["error", "warn", "op", "info", "?"]), at=at, id=f"E{at:%m%d-%H%M}-{i:03d}", **f))
notes = {recs[0]["id"]: {**r.clean_analysis({"whys": ["a", " b ", "y" * 500], "measure": "直す", "status": "done", "by": "山" * 50}), "at": "2026-10-02T00:00:00"},
         recs[1]["id"]: r.clean_analysis({"status": "変"})}
buf = io.StringIO(); w = csv.writer(buf, lineterminator="\r\n"); w.writerow(r.CSV_HEADER)
for x in recs: w.writerow(r.csv_row(x, notes.get(x["id"])))
out["records"] = recs; out["notes"] = notes; out["csv"] = buf.getvalue()
out["steps"] = [r.step_text(x) for x in recs]
out["headlines"] = [r.headline(x) for x in recs]
out["hints"] = [r.why_hints(x) for x in recs]
out["details"] = [r.detail_lines(x) for x in recs]
out["timelines"] = [[y["id"] for y in r.timeline(recs, x)] for x in recs]
out["selects"] = [[s, t, q, [x["id"] for x in r.select(recs, scope=s, terminal=t, text=q, limit=20)]] for s in ("errors", "problems", "all") for t in ("", "PC1") for q in ("", "印刷", "e101")]
out["dumps"] = [json.dumps(x, ensure_ascii=False) for x in recs]
out["safe"] = [[x, r.safe_name(x)] for x in ["PC 1", "a/b:c", "", "__x__", "日本 語", "NLM-NGY-240638"]]
files = [f"{p}{m}{s}" for p in ("photocleaner_", "photo_cleaner_", "", "nippou_") for m in ("PC1_20261019", "記録_PC1_20261019", "20261019_PC1", "20261019", "処理結果_20261019_153025_PC1", "処理結果_20261019_153025_PC1_2", "処理結果_20261019_153025_PC1_A", "変換結果_20261019_153025", "出来事_2026-10-19_PC1", "出来事_2026-13-19_PC1", "なぜなぜ_PC1") for s in (".log", ".jsonl", ".csv")]
out["names"] = [[f, n.is_own_file(f, "PC1"), n.is_own_legacy_file(f, "PC1", False), n.is_own_legacy_file(f, "PC1", True),
                 str(n.event_file_day(f) or ""), str(n.event_file_day(f, True) or "")] for f in files]
errs = {"PhotoCleaner": ce.PhotoCleanerError, "Unsupported": ce.UnsupportedFormatError, "Corrupt": ce.CorruptImageError, "MetadataWrite": ce.MetadataWriteError,
        "Verification": ce.VerificationError, "FileChanged": ce.FileChangedError, "Conversion": ie.ConversionError, "CodecUnavailable": ie.CodecUnavailableError,
        "ImageDecode": ie.DecodeError, "ImageTooLarge": ie.ImageTooLargeError, "Audio": ae.AudioError, "AudioCodecUnavailable": ae.AudioCodecUnavailableError,
        "AudioDecode": ae.AudioDecodeError, "AudioEncode": ae.AudioEncodeError, "Memory": MemoryError, "Value": ValueError}
def info(e):
    x = d.diagnose(e); return [x.code, x.title, x.message, x.whys, x.remedy, x.exception, x.technical["type"], x.technical["chain"]]
out["errors"] = [[k, info(c("だめ"))] for k, c in errs.items()]
out["oserrors"] = [[no, info(OSError(no, "strerror", "C:\\a'b.jpg"))] for no in (1, 2, 5, 13, 17, 18, 20, 28)]
def chained():
    try:
        try: raise OSError(28, "full", "x")
        except OSError as e: raise ie.ConversionError("書けない") from e
    except Exception as e: return info(e)
out["chained"] = chained()
out["catalog"] = {k: [t, c, m] for k, (t, c, m) in d.CATALOG.items()}
out["sizes"] = [[v, fu.format_size(v)] for v in (0, 1, 1023, 1024, 1536, 10**6, 5*10**9, 3*10**13)]
json.dump(out, open("crates/base/tests/golden/base.json", "w", encoding="utf-8"), ensure_ascii=False, indent=0)
