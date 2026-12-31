/* 画面の共通部品。裏側（Rust）とは pc.call と pc.on だけでつながる。計算・ファイルは裏側が持つ。 */
"use strict";
const pc = (() => {
  const APP_NAME = "Photo Cleaner";
  const views = {};
  const handlers = {};
  let label = "", raw = null;

  // ---------------------------------------------------------------- 裏側とのやり取り
  async function connect() {
    if (window.__TAURI__) {
      const t = window.__TAURI__;
      const me = t.webviewWindow.getCurrentWebviewWindow();
      label = me.label;
      raw = (name, args) => t.core.invoke("api", { name, args });
      await me.listen("pc", e => dispatch(e.payload));
    } else {                                   // 試験の橋（crates/ui/examples/bridge.rs。EXE には入らない）
      label = new URLSearchParams(location.search).get("label") || "home";
      raw = async (name, args) => {
        const r = await fetch("/api/" + encodeURIComponent(label), { method: "POST", body: JSON.stringify({ name, args }) });
        const v = await r.json();
        if (v.error !== undefined) throw v.error;
        return v.ok;
      };
      await new Promise(ok => { const es = new EventSource("/events/" + encodeURIComponent(label)); es.onopen = ok; es.onmessage = e => dispatch(JSON.parse(e.data)); });
    }
  }
  function dispatch(m) { (handlers[m.event] || []).slice().forEach(f => guard(() => f(m.payload))); }
  const on = (event, f) => { (handlers[event] = handlers[event] || []).push(f); };
  const call = (name, args = {}) => raw(name, args);
  // 画面の操作中のエラー：記録して番号を出す（前の版の report_callback_exception）
  async function uiError(e) {
    const text = e && e.message ? e.message + "\n" + (e.stack || "") : typeof e === "string" ? e : JSON.stringify(e);
    let m;
    try { m = await call("ui.error", { text }); } catch (x) { m = `エラーが発生しました。\n\n${text}`; }
    return error(m);
  }
  async function guard(f) { try { return await f(); } catch (e) { return uiError(e); } }

  // ---------------------------------------------------------------- 部品
  function h(tag, props = {}, ...kids) {
    const [name, ...cls] = tag.split(".");
    const e = document.createElement(name || "div");
    if (cls.length) e.className = cls.join(" ");
    for (const [k, v] of Object.entries(props || {})) {
      if (k === "text") e.textContent = v;
      else if (k === "style" && typeof v !== "string") Object.assign(e.style, v);
      else if (k.startsWith("on")) e.addEventListener(k.slice(2), ev => guard(() => v(ev)));
      else if (k in e && k !== "list") e[k] = v;
      else e.setAttribute(k, v);
    }
    e.append(...kids.flat(9).filter(x => x !== null && x !== undefined));
    return e;
  }
  const button = (text, onclick, cls = "", props = {}) => h("button" + (cls ? "." + cls : ""), { text, onclick, type: "button", ...props });
  /** 値の読み書き（get / set）ごと足す（Object.assign は、そのときの値の写しになる） */
  const mix = (e, o) => Object.defineProperties(e, Object.getOwnPropertyDescriptors(o));
  function check(text, checked, onchange) {
    const input = h("input", { type: "checkbox", checked, onchange: () => onchange && onchange(input.checked) });
    const e = h("label", {}, input, text);
    return mix(e, { input, get value() { return input.checked; }, set value(v) { input.checked = v; },
      set off(v) { input.disabled = v; e.classList.toggle("off", v); } });
  }
  let radioCount = 0;
  /** items: [[値, 文字], …]。group.items[値] は各ラベル */
  function radios(items, value, onchange) {
    const name = "r" + (++radioCount), out = { items: {}, list: [] };
    let now = value;
    for (const [v, text] of items) {
      const input = h("input", { type: "radio", name, value: v, checked: v === value, onchange: () => { now = v; onchange && onchange(v); } });
      const e = h("label", {}, input, text);
      out.items[v] = e; out.list.push(e); e.input = input;
    }
    return mix(out, { get value() { return now; }, set value(v) { now = v; if (out.items[v]) out.items[v].input.checked = true; },
      set off(v) { out.list.forEach(e => { e.input.disabled = v; e.classList.toggle("off", v); }); } });
  }
  /** items: [[値, 文字], …] か 文字の並び */
  function select(items, value, onchange, props = {}) {
    const e = h("select", { ...props, onchange: () => onchange && onchange(e.value) });
    e.fill = (list, v) => { e.replaceChildren(...list.map(x => { const [k, t] = Array.isArray(x) ? x : [x, x]; return h("option", { value: k, text: t }); })); if (v !== undefined) e.value = v; };
    e.fill(items, value);
    return e;
  }
  const group = (title, cls, ...kids) => h("fieldset" + (cls ? "." + cls : ""), {}, h("legend", { text: title }), ...kids);

  /** 文字だけの一覧（Listbox） */
  function listbox(props = {}) {
    const e = h("div.list", { tabIndex: 0, ...props.attrs });
    const box = { el: e, index: -1, rows: [], selected: new Set() };
    const mark = () => [...e.children].forEach((c, i) => c.classList.toggle("sel", box.selected.has(i)));
    box.set = rows => { box.rows = rows; box.selected.clear(); box.index = -1; e.replaceChildren(...rows.map(t => h("div", { text: t }))); };
    box.select = (i, notify = true) => { box.selected = new Set(i < 0 ? [] : [i]); box.index = i; mark(); if (e.children[i]) e.children[i].scrollIntoView({ block: "nearest" }); if (notify && props.onselect) guard(() => props.onselect(i)); };
    box.selectMany = list => { box.selected = new Set(list); box.index = list.length ? list[0] : -1; mark(); };
    e.addEventListener("click", ev => {
      const i = [...e.children].indexOf(ev.target);
      if (i < 0) return;
      if (props.multiple && ev.shiftKey && box.index >= 0) {
        const [a, b] = [Math.min(i, box.index), Math.max(i, box.index)];
        box.selected = new Set(Array.from({ length: b - a + 1 }, (_, k) => a + k)); mark();
        if (props.onselect) guard(() => props.onselect(i));
      } else if (props.multiple && ev.ctrlKey) {
        box.selected.has(i) ? box.selected.delete(i) : box.selected.add(i); box.index = i; mark();
        if (props.onselect) guard(() => props.onselect(i));
      } else box.select(i);
    });
    e.addEventListener("keydown", ev => {
      const d = { ArrowUp: -1, ArrowDown: 1 }[ev.key];
      if (d && box.rows.length) { ev.preventDefault(); box.select(Math.min(Math.max(box.index + d, 0), box.rows.length - 1)); }
    });
    return box;
  }

  /** 列のある一覧（Treeview）。rows: {key, cells:[…], cls, indent} */
  function tree(columns, props = {}) {
    const body = h("tbody"), t = h("table.tree", {},
      h("colgroup", {}, columns.map(c => h("col", { style: { width: (c.width || 100) + "px" } }))),
      props.headless ? null : h("thead", {}, h("tr", {}, columns.map(c => h("th", { text: c.text })))), body);
    const total = columns.reduce((a, c) => a + (c.width || 100), 0);
    t.style.width = "max(100%, " + total + "px)";
    const box = { el: h("div.treebox", { tabIndex: 0 }, t), rows: [], key: null, byKey: new Map() };
    const make = r => {
      const tr = h("tr" + (r.cls ? "." + r.cls : ""), {}, columns.map((c, i) => h("td" + (c.right ? ".r" : ""), { text: r.cells[i] ?? "", title: r.cells[i] ?? "", style: { color: r.color || "", paddingLeft: i === 0 && r.indent ? r.indent + "px" : "" } })));
      tr.dataset.key = r.key;
      return tr;
    };
    box.set = rows => { box.rows = rows.slice(); box.byKey = new Map(rows.map(r => [String(r.key), r])); box.key = null; body.replaceChildren(...rows.map(make)); };
    box.add = r => { box.rows.push(r); box.byKey.set(String(r.key), r); body.append(make(r)); };
    box.row = key => [...body.children].find(x => x.dataset.key === String(key));
    box.select = (key, notify = true) => {
      box.key = key === null ? null : String(key);
      for (const x of body.children) x.classList.toggle("sel", x.dataset.key === box.key);
      const x = box.key !== null && box.row(box.key);
      if (x) x.scrollIntoView({ block: "nearest" });
      if (notify && props.onselect) guard(() => props.onselect(box.byKey.get(box.key), box.key));
    };
    const pick = ev => ev.target.closest("tr[data-key]");
    body.addEventListener("click", ev => { const x = pick(ev); if (x && box.byKey.get(x.dataset.key)?.head !== true) box.select(x.dataset.key); });
    body.addEventListener("dblclick", ev => { const x = pick(ev); if (x && props.onopen) guard(() => props.onopen(box.byKey.get(x.dataset.key))); });
    box.el.addEventListener("keydown", ev => {
      const d = { ArrowUp: -1, ArrowDown: 1 }[ev.key];
      const rows = box.rows.filter(r => !r.head);
      if (!d || !rows.length) return;
      ev.preventDefault();
      const i = rows.findIndex(r => String(r.key) === box.key);
      box.select(rows[Math.min(Math.max(i + d, 0), rows.length - 1)].key);
    });
    return box;
  }

  // ---------------------------------------------------------------- 知らせ（messagebox）
  const topDialog = () => [...document.querySelectorAll("dialog[open]")].pop();
  function message(icon, text, buttons, focus) {
    return new Promise(ok => {
      const d = h("dialog", { "data-kind": icon });
      const done = v => { d.close(); d.remove(); ok(v); };
      const bs = buttons.map(([t, v]) => h("button", { text: t, type: "button", onclick: () => done(v) }));
      d.append(h("div.head", { text: APP_NAME }), h("div.body", {}, h("div.icon", { text: { info: "ℹ️", ask: "❓", warn: "⚠️", error: "❌" }[icon] }), h("div", { text })), h("div.foot", {}, bs));
      d.addEventListener("cancel", e => { e.preventDefault(); done(buttons[buttons.length - 1][1]); });
      document.body.append(d);
      d.showModal();
      bs[focus || 0].focus();
    });
  }
  const info = t => message("info", t, [["OK", true]]);
  const warn = t => message("warn", t, [["OK", true]]);
  const error = t => message("error", t, [["OK", true]]);
  const ask = (t, icon = "ask") => message(icon, t, [["はい(Y)", true], ["いいえ(N)", false]]);
  document.addEventListener("keydown", e => {        // Windows の知らせと同じく Y / N でも答えられる
    const d = topDialog();
    if (!d || !d.dataset.kind) return;
    const b = [...d.querySelectorAll(".foot button")].find(x => x.textContent.endsWith(`(${e.key.toUpperCase()})`));
    if (b) b.click();
  });
  document.addEventListener("contextmenu", e => { if (!e.target.closest("input,textarea,.info,dialog")) e.preventDefault(); });
  document.addEventListener("dragover", e => e.preventDefault());
  document.addEventListener("drop", e => e.preventDefault());

  // ---------------------------------------------------------------- 数・時間
  const comma = n => Number(n).toLocaleString("en-US");
  /** Python の round（ちょうど半分は偶数へ） */
  const round = x => { const f = Math.floor(x), d = x - f; return d > 0.5 || (d === 0.5 && f % 2 !== 0) ? f + 1 : f; };
  const pad2 = n => String(n).padStart(2, "0");
  function duration(sec) {
    sec = round(Math.max(sec, 0));
    if (sec < 60) return `${sec}秒`;
    const m = Math.floor(sec / 60);
    if (m < 60) return `${m}分${pad2(sec % 60)}秒`;
    return `${Math.floor(m / 60)}時間${pad2(m % 60)}分`;
  }

  // ---------------------------------------------------------------- 進み具合（全体を 1 本のバーで。後戻りしない）
  function stages(items) {
    let list = items.filter(x => x[2] > 0);
    if (!list.length) list = items.slice(0, 1);
    const total = list.reduce((a, x) => a + Math.max(x[2], 0), 0) || 1;
    let pos = 0;
    const out = list.map(([key, text, w]) => { const s = { key, label: text, start: pos, end: pos + Math.max(w, 0) / total }; pos = s.end; return s; });
    if (out.length) out[out.length - 1].end = 1;
    return out;
  }
  class Tracker {
    constructor(list, clock = () => performance.now() / 1000) { this.stages = list; this.clock = clock; this.started = clock(); this.fraction = 0; }
    label(key) { const i = this.stages.findIndex(s => s.key === key); return i < 0 ? "" : `手順 ${i + 1}/${this.stages.length} ${this.stages[i].label}`; }
    update(key, current, total) {
      const s = this.stages.find(x => x.key === key);
      if (s) this.fraction = Math.max(this.fraction, s.start + (s.end - s.start) * (total > 0 ? Math.min(Math.max(current / total, 0), 1) : 0));
      return this.fraction;
    }
    elapsed() { return this.clock() - this.started; }
    remaining() { const e = this.elapsed(); return this.fraction < 0.03 || e < 2 ? null : e * (1 - this.fraction) / this.fraction; }
    text() { const r = this.remaining(); return `経過 ${duration(this.elapsed())}` + (r === null ? "" : ` ／ 残り 約${duration(r)}`); }
  }
  /** 進み具合の表示（バー・%・今していること・経過/残り時間） */
  function panel(opts = {}) {
    const fill = h("i"), bar = h("div.bar", {}, fill), pct = h("div.pct"), status = h("div.wrap.status"), time = h("div.sub.time");
    const p = { el: h("div.col", { style: { gap: "4px" } }, h("div.row.nowrap", {}, bar, pct), status, time), tracker: null, active: false, pulsing: false };
    const width = f => { fill.style.width = (f * 100).toFixed(1) + "%"; };
    const pulse = v => { p.pulsing = v; bar.classList.toggle("pulse", v); };
    p.status = t => { if (t !== undefined) status.textContent = t; return status.textContent; };
    p.time = t => { time.textContent = t; };
    p.percent = () => pct.textContent;
    p.begin = (list = null, text = "") => {
      p.active = true; p.tracker = new Tracker(list || stages([["work", "", 1]]));
      pulse(list === null); width(0); pct.textContent = list ? "0%" : ""; p.status(text); p.time("");
    };
    p.update = (stage, current, total, msg = "") => {
      if (!p.active || !p.tracker) return;
      if (p.pulsing) { if (msg) p.status(msg); return; }
      const f = p.tracker.update(stage, current, total);
      width(round(f * 1000) / 1000); pct.textContent = Math.floor(f * 100) + "%";
      if (msg) { const l = p.tracker.stages.length > 1 || opts.always ? p.tracker.label(stage) : ""; p.status(l ? `${l}：${msg}` : msg); }
    };
    p.counting = (list, text = "") => { const s = p.tracker && p.tracker.started; p.begin(list, text); if (s) p.tracker.started = s; };
    p.end = (text, completed = true) => {
      const was = p.pulsing;
      pulse(false);
      if (completed) { width(1); pct.textContent = "100%"; } else if (was || opts.zero) { width(0); pct.textContent = ""; }
      if (p.tracker) p.time(`かかった時間 ${duration(p.tracker.elapsed())}`);
      if (text !== undefined && text !== null) p.status(text);
      p.active = false;
    };
    p.reset = (text = "") => { pulse(false); width(0); pct.textContent = ""; p.time(""); p.status(text); p.active = false; p.tracker = null; };
    setInterval(() => { if (p.active && p.tracker && !opts.notime) p.time(p.pulsing ? `経過 ${duration(p.tracker.elapsed())}` : p.tracker.text()); }, 500);
    return p;
  }

  // ---------------------------------------------------------------- 写真のプレビュー
  let previewCount = 0;
  function preview(size = 300) {
    const id = "p" + (++previewCount);
    const pic = h("div.pic", { text: "写真を選ぶと\nプレビューを表示します", style: { width: size + "px", height: size + "px" } }), text = h("div.info.grow");
    const box = { el: h("div.preview", { style: { width: size + 10 + "px", paddingLeft: "10px" } }, pic, text), info: text, pic };
    let gen = 0;
    box.show = async (path, lines) => {
      const g = ++gen;
      text.textContent = lines.join("\n"); text.scrollTop = 0;
      if (!path) { pic.textContent = "写真を選ぶと\nプレビューを表示します"; return; }
      pic.textContent = "読み込み中…";
      const r = await call("preview", { id, path, size });
      if (g !== gen || r === null) return;
      if (r.url) pic.replaceChildren(h("img", { src: r.url, onerror: () => { pic.textContent = "プレビューできません（画像を読み取れません）。"; } }));
      else pic.textContent = r.message;
    };
    return box;
  }

  // ---------------------------------------------------------------- 窓
  const ui = { closing: null };
  const close = () => call("window.close");
  const title = t => { document.title = t; return call("window.title", { title: t }); };
  async function openFolder(path, sel = false) { const m = await call("open.folder", { path, select: sel }); if (m) await error(m); }
  async function openFile(path, what = "ファイル") { const m = await call("open.file", { path }); if (m) await error(`${what}を開けませんでした。\n${m}`); }

  async function start() {
    await connect();
    const p = await call("window.params");
    const root = h("div", { id: "view" });
    document.body.prepend(root);
    // × を押したとき：画面が受け取ったと答えてから、閉じてよいかを決める
    on("close", async () => { await call("window.ack"); if (ui.closing) await ui.closing(); else await close(); });
    await guard(() => views[p.kind](root, p.params || {}, p));
    document.body.dataset.ready = p.kind;
    await call("window.ready");
  }
  const view = (kind, f) => { views[kind] = f; };
  window.addEventListener("error", e => uiError(e.error || e.message));
  window.addEventListener("unhandledrejection", e => uiError(e.reason));

  return { APP_NAME, start, view, call, on, h, button, check, radios, select, group, listbox, tree, info, warn, error, ask, comma, round, pad2,
    duration, stages, Tracker, panel, preview, ui, close, title, openFolder, openFile, guard, get label() { return label; } };
})();
