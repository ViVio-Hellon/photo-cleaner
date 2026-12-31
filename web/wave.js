/* 波形（編集前・編集後） */
"use strict";
(() => {
  const { h, button, call, on } = pc;
  const RULER = 18, FONT = '11px "Yu Gothic UI","Meiryo UI",sans-serif', SMALL = '10.5px "Yu Gothic UI","Meiryo UI",sans-serif';
  const C = { peakA: "#a9c1dc", rmsA: "#2f639b", peakB: "#a9d8b4", rmsB: "#24834a", removed: "#f6d3d3", cut: "#b03030", quiet: "#d77a00", ceiling: "#c62828", split: "#2e7d32", gain: "#7b3fb0", select: "rgba(255,213,79,.3)", cursor: "#1565c0" };

  pc.view("wave", async root => {
    const st = await call("wave.init");
    let data = null, selection = null, drag = null, quiet = null, heads = [null, null], ticking = false;
    const info = h("div.value.wrap", { id: "info", style: { minHeight: "38px" } }), hover = h("div.wrap", { id: "hover", style: { minHeight: "19px" } });
    const scale = pc.radios([["db", "dB（小さい音も見やすい）"], ["amp", "振幅"]], "db", () => draw()), gain = pc.check("倍率の線", true, () => paint());
    const useCut = button("選んだ範囲を切り取りにする", async () => { if (!selection) return; const [from, to] = selection.range; selection = null; await call("wave.use_cut", { from, to }); await draw(); });
    const length = pc.select(st.lengths, st.lengths[0][0]), start = processed => call("wave.play", { processed, length: length.value });
    const playA = button("▶ 編集前をここから", () => start(false)), playB = button("▶ 編集後をここから", () => start(true)), stop = button("■ 止める", async () => { await call("wave.stop"); await tick(); }, "", { disabled: !st.can_play });
    const status = h("span.sub.wrap", { id: "play-text", style: { flex: "1 1 0", minWidth: 0 }, text: st.can_play ? "波形をクリックすると、その位置（青い縦線）から再生できます。ダブルクリックですぐ再生。" : "再生は Windows だけです（波形の表示と調節はできます）。" });
    const canvas = id => h("canvas", { id, style: { width: "100%", height: "100%", display: "block" } }), before = canvas("before"), after = canvas("after");
    const frame = c => h("div", { style: { flex: "1 1 0", minHeight: "90px", border: "1px solid #c8c8c8", background: "#fff", overflow: "hidden", minWidth: 0 } }, c);
    const thumb = h("div", { style: { position: "absolute", top: 0, bottom: 0, background: "#cdcdcd" } }), bar = h("div", { id: "scroll", style: { position: "relative", height: "17px", background: "#f0f0f0", marginTop: "4px", flex: "none" } }, thumb);
    before.style.cursor = "crosshair";
    root.append(info,
      h("div.row", {}, button("全体を表示", () => move("wave.all")), button("－ 縮小", () => move("wave.zoom", { factor: 2 })), button("＋ 拡大", () => move("wave.zoom", { factor: 0.5 })),
        h("span", { text: "縦の目盛り：", style: { marginLeft: "10px" } }), scale.list, h("span.gap8"), gain, h("div.end"), button("無音の線を自動に戻す", () => call("wave.use_quiet", { db: null })), useCut),
      h("div.row.nowrap", {}, h("span", { text: "再生：" }), playA, playB, stop, h("span", { text: "長さ", style: { marginLeft: "6px" } }), length, status),
      h("div.sub", { text: "編集前（クリックで再生位置・ドラッグで範囲を選ぶ・オレンジの点線は上下にドラッグ）" }), frame(before),
      h("div.sub", { text: "編集後（加工した結果。削った所は詰めて短くなります。クリックで再生位置）" }), frame(after), bar, hover,
      h("div.sub.wrap", { text: "色：薄い色＝いちばん大きい値・濃い色＝音の大きさ／赤い所＝削る所／オレンジの点線＝無音とみなす大きさ（音の大きさがこれより下の所を無音・雑音だけとする）／紫の線＝倍率（真ん中 0 dB・上下の端 ±40 dB）／赤い点線＝-1 dB（割れない上限）／緑の線＝分割の位置／青い線＝再生位置" }),
      h("div.row", { style: { justifyContent: "flex-end" } }, button("閉じる", () => pc.close())));

    const size = () => ({ w: Math.max(50, Math.floor(before.clientWidth)), h: Math.max(60, Math.floor(before.clientHeight) - RULER), scale: scale.value });
    const move = async (name, args = {}) => { await call(name, { ...size(), ...args }); await draw(); };

    // ---------------------------------------------------------------- 描く
    let turn = 0;
    async function draw() {
      const t = ++turn, d = await call("wave.draw", size());
      if (t !== turn) return;
      data = d; heads = d.heads;
      const n = d.blocks || 1; thumb.style.left = d.view[0] / n * 100 + "%"; thumb.style.width = (d.blocks ? (d.view[1] - d.view[0]) / n * 100 : 100) + "%";
      playA.disabled = playB.disabled = !d.ready;
      paint();
    }
    function paint() { useCut.disabled = !selection; if (!data) return; one(before, data.before, C.peakA, C.rmsA, 0); one(after, data.after, C.peakB, C.rmsB, 1); }
    function one(canvas, d, peak, rms, side) {
      const { w, h: H } = size(), dpr = window.devicePixelRatio || 1, g = canvas.getContext("2d"), mid = H / 2, half = H / 2 - 2;
      canvas.width = Math.round(w * dpr); canvas.height = Math.round((H + RULER) * dpr);
      g.scale(dpr, dpr); g.font = FONT;
      const text = (t, x, y, color, align = "left", base = "top", font = FONT) => { g.fillStyle = color; g.textAlign = align; g.textBaseline = base; g.font = font; g.fillText(t, x, y); };
      const line = (x0, y0, x1, y1, color, width = 1, dash = []) => { const o = width % 2 ? 0.5 : 0; g.strokeStyle = color; g.lineWidth = width; g.setLineDash(dash); g.beginPath(); g.moveTo(Math.floor(x0) + (x0 === x1 ? o : 0), Math.floor(y0) + (y0 === y1 ? o : 0)); g.lineTo(Math.floor(x1) + (x0 === x1 ? o : 0), Math.floor(y1) + (y0 === y1 ? o : 0)); g.stroke(); g.setLineDash([]); };
      const hline = ([top, bottom], color, label) => { line(0, top, w, top, color, 1, [4, 3]); line(0, bottom, w, bottom, color, 1, [4, 3]); text(label, w - 4, top - 2, color, "right", "bottom", SMALL); };
      if (d.note !== undefined) text(d.note, w / 2, mid, "#666", "center", "middle");
      for (const [a, b] of d.removed || []) { g.fillStyle = C.removed; g.fillRect(a, 0, b - a, H); if (b - a > 40) text("削る", (a + b) / 2, 10, C.cut, "center", "middle"); }
      if (d.bars) {
        line(0, mid, w, mid, "#ddd");
        for (const [k, color] of [[0, peak], [1, rms]]) { g.fillStyle = color; d.bars.forEach((b, x) => { if (b[k] >= 0.5) g.fillRect(x, mid - b[k], 1, 2 * b[k] + 1); }); }
      }
      const q = side === 0 && (quiet || d.quiet);
      if (q) hline(q.lines, C.quiet, q.text);
      if (d.curve && gain.value) {
        g.strokeStyle = C.gain; g.lineWidth = 2;
        for (const c of d.curve) { g.beginPath(); for (let i = 0; i < c.length; i += 2) g.lineTo(c[i], c[i + 1]); g.stroke(); }
        text("倍率 +40 dB", 4, 4, C.gain, "left", "top", SMALL); text("-40 dB", 4, H - 4, C.gain, "left", "bottom", SMALL);
      }
      for (const [x, label] of d.cuts || []) { line(x, 0, x, H, C.cut, 2); text(label, x + 3, H - 4, C.cut, "left", "bottom"); }
      if (d.ceiling) hline(d.ceiling, C.ceiling, "-1 dB");
      for (const [x, label] of d.splits || []) { line(x, 0, x, H, C.split, 2); text(label, x + 3, 4, C.split); }
      if (side === 0 && selection) { const [a, b] = selection.x; g.fillStyle = C.select; g.fillRect(a, 0, b - a, H); g.strokeStyle = "#c9a227"; g.lineWidth = 1; g.strokeRect(a + 0.5, 0.5, b - a, H - 1); }
      if (d.ruler) { line(0, H, w, H, "#bbb"); for (const [x, label] of d.ruler) { line(x, H, x, H + 5, "#888"); text(label, x + 2, H + 4, "#555", "left", "top", SMALL); } }
      const x = heads[side];
      if (x !== null && x !== undefined) line(x, 0, x, H, C.cursor, 2);
    }

    // ---------------------------------------------------------------- 鳴っているあいだの青い線
    async function tick() {
      const r = await call("wave.tick", size());
      heads = r.heads; if (r.over) status.textContent = "再生が終わりました。";
      paint();
      if (r.playing) { if (!ticking) { ticking = true; setTimeout(() => { ticking = false; tick(); }, 50); } }
    }

    // ---------------------------------------------------------------- マウス（続けて動いたら、最後の位置だけを使う）
    const latest = f => { let next = null, busy = false; return async (...a) => { next = a; if (busy) return; busy = true; try { while (next) { const v = next; next = null; await f(...v); } } finally { busy = false; } }; };
    const at = (c, e) => { const r = c.getBoundingClientRect(); return { x: e.clientX - r.left, y: e.clientY - r.top }; };
    const showHover = latest(async (c, e) => { if (drag) return; const t = await call("wave.hover", { ...size(), ...at(c, e) }); if (t && !drag) hover.textContent = t; });
    const onDrag = latest(async e => {
      const m = drag && await drag.ready; if (!m || !drag) return;
      const p = at(before, e);
      if (m.mode === "quiet") { const r = await call("wave.quiet", { ...size(), ...p }); if (!drag) return; quiet = r.quiet; hover.textContent = r.text; }
      else { const r = await call("wave.select", { ...size(), ...p, from: m.block }); if (!drag) return; selection = r; hover.textContent = r.text; }
      paint();
    });
    for (const c of [before, after]) {
      c.addEventListener("wheel", e => { e.preventDefault(); move("wave.zoom", { factor: e.deltaY < 0 ? 0.8 : 1.25, x: at(c, e).x }); }, { passive: false });
      c.addEventListener("mousemove", e => { if (!drag) showHover(c, e); });
    }
    before.addEventListener("pointerdown", e => {
      if (e.button) return;
      before.setPointerCapture(e.pointerId); selection = null;
      drag = { x: e.clientX, y: e.clientY, moved: false, ready: call("wave.press", { ...size(), ...at(before, e) }) };
    });
    before.addEventListener("pointermove", e => { if (drag && (drag.moved || Math.abs(e.clientX - drag.x) + Math.abs(e.clientY - drag.y) > 0)) { drag.moved = true; onDrag(e); } });
    before.addEventListener("pointerup", async e => {
      if (!drag) return;
      const d = drag, m = await d.ready, p = at(before, e);
      if (m.mode === "quiet") {
        const r = d.moved && await call("wave.quiet", { ...size(), ...p });
        drag = null; quiet = null;
        if (r) await call("wave.use_quiet", { db: r.quiet.db });
      } else {
        const r = await call("wave.select", { ...size(), ...p, from: m.block });
        drag = null;
        if (r.range[1] - r.range[0] < 2) { selection = null; hover.textContent = await call("wave.cursor", { block: m.block }); } else { selection = r; hover.textContent = r.text; } // ドラッグしなかった：再生位置
      }
      await draw();
    });
    before.addEventListener("dblclick", () => { if (!playA.disabled) start(false); });
    after.addEventListener("click", async e => { const t = await call("wave.after_click", { ...size(), ...at(after, e) }); if (t) { hover.textContent = t; await draw(); } });
    after.addEventListener("dblclick", () => { if (!playB.disabled) start(true); });
    let grab = null;
    const scroll = latest(to => move("wave.scroll", { to }));
    bar.addEventListener("pointerdown", e => {
      const r = bar.getBoundingClientRect(), k = thumb.getBoundingClientRect(), x = e.clientX;
      if (x < k.left || x > k.right) { const span = k.width / r.width, a = (k.left - r.left) / r.width; scroll(x < k.left ? a - span : a + span); return; } // 帯の外：1 画面ぶん動かす
      bar.setPointerCapture(e.pointerId); grab = x - k.left;
    });
    bar.addEventListener("pointermove", e => { if (grab !== null) { const r = bar.getBoundingClientRect(); scroll((e.clientX - grab - r.left) / r.width); } });
    bar.addEventListener("pointerup", () => { grab = null; });

    on("info", t => { info.textContent = t; });
    on("play", t => { status.textContent = t; });
    on("redraw", () => draw());
    on("loaded", () => { selection = null; return draw(); });
    on("playing", () => tick());
    new ResizeObserver(() => requestAnimationFrame(() => draw())).observe(before);
    await call("wave.refresh"); await draw();
  });
})();
