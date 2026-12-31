/* 写真を探す（ドライブ → 写真のあるフォルダ → 縮小画像で選ぶ） */
"use strict";
(() => {
  const { h, button, call, on, comma } = pc;
  const TILE = 150, WATCH_MS = 2000;
  const MTP = "スマホや一部のカメラは、USBでつないでもドライブにならず、ここに出ません（MTPという方式のため）。SDカードをカードリーダーで読み込むか、カメラのUSB設定を「マスストレージ」にしてください。";

  pc.view("finder", async (root, p) => {
    let photos = [], folder = null, folders = new Map(), scanning = false, scan = 0, thumbTurn = 0;
    const chosen = new Map(), thumbs = new Map(); // 選んだ順を保つ
    const places = pc.tree([{ text: "", width: 300 }], { headless: true, onselect: r => r && choosePlace(r.key) });
    const note = h("div.sub.wrap"), panel = pc.panel(), stop = button("中止", () => call("window.cancel"), "", { disabled: true });
    const list = pc.tree([{ text: "フォルダ", width: 150 }, { text: "枚数", width: 85, right: true }, { text: "日付", width: 150 }], { onselect: r => showFolder(r ? r.key : null) });
    const title = h("div.wrap", { id: "folder", text: "フォルダを選ぶと、写真が並びます。クリックで選べます。" }), all = button("このフォルダをすべて選ぶ", () => selectAll(true)), none = button("このフォルダの選択を外す", () => selectAll(false));
    const making = h("div.row.nowrap", { hidden: true }), makeBar = h("i"), makeText = h("span.sub"), grid = h("div.grow", { id: "tiles", style: { background: "#f7f7f7", overflow: "auto", display: "flex", flexWrap: "wrap", alignContent: "flex-start", padding: "4px" } }), hover = h("div.sub", { style: { minHeight: "19px" } });
    making.append(h("div.bar", {}, makeBar), makeText);
    const count = h("div.value", { text: "選んだ写真：0枚", id: "chosen" }), clear = button("選択をすべて外す", () => { chosen.clear(); draw(); }), use = button(p.action, send, "start", { id: "use" });
    panel.status("左の「場所」を選ぶと、写真のあるフォルダを探します。");
    root.append(h("div.row.nowrap.grow", { style: { alignItems: "stretch", gap: "10px" } },
      h("fieldset.col", { style: { width: "350px", gap: "6px" } }, h("legend", { text: "1. 場所" }), Object.assign(places.el, { style: "flex:1 1 0" }), note, h("div", {}, button("最新の状態にする", () => load("finder.places"))), h("div.sub", { text: MTP })),
      h("fieldset.col", { style: { width: "420px", gap: "6px" } }, h("legend", { text: "2. 写真のあるフォルダ" }), h("div.row.nowrap", { style: { alignItems: "flex-start" } }, h("div.grow", {}, panel.el), stop), Object.assign(list.el, { style: "flex:1 1 0" }),
        h("div.sub", { text: "青い字はカメラ・スマホの写真フォルダ（DCIMなど）です。日付はファイルの日付です。小さな画像（20KB未満のアイコンなど）は数えていません。" })),
      h("fieldset.col.grow", { style: { gap: "6px" } }, h("legend", { text: "3. 写真を選ぶ（クリックで選ぶ・もう一度で外す）" }), title, h("div.row", {}, all, none), making, grid, hover)),
      h("div.row", {}, count, h("div.end"), clear, use, button("閉じる", pc.close)));

    // ---------------------------------------------------------------- 1. 場所
    let reselect = false;
    function applyPlaces(r) {
      places.set(r.groups.flatMap(g => [{ key: "g:" + g.name, cells: ["▾ " + g.name], head: true }, ...g.places.map(x => ({ key: x.path, cells: [x.text], indent: 22 }))]));
      if (r.found) panel.status(r.found);
      if (r.select) { reselect = !!r.keep; places.select(r.select); } // keep：一覧を作り直しただけ（探し直さない）
    }
    const load = async (name, args) => { const r = await call(name, args); if (r) applyPlaces(r); };
    async function choosePlace(path) {
      if (reselect) { reselect = false; return; }
      const r = await call("finder.choose", { path });
      if (!r) return;
      note.textContent = r.note;
      if (r.empty) return panel.reset(r.empty);
      if (r.same) return;
      scan = r.scan; scanning = true; stop.disabled = false;
      folders = new Map(); list.set([]); await showFolder(null);
      panel.begin(pc.stages([["scan", "探す", 1]]), `${r.title} の中を探しています…`);
      await call("finder.scan", { scan: r.scan });
    }
    // ---------------------------------------------------------------- 2. フォルダ
    const rowOf = f => ({ key: f.path, cells: [f.label, f.count_text, f.period], color: f.camera ? "#0b57d0" : "" });
    on("found", ([n, f]) => { if (n !== scan || folders.has(f.path)) return; folders.set(f.path, f); list.add(rowOf(f)); if (list.key === null && f.count) list.select(f.path); });
    on("scan", ([n, part, msg]) => { if (n === scan) panel.update("scan", part, 1, msg); });
    on("scan_done", ([n, r]) => {
      if (n !== scan) return;
      scanning = false; stop.disabled = true;
      const key = list.key;
      folders = new Map(r.folders.map(f => [f.path, f])); list.set(r.folders.map(rowOf)); // カメラのフォルダを先頭に並べ直す
      if (key !== null && folders.has(key)) list.select(key, false);
      else { const first = r.folders.find(f => f.count); if (first) list.select(first.path); }
      panel.end(r.text, !r.cancelled);
    });
    on("scan_failed", ([n, i]) => { if (n !== scan) return; scanning = false; stop.disabled = true; panel.end(`探せませんでした：[${i.code}] ${i.message}`, false); });
    // ---------------------------------------------------------------- 3. 写真
    async function showFolder(path) {
      if (path !== null && path === folder) return; // 同じフォルダを選び直しただけ（読み直さない）
      folder = path; const g = ++thumbTurn;
      photos = []; title.textContent = "フォルダを選ぶと、写真が並びます。クリックで選べます。";
      if (path !== null) {
        const r = await call("finder.photos", { path });
        if (g !== thumbTurn) return;
        if (r.error) title.textContent = `フォルダを開けません：${r.error}`;
        else if (r.photos.length) title.textContent = `${path}（${comma(r.photos.length)}枚）`;
        photos = r.photos || [];
      }
      build();
      const want = photos.filter(x => !thumbs.has(x.path)).map(x => x.path);
      making.hidden = !want.length;
      let done = 0;
      const step = () => { makeBar.style.width = (done / Math.max(want.length, 1) * 100) + "%"; makeText.textContent = `縮小画像を作っています ${comma(done)}／${comma(want.length)}枚`; making.hidden = done >= want.length; };
      step();
      for (const x of want) {
        if (g !== thumbTurn) return;
        const r = await call("thumb", { path: x });
        thumbs.set(x, r); const t = tiles.get(x); if (t && g === thumbTurn) paint(t, x);
        done++; if (g === thumbTurn) step();
      }
    }
    let tiles = new Map();
    function build() {
      tiles = new Map(); grid.scrollTop = 0;
      const short = n => [...n].length <= 18 ? n : [...n].slice(0, 8).join("") + "…" + [...n].slice(-8).join("");
      grid.replaceChildren(...photos.map(f => {
        const pic = h("div.t", { style: { height: "118px", width: "130px", display: "flex", alignItems: "center", justifyContent: "center", fontSize: "11px", color: "#999" } });
        const t = h("div.tilebox", { style: { width: TILE - 8 + "px", height: TILE - 8 + "px", margin: "0 8px 8px 0", background: "#fff", position: "relative", display: "flex", flexDirection: "column", alignItems: "center", paddingTop: "4px" } }, pic, h("div", { text: short(f.name), style: { fontSize: "11px", whiteSpace: "nowrap" } }), h("div.mark", { text: "✓", hidden: true, style: { position: "absolute", left: "4px", top: "4px", width: "22px", height: "22px", background: "#0b57d0", color: "#fff", fontWeight: 700, textAlign: "center" } }));
        t.dataset.path = f.path;
        t.addEventListener("click", () => { chosen.has(f.path) ? chosen.delete(f.path) : chosen.set(f.path, f); paint(t, f.path); update(); });
        t.addEventListener("dblclick", () => call("open.file", { path: f.path })); // いつものアプリで大きく見る
        t.addEventListener("mouseenter", () => { hover.textContent = f.hover; }); t.addEventListener("mouseleave", () => { hover.textContent = ""; });
        tiles.set(f.path, t); paint(t, f.path);
        return t;
      }));
      if (!photos.length && folder !== null) grid.append(h("div", { text: "このフォルダには、選べる写真がありません", style: { color: "#777", margin: "50px auto" } }));
      update();
    }
    function paint(t, path) {
      const on = chosen.has(path), pic = t.firstChild, v = thumbs.get(path);
      t.style.outline = on ? "3px solid #0b57d0" : "1px solid #d0d0d0"; t.style.background = on ? "#dbe9ff" : "#fff"; t.lastChild.hidden = !on;
      if (v === undefined) pic.textContent = "読み込み中…";
      else if (v === null) pic.textContent = "縮小画像なし";
      else if (!pic.querySelector("img")) pic.replaceChildren(h("img", { src: v, style: { maxWidth: "118px", maxHeight: "118px" } }));
    }
    const draw = () => { tiles.forEach(paint); update(); };
    function selectAll(v) { photos.forEach(f => { if (!v) chosen.delete(f.path); else if (!chosen.has(f.path)) chosen.set(f.path, f); }); draw(); }
    function update() {
      const n = chosen.size, dirs = new Set([...chosen.values()].map(f => f.folder)).size;
      count.textContent = `選んだ写真：${comma(n)}枚` + (dirs > 1 ? `（${comma(dirs)}フォルダから）` : "");
      use.disabled = clear.disabled = !n; all.disabled = none.disabled = !photos.length;
    }
    async function send() { if (!chosen.size) return pc.info("写真を選んでください（縮小画像をクリックすると選べます）。"); await call("finder.use", { paths: [...chosen.keys()] }); await pc.close(); }

    build();
    await load("finder.places", { first: true });
    setInterval(() => load("finder.watch").catch(() => {}), WATCH_MS); // カードを差し込んだ・抜いたことに気付いて、一覧を作り直す
  });
})();
