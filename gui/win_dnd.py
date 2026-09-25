"""エクスプローラーからのドラッグ＆ドロップを受け取る（Windows 専用）。

tkinter には標準でこの機能が無いため、Windows の仕組み（WM_DROPFILES）を
標準ライブラリの ctypes から直接使う。追加ライブラリは不要。

しくみ:
  1. DragAcceptFiles で、ウィンドウを「ファイルを受け付ける」状態にする
  2. ウィンドウに届くメッセージの受け口（ウィンドウプロシージャ）を差し替え、
     WM_DROPFILES が来たら DragQueryFileW でパスを取り出す
  3. それ以外のメッセージは、元の受け口へそのまま渡す

受け口は Tk のメッセージ処理の途中で呼ばれるため、ここでは tkinter を触らない。
取り出したパスを on_drop に渡すだけにし、画面側はキュー経由で受け取る。

Windows 以外では何もしない（enable() が False を返す）。
"""

from __future__ import annotations

import ctypes
import logging
import sys
from typing import Callable, List, Optional

logger = logging.getLogger(__name__)

WM_DROPFILES = 0x0233
WM_COPYDATA = 0x004A
WM_COPYGLOBALDATA = 0x0049
GWLP_WNDPROC = -4
MSGFLT_ALLOW = 1
QUERY_COUNT = 0xFFFFFFFF  # DragQueryFileW にこの番号を渡すと、ドロップされた数が返る


def is_supported() -> bool:
    return sys.platform.startswith("win")


def read_dropped_paths(hdrop, drag_query_file: Callable, drag_finish: Callable) -> List[str]:
    """ドロップされたファイル・フォルダのパスを取り出す。

    最後に必ず DragFinish を呼び、Windows が用意したメモリを解放する。
    """
    try:
        count = drag_query_file(hdrop, QUERY_COUNT, None, 0)
        paths: List[str] = []
        for i in range(count):
            length = drag_query_file(hdrop, i, None, 0)  # 終端の NUL を含まない文字数
            if not length:
                continue
            buf = ctypes.create_unicode_buffer(length + 1)
            if drag_query_file(hdrop, i, buf, length + 1):
                paths.append(buf.value)
        return paths
    finally:
        drag_finish(hdrop)


class _Win32:
    """使う Windows API の宣言。

    64 ビット版 Python では、ポインタ幅の引数・戻り値の型を正しく指定しないと
    値が切り詰められて落ちるため、すべて明示する（VBA の LongPtr と同じ注意点）。
    """

    def __init__(self) -> None:
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)

        self.LRESULT = ctypes.c_ssize_t
        self.WNDPROC = ctypes.WINFUNCTYPE(self.LRESULT, wintypes.HWND, wintypes.UINT,
                                          wintypes.WPARAM, wintypes.LPARAM)

        try:
            self.set_window_long = user32.SetWindowLongPtrW
        except AttributeError:  # 32 ビット版 Python には SetWindowLongPtrW が無い
            self.set_window_long = user32.SetWindowLongW
        self.set_window_long.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
        self.set_window_long.restype = ctypes.c_void_p

        self.call_window_proc = user32.CallWindowProcW
        self.call_window_proc.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT,
                                          wintypes.WPARAM, wintypes.LPARAM]
        self.call_window_proc.restype = self.LRESULT

        self.drag_accept_files = shell32.DragAcceptFiles
        self.drag_accept_files.argtypes = [wintypes.HWND, wintypes.BOOL]
        self.drag_accept_files.restype = None

        self.drag_query_file = shell32.DragQueryFileW
        self.drag_query_file.argtypes = [ctypes.c_void_p, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
        self.drag_query_file.restype = wintypes.UINT

        self.drag_finish = shell32.DragFinish
        self.drag_finish.argtypes = [ctypes.c_void_p]
        self.drag_finish.restype = None

        # 管理者として実行したときも、通常権限のエクスプローラーからのドロップを通す
        try:
            self.change_message_filter = user32.ChangeWindowMessageFilterEx
            self.change_message_filter.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.DWORD, ctypes.c_void_p]
            self.change_message_filter.restype = wintypes.BOOL
        except AttributeError:
            self.change_message_filter = None


class FileDropTarget:
    """Tk のウィンドウ全体を、ファイル・フォルダのドロップ先にする。"""

    def __init__(self, root, on_drop: Callable[[List[str]], None]):
        self.root = root
        self.on_drop = on_drop
        self._api: Optional[_Win32] = None
        self._hwnd: Optional[int] = None
        self._old_proc: Optional[int] = None
        self._callback = None  # Python 側で参照を持ち続けないと、片付けられて落ちる

    @property
    def enabled(self) -> bool:
        return self._old_proc is not None

    def enable(self) -> bool:
        """ドロップの受け付けを始める。使えない環境では False を返す（例外は出さない）。"""
        if self.enabled:
            return True
        if not is_supported():
            return False
        try:
            api = _Win32()
            hwnd = self._target_hwnd()
            callback = api.WNDPROC(self._window_proc)
            self._api, self._hwnd, self._callback = api, hwnd, callback
            old = api.set_window_long(hwnd, GWLP_WNDPROC, ctypes.cast(callback, ctypes.c_void_p))
            if not old:
                logger.warning("ドラッグ＆ドロップを有効にできませんでした（受け口の差し替えに失敗）")
                return False
            self._old_proc = old
            if api.change_message_filter is not None:
                for message in (WM_DROPFILES, WM_COPYDATA, WM_COPYGLOBALDATA):
                    api.change_message_filter(hwnd, message, MSGFLT_ALLOW, None)
            api.drag_accept_files(hwnd, True)
            logger.info("ドラッグ＆ドロップを有効にしました (hwnd=0x%x)", hwnd)
            return True
        except Exception:
            logger.exception("ドラッグ＆ドロップを有効にできませんでした")
            return False

    def disable(self) -> None:
        """元の受け口に戻す（ウィンドウを閉じる前に呼ぶ）。"""
        if not self.enabled or self._api is None:
            return
        try:
            self._api.drag_accept_files(self._hwnd, False)
            self._api.set_window_long(self._hwnd, GWLP_WNDPROC, self._old_proc)
            self._old_proc = None
        except Exception:
            logger.exception("ドラッグ＆ドロップの後片付けに失敗しました")

    def _target_hwnd(self) -> int:
        """画面全体を表す Tk のウィンドウ番号。

        ボタンや一覧などの部品はこのウィンドウの子なので、どこに落としても
        Windows が親をたどってこのウィンドウへ届けてくれる。
        """
        self.root.update_idletasks()
        return self.root.winfo_id()

    def _window_proc(self, hwnd, msg, wparam, lparam):
        if msg == WM_DROPFILES:
            try:
                paths = read_dropped_paths(wparam, self._api.drag_query_file, self._api.drag_finish)
                if paths:
                    self.on_drop(paths)
            except Exception:
                logger.exception("ドロップされたファイルを受け取れませんでした")
            return 0
        return self._api.call_window_proc(self._old_proc, hwnd, msg, wparam, lparam)
