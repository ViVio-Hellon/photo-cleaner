/* 印刷（A4 に並べて印刷）と、加工の見本。写真・並べ方の計算は裏側が持ち、ここはその位置（mm）どおりに描く */
"use strict";
(() => {
  const { h, button, call, on, comma } = pc;

  /** 強さ（1〜5）を「－」「＋」で選ぶ部品。■■■□□ と言葉で見せる（音声の画面でも使う） */
  pc.strength = (names, value, onchange) => {
    let level = value, off = false;
    const down = button("－", () => step(-1)), up = button("＋", () => step(1)), text = h("span", { style: { display: "inline-block", width: "150px" } });
    const show = () => { text.textContent = `${"■".repeat(level)}${"□".repeat(5 - level)} ${level} ${names[level - 1]}`; text.style.color = off ? "#8a8a8a" : ""; down.disabled = off || level <= 1; up.disabled = off || level >= 5; };
    const step = d => { const v = Math.min(Math.max(level + d, 1), 5); if (v !== level) { level = v; show(); return onchange && onchange(level); } };
    show();
    return { el: h("span.row.nowrap.strength", {}, "強さ", down, text, up), get value() { return level; }, set value(v) { level = v; show(); }, set off(v) { off = v; show(); } };
  };

  pc.view("print", async (root, p) => {
    const st = await call("print.init"); // 選択肢・説明・初めの値
    let photos = [], layout = null, index = 0, busy = "", canceling = false, issues = 0, printers = [], pending = [], turn = 0, timer = 0;

    const files = button("画像を追加", () => pick("print.pick_files", "ファイル選択")), folder = button("フォルダを追加", () => pick("print.pick_folder", "フォルダ選択")),
      find = button("写真を探す（ドライブ・SDカード）", () => call("finder.open", { action: "この写真を印刷に追加" }), "", { style: { width: "100%" } });
    const count = h("div.sub", { id: "photo-count" }), list = pc.listbox({ multiple: true, onselect: showSelectedPage, attrs: { className: "list grow" } });
    const order = [button("↑", () => move(-1)), button("↓", () => move(1)), button("外す", () => edit("print.remove", { selected: selected() })), button("すべて外す", async () => { index = 0; issues = 0; await edit("print.clear"); panel.status(""); })];
    const sorts = [button("名前順", () => edit("print.sort", { key: "name" })), button("撮影日順", () => edit("print.sort", { key: "taken" }))];

    const change = () => schedule();
    const orientation = pc.radios([["portrait", "縦"], ["landscape", "横"]], "portrait", change);
    const arrangement = pc.radios([...st.grids, ...st.sizes], "4", change);
    const fit = pc.radios([["pad", "写真全体を入れる（枠に余白が出ることがある）"], ["crop", "枠いっぱいに入れる（はみ出す部分は切る）"]], "pad", change);
    const rotate = pc.check("写真を回して枠の向きに合わせる（大きく入る）", false, change);
    const enhance = pc.radios(st.modes, "none", onEnhance), strength = pc.strength(st.level_names, st.default_level, () => sync()), enote = h("div.sub.wrap", { style: { minHeight: "38px" } });
    const caption = pc.select(st.captions, "none", change), title = h("input", { type: "text", id: "title", oninput: change, style: { width: "270px" } });
    const numbers = pc.check("ページ番号を入れる", true, change), margin = pc.select(["5", "10", "15", "20"], st.default_margin, change), mnote = h("div.sub.wrap", { id: "margin-note", style: { minHeight: "38px" } });

    const prev = button("◀ 前のページ", () => go(-1)), next = button("次のページ ▶", () => go(1)), pageText = h("span", { id: "page", style: { minWidth: "110px", textAlign: "center" } });
    const making = h("div.row.nowrap", { hidden: true, style: { marginLeft: "10px" } }), makeBar = h("i"), makeText = h("span.sub");
    making.append(h("div.bar", { style: { width: "110px", flex: "none" } }, makeBar), makeText);
    const stage = h("div.grow", { id: "stage", style: { background: "#c8c8c8", position: "relative", overflow: "hidden" } });

    const summary = h("div.value.wrap", { id: "summary" }), panel = pc.panel();
    const printer = pc.select([st.available ? "プリンターを調べています…" : "（印刷は Windows でできます）"], undefined, change, { disabled: true, id: "printer", style: { width: "330px" } });
    const psettings = button("プリンターの設定…", editPrinter), copies = h("input.num", { type: "number", min: 1, max: 99, value: 1, id: "copies", style: { width: "56px" } });
    const mode = pc.radios([["all", "すべて"], ["current", "表示中のページ"], ["range", "指定"]], "all"), range = h("input", { type: "text", id: "range", style: { width: "70px" }, onfocus: () => { mode.value = "range"; } });
    const problems = button("追加できなかった写真・エラー", () => call("print.issues")), cancel = button("中止", doCancel), print = button("印刷する", doPrint, "start", { id: "start" });
    const lab = t => h("div", { text: t, style: { marginTop: "8px" } });
    root.append(
      h("div.row.nowrap.grow", { style: { alignItems: "stretch", gap: "10px" } },
        h("fieldset.col", { style: { width: "290px", gap: "6px" } }, h("legend", { text: "1. 印刷する写真" }), h("div.row", {}, files, folder), find, count, list.el, h("div.row", {}, order), h("div.row", {}, "並び順：", sorts), h("div.sub", { text: "画像やフォルダをこの画面へドラッグ＆ドロップできます。" })),
        h("fieldset.col", { style: { width: "362px", gap: "3px", overflow: "auto", alignItems: "flex-start" } }, h("legend", { text: "2. 並べ方" }),
          h("div.row", {}, "用紙", h("span.value", { text: "A4" }), h("span", { text: "向き", style: { marginLeft: "18px" } }), orientation.list),
          lab("1ページに並べる枚数"), h("div", { style: { display: "grid", gridTemplateColumns: "repeat(5, 62px)", gap: "2px" } }, st.grids.map(g => arrangement.items[g[0]])), h("div.row", {}, st.sizes.map(g => arrangement.items[g[0]])),
          h("div.sub", { text: "L判・2L判・名刺は、その大きさで並べます（89×127mm・127×178mm・55×91mm）" }),
          lab("写真の合わせ方"), fit.list, rotate, h("div.sub", { text: "縦長の写真が横向きに印刷されることがあります", style: { paddingLeft: "22px" } }),
          lab("文字をくっきりさせる加工（印刷のときに行う）"), h("div.row", {}, enhance.list), strength.el, enote, button("見本を見る（効き具合を拡大して確かめる）", openSample),
          h("div.row", { style: { marginTop: "8px" } }, "写真の下の文字", caption), lab("タイトル（各ページの上に入れる。空なら入れない）"), title,
          h("div.row", { style: { marginTop: "8px" } }, numbers, h("span", { text: "余白", style: { marginLeft: "14px" } }), margin, "mm"), mnote),
        h("fieldset.col.grow", { style: { gap: "6px" } }, h("legend", { text: "3. プレビュー" }), h("div.row.nowrap", {}, prev, pageText, next, making), stage)),
      summary, panel.el,
      h("div.row", {}, "プリンター", printer, psettings, h("span", { text: "部数", style: { marginLeft: "12px" } }), copies, h("span", { text: "ページ", style: { marginLeft: "12px" } }), mode.list, range, h("span.sub", { text: "例 2-5" })),
      h("div.sub", { text: "写真ファイルは読むだけで、書き換えません。PDFにしたいときは、プリンターで「Microsoft Print to PDF」を選ぶと、保存先を聞きます。" }),
      h("div.row", { style: { justifyContent: "flex-end", gap: "8px" } }, problems, cancel, print, button("閉じる", () => pc.ui.closing()), st.available ? null : h("span.sub", { text: "（印刷は Windows でできます）" })));

    const selected = () => [...list.selected].sort((a, b) => a - b);
    const settings = () => ({ orientation: orientation.value, arrangement: arrangement.value, fit: fit.value, auto_rotate: rotate.value, caption: caption.value, title: title.value,
      page_numbers: numbers.value, margin_mm: +margin.value, enhance: enhance.value, enhance_level: strength.value, printer: printers.length ? printer.value : "" });
    function onEnhance() { strength.off = enhance.value === "none"; enote.textContent = st.descriptions[enhance.value]; return sync(); }
    const sync = () => call("print.enhance", { mode: enhance.value, level: strength.value }); // 見本の画面と同じ選び方にする

    // ---------------------------------------------------------------- 並べ方の計算とプレビュー
    function schedule() { clearTimeout(timer); timer = setTimeout(() => pc.guard(refresh), 150); }
    async function refresh() {
      clearTimeout(timer);
      const g = ++turn, r = await call("print.layout", { settings: settings(), index });
      if (g !== turn) return;
      layout = r; index = r.index;
      mnote.textContent = r.margin_note; summary.textContent = r.summary;
      draw(); update();
      if (r.edges_unknown) { await call("print.edges", { settings: settings() }); if (g === turn) schedule(); } // 印刷できない縁を裏で調べ、分かったら並べ直す
    }
    const cache = new Map();
    let drawing = 0;
    function draw() {
      const g = ++drawing, r = layout, W = stage.clientWidth, H = stage.clientHeight;
      if (!r) return;
      const s = Math.min((W - 24) / r.width, (H - 24) / r.height), ox = (W - r.width * s) / 2, oy = (H - r.height * s) / 2;
      const at = (b, style = {}, text) => h("div", { text: text || "", style: { position: "absolute", left: ox + b.x * s + "px", top: oy + b.y * s + "px", width: b.w * s + "px", height: b.h * s + "px", ...style } });
      const center = { display: "flex", alignItems: "center", justifyContent: "center", textAlign: "center", whiteSpace: "pre-wrap" };
      const page = { x: 0, y: 0, w: r.width, h: r.height }, small = Math.max(7, Math.floor(s * 2.6)) * 4 / 3;
      const out = [at(page, { background: "#fff", outline: "1px solid #888", boxShadow: "3px 3px 0 #9a9a9a" })];
      const [l, t, R, b] = r.edges;
      if (l || t || R || b) out.push(at({ x: l, y: t, w: r.width - l - R, h: r.height - t - b }, { border: "1px dotted #e3a3a3" })); // この線の外は印刷されない
      const finish = () => stage.replaceChildren(...out);
      making.hidden = true;
      if (r.error) { out.push(at(page, { ...center, color: "#b00020", padding: "20px" }, r.error)); pageText.textContent = ""; return finish(); }
      if (!r.pages) { out.push(at(page, { ...center, color: "#777" }, "写真を追加すると、\nここに印刷の見本が出ます")); pageText.textContent = ""; return finish(); }
      pageText.textContent = `${r.index + 1} / ${r.pages} ページ`;
      if (r.title) out.push(at(r.title.rect, { display: "flex", alignItems: "center", fontWeight: 700, whiteSpace: "nowrap", overflow: "hidden", fontSize: Math.max(8, Math.floor(s * r.title.mm * 0.42)) * 4 / 3 + "px" }, r.title.text));
      for (const x of r.slots) out.push(at(x, { border: "1px dashed #d6d6d6" }));
      const wants = [];
      const bad = (x, text) => at(x, { ...center, background: "#e6e6e6", border: "1px solid #999", color: "#555", fontSize: "11px", overflow: "hidden" }, text);
      for (const x of r.placed) {
        if (!x.ok) out.push(bad(x.slot, "読み込めません"));
        else {
          const w = Math.max(1, pc.round(x.drawn.w * s)), hh = Math.max(1, pc.round(x.drawn.h * s)), key = [x.path, w, hh, r.fit, x.rotate].join("|");
          const e = at(x.drawn, { ...center, background: "#eee", color: "#888", fontSize: small + "px", overflow: "hidden" }, "読み込み中…");
          const show = v => { if (v) e.replaceChildren(h("img", { src: v, style: { width: "100%", height: "100%" } })); else e.replaceWith(bad(x.slot, "プレビューできません\n（印刷はできることがあります）")); };
          out.push(e);
          if (cache.has(key)) wants.push({ show: () => show(cache.get(key)) }); else wants.push({ key, show, args: { photo: x.photo, w, h: hh, fit: r.fit, rotate: x.rotate } });
        }
        if (x.caption) out.push(at(x.caption.rect, { textAlign: "center", fontSize: small + "px", lineHeight: 1.1, whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }, x.caption.text));
      }
      if (r.footer) out.push(at(r.footer.rect, { ...center, whiteSpace: "nowrap", fontSize: small + "px" }, r.footer.text));
      finish();
      wants.filter(w => !w.key).forEach(w => w.show());
      return pc.guard(async () => {
        const list = wants.filter(w => w.key);
        for (let i = 0; i < list.length; i++) {
          making.hidden = false; makeBar.style.width = i / list.length * 100 + "%"; makeText.textContent = `プレビューを作っています ${i}／${list.length}枚`;
          const v = await call("print.preview", list[i].args);
          if (cache.size > 240) cache.clear();
          cache.set(list[i].key, v);
          if (g !== drawing) return; // もう別のページ・設定を表示している
          list[i].show(v);
        }
        making.hidden = true;
      });
    }
    new ResizeObserver(() => requestAnimationFrame(() => { if (layout) draw(); })).observe(stage);
    async function go(d) { index += d; return refresh(); }
    async function showSelectedPage(i) { if (!layout || !layout.per_page) return; const q = Math.floor(Math.min(...list.selected, i) / layout.per_page); if (q !== index && q < layout.pages) { index = q; return refresh(); } }

    // ---------------------------------------------------------------- 写真の追加・並べ替え
    function showPhotos(r, keep = []) {
      photos = r.photos; issues = r.issues;
      list.set(photos.map((f, i) => `${String(i + 1).padStart(3, " ")}. ${f.name}${f.ok ? "" : "（読めません）"}`));
      photos.forEach((f, i) => { if (!f.ok) list.el.children[i].style.color = "#b00020"; });
      list.selectMany(keep);
      const bad = photos.filter(f => !f.ok).length;
      count.textContent = `${comma(photos.length)}枚` + (bad ? `（読めない写真 ${comma(bad)}枚）` : "") + (photos.length > 1 ? "　↑↓で順番を変えられます" : "");
    }
    async function edit(name, args = {}, keep) { if (busy || !photos.length) return; showPhotos(await call(name, args), keep); await refresh(); }
    async function move(d) {
      const s = selected();
      if (!s.length || (d < 0 ? s[0] === 0 : s[s.length - 1] === photos.length - 1)) return;
      const keep = s.map(i => i + d);
      await edit("print.move", { selected: s, step: d }, keep);
      list.el.children[keep[0]].scrollIntoView({ block: "nearest" });
      await showSelectedPage(keep[0]);
    }
    async function pick(name, how) { const v = await call(name); if (v.length) await add(v, how); }
    async function add(paths, how) {
      if (busy === "print") return pc.info("印刷中のため追加できません。終わってからもう一度追加してください。");
      if (busy) { pending.push(...paths); return; }
      panel.begin(null, "写真を探しています…"); busy = "add"; canceling = false; update();
      await call("print.add", { paths, how });
    }

    // ---------------------------------------------------------------- プリンター・印刷
    async function loadPrinters() {
      const r = await call("print.printers");
      printers = r;
      printer.disabled = !r.length;
      printer.fill(r.length ? r.map(x => [x.name, x.label]) : ["プリンターがありません（Windows の設定で追加してください）"], r.length ? r[0].name : undefined);
      schedule(); update();
    }
    async function editPrinter() {
      const r = await call("print.printer_settings", { settings: settings() });
      if (!r) return;
      if (r.error) return pc.error(r.error);
      if (r.orientation !== orientation.value) orientation.value = r.orientation; // プレビューも向きに合わせて並べ直す
      panel.status(r.text); schedule();
    }
    async function doPrint() {
      if (busy || !layout || !layout.pages) return;
      const args = { settings: settings(), mode: mode.value, range: range.value, copies: copies.value, index };
      const c = await call("print.check", args);
      if (c.none) return;
      if (c.info) return pc.info(c.info);
      if (c.warn) return pc.warn(c.warn);
      if (!await pc.ask(c.text)) return;
      panel.begin(pc.stages([["print", "印刷", 1]]), `「${printer.value}」へ送る準備をしています…`); busy = "print"; canceling = false; update();
      await call("print.start", { settings: args.settings, first: c.first, last: c.last, copies: c.copies, output: c.output });
    }
    async function doCancel() { if (busy) { canceling = true; await call("print.cancel"); panel.status("中止しています…"); } }
    async function openSample() {
      if (!layout || !layout.pages) return pc.info("写真を追加してください。");
      const s = selected(), m = await call("print.sample", { settings: settings(), index, selected: s.length ? s[0] : -1 });
      if (m) return pc.info(m);
    }
    function update() {
      const has = photos.length > 0, b = !!busy;
      print.disabled = !(layout && layout.pages && !b && printers.length); psettings.disabled = !printers.length || b; cancel.disabled = !b;
      [files, folder, find].forEach(x => { x.disabled = busy === "print"; });
      [...order, ...sorts].forEach(x => { x.disabled = !has || b; });
      prev.disabled = !(index > 0); next.disabled = !(layout && index < layout.pages - 1);
      problems.disabled = !(issues || photos.some(f => !f.ok));
    }
    on("progress", ([, stage, cur, total, msg]) => {
      if (!busy || canceling) return;
      if (stage === "print") panel.update("print", cur, total, `印刷しています：${msg}`);
      else if (stage === "inspect") {
        if (panel.pulsing) panel.counting(pc.stages([["inspect", "写真を調べる", 1]]));
        panel.update("inspect", cur, total, `写真を調べています：${msg}（${comma(cur + 1)}／${comma(total)}枚）`);
      } else panel.update(stage, cur, total, msg);
    });
    on("done", async ([kind, r]) => {
      busy = "";
      if (kind === "add") {
        panel.end(r.text); showPhotos(r); await refresh();
        if (pending.length) { const v = pending; pending = []; await add(v, "追加中に指定"); }
      } else { issues = r.issues; panel.end(null, !r.cancelled); panel.time(`かかった時間 ${pc.duration(r.seconds)}`); panel.status(r.text); }
      update();
    });
    on("cancelled", () => { busy = ""; pending = []; panel.end("中止しました。", false); update(); });
    on("failed", async ([, i]) => { busy = ""; issues++; panel.end(`止まりました：[${i.code}] ${i.message}`, false); update(); await pc.error(`[${i.code}] ${i.message}\n\n${i.number_text}\n実行ID：${i.run_id}`); });
    on("enhance", v => { enhance.value = v.mode; strength.value = v.level; strength.off = v.mode === "none"; enote.textContent = st.descriptions[v.mode]; });
    on("drop", paths => add(paths, "ドラッグ＆ドロップ"));
    on("add", m => add(m.paths, m.how));
    pc.ui.closing = async () => { if (busy === "print" && !await pc.ask("印刷中です。中止して閉じますか？")) return; await call("window.cancel"); return pc.close(); };

    await onEnhance(); update(); await refresh();
    if (st.available) pc.guard(loadPrinters);
    if (p.initial && p.initial.length) await add(p.initial, "起動時の指定");
  });

  /** 加工の見本：写真の真ん中あたりを、印刷と同じ細かさで、加工なしと並べて見せる */
  pc.view("sample", async (root, p) => {
    const st = p.init, SIZE = 420;
    let ready = false, turn = 0;
    const mode = pc.radios(st.modes, p.mode, changed), strength = pc.strength(st.level_names, p.level, changed);
    const right = h("div.value", { id: "sample-title" }), status = h("div.sub.wrap", { id: "sample-status", style: { minHeight: "38px" } }), panel = pc.panel();
    const box = () => h("div", { style: { width: SIZE + "px", height: SIZE + "px", background: "#e6e6e6", display: "flex", alignItems: "center", justifyContent: "center" } }), a = box(), b = box();
    root.append(h("div.sub", { text: "写真の真ん中あたりを、印刷と同じ細かさで表示しています（画面では紙より大きく見えます）。" }),
      h("div.row", {}, "加工：", mode.list, h("span.gap16"), strength.el),
      h("div", { style: { display: "grid", gridTemplateColumns: `${SIZE}px ${SIZE}px`, gap: "4px 10px" } }, h("div.value", { text: "加工なし（目安）" }), right, a, b), status, panel.el, h("div.grow"), h("div.row", {}, h("div.end"), button("閉じる", pc.close)));
    async function changed() { await call("sample.enhance", { mode: mode.value, level: strength.value }); return draw(); }
    const labels = () => { strength.off = mode.value === "none"; right.textContent = st.modes.find(m => m[0] === mode.value)[1] + (mode.value === "none" ? "" : `（強さ ${strength.value}／5）`); };
    async function draw() {
      labels();
      if (!ready) return;
      const g = ++turn, r = await call("sample.view", { mode: mode.value, level: strength.value });
      if (g !== turn) return;
      status.textContent = r.text;
      a.replaceChildren(h("img", { src: r.plain })); b.replaceChildren(h("img", { src: r.view }));
    }
    on("step", t => panel.update("work", 0, 0, t));
    on("loaded", e => { if (e) return panel.end(`見本を作れませんでした：${e}`, false); panel.el.hidden = true; ready = true; return draw(); });
    on("enhance", v => { mode.value = v.mode; strength.value = v.level; return draw(); });
    labels(); panel.begin(null, "元の細かさで読み込んでいます（1／2）");
    await call("sample.load");
  });
})();
