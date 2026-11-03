"""「写真を探す」画面：ドライブ（SD カード・USB・C: など）から、写真のあるフォルダを探して選ぶ。

デジカメをつないでも、写真が DCIM\\100CANON のような深い場所にあって分かりにくい ──
を解消するための画面。

    1. 場所を選ぶ（つながっているドライブと、ピクチャなどのよく使う場所）
       カードを差し込むと自動で一覧に出る
    2. 選んだ場所の中から、写真のあるフォルダを探して並べる（カメラのフォルダが先頭）
    3. フォルダを選ぶと縮小画像が並ぶので、クリックで選ぶ（フォルダをまたいで選べる）
    4. 選んだ写真を、印刷・変換・重複/GPS の処理へ渡す

写真ファイルは読むだけで、書き換えない。
"""

from __future__ import annotations

import logging
import queue
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Callable, Dict, List, Optional, Tuple

from config import APP_NAME
from core import drives, photo_finder
from gui.progress import make_stages
from gui.progress_panel import ProgressPanel
from gui.thumbnail import PreviewImage, load_preview, shrink_factor
from utils import event_log
from utils.file_utils import format_size, open_file

logger = logging.getLogger(__name__)

PAD = 10
TILE = 150  # 縮小画像 1 枚分の枠
THUMB = 118
DRIVE_WATCH_MS = 2000
# 自分から選んで探し始めるドライブの種類（差し込んだカード・USB）。ネットワーク・ローカルディスクは選ぶまで探さない
AUTO_SELECT_KINDS = (drives.KIND_REMOVABLE,)
MTP_NOTE = ("スマホや一部のカメラは、USBでつないでもドライブにならず、ここに出ません（MTPという方式のため）。"
            "SDカードをカードリーダーで読み込むか、カメラのUSB設定を「マスストレージ」にしてください。")

Action = Tuple[str, Callable[[List[Path]], None]]


class PhotoFinderWindow(tk.Toplevel):
    def __init__(self, parent: tk.Misc, actions: List[Action], title: str = "写真を探す（ドライブ・SDカード）"):
        super().__init__(parent)
        self.title(title)
        self.geometry("1320x860")
        self.minsize(1120, 760)
        self.transient(parent)
        self.actions = actions

        self.places: Dict[str, drives.Place] = {}
        self.place: Optional[drives.Place] = None
        self.folders: Dict[str, photo_finder.PhotoFolder] = {}
        self.folder: Optional[Path] = None
        self.folder_photos: List[Path] = []
        self.selected: Dict[str, Path] = {}  # 選んだ順を保つ
        self.thumbs: Dict[str, Optional[tk.PhotoImage]] = {}
        self.events: "queue.Queue[tuple]" = queue.Queue()
        self.scan_generation = 0
        self.scan_cancel = threading.Event()
        self.scan_thread: Optional[threading.Thread] = None
        self.thumb_generation = 0
        self.thumb_requests: "queue.Queue[Tuple[int, Path]]" = queue.Queue()
        self.drive_mask: Optional[int] = None
        self.pending_mask: Optional[int] = None  # 変わったばかりのドライブの並び（次の見張りでも同じなら受け入れる）
        self.reselecting = False  # 一覧を作り直して、前と同じ場所を選び直しているところ（探し直さない）
        self.cols = 1

        self.var_place_note = tk.StringVar(value="")
        self.var_scan = tk.StringVar(value="左の「場所」を選ぶと、写真のあるフォルダを探します。")
        self.var_folder = tk.StringVar(value="フォルダを選ぶと、写真が並びます。クリックで選べます。")
        self.var_hover = tk.StringVar(value="")
        self.var_thumbs = tk.StringVar(value="")
        self.thumb_total = 0  # 表示中のフォルダで、作っている縮小画像の数
        self.thumb_done = 0
        self.folder_index: Dict[str, int] = {}
        self.var_selected = tk.StringVar(value="選んだ写真：0枚")

        self._build()
        threading.Thread(target=self._thumb_work, name="photo-cleaner-finder-thumbs", daemon=True).start()
        self.protocol("WM_DELETE_WINDOW", self._close)
        self._load_places(first=True)
        self.after(100, self._poll)
        self.after(DRIVE_WATCH_MS, self._watch_drives)

    # ================================================================ 画面
    def _build(self) -> None:
        outer = ttk.Frame(self, padding=PAD)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(2, weight=1)
        outer.rowconfigure(0, weight=1)

        # 1. 場所
        left = ttk.LabelFrame(outer, text=" 1. 場所 ", padding=PAD)
        left.grid(row=0, column=0, sticky="nsew")
        left.rowconfigure(0, weight=1)
        left.columnconfigure(0, weight=1)
        self.place_tree = ttk.Treeview(left, show="tree", selectmode="browse", height=14)
        self.place_tree.column("#0", width=320)
        self.place_tree.grid(row=0, column=0, sticky="nsew")
        self.place_tree.bind("<<TreeviewSelect>>", lambda e: self._on_place_selected())
        ttk.Label(left, textvariable=self.var_place_note, style="Sub.TLabel", wraplength=320, justify="left").grid(
            row=1, column=0, sticky="w", pady=(6, 0))
        ttk.Button(left, text="最新の状態にする", command=lambda: self._load_places()).grid(
            row=2, column=0, sticky="w", pady=(6, 0))
        ttk.Label(left, text=MTP_NOTE, style="Sub.TLabel", wraplength=320, justify="left").grid(
            row=3, column=0, sticky="w", pady=(10, 0))

        # 2. 写真のあるフォルダ
        mid = ttk.LabelFrame(outer, text=" 2. 写真のあるフォルダ ", padding=PAD)
        mid.grid(row=0, column=1, sticky="nsew", padx=(PAD, 0))
        mid.rowconfigure(1, weight=1)
        mid.columnconfigure(0, weight=1)
        head = ttk.Frame(mid)
        head.grid(row=0, column=0, sticky="ew")
        head.columnconfigure(0, weight=1)
        self.scan_panel = ProgressPanel(head, status_var=self.var_scan, wraplength=300)
        self.scan_panel.grid(row=0, column=0, sticky="ew")
        self.btn_stop = ttk.Button(head, text="中止", command=self._stop_scan, state="disabled")
        self.btn_stop.grid(row=0, column=1, sticky="ne", padx=(6, 0))
        frame = ttk.Frame(mid)
        frame.grid(row=1, column=0, sticky="nsew", pady=(6, 0))
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        self.folder_tree = ttk.Treeview(frame, columns=("count", "period"), selectmode="browse")
        self.folder_tree.heading("#0", text="フォルダ")
        self.folder_tree.heading("count", text="枚数")
        self.folder_tree.heading("period", text="日付")
        self.folder_tree.column("#0", width=150)
        self.folder_tree.column("count", width=85, anchor="e")
        self.folder_tree.column("period", width=150)
        scroll = ttk.Scrollbar(frame, orient="vertical", command=self.folder_tree.yview)
        self.folder_tree.configure(yscrollcommand=scroll.set)
        self.folder_tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self.folder_tree.tag_configure("camera", foreground="#0b57d0")
        self.folder_tree.bind("<<TreeviewSelect>>", lambda e: self._on_folder_selected())
        ttk.Label(mid, text="青い字はカメラ・スマホの写真フォルダ（DCIMなど）です。日付はファイルの日付です。"
                            "小さな画像（20KB未満のアイコンなど）は数えていません。",
                  style="Sub.TLabel", wraplength=390, justify="left").grid(row=2, column=0, sticky="w", pady=(6, 0))

        # 3. 写真を選ぶ
        right = ttk.LabelFrame(outer, text=" 3. 写真を選ぶ（クリックで選ぶ・もう一度で外す） ", padding=PAD)
        right.grid(row=0, column=2, sticky="nsew", padx=(PAD, 0))
        right.rowconfigure(1, weight=1)
        right.columnconfigure(0, weight=1)
        bar = ttk.Frame(right)
        bar.grid(row=0, column=0, columnspan=2, sticky="ew")
        bar.columnconfigure(0, weight=1)
        folder_label = ttk.Label(bar, textvariable=self.var_folder, justify="left")
        folder_label.grid(row=0, column=0, columnspan=3, sticky="ew")
        folder_label.bind("<Configure>", lambda e: folder_label.configure(wraplength=max(200, e.width - 4)))
        self.btn_all = ttk.Button(bar, text="このフォルダをすべて選ぶ", command=lambda: self._select_folder(True))
        self.btn_none = ttk.Button(bar, text="このフォルダの選択を外す", command=lambda: self._select_folder(False))
        self.btn_all.grid(row=1, column=0, sticky="w", pady=(6, 0))
        self.btn_none.grid(row=1, column=1, sticky="w", padx=(6, 0), pady=(6, 0))
        # 縮小画像を作っている間の進み具合
        self.thumb_bar = ttk.Progressbar(bar, mode="determinate")
        self.thumb_label = ttk.Label(bar, textvariable=self.var_thumbs, style="Sub.TLabel")
        self.canvas = tk.Canvas(right, background="#f7f7f7", highlightthickness=0)
        vscroll = ttk.Scrollbar(right, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=vscroll.set)
        self.canvas.grid(row=1, column=0, sticky="nsew", pady=(6, 0))
        vscroll.grid(row=1, column=1, sticky="ns", pady=(6, 0))
        self.canvas.bind("<Configure>", lambda e: self._layout_tiles())
        self.canvas.bind("<Button-1>", self._on_click)
        self.canvas.bind("<Double-Button-1>", self._on_double_click)
        self.canvas.bind("<Motion>", self._on_motion)
        self.canvas.bind("<MouseWheel>", lambda e: self.canvas.yview_scroll(-1 if e.delta > 0 else 1, "units"))
        self.canvas.bind("<Button-4>", lambda e: self.canvas.yview_scroll(-1, "units"))
        self.canvas.bind("<Button-5>", lambda e: self.canvas.yview_scroll(1, "units"))
        ttk.Label(right, textvariable=self.var_hover, style="Sub.TLabel").grid(row=2, column=0, sticky="w",
                                                                                pady=(4, 0))

        # 選んだ写真と、渡す先
        bottom = ttk.Frame(outer)
        bottom.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(PAD, 0))
        bottom.columnconfigure(0, weight=1)
        ttk.Label(bottom, textvariable=self.var_selected, style="Value.TLabel").grid(row=0, column=0, sticky="w")
        buttons = ttk.Frame(bottom)
        buttons.grid(row=0, column=1, sticky="e")
        self.btn_clear = ttk.Button(buttons, text="選択をすべて外す", command=self._clear_selection)
        self.btn_clear.pack(side="left")
        self.action_buttons = []
        for label, callback in self.actions:
            button = ttk.Button(buttons, text=label, style="Start.TButton" if not self.action_buttons else "TButton",
                                command=lambda cb=callback, lb=label: self._do_action(lb, cb))
            button.pack(side="left", padx=(8, 0))
            self.action_buttons.append(button)
        ttk.Button(buttons, text="閉じる", command=self._close).pack(side="left", padx=(8, 0))
        self._update_buttons()

    # ================================================================ 1. 場所
    def _load_places(self, first: bool = False, newly: Optional[set] = None,
                     found: Optional[List[drives.Place]] = None, mask: Optional[int] = None) -> None:
        current = str(self.place.path) if self.place else None
        tree = self.place_tree
        tree.delete(*tree.get_children())
        self.places = {}
        found = drives.list_drives() if found is None else found
        self.drive_mask = drives.drive_mask() if mask is None else mask
        groups: Dict[str, str] = {}
        order = [drives.KIND_REMOVABLE, drives.KIND_FIXED, drives.KIND_NETWORK, drives.KIND_CDROM, drives.KIND_RAM,
                 drives.KIND_UNKNOWN]
        for place in sorted(found, key=lambda p: (order.index(p.kind) if p.kind in order else 99, str(p.path))):
            if place.kind not in groups:
                groups[place.kind] = tree.insert("", "end", text=place.kind_name, open=True)
            text = place.short_title()
            if place.has_dcim:
                text += "　★カメラの写真"
            elif not place.ready:
                text += "（空）"
            iid = tree.insert(groups[place.kind], "end", text=text)
            self.places[iid] = place
        group = tree.insert("", "end", text="よく使う場所", open=True)
        for place in drives.common_folders():
            iid = tree.insert(group, "end", text=place.title())
            self.places[iid] = place
        # 新しく差し込んだカード・USB（DCIM のあるものを優先）を選ぶ。ネットワークドライブなどは、
        # 現れても勝手に選ばない（付いたり外れたりするドライブを、そのたびに探し直さないように）
        target = None
        if newly:
            fresh = [i for i, p in self.places.items() if str(p.path) in newly and p.ready
                     and (p.kind in AUTO_SELECT_KINDS or p.has_dcim)]
            fresh.sort(key=lambda i: not self.places[i].has_dcim)
            target = fresh[0] if fresh else None
        if target is not None:
            tree.selection_set(target)
            tree.see(target)
            return
        if current:
            # 前と同じ場所を選び直すだけ（探し直さない。見ていたフォルダ・写真はそのまま）
            same = next((i for i, p in self.places.items() if str(p.path) == current), None)
            if same is not None:
                if same not in tree.selection():
                    self.reselecting = True  # 選んだ知らせ（<<TreeviewSelect>>）を受けたところで消す
                    self.after(1000, lambda: setattr(self, "reselecting", False))
                    tree.selection_set(same)
                tree.see(same)
                return
        if first:
            cameras = [i for i, p in self.places.items() if p.has_dcim and p.ready]
            target = cameras[0] if len(cameras) == 1 else None  # カメラのカードが 1 枚だけなら、すぐ探す
        if target is not None:
            tree.selection_set(target)
            tree.see(target)

    def _watch_drives(self) -> None:
        """カードを差し込んだ・抜いたことに気付いて、一覧を作り直す。"""
        try:
            mask = drives.drive_mask()
            if self.drive_mask is None or mask == self.drive_mask:
                self.pending_mask = None
            elif mask != self.pending_mask:
                # 変わったのを見つけたら、次の見張り（2 秒後）でも同じかを確かめてから受け入れる。
                # 一瞬だけ現れて消えるネットワークドライブなどで、一覧を作り直し続けないように
                self.pending_mask = mask
            else:
                self.pending_mask = None
                found = drives.list_drives()
                before = {str(p.path) for p in self.places.values() if p.is_drive}
                after = {str(p.path) for p in found}
                newly = after - before
                logger.info("ドライブがつながった・外れた: 追加 %s / 外れた %s", sorted(newly), sorted(before - after))
                self._load_places(newly=newly, found=found, mask=mask)
                if newly:
                    self.var_scan.set(f"新しくつながった {', '.join(sorted(drives.drive_name(Path(n)) for n in newly))}"
                                      " を見つけました。")
        except Exception as exc:
            logger.debug("ドライブの見張りでエラー: %s", exc)
        try:
            self.after(DRIVE_WATCH_MS, self._watch_drives)
        except tk.TclError:
            pass

    def _on_place_selected(self) -> None:
        selection = self.place_tree.selection()
        place = self.places.get(selection[0]) if selection else None
        if place is None:
            return
        reselecting, self.reselecting = self.reselecting, False
        if reselecting and self.place is not None and self.place.path == place.path:
            self.place = place  # 一覧を作り直しただけ（探し直さない）
            return
        self.var_place_note.set(place.note() or str(place.path))
        if not place.ready:
            self.scan_panel.reset(f"{place.title()} にはカード・ディスクが入っていません。")
            return
        if self.place is not None and self.place.path == place.path and self._scanning():
            return
        self.place = place
        self._start_scan(place)

    # ================================================================ 2. フォルダを探す
    def _scanning(self) -> bool:
        return self.scan_thread is not None and self.scan_thread.is_alive()

    def _start_scan(self, place: drives.Place) -> None:
        event_log.operation(f"写真を探す：{place.path}", screen=event_log.SCREEN_FINDER)
        self.scan_cancel.set()  # 前の検索を止める（結果は世代で見分けて捨てる）
        self.scan_generation += 1
        generation = self.scan_generation
        cancel = threading.Event()
        self.scan_cancel = cancel
        self.folders = {}
        self.folder_tree.delete(*self.folder_tree.get_children())
        self._show_folder(None)
        self.scan_panel.begin(make_stages([("scan", "探す", 1)]), f"{place.title()} の中を探しています…")
        events = self.events

        def work() -> None:
            try:
                result = photo_finder.find_photo_folders(
                    place.path, cancel,
                    progress=lambda dirs, photos, path, part: events.put(
                        ("scan_progress", generation, dirs, photos, path, part)),
                    on_found=lambda folder: events.put(("found", generation, folder)))
                events.put(("scan_done", generation, result))
            except Exception as exc:
                from core.diagnostics import record_failure

                events.put(("scan_failed", generation, record_failure(logger, place.path, "写真を探す", exc)))

        self.scan_thread = threading.Thread(target=work, name="photo-cleaner-finder", daemon=True)
        self.scan_thread.start()
        self.btn_stop.configure(state="normal")

    def _stop_scan(self) -> None:
        self.scan_cancel.set()

    def _folder_label(self, folder: photo_finder.PhotoFolder) -> str:
        root = self.place.path if self.place else folder.path
        try:
            relative = folder.path.relative_to(root)
        except ValueError:
            relative = folder.path
        return "（この場所の直下）" if str(relative) in ("", ".") else str(relative)

    def _insert_folder(self, folder: photo_finder.PhotoFolder) -> None:
        key = str(folder.path)
        if key in self.folders:
            return
        self.folders[key] = folder
        count = f"{folder.count:,}"
        if folder.raw_count:
            count += f"・RAW {folder.raw_count:,}"
        self.folder_tree.insert("", "end", iid=key, text=self._folder_label(folder), values=(count, folder.period()),
                                tags=("camera",) if folder.is_camera else ())
        if not self.folder_tree.selection() and folder.count:
            self.folder_tree.selection_set(key)  # 最初に見つかったフォルダを、すぐ見せる

    def _on_scan_done(self, result: photo_finder.FinderResult) -> None:
        self.btn_stop.configure(state="disabled")
        selected = self.folder_tree.selection()
        self.folder_tree.delete(*self.folder_tree.get_children())
        for folder in result.folders:  # カメラのフォルダを先頭に並べ直す
            self.folders.pop(str(folder.path), None)
            self._insert_folder(folder)
        if selected and self.folder_tree.exists(selected[0]):
            self.folder_tree.selection_set(selected[0])
            self.folder_tree.see(selected[0])
        head = "探すのを中止しました" if result.cancelled else "探し終わりました"
        self.scan_panel.end(completed=not result.cancelled)
        if not result.folders:
            self.var_scan.set(f"{head}：写真は見つかりませんでした（{result.scanned_dirs:,}フォルダを調べました）。")
            return
        cameras = sum(1 for f in result.folders if f.is_camera)
        text = f"{head}：写真のあるフォルダ{len(result.folders):,}か所\n写真{result.photo_count:,}枚"
        if cameras:
            text += f"\n（うちカメラ・スマホのフォルダ{cameras:,}か所）"
        if result.unreadable_dirs:
            text += f"\n開けないフォルダ{result.unreadable_dirs:,}か所"
        self.var_scan.set(text)

    # ================================================================ 3. 写真を選ぶ
    def _on_folder_selected(self) -> None:
        selection = self.folder_tree.selection()
        folder = self.folders.get(selection[0]) if selection else None
        if folder is not None and folder.path == self.folder:
            return  # 同じフォルダを選び直しただけ（読み直さない）
        self._show_folder(folder.path if folder else None)

    def _show_folder(self, path: Optional[Path]) -> None:
        self.thumb_generation += 1
        self.folder = path
        self.folder_photos = []
        if path is not None:
            try:
                self.folder_photos = photo_finder.list_photos(path)
            except OSError as exc:
                self.var_folder.set(f"フォルダを開けません：{exc}")
        if path is None:
            self.var_folder.set("フォルダを選ぶと、写真が並びます。クリックで選べます。")
        elif self.folder_photos:
            self.var_folder.set(f"{path}（{len(self.folder_photos):,}枚）")
        self.folder_index = {str(p): i for i, p in enumerate(self.folder_photos)}
        self.canvas.yview_moveto(0)
        self._layout_tiles()
        generation = self.thumb_generation
        self.thumb_total, self.thumb_done = 0, 0
        for photo in self.folder_photos:
            if str(photo) not in self.thumbs:
                self.thumb_requests.put((generation, photo))
                self.thumb_total += 1
        self._show_thumb_progress()
        self._update_buttons()

    def _show_thumb_progress(self) -> None:
        """縮小画像を作っている間だけ、小さなバーと枚数を出す。"""
        if self.thumb_total and self.thumb_done < self.thumb_total:
            self.thumb_bar.configure(maximum=self.thumb_total, value=self.thumb_done)
            self.var_thumbs.set(f"縮小画像を作っています {self.thumb_done:,}／{self.thumb_total:,}枚")
            if not self.thumb_bar.winfo_ismapped():
                self.thumb_bar.grid(row=2, column=0, sticky="ew", pady=(6, 0))
                self.thumb_label.grid(row=2, column=1, columnspan=2, sticky="w", padx=(6, 0), pady=(6, 0))
        else:
            self.thumb_bar.grid_remove()
            self.thumb_label.grid_remove()

    def _layout_tiles(self) -> None:
        canvas = self.canvas
        canvas.delete("all")
        width = max(TILE, canvas.winfo_width())
        self.cols = max(1, width // TILE)
        for index in range(len(self.folder_photos)):
            self._draw_tile(index)
        rows = (len(self.folder_photos) + self.cols - 1) // self.cols
        canvas.configure(scrollregion=(0, 0, self.cols * TILE, max(rows * TILE + 8, canvas.winfo_height())))
        if not self.folder_photos and self.folder is not None:
            canvas.create_text(width / 2, 60, text="このフォルダには、選べる写真がありません", fill="#777777")

    def _tile_origin(self, index: int) -> Tuple[int, int]:
        return (index % self.cols) * TILE + 4, (index // self.cols) * TILE + 4

    def _draw_tile(self, index: int) -> None:
        canvas = self.canvas
        path = self.folder_photos[index]
        tag = f"t{index}"
        canvas.delete(tag)
        x, y = self._tile_origin(index)
        chosen = str(path) in self.selected
        canvas.create_rectangle(x, y, x + TILE - 8, y + TILE - 8, fill="#dbe9ff" if chosen else "white",
                                outline="#0b57d0" if chosen else "#d0d0d0", width=3 if chosen else 1, tags=tag)
        center = (x + (TILE - 8) / 2, y + 6 + THUMB / 2)
        image = self.thumbs.get(str(path))
        if image is not None:
            canvas.create_image(*center, image=image, tags=tag)
        else:
            text = "読み込み中…" if str(path) not in self.thumbs else "縮小画像なし"
            canvas.create_text(*center, text=text, fill="#999999", font=("TkDefaultFont", 8), tags=tag)
        name = path.name if len(path.name) <= 18 else path.name[:8] + "…" + path.name[-8:]
        canvas.create_text(x + (TILE - 8) / 2, y + TILE - 17, text=name, font=("TkDefaultFont", 8), tags=tag)
        if chosen:
            canvas.create_rectangle(x + 4, y + 4, x + 26, y + 26, fill="#0b57d0", outline="", tags=tag)
            canvas.create_text(x + 15, y + 15, text="✓", fill="white", font=("TkDefaultFont", 11, "bold"), tags=tag)

    def _index_at(self, event) -> Optional[int]:
        x, y = self.canvas.canvasx(event.x), self.canvas.canvasy(event.y)
        col, row = int(x // TILE), int(y // TILE)
        if col >= self.cols or x < 0 or y < 0:
            return None
        index = row * self.cols + col
        return index if index < len(self.folder_photos) else None

    def _on_click(self, event) -> None:
        index = self._index_at(event)
        if index is None:
            return
        path = self.folder_photos[index]
        if str(path) in self.selected:
            del self.selected[str(path)]
        else:
            self.selected[str(path)] = path
        self._draw_tile(index)
        self._update_buttons()

    def _on_double_click(self, event) -> None:
        index = self._index_at(event)
        if index is not None:
            try:
                open_file(self.folder_photos[index])  # いつものアプリで大きく見る
            except Exception as exc:
                logger.info("写真を開けません: %s", exc)

    def _on_motion(self, event) -> None:
        index = self._index_at(event)
        if index is None:
            self.var_hover.set("")
            return
        path = self.folder_photos[index]
        try:
            st = path.stat()
            when = time.strftime("%Y/%m/%d %H:%M", time.localtime(st.st_mtime))
            self.var_hover.set(f"{path.name}　{format_size(st.st_size)}　{when}　（ダブルクリックで大きく見る）")
        except OSError:
            self.var_hover.set(path.name)

    def _select_folder(self, on: bool) -> None:
        for path in self.folder_photos:
            if on:
                self.selected.setdefault(str(path), path)
            else:
                self.selected.pop(str(path), None)
        self._layout_tiles()
        self._update_buttons()

    def _clear_selection(self) -> None:
        self.selected = {}
        self._layout_tiles()
        self._update_buttons()

    def _thumb_work(self) -> None:
        while True:
            generation, path = self.thumb_requests.get()
            if generation != self.thumb_generation:
                continue  # 別のフォルダに切り替わった
            try:
                image, _ = load_preview(path, THUMB)
            except Exception:
                image = None
            self.events.put(("thumb", generation, path, image))

    def _make_thumb(self, image: Optional[PreviewImage]) -> Optional[tk.PhotoImage]:
        if image is None:
            return None
        try:
            if image.kind == "ppm":
                photo = tk.PhotoImage(data=image.data, format="PPM")
            else:
                photo = tk.PhotoImage(file=str(image.path))
            factor = shrink_factor(photo.width(), photo.height(), THUMB)
            return photo.subsample(factor, factor) if factor > 1 else photo
        except tk.TclError:
            return None

    # ================================================================ 渡す
    def _do_action(self, label: str, callback: Callable[[List[Path]], None]) -> None:
        paths = list(self.selected.values())
        if not paths:
            messagebox.showinfo(APP_NAME, "写真を選んでください（縮小画像をクリックすると選べます）。", parent=self)
            return
        logger.info("写真を探す: %d 枚を「%s」へ", len(paths), label,
                    extra={"event": {"type": "finder_action", "action": label, "count": len(paths)}})
        self._close()
        callback(paths)

    def _update_buttons(self) -> None:
        count = len(self.selected)
        folders = len({str(p.parent) for p in self.selected.values()})
        self.var_selected.set(f"選んだ写真：{count:,}枚" + (f"（{folders:,}フォルダから）" if folders > 1 else ""))
        for button in self.action_buttons:
            button.configure(state="normal" if count else "disabled")
        self.btn_clear.configure(state="normal" if count else "disabled")
        state = "normal" if self.folder_photos else "disabled"
        self.btn_all.configure(state=state)
        self.btn_none.configure(state=state)

    # ================================================================ イベント
    def _poll(self) -> None:
        try:
            while True:
                event = self.events.get_nowait()
                kind = event[0]
                if kind == "thumb":
                    _, generation, path, image = event
                    self.thumbs[str(path)] = self._make_thumb(image)
                    if generation == self.thumb_generation and str(path) in self.folder_index:
                        self._draw_tile(self.folder_index[str(path)])
                        self.thumb_done += 1
                        self._show_thumb_progress()
                elif kind in ("found", "scan_progress", "scan_done", "scan_failed"):
                    if event[1] != self.scan_generation:
                        continue  # 前に選んでいた場所の結果
                    if kind == "found":
                        self._insert_folder(event[2])
                    elif kind == "scan_progress":
                        _, _, dirs, photos, path, part = event
                        self.scan_panel.update("scan", part, 1, f"探しています（%は目安）… {dirs:,}フォルダを調べ、"
                                                                f"写真 {photos:,}枚\n{path}")
                    elif kind == "scan_done":
                        self._on_scan_done(event[2])
                    else:
                        self.btn_stop.configure(state="disabled")
                        issue = event[2]
                        self.scan_panel.end(f"探せませんでした：[{issue.code}] {issue.message}", completed=False)
        except queue.Empty:
            pass
        except tk.TclError:
            return
        try:
            self.after(80, self._poll)
        except tk.TclError:
            pass

    def _close(self) -> None:
        self.scan_cancel.set()
        self.thumb_generation += 1
        try:
            self.destroy()
        except tk.TclError:
            pass

