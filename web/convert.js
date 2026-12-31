/* 画像の形式変換・サイズ変更（1 枚でも、フォルダごとまとめてでも） */
"use strict";
(() => {
  const { h, button, call, on, comma } = pc;
  const FREE = "自由入力（横:縦）";
  const NO_SOURCE = "画像またはフォルダを選んでください（ドラッグ＆ドロップもできます。フォルダは中身を調べて変換します）";
  const NOTES = {
    jpg: "写真向き。画質を下げるほど小さくなります。透明な部分は白になります。",
    jpeg: "JPGと同じ形式で、拡張子が「.jpeg」になります。透明な部分は白になります。",
    png: "劣化しません。写真ではファイルが大きくなります。透明もそのまま残ります。",
    gif: "256色までの形式です。写真は色の段差が出ます。透明な部分は白になります。",
    webp: "劣化しない「可逆」形式で保存します。写真ではPNGと同じくらい大きくなることがあります（画質を下げて小さくするWebPは、追加ライブラリが必要なため作れません）。",
  };

  pc.view("convert", async (root, p) => {
    const st = await call("convert.init"); // {formats:[[key,label]], ratios:[…], wic}
    let busy = "", recollect = false, canceling = false, finished = false, count = 0, issues = 0, custom = "", last = "width", rule = null, sources = 0;

    const files = button("画像を選択（複数可）", () => pick("convert.pick_files", "ファイル選択")), folder = button("フォルダを選択", () => pick("convert.pick_folder", "フォルダ選択")), clear = button("クリア", doClear);
    const sub = pc.check("サブフォルダも含める", true, () => collect()), find = button("写真を探す（ドライブ・SDカード）", () => call("finder.open", { action: "この写真を変換に追加" })), problems = button("対象外・エラーの一覧", () => call("convert.issues"));
    const summary = h("div.wrap", { text: NO_SOURCE, id: "summary" });
    const list = pc.listbox({ onselect: i => selectImage(i), attrs: { className: "list", style: "height:84px" } });
    const view = pc.preview(260);
    const format = pc.radios(st.formats, "jpg", onFormat);
    const quality = h("input", { type: "range", min: 10, max: 100, value: 90, id: "quality", style: { width: "220px" }, oninput: () => { qtext.textContent = quality.value; } }), qtext = h("span", { text: "90", style: { width: "30px", display: "inline-block" } });
    const fnote = h("div.sub.wrap", { id: "format-note" });
    const resize = pc.check("サイズを変更する（縦横比を選んで、幅か高さを指定）", false, onResize);
    const ratio = pc.select([...st.ratios, FREE], st.ratios[0], onRatio), free = h("input", { type: "text", value: "4:3", id: "free-ratio", style: { width: "90px" }, oninput: onRatio });
    const width = h("input.num", { type: "text", id: "width", style: { width: "72px" }, oninput: () => typed("width") }), height = h("input.num", { type: "text", id: "height", style: { width: "72px" }, oninput: () => typed("height") });
    const fit = pc.radios([["crop", "中央を切り抜いて合わせる"], ["pad", "白い余白を付けて合わせる（全体を残す）"]], "crop", refresh);
    const size = h("div.value.wrap", { id: "size" }), output = h("input.grow", { type: "text", readOnly: true, id: "output" });
    const panel = pc.panel();
    const open = button("保存先を開く", () => call("convert.open_output").then(m => m && pc.error(m)), "", { disabled: true }), cancel = button("中止", doCancel), start = button("変換する", doConvert, "start", { id: "start" });
    root.append(
      h("fieldset.col", { style: { gap: "6px" } }, h("legend", { text: "1. 変換する画像（ファイル・フォルダ）" }),
        h("div.row", {}, files, folder, clear, h("span.gap16"), sub, h("span.gap16"), find, h("div.end"), problems), summary,
        h("div.sub", { text: "エクスプローラーから画像やフォルダを、この画面へドラッグ＆ドロップできます（複数まとめて可）。" }), list.el),
      h("div.row.nowrap.grow", { style: { alignItems: "stretch" } },
        h("div.col.grow", { style: { gap: "10px", overflow: "auto" } },
          pc.group("2. 変換後の形式", "", h("div.row", { style: { gap: "12px" } }, format.list),
            h("div.row", { style: { marginTop: "6px" } }, "画質：", quality, qtext, h("span.sub", { text: "（JPG・JPEGのみ。90前後がおすすめ）" })), h("div", { style: { marginTop: "6px" } }, fnote)),
          pc.group("3. サイズ", "", h("div.col", { style: { gap: "8px" } }, h("div", {}, resize), h("div.row", {}, "縦横比：", ratio, free), h("div.row", {}, "幅", width, "px  ×  高さ", height, "px"),
            h("div.row", {}, "元の比率と違うとき：", fit.list), size,
            h("div.sub", { text: "幅か高さの片方を入れると、もう片方は縦横比から自動で決まります。「元の比率」でまとめて変換するときは、画像ごとの比率で決まります。" }))),
          pc.group("4. 保存先", "", h("div.row.nowrap", {}, output, button("変更", async () => { const d = await call("convert.pick_output"); if (d) { custom = d; await showOutput(); } }), button("既定に戻す", () => { custom = ""; return showOutput(); })),
            h("div.sub", { style: { marginTop: "4px" }, text: "フォルダを指定したときは、元のフォルダ構成のまま保存します。同じ名前のファイルがあるときは番号を付けて保存します（上書きしません）。変換後の画像には、撮影日時・GPSなどの情報は入りません。" }))),
        view.el),
      panel.el,
      h("div.row", { style: { justifyContent: "flex-end", gap: "8px" } }, open, cancel, start, button("閉じる", () => pc.ui.closing())));

    // ---------------------------------------------------------------- 画像の指定
    async function pick(name, how) { const v = await call(name); if (v.length) await add(v, how); }
    async function add(paths, how) {
      if (busy === "convert") return pc.info("変換中のため受け付けませんでした。終わってから、もう一度指定してください。");
      sources = await call("convert.add", { paths, how, fresh: finished }); // 変換が終わった後は、新しく選び直す
      finished = false;
      await collect();
    }
    async function doClear() {
      if (busy) return;
      await call("convert.clear");
      sources = count = issues = 0; finished = false;
      list.set([]); summary.textContent = NO_SOURCE; await view.show(null, []); panel.reset(); open.disabled = true;
      await showOutput(); await refresh();
    }
    async function collect() {
      if (!sources) return;
      if (busy) { if (busy === "collect") { recollect = true; await call("window.cancel"); } return; }
      summary.textContent = `${comma(sources)}件を調べています…`;
      panel.begin(null, "画像を探しています…");
      busy = "collect"; canceling = false; update();
      await call("convert.collect", { recursive: sub.value });
    }
    async function collected(r) {
      count = r.names.length; issues = r.issues;
      panel.end(`画像を探し終わりました：${comma(count)}枚。` + (count ? "設定を選んで「変換する」を押してください。" : ""));
      list.set(r.names);
      const notes = [];
      if (r.skipped) notes.push(`画像以外 ${comma(r.skipped)}件は対象外`);
      if (r.problems) notes.push(`確認が必要 ${comma(r.problems)}件（「対象外・エラーの一覧」で確認）`);
      summary.textContent = `変換する画像：${comma(count)}枚（フォルダ ${comma(r.folders)}・ファイル ${comma(r.files)} を調べました）` + (notes.length ? "／" + notes.join("／") : "");
      if (count) list.select(0); else { await call("convert.select", { index: -1 }); await view.show(null, []); }
      await showOutput(); await refresh();
    }
    async function selectImage(i) {
      const r = await call("convert.select", { index: i });
      if (!r) return;
      view.show(r.path, r.lines);
      if (r.width && !width.value && !height.value) { width.value = r.width; last = "width"; }
      await typed(last);
    }
    // ---------------------------------------------------------------- 形式・サイズ
    function onFormat(key) {
      fnote.textContent = NOTES[key] + (!st.wic && (key === "jpg" || key === "jpeg") ? "\nこの環境（Windows 以外）では JPEG に書き出せません。" : "");
      quality.disabled = !(key === "jpg" || key === "jpeg"); update();
    }
    function onResize() { const v = resize.value; ratio.disabled = width.disabled = height.disabled = !v; fit.off = !v; return onRatio(); }
    function onRatio() { free.disabled = !(ratio.value === FREE && resize.value); return typed(last); }
    async function typed(which) { last = which; return refresh(true); }
    let turn = 0;
    /** 大きさの決まりを裏側で計算して、もう片方の数字と「出来上がり」を出す */
    async function refresh(fill = false) {
      const g = ++turn;
      const r = await call("convert.size", { resize: resize.value, ratio: ratio.value === FREE ? free.value : ratio.value, free: ratio.value === FREE, width: width.value, height: height.value, last, fit: fit.value, count, fill: fill === true });
      if (g !== turn) return;
      if (r.width !== null) width.value = r.width;
      if (r.height !== null) height.value = r.height;
      size.textContent = r.text; rule = r.rule; update();
    }
    async function showOutput() { output.value = custom || await call("convert.output"); }
    // ---------------------------------------------------------------- 変換
    function update() {
      const b = !!busy;
      start.disabled = !(count > 0 && !b && (!resize.value || rule));
      cancel.disabled = !b;
      [files, folder, clear, find].forEach(x => { x.disabled = busy === "convert"; }); sub.off = busy === "convert";
      problems.disabled = !issues;
    }
    async function doConvert() {
      if (!count || busy) return;
      if (resize.value && !rule) return pc.warn(size.textContent.replace(/^⚠ /, ""));
      const args = { format: format.value, quality: +quality.value, rule: resize.value ? rule : null, output: custom };
      if (count > 1) {
        const where = await call("convert.where", { output: custom });
        const name = st.formats.find(f => f[0] === format.value)[1];
        if (!await pc.ask(`${comma(count)}枚を ${name} に変換します。\n\n保存先：${where.text}\n元の画像は変更しません。よろしいですか？`)) return;
        args.output = where.path;
      }
      panel.begin(pc.stages([["convert", "変換", 1]]), "変換しています…");
      busy = "convert"; canceling = false; update();
      await call("convert.start", args);
    }
    async function doCancel() { if (busy) { canceling = true; await call("convert.cancel"); panel.status("中止しています…（変換中の 1 枚が終わるまでお待ちください）"); } }
    async function converted(r) {
      finished = true; issues = r.issues;
      panel.end(null, !r.cancelled); panel.time(`かかった時間 ${pc.duration(r.seconds)}`);
      open.disabled = !r.ok;
      panel.status(r.text + "\n同じ画像を別の形式・サイズでも変換できます。新しく画像やフォルダを指定すると、選び直しになります。");
      update();
      if (r.error) await pc.error(r.error);
    }
    on("progress", ([, stage, cur, total, msg]) => { if (busy && !canceling) panel.update(stage, cur, total, stage === "collect" ? msg : `変換しています：${msg}`); });
    on("done", async ([kind, r]) => {
      busy = "";
      if (kind === "collect") { if (recollect) { recollect = false; return collect(); } await collected(r); } else await converted(r);
      update();
    });
    on("cancelled", async ([kind]) => {
      busy = "";
      if (kind === "collect" && recollect) { recollect = false; return collect(); }
      summary.textContent = "画像を探すのを中止しました。"; panel.end("画像を探すのを中止しました。", false); update();
    });
    on("failed", async ([, i]) => { busy = ""; panel.end(`止まりました：[${i.code}] ${i.message}`, false); update(); await pc.error(`[${i.code}] ${i.message}\n\n${i.number_text}\n実行ID：${i.run_id}`); });
    on("drop", paths => add(paths, "ドラッグ＆ドロップ"));
    on("add", m => add(m.paths, m.how));
    pc.ui.closing = async () => {
      if (busy === "convert") {
        if (!await pc.ask("変換中です。中止して閉じますか？（変換中の 1 枚は最後まで処理されます）")) return;
        await call("window.cancel");
      }
      return pc.close();
    };
    onFormat("jpg"); await onResize(); await showOutput(); update();
    if (p.initial && p.initial.length) await add(p.initial, "起動時の指定");
  });
})();
