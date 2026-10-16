"""終了の合図を出したあと、処理が止まるのを待つ（止まらなければ、強制的に終えるか聞く）。

処理は「今の 1 枚」が終わってから止まる。ふつうは数秒で止まるが、届かない共有フォルダ・抜けかけた
SD カード・応答しないプリンターを読み書きしていると、いつまでも止まらないことがある。
そのとき待ち続けると、画面も Python も残り、タスクマネージャーで切るしかなくなる
（アプリのフォルダも消せない）。そこで一定の時間たったら、強制的に終えるかを人に聞く。

強制的に終えても元の写真は変わらない（移動は名前の変更 1 回、保存は一時ファイルに書いてから
名前を変える。utils/file_utils.py）。書きかけの一時ファイル（.~名前.partial）が残ることはある。
"""

from __future__ import annotations

import time
from typing import Callable, Optional

STOP_WAIT_SECONDS = 20  # これだけ待っても止まらなければ、強制的に終えるか聞く


class StopWait:
    def __init__(self, limit: float = STOP_WAIT_SECONDS, clock: Callable[[], float] = time.monotonic):
        self.limit = limit
        self.clock = clock
        self.started: Optional[float] = None
        self.first: Optional[float] = None

    def start(self) -> None:
        """終了の合図を出した。"""
        self.started = self.first = self.clock()

    @property
    def active(self) -> bool:
        return self.started is not None

    def waited(self) -> float:
        """合図を出してからの秒数（もう少し待つと決めても、最初からの秒数）。"""
        return 0.0 if self.first is None else self.clock() - self.first

    def should_ask(self) -> bool:
        """強制的に終えるか聞くときか。"""
        return self.started is not None and self.clock() - self.started >= self.limit

    def wait_more(self) -> None:
        """「もう少し待つ」が選ばれた。また同じだけ待ってから聞く。"""
        self.started = self.clock()
