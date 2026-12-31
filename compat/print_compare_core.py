"""印刷の計算と手順を、いまの Python と Rust で直に比べる（プリンターは見せかけ。どの OS でも動く）。

    python3.12 compat/print_compare_core.py [種 [倍率]]     比べる（違えば終了コード 1）
    python3.12 compat/print_compare_core.py golden          見本 crates/print/tests/golden/print.json を作る
"""
import json
import logging
import os
import random
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "compat"))
import print_cases as pc  # noqa: E402

plain = lambda v: json.loads(json.dumps(v, ensure_ascii=False))  # noqa: E731


def golden():
    r = random.Random(20261231)
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp) / "photos"
        pc.make_files(folder)
        (folder / "big.png").unlink()  # 見本を小さくするため（無いファイルとして扱う）
        picked = pc.cases(r, 0.03)
        items = [[c, plain(pc.answer(c, folder))] for c in picked]
        files = {p.name: p.read_bytes().hex() for p in sorted(folder.iterdir())}
    out = ROOT / "crates/print/tests/golden/print.json"
    text = ",\n".join(json.dumps(i, ensure_ascii=False, separators=(",", ":")) for i in items)
    out.write_text('{"files": ' + json.dumps(files) + ',\n"cases": [\n' + text + "\n]}\n", encoding="utf-8", newline="\n")
    print(f"見本 {len(items)} 件・{out.stat().st_size:,} バイト")


def compare(seed, scale):
    subprocess.run(["cargo", "build", "-q", "-p", "pc-print", "--example", "print_answer"], cwd=ROOT, check=True)
    target = Path(os.environ.get("CARGO_TARGET_DIR", ROOT / "target"))
    exe = target / "debug" / "examples" / ("print_answer" + (".exe" if os.name == "nt" else ""))
    picked = pc.cases(random.Random(seed), scale)
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp) / "photos"
        pc.make_files(folder)
        picked.append(pc.huge_case(folder))
        lines = Path(tmp) / "cases.jsonl"
        lines.write_text("".join(json.dumps(c, ensure_ascii=False) + "\n" for c in picked), encoding="utf-8", newline="\n")
        t = time.time()
        run = subprocess.run([str(exe), str(lines), str(folder)], capture_output=True)
        rust_time, t = time.time() - t, time.time()
        answers = run.stdout.decode("utf-8").splitlines()
        if run.returncode or len(answers) != len(picked):
            print(run.stderr.decode("utf-8", "replace")[-3000:], f"\nRust の答えが {len(answers)} 件で止まりました")
            print(json.dumps(picked[min(len(answers), len(picked) - 1)], ensure_ascii=False)[:2000])
            return 1
        bad, seen, ends = Counter(), Counter(), Counter()
        for c, line in zip(picked, answers):
            seen[c["op"]] += 1
            mine = plain(pc.answer(c, folder))
            diff = pc.difference("", mine, json.loads(line))
            if c["op"] == "print":  # 印刷の終わり方（どの道も通っているかを見る）
                end = mine.get("outcome", mine["prepare"])
                ends[end["error"][1][:18] if isinstance(end, dict) else "中止" if end[-1] else "完了"] += 1
                ends["1 枚を分けた帯の数（最多）"] = max(ends["1 枚を分けた帯の数（最多）"],
                                                sum(x[0] == "StretchDIBits" and x[8] == 2600 for x in mine["calls"]))
            if diff:
                bad[c["op"]] += 1
                if bad[c["op"]] <= 3:
                    print(f"違い {c['op']}: Python ／ Rust {diff[:600]}\n   問い {json.dumps(c, ensure_ascii=False)[:700]}")
        print(f"種 {seed}：{sum(seen.values())} 件（{dict(seen)}）・違い {sum(bad.values())} 件　Rust {rust_time:.1f} 秒・Python {time.time() - t:.1f} 秒")
        print(f"   印刷の終わり方 {dict(ends)}")
        return 1 if bad else 0


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)  # 読めない写真などの記録で画面を埋めない
    if sys.argv[1:2] == ["golden"]:
        golden()
    else:
        sys.exit(compare(int(sys.argv[1]) if len(sys.argv) > 1 else 1, float(sys.argv[2]) if len(sys.argv) > 2 else 1.0))
