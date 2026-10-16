"""エラーの記録（なぜなぜ）：全 PC の出来事を一覧にし、1 件ずつなぜなぜを書いて残す。

日報（vba-daily-report-python-migration の「ログ」画面）と同じ考え方:
    一覧      … 期間・見る範囲（エラーだけ／エラーと警告／操作も全部）・PC・文字や番号で絞る
    詳しく    … 起きたこと・直接の原因・そのときの状態・なぜの手がかり・それまでの経過・通り道
    なぜなぜ  … なぜ 1〜5・対策・状態（未着手／対策中／対策済）・書いた人を書いて保存する
    CSV       … 表示中の一覧を、なぜなぜと一緒に CSV にする（ログの保存先の「書き出し」に置く）

記録は共有フォルダにあることがあるので、読むのも書くのも裏のスレッドでする（画面を待たせない）。
"""

from __future__ import annotations

import logging
import queue
import threading
import tkinter as tk
from datetime import date, timedelta
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Dict, List, Optional

from config import APP_NAME
from utils import event_log, event_rules as rule
from utils.file_utils import describe_error, open_in_explorer

logger = logging.getLogger(__name__)

PAD = 10
PERIODS = [("今日", 1), ("この 3 日", 3), ("この 7 日", 7), ("この 30 日", 30), ("この 180 日", 180)]
ALL_PCS = "すべての PC"
STATUS_BY_LABEL = {label: key for key, label in rule.STATUS_LABELS.items()}


class EventLogWindow(tk.Toplevel):
    def __init__(self, parent: tk.Misc, on_changed=None, find_id: str = ""):
        super().__init__(parent)
        self.title("エラーの記録（なぜなぜ）")
        self.geometry("1240x900")
        self.minsize(980, 700)
        self.on_changed = on_changed
        self.events: "queue.Queue[tuple]" = queue.Queue()
        self.records: List[dict] = []
        self.shown: List[dict] = []
        self.notes: Dict[str, dict] = {}
        self.by_item: Dict[str, dict] = {}
        self.current: Optional[dict] = None
        self.generation = 0

        self.var_period = tk.StringVar(value=PERIODS[2][0])
        self.var_scope = tk.StringVar(value=rule.SCOPE_LABELS[rule.SCOPE_ERRORS])
        self.var_pc = tk.StringVar(value=ALL_PCS)
        self.var_text = tk.StringVar(value=find_id)
        self.var_where = tk.StringVar()
        self.var_count = tk.StringVar()
        self.var_whys = [tk.StringVar() for _ in range(rule.WHY_COUNT)]
        self.var_measure = tk.StringVar()
        self.var_status = tk.StringVar(value=rule.STATUS_LABELS[rule.STATUS_OPEN])
        self.var_by = tk.StringVar(value=event_log.user_name())
        self.var_saved = tk.StringVar()

        outer = ttk.Frame(self, padding=PAD)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(4, weight=1)

        ttk.Label(outer, text="エラーの記録（なぜなぜ）", style="Title.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(outer, textvariable=self.var_where, style="Sub.TLabel", wraplength=1180, justify="left").grid(
            row=1, column=0, sticky="w", pady=(2, 6))

        filters = ttk.Frame(outer)
        filters.grid(row=2, column=0, sticky="ew", pady=(0, 6))
        ttk.Label(filters, text="期間：").pack(side="left")
        period = ttk.Combobox(filters, textvariable=self.var_period, values=[p for p, _ in PERIODS],
                              state="readonly", width=11)
        period.pack(side="left")
        period.bind("<<ComboboxSelected>>", lambda e: self.reload())
        ttk.Label(filters, text="見る範囲：").pack(side="left", padx=(12, 0))
        scope = ttk.Combobox(filters, textvariable=self.var_scope, values=list(rule.SCOPE_LABELS.values()),
                             state="readonly", width=11)
        scope.pack(side="left")
        scope.bind("<<ComboboxSelected>>", lambda e: self._refilter())
        ttk.Label(filters, text="PC：").pack(side="left", padx=(12, 0))
        self.pc_box = ttk.Combobox(filters, textvariable=self.var_pc, values=[ALL_PCS], state="readonly", width=16)
        self.pc_box.pack(side="left")
        self.pc_box.bind("<<ComboboxSelected>>", lambda e: self._refilter())
        ttk.Label(filters, text="探す（番号・文字）：").pack(side="left", padx=(12, 0))
        entry = ttk.Entry(filters, textvariable=self.var_text, width=22)
        entry.pack(side="left")
        entry.bind("<Return>", lambda e: self._search())
        ttk.Button(filters, text="探す", command=self._search).pack(side="left", padx=(4, 0))
        ttk.Button(filters, text="読み直す", command=self.reload).pack(side="left", padx=(12, 0))
        ttk.Label(outer, textvariable=self.var_count, style="Value.TLabel").grid(row=3, column=0, sticky="w",
                                                                              pady=(0, 4))

        panes = ttk.Panedwindow(outer, orient="vertical")
        panes.grid(row=4, column=0, sticky="nsew")

        top = ttk.Frame(panes)
        top.columnconfigure(0, weight=1)
        top.rowconfigure(0, weight=1)
        columns = ("id", "at", "kind", "pc", "screen", "label", "message", "status")
        heads = ("番号", "日時", "種類", "PC", "画面", "何をした", "何と出た", "なぜなぜ")
        widths = (130, 120, 60, 110, 140, 170, 380, 70)
        self.tree = ttk.Treeview(top, columns=columns, show="headings", selectmode="browse", height=12)
        for col, head, width in zip(columns, heads, widths):
            self.tree.heading(col, text=head)
            self.tree.column(col, width=width, stretch=col == "message", anchor="w")
        self.tree.tag_configure("error", foreground="#b00020")
        self.tree.tag_configure("warn", foreground="#8a5a00")
        self.tree.tag_configure("op", foreground="#666666")
        self.tree.tag_configure("done", foreground="#2e7d32")
        scroll = ttk.Scrollbar(top, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._select())
        panes.add(top, weight=2)

        bottom = ttk.Frame(panes)
        bottom.columnconfigure(0, weight=3)
        bottom.columnconfigure(1, weight=2)
        bottom.rowconfigure(0, weight=1)
        text_box = ttk.Frame(bottom)
        text_box.grid(row=0, column=0, sticky="nsew", padx=(0, PAD))
        text_box.columnconfigure(0, weight=1)
        text_box.rowconfigure(0, weight=1)
        self.text = tk.Text(text_box, wrap="word", height=16, relief="flat", background="#fafafa",
                            padx=8, pady=6, font="TkDefaultFont")
        text_scroll = ttk.Scrollbar(text_box, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=text_scroll.set, state="disabled")
        self.text.grid(row=0, column=0, sticky="nsew")
        text_scroll.grid(row=0, column=1, sticky="ns")
        self.text.tag_configure("head", font=("TkDefaultFont", 10, "bold"), spacing1=6)
        self.text.tag_configure("target", foreground="#b00020")
        self.text.tag_configure("muted", foreground="#666666")

        form = ttk.Frame(bottom)
        form.grid(row=0, column=1, sticky="nsew")
        form.columnconfigure(1, weight=1)
        ttk.Label(form, text="なぜなぜ（書くのは人。保存すると全 PC から見えます）", style="Value.TLabel").grid(
            row=0, column=0, columnspan=2, sticky="w")
        for i, var in enumerate(self.var_whys):
            ttk.Label(form, text=f"なぜ{i + 1}：").grid(row=1 + i, column=0, sticky="w", pady=(4, 0))
            ttk.Entry(form, textvariable=var).grid(row=1 + i, column=1, sticky="ew", pady=(4, 0))
        row = 1 + rule.WHY_COUNT
        ttk.Label(form, text="対策：").grid(row=row, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(form, textvariable=self.var_measure).grid(row=row, column=1, sticky="ew", pady=(8, 0))
        ttk.Label(form, text="状態：").grid(row=row + 1, column=0, sticky="w", pady=(4, 0))
        ttk.Combobox(form, textvariable=self.var_status, values=list(rule.STATUS_LABELS.values()),
                     state="readonly", width=10).grid(row=row + 1, column=1, sticky="w", pady=(4, 0))
        ttk.Label(form, text="書いた人：").grid(row=row + 2, column=0, sticky="w", pady=(4, 0))
        ttk.Entry(form, textvariable=self.var_by, width=20).grid(row=row + 2, column=1, sticky="w", pady=(4, 0))
        buttons = ttk.Frame(form)
        buttons.grid(row=row + 3, column=0, columnspan=2, sticky="w", pady=(10, 0))
        self.btn_hint = ttk.Button(buttons, text="手がかりをなぜ欄に写す", command=self._copy_hints)
        self.btn_hint.pack(side="left")
        self.btn_save = ttk.Button(buttons, text="なぜなぜを保存", command=self._save, style="Start.TButton")
        self.btn_save.pack(side="left", padx=(8, 0))
        ttk.Label(form, textvariable=self.var_saved, style="Sub.TLabel", wraplength=440, justify="left").grid(
            row=row + 4, column=0, columnspan=2, sticky="w", pady=(6, 0))
        panes.add(bottom, weight=3)

        footer = ttk.Frame(outer)
        footer.grid(row=5, column=0, sticky="ew", pady=(PAD, 0))
        ttk.Button(footer, text="表示中の一覧を CSV にする（なぜなぜも一緒に）", command=self._export).pack(side="left")
        ttk.Button(footer, text="ログフォルダを開く", command=self._open_folder).pack(side="left", padx=(6, 0))
        ttk.Button(footer, text="閉じる", command=self.destroy).pack(side="right")

        self._set_form_enabled(False)
        self._show_where()
        self.reload()
        self.after(100, self._poll)

    # ================================================================ 読む（裏のスレッド）
    def _days(self) -> int:
        return dict(PERIODS).get(self.var_period.get(), 7)

    def reload(self) -> None:
        self.generation += 1
        generation, days = self.generation, self._days()
        self.var_count.set("読み込んでいます…")

        def work() -> None:
            try:
                today = date.today()
                records = event_log.load(today - timedelta(days=days - 1), today)
                self.events.put(("loaded", generation, records, event_log.analyses()))
            except Exception as exc:
                self.events.put(("failed", generation, describe_error(exc)))

        threading.Thread(target=work, name="photo-cleaner-event-log", daemon=True).start()

    def _search(self) -> None:
        """番号なら、期間の外でもその日を読んで開く。文字なら一覧を絞る。"""
        text = self.var_text.get().strip()
        if rule.is_id(text) and not any(r.get("id") == text.upper() for r in self.records):
            self.generation += 1
            generation = self.generation
            self.var_count.set("番号を探しています…")

            def work() -> None:
                target, records = event_log.find(text)
                self.events.put(("found", generation, target, records, event_log.analyses()))

            threading.Thread(target=work, name="photo-cleaner-event-find", daemon=True).start()
            return
        self._refilter(select_id=text.upper() if rule.is_id(text) else "")

    def _poll(self) -> None:
        try:
            while True:
                event = self.events.get_nowait()
                if event[1] != self.generation and event[0] in ("loaded", "found", "failed"):
                    continue
                if event[0] == "loaded":
                    self.records, self.notes = event[2], event[3]
                    self._update_pcs()
                    self._refilter(select_id=self.var_text.get().strip().upper())
                elif event[0] == "found":
                    target, records, self.notes = event[2], event[3], event[4]
                    if target is None:
                        self.var_count.set("その番号の記録は見つかりませんでした")
                        continue
                    self.records = records
                    if target.get("kind") not in rule.SCOPES[self._scope()]:
                        self.var_scope.set(rule.SCOPE_LABELS[rule.SCOPE_ALL])
                    self.var_pc.set(ALL_PCS)
                    self._update_pcs()
                    self._refilter(select_id=target["id"])
                elif event[0] == "failed":
                    self.var_count.set(f"記録を読めませんでした：{event[2]}")
                elif event[0] == "saved":
                    self._on_saved(event[1], event[2])
                elif event[0] == "save_failed":
                    self.btn_save.configure(state="normal")
                    self.var_saved.set(f"保存できませんでした：{event[1]}")
        except queue.Empty:
            pass
        except tk.TclError:
            return
        try:
            self.after(150, self._poll)
        except tk.TclError:
            pass

    def _update_pcs(self) -> None:
        pcs = event_log.terminals(self.records)
        self.pc_box.configure(values=[ALL_PCS] + pcs)
        if self.var_pc.get() not in pcs:
            self.var_pc.set(ALL_PCS)

    def _scope(self) -> str:
        return next((k for k, v in rule.SCOPE_LABELS.items() if v == self.var_scope.get()), rule.SCOPE_ERRORS)

    def _refilter(self, select_id: str = "") -> None:
        pc = "" if self.var_pc.get() == ALL_PCS else self.var_pc.get()
        text = "" if select_id else self.var_text.get()
        self.shown = rule.select(self.records, scope=self._scope(), terminal=pc, text=text)
        self.tree.delete(*self.tree.get_children())
        self.by_item = {}
        open_count = 0
        select_item = None
        for rec in self.shown:
            note = self.notes.get(str(rec.get("id", "")))
            status = rule.STATUS_LABELS.get((note or {}).get("status", ""), "") if note else ""
            if rule.is_open_error(rec, note):
                open_count += 1
            at = rule.parse_at(rec.get("at", ""))
            tag = "done" if note and note.get("status") == rule.STATUS_DONE else rec.get("kind", "")
            item = self.tree.insert("", "end", tags=(tag,), values=(
                rec.get("id", ""), at.strftime("%m/%d %H:%M:%S") if at else "",
                rule.KIND_LABELS.get(rec.get("kind"), ""), rec.get("terminal", ""), rec.get("screen", ""),
                rec.get("label", ""), rule.clip(rule.headline(rec), 160),
                status or ("未着手" if rec.get("kind") == rule.KIND_ERROR else "")))
            self.by_item[item] = rec
            if select_id and rec.get("id") == select_id:
                select_item = item
        self.var_count.set(f"{len(self.shown):,} 件（まだなぜなぜを済ませていないエラー {open_count:,} 件）")
        if select_item is not None:
            self.tree.selection_set(select_item)
            self.tree.see(select_item)
        else:
            self._show(None)

    # ================================================================ 詳しく
    def _select(self) -> None:
        selection = self.tree.selection()
        self._show(self.by_item.get(selection[0]) if selection else None)

    def _show(self, rec: Optional[dict]) -> None:
        self.current = rec
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        if rec is None:
            self.text.insert("end", "一覧から 1 件選ぶと、ここに詳しい内容が出ます。", "muted")
            self.text.configure(state="disabled")
            self._fill_form(None)
            return
        for title, rows in rule.detail_lines(rec):
            if rows:
                self.text.insert("end", f"■ {title}\n", "head")
                for key, value in rows:
                    self.text.insert("end", f"{key}：{value}\n")
        hints = rule.why_hints(rec)
        if hints:
            self.text.insert("end", "■ なぜの手がかり（記録から分かること）\n", "head")
            for n, hint in enumerate(hints, start=1):
                self.text.insert("end", f"{n}. {hint}\n")
        self.text.insert("end", "■ それまでの経過（同じ PC の前 30 分・後 5 分）\n", "head")
        for step in rule.timeline(self.records, rec):
            self.text.insert("end", rule.step_text(step) + "\n", "target" if step is rec else "")
        if rec.get("trace"):
            self.text.insert("end", "■ 通り道（技術情報）\n", "head")
            self.text.insert("end", str(rec["trace"]) + "\n", "muted")
        self.text.configure(state="disabled")
        self._fill_form(rec)

    def _fill_form(self, rec: Optional[dict]) -> None:
        note = self.notes.get(str(rec.get("id", ""))) if rec else None
        whys = list((note or {}).get("whys") or []) + [""] * rule.WHY_COUNT
        for var, why in zip(self.var_whys, whys):
            var.set(why)
        self.var_measure.set((note or {}).get("measure", ""))
        self.var_status.set(rule.STATUS_LABELS.get((note or {}).get("status", rule.STATUS_OPEN), "未着手"))
        if note and note.get("by"):
            self.var_by.set(note["by"])
        if note:
            at = rule.parse_at(note.get("at", ""))
            self.var_saved.set(f"前回の保存：{at:%Y/%m/%d %H:%M}（{note.get('terminal', '')}）" if at else "")
        else:
            self.var_saved.set("")
        self._set_form_enabled(rec is not None and rec.get("kind") != rule.KIND_OP)

    def _set_form_enabled(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        self.btn_save.configure(state=state)
        self.btn_hint.configure(state=state)

    def _copy_hints(self) -> None:
        if self.current is None:
            return
        hints = rule.why_hints(self.current)
        for var, hint in zip(self.var_whys, hints):
            if not var.get().strip():
                var.set(rule.clip(hint, rule.NOTE_MAX - 1))

    # ================================================================ 書く
    def _save(self) -> None:
        if self.current is None:
            return
        event_id = str(self.current.get("id", ""))
        body = {"whys": [v.get() for v in self.var_whys], "measure": self.var_measure.get(),
                "status": STATUS_BY_LABEL.get(self.var_status.get(), rule.STATUS_OPEN), "by": self.var_by.get()}
        self.btn_save.configure(state="disabled")
        self.var_saved.set("保存しています…")

        def work() -> None:
            try:
                self.events.put(("saved", event_id, event_log.save_analysis(event_id, body)))
            except Exception as exc:
                self.events.put(("save_failed", describe_error(exc)))

        threading.Thread(target=work, name="photo-cleaner-event-save", daemon=True).start()

    def _on_saved(self, event_id: str, note: dict) -> None:
        self.notes[event_id] = note
        logger.info("なぜなぜを保存しました: %s（%s）", event_id, rule.STATUS_LABELS.get(note.get("status"), ""))
        selected = self.current.get("id") if self.current else ""
        self._refilter(select_id=selected)
        self.var_saved.set(f"保存しました（{rule.STATUS_LABELS.get(note.get('status'), '')}）。")
        self._show_where()
        if self.on_changed:
            self.on_changed()

    def _export(self) -> None:
        if not self.shown:
            messagebox.showinfo(APP_NAME, "一覧に何もありません。", parent=self)
            return
        try:
            path = event_log.export_csv(self.shown, self.notes)
        except Exception as exc:
            messagebox.showerror(APP_NAME, f"CSV を作れませんでした。\n{describe_error(exc)}", parent=self)
            return
        logger.info("エラーの記録を CSV にしました: %s（%d 件）", path, len(self.shown))
        if messagebox.askyesno(APP_NAME, f"CSV を作りました（{len(self.shown):,} 件）。\n{path}\n\n"
                                         "置いたフォルダを開きますか？", parent=self):
            self._open(path, True)

    def _open_folder(self) -> None:
        folder = event_log.configured_dir()
        if folder is not None:
            self._open(folder, False)

    def _open(self, path: Path, select: bool) -> None:
        try:
            open_in_explorer(Path(path), select)
        except Exception as exc:
            messagebox.showerror(APP_NAME, f"フォルダを開けませんでした。\n{describe_error(exc)}", parent=self)

    def _show_where(self) -> None:
        state = event_log.status()
        text = f"記録の置き場所：{state['dir']}　（この PC：{state['terminal']}）"
        if state["fallback"]:
            text += f"\n※ {state['fallback']}。いまはこの PC の中（{state['writing_to']}）に書いています。一覧には両方の記録が並びます。"
        self.var_where.set(text)
