"""ログを裏の 1 本のスレッドで書く（共有フォルダに届かなくても、画面や処理を待たせない）。

共有フォルダ（\\\\server\\share など）は、届かないと 1 回の書き込みで何十秒も待たされることがある。
画面の操作のたびに待たされると使えなくなるので、書く内容は列に置くだけで戻り、書くのは裏のスレッドがする。

【書けないとき ── ログのせいで止めない】
設定のフォルダに書けなければ、この PC の中のフォルダ（逃げ先）へ書く。
5 分たったら、もう一度設定のフォルダを試す（そのあいだに書いた分は逃げ先に残る。一覧には両方並ぶ）。

書く先は、列に置いた時点で決める（書く時点で決めると、そのあいだに設定が変わったとき別の所へ書いてしまう）。
"""

from __future__ import annotations

import atexit
import queue
import threading
import time
from pathlib import Path
from typing import Dict, List, Tuple

RETRY_SECONDS = 300  # 設定のフォルダに書けなかったあと、もう一度試すまで（秒）
BATCH = 500  # 1 回にまとめて書く行の数（共有フォルダを開く回数を減らす）

Item = Tuple[str, str, Path, Path]  # (ファイル名, 書く文字, 設定のフォルダ, 逃げ先)

_queue: "queue.Queue[Item]" = queue.Queue()
_lock = threading.Lock()
_thread = None
_fallback: Dict[str, object] = {"reason": "", "since": 0.0, "dir": ""}


def put(name: str, text: str, want: Path, local: Path) -> None:
    """1 件を列に置く。すぐ戻る。"""
    _ensure_thread()
    _queue.put((name, text, Path(want), Path(local)))


def flush(timeout: float = 5.0) -> bool:
    """列が空になるまで待つ（終わり際・テスト・一覧を読む前）。"""
    if _thread is None:
        return True
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if _queue.unfinished_tasks == 0:
            return True
        time.sleep(0.01)
    return False


def status() -> Dict[str, str]:
    """設定のフォルダに書けているか。書けていなければ、その理由と、いま書いている逃げ先。"""
    return {"reason": str(_fallback["reason"] or ""), "fallback_dir": str(_fallback["dir"] or "")}


def reset() -> None:
    """書く先を変えたとき。書けなかった印を消して、すぐ新しい先を試す。"""
    flush(2.0)
    _fallback.update(reason="", since=0.0, dir="")


def _ensure_thread() -> None:
    global _thread
    with _lock:
        if _thread is not None and _thread.is_alive():
            return
        _thread = threading.Thread(target=_drain, name="photo-cleaner-log-writer", daemon=True)
        _thread.start()


def _drain() -> None:
    while True:
        items: List[Item] = [_queue.get()]
        while len(items) < BATCH:
            try:
                items.append(_queue.get_nowait())
            except queue.Empty:
                break
        try:
            groups: Dict[Tuple[str, Path, Path], List[str]] = {}
            for name, text, want, local in items:  # 同じファイルへの行は 1 回で書く（順番は保つ）
                groups.setdefault((name, want, local), []).append(text)
            for (name, want, local), texts in groups.items():
                try:
                    _append(name, "".join(texts), want, local)
                except Exception:  # 書き手は止めない（逃げ先にも書けないときは捨てる）
                    pass
        finally:
            for _ in items:
                _queue.task_done()


def _append(name: str, text: str, want: Path, local: Path) -> None:
    if want != local:
        stuck = _fallback["reason"] and time.monotonic() - float(_fallback["since"]) < RETRY_SECONDS
        if not stuck:
            try:
                _write(want / name, text)
                if _fallback["reason"]:
                    _fallback.update(reason="", since=0.0, dir="")
                return
            except OSError as exc:
                _fallback.update(reason=f"{want} に書けません（{exc}）", since=time.monotonic(), dir=str(local))
    _write(local / name, text)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(text)


atexit.register(flush, 2.0)
