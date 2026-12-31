"""音声の見本：いまの Python の答えを crates/audio/tests/golden/ に固める（Linux の python3.12 で動かす）。"""
import json, random, shutil, sys, tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import audio_compare as ac
import audio_jobs as jobs

ac.OUTPUTS = ["same", "wav"]  # M4A・MP3 は環境で変わるので、見本に入れない
ROOT = Path(__file__).resolve().parent.parent / "crates" / "audio" / "tests" / "golden"
QUOTA = {"pcm": 60, "form": 60, "text": 40, "time": 40, "format": 30, "plan": 30, "detect": 15, "math": 1, "wav": 40, "process": 40, "preview": 10, "wave": 25, "batch": 12}


def main():
    top = Path(tempfile.mkdtemp())
    base, a, b = top / "in", top / "a", top / "b"
    for d in (base, a, b): d.mkdir()
    shutil.rmtree(ROOT, ignore_errors=True)
    (ROOT / "in").mkdir(parents=True)
    left, room, copied, lines = dict(QUOTA), 950_000, set(), []
    for j in ac.build(random.Random(20), 1, base, a, b):
        op = j["op"]
        if not left[op] or len(json.dumps(j)) > 9000:
            continue
        if op == "math":
            j["n"] = 20000
        if op == "batch":  # 入力は名前を変えて置き、試験のときに元の形に並べる
            root, files = a / j["root"], {}
            if (root / "out").is_file() or any(p.is_symlink() for p in root.rglob("*")): continue
            for n, p in enumerate(sorted(p for p in root.rglob("*") if p.is_file())):
                files[p.relative_to(root).as_posix()] = f"{j['root']}_{n}.bin"
                shutil.copy(p, base / f"{j['root']}_{n}.bin")
            if not files: continue
            j["files"], names = files, list(files.values())
        else:
            names = j.get("items", []) + ([j["path"]] if "path" in j else [])
        new = [n for n in names if n not in copied]
        size = sum((base / n).stat().st_size for n in new)
        if size > 60_000 or size > room: continue
        room -= size
        copied.update(new)
        left[op] -= 1
        for n in new: shutil.copy(base / n, ROOT / "in" / n)
        work = top / f"w{len(lines)}"
        work.mkdir()
        if op == "batch":
            for to, src in j["files"].items():
                (work / j["root"] / to).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(base / src, work / j["root"] / to)
        lines.append(json.dumps([j, jobs.run(j, base, work)], ensure_ascii=False, separators=(",", ":")))
    (ROOT / "audio.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    print(len(lines), "件", {k: v for k, v in left.items() if v}, sum(p.stat().st_size for p in ROOT.rglob("*") if p.is_file()), "バイト")
    shutil.rmtree(top)


if __name__ == "__main__":
    main()
