/* 音声の加工 */
"use strict";
(() => {
  const { h, button, call, on, comma } = pc;
  const NO_SOURCE = "音声ファイルまたはフォルダを選んでください（ドラッグ＆ドロップもできます。フォルダは中身を調べます）";

  pc.view("audio", async (root, p) => {
    const st = await call("audio.init");
    let sources = 0, items = [], issues = 0, busy = "", recollect = false, canceling = false, finished = false, custom = "", valid = false, turn = 0;
    const files = button("音声を選択（複数可）", () => pick("audio.pick_files", "ファイル選択")), folder = button("フォルダを選択", () => pick("audio.pick_folder", "フォルダ選択")), clear = button("クリア", doClear),
      sub = pc.check("サブフォルダも含める", true, () => collect()), problems = button("対象外・エラーの一覧", () => call("audio.issues"));
    const summary = h("div.wrap", { text: NO_SOURCE, id: "summary" });
    const list = pc.tree([["ファイル", 260], ["形式", 60], ["長さ", 80], ["周波数・チャンネル", 150], ["フォルダ", 380]].map(([text, width]) => ({ text, width })), { onselect: () => changed({ selected: true }) });
    const up = button("↑", () => move(-1)), down = button("↓", () => move(1));

    const ch = () => changed(), field = (id, value, w) => h("input.num", { type: "text", id, value, style: { width: w + "px" }, oninput: ch });
    const join = pc.check("結合", false, ch), channels = pc.select(st.channels, st.channels[0][0], ch);
    const cut = pc.check("切り取り", false, ch), cutStart = field("cut-start", "", 80), cutEnd = field("cut-end", "", 80);
    const trimOn = pc.check("無音を詰める", false, ch), trim = pc.select(st.trims, st.trims[0][0], ch), gate = pc.check("ノイズゲート", false, ch), gateDb = pc.select(st.gates, st.default_gate, ch), quiet = field("quiet", "", 50);
    const volume = pc.radios(st.volumes, st.default_volume, ch), strength = pc.strength(st.level_names, st.default_level, ch), gain = field("gain", "+6", 60);
    const fade = pc.check("フェード", false, ch), fadeIn = field("fade-in", "2", 50), fadeOut = field("fade-out", "2", 50), split = pc.check("分割：", false, ch), minutes = field("minutes", "10", 50);
    const effects = h("div.value.wrap", { id: "effects" }), playA = button("▶ 元の音を聴く", () => play("original")), playB = button("▶ 加工した音を聴く", () => play("boosted")), stop = button("■ 止める", () => call("audio.stop"));
    const wave = button("📈 波形を見る（編集前・編集後）", () => call("audio.wave")), ptext = h("span.sub.wrap", { id: "preview-text", style: { flex: "1 1 0", minWidth: 0 } });
    const format = pc.radios(st.formats, st.formats[0][0], () => { showNote(); return changed(); }), fnote = h("div.sub.wrap", { id: "format-note", style: { maxWidth: "390px", minHeight: "57px" } });
    const output = h("input.grow", { type: "text", readOnly: true, id: "output" }), panel = pc.panel();
    const open = button("保存先を開く", () => call("audio.open_output").then(m => m && pc.error(m)), "", { disabled: true }), cancel = button("中止", doCancel), start = button("加工して保存", doStart, "start", { id: "start" });
    const line = (head, ...body) => [h("div", { style: { paddingTop: "3px" } }, head), h("div.row", {}, body)], g = t => h("span", { text: t }), sp = t => h("span", { text: t, style: { marginLeft: "16px" } });
    const showNote = () => { fnote.textContent = st.notes[format.value]; };
    root.append(
      h("fieldset.col.grow", { style: { gap: "6px" } }, h("legend", { text: "1. 加工する音声（ファイル・フォルダ）" }),
        h("div.row", {}, files, folder, clear, h("span.gap16"), sub, h("div.end"), problems), summary, h("div.sub", { text: "エクスプローラーから音声やフォルダを、この画面へドラッグ＆ドロップできます（複数まとめて可）。" }),
        h("div.row.nowrap.grow", { style: { alignItems: "stretch" } }, Object.assign(list.el, { style: "flex:1 1 0;min-height:90px" }), h("div.col", { style: { gap: "4px", alignItems: "center" } }, up, down, h("span.sub", { text: "順番" })))),
      pc.group("2. 加工（チェックしたものを、上から順にかけます）", "", h("div", { style: { display: "grid", gridTemplateColumns: "max-content 1fr", gap: "4px 8px" } },
        line(join, g("一覧の音声を上から順に 1 つにつなぐ（並べ替えは右の ↑↓）"), sp("左右"), channels),
        line(cut, cutStart, g("から"), cutEnd, h("span.sub", { text: "まで（「12:30」「1:02:03」の形。空なら最初から・最後まで）" })),
        line(trimOn, trim, h("span.gap16"), gate, gateDb, sp("無音とみなす大きさ"), quiet, h("span.sub", { text: "dB（空＝自動）" })),
        line("音量", st.volumes.flatMap(([k]) => [volume.items[k], ...(k === "boost" ? [strength.el, h("span")] : k === "gain" ? [gain, g("dB")] : [])])),
        line(fade, g("始め"), fadeIn, g("秒・終わり"), fadeOut, g("秒"), h("span.gap16"), split, minutes, g("分ごとに分ける（名前_01・名前_02 …）"))),
        h("div.sub", { style: { marginTop: "6px" }, text: "「小さい声を聞きやすく」は話し声を聞きやすい大きさまで上げ、声の大小をそろえます（雑音は話し声より上げない）。上げた所は -1 dB を超えないよう抑えます（割れない）。" }), effects,
        h("div.row.nowrap", { style: { marginTop: "8px" } }, playA, playB, stop, h("span.gap8"), wave, ptext)),
      h("div.row.nowrap", { style: { alignItems: "stretch", gap: "10px" } }, pc.group("3. 保存の形式", "", h("div.row", { style: { gap: "12px" } }, format.list), fnote),
        pc.group("4. 保存先", "grow", h("div.row.nowrap", {}, output, button("変更", async () => { const d = await call("audio.pick_output"); if (d) { custom = d; await showOutput(); } }), button("既定に戻す", () => { custom = ""; return showOutput(); })),
          h("div.sub", { style: { marginTop: "4px" }, text: st.output_note }))),
      panel.el, h("div.row", { style: { justifyContent: "flex-end", gap: "8px" } }, open, cancel, start, button("閉じる", () => pc.ui.closing())));

    const form = () => ({ join: join.value, channels: channels.value, cut: cut.value, cut_start: cutStart.value, cut_end: cutEnd.value, trim_on: trimOn.value, trim: trim.value, gate: gate.value, gate_db: gateDb.value, quiet: quiet.value,
      volume: volume.value, level: strength.value, gain: gain.value, fade: fade.value, fade_in: fadeIn.value, fade_out: fadeOut.value, split: split.value, minutes: minutes.value, format: format.value });
    const index = () => list.key === null ? -1 : items.findIndex(x => x.key === list.key);
    /** 加工か選んでいる音声が変わった：説明・試聴の文・波形を合わせる（裏側が同じ設定を持つ） */
    async function changed(o = {}) {
      strength.off = volume.value !== "boost"; gain.disabled = volume.value !== "gain";
      const t = ++turn, r = await call("audio.changed", { form: form(), index: index(), selected: !!o.selected });
      if (t !== turn) return;
      effects.textContent = r.text; valid = r.valid; ptext.textContent = r.preview; update();
    }
    const showOutput = async () => { output.value = custom || await call("audio.output"); };
    async function pick(name, how) { const v = await call(name); if (v.length) await add(v, how); }
    async function add(paths, how) {
      if (busy === "audio") return pc.info("加工している最中のため受け付けませんでした。終わってから、もう一度指定してください。");
      sources = await call("audio.add", { paths, how, fresh: finished }); finished = false;
      await collect();
    }
    async function doClear() {
      if (busy) return;
      await call("audio.clear"); sources = 0; items = []; issues = 0; finished = false;
      list.set([]); summary.textContent = NO_SOURCE; panel.reset(); open.disabled = true;
      await showOutput(); await changed();
    }
    async function collect() {
      if (!sources) return;
      if (busy) { if (busy === "collect") { recollect = true; canceling = true; await call("window.cancel"); } return; }
      summary.textContent = `${comma(sources)}件を調べています…`; panel.begin(null, "音声を探しています…"); busy = "collect"; canceling = false; update();
      await call("audio.collect", { recursive: sub.value });
    }
    const rows = v => { items = v; list.set(v.map(x => ({ key: x.key, cells: x.cells }))); };
    async function move(d) {
      const i = index(), t = i + d;
      if (i < 0 || busy || t < 0 || t >= items.length) return;
      const key = items[i].key;
      rows(await call("audio.move", { index: i, step: d })); list.select(key, false);
      await changed();
    }
    async function play(which) {
      const r = await call("audio.play", { which });
      if (r.warn) return pc.warn(r.warn);
      if (r.error) return pc.error(r.error);
      if (r.making) { busy = "preview"; canceling = false; panel.begin(null, "試しに聴く音を作っています…"); update(); await call("audio.preview", { which }); }
    }
    async function doStart() {
      if (!items.length || busy) return;
      const c = await call("audio.check", { output: custom });
      if (c.warn) return pc.warn(c.warn);
      if (c.text && !await pc.ask(c.text)) return;
      panel.begin(pc.stages([["audio", "音声の加工", 1]]), "加工しています…"); busy = "audio"; canceling = false; update();
      await call("audio.start", { output: c.output });
    }
    async function doCancel() { if (busy) { canceling = true; await call("audio.cancel"); panel.status("中止しています…"); } }
    function update() {
      const b = !!busy, n = items.length, a = busy === "audio", can = st.can_play && index() >= 0 && !b;
      start.disabled = !(n && !b && valid); up.disabled = down.disabled = !(n > 1 && !b); cancel.disabled = !b;
      [files, folder, clear].forEach(x => { x.disabled = a; }); sub.off = a;
      wave.disabled = !n; playA.disabled = playB.disabled = !can; stop.disabled = !st.can_play; problems.disabled = !issues;
    }
    on("progress", ([, stage, cur, total, msg]) => { if (!busy || canceling) return; if (stage === "preview") panel.status(msg); else panel.update(stage, cur, total, msg); });
    on("done", async ([kind, r]) => {
      busy = "";
      if (kind === "collect") {
        if (recollect) { recollect = false; return collect(); }
        issues = r.issues; panel.end(r.status); rows(r.items); summary.textContent = r.summary;
        if (items.length) list.select(items[0].key, false);
        await showOutput(); await changed({ selected: true });
      } else if (kind === "preview") { panel.end("試しに聴く音を作りました。"); ptext.textContent = r.text; if (r.error) await pc.error(r.error); }
      else {
        finished = true; issues = r.issues; panel.end(null, !r.cancelled); panel.time(`かかった時間 ${pc.duration(r.seconds)}`); open.disabled = !r.ok;
        panel.status(r.text + "\n同じ音声を別の加工・形式でも保存できます。新しく指定すると、選び直しになります。"); update();
        if (r.error) await pc.error(r.error);
      }
      update();
    });
    on("cancelled", async ([kind]) => { busy = ""; if (kind === "collect" && recollect) { recollect = false; return collect(); } panel.end("中止しました。", false); update(); });
    on("failed", async ([, i]) => { busy = ""; panel.end(`止まりました：[${i.code}] ${i.message}`, false); update(); await pc.error(`[${i.code}] ${i.message}\n\n${i.number_text}\n実行ID：${i.run_id}`); });
    on("cut", v => { cut.value = true; cutStart.value = v[0]; cutEnd.value = v[1]; return changed(); });  // 波形で選んだ範囲
    on("quiet", v => { quiet.value = v; return changed(); });                                             // 波形で動かした無音の線（空＝自動）
    on("drop", paths => add(paths, "ドラッグ＆ドロップ"));
    on("add", m => add(m.paths, m.how));
    pc.ui.closing = async () => { if (busy === "audio" && !await pc.ask("加工している最中です。中止して閉じますか？")) return; await call("audio.close"); return pc.close(); };
    showNote(); await showOutput(); await changed();
    if (p.initial && p.initial.length) await add(p.initial, "起動時の指定");
  });
})();
