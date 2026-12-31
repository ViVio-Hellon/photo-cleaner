/* 重複削除・GPS/EXIF 削除と、一覧（重複・エラー）・処理結果 */
"use strict";
(() => {
  const { h, button, call, on, comma } = pc;
  const ANALYSIS = () => pc.stages([["scan", "写真を探す", 1], ["inspect", "GPS・形式の確認", 6], ["hash", "重複チェック", 3]]);
  // 退避は照合のために 2 回読むので、1 枚あたりの重さを 2 とする
  const PROCESS = (move, clean) => pc.stages([["move", "重複の退避", move * 2], ["clean", "GPS・EXIF の削除", clean * 3]]);
  const START = "写真またはフォルダを指定してください。";

  pc.view("clean", async (root, p) => {
    const st = await call("clean.init");
    let sources = [], busy = "", restart = false, stale = false, canceling = false, closing = false, custom = "", fallback = "", sum = null, issues = 0;

    const legend = h("legend", { text: "1. 写真・フォルダを指定して下さい" }), list = pc.listbox({ attrs: { className: "list grow", style: "min-height:80px" } });
    const files = button("ファイル選択", () => pick("clean.pick_files", "ファイル選択")), folder = button("フォルダ選択", () => pick("clean.pick_folder", "フォルダ選択")), clear = button("選択をクリア", doClear);
    const sub = pc.check("サブフォルダも含める", st.settings.include_subfolders, () => { if (sources.length) return analyze(); });
    const counts = {}, cell = (key, name, unit) => { counts[key] = h("span.count", { text: "－", id: "n-" + key }); return h("div.grow", {}, h("div.sub", { text: name }), h("div", {}, counts[key], ` ${unit}`)); };
    const dups = button("重複一覧", () => call("clean.dups")), list2 = button("エラー・対象外の一覧", () => call("clean.issues")), rescan = button("再読み込み", () => analyze());
    const organize = pc.check("重複写真を整理", st.settings.organize_duplicates, update), gps = pc.check("GPS位置情報を削除", st.settings.remove_gps, update),
      exif = pc.check("EXIF情報をすべて削除", st.settings.remove_exif, v => { if (v) gps.value = true; update(); }); // EXIF をすべて削除する場合は GPS も必ず消える
    const output = h("input.grow", { type: "text", readOnly: true, id: "output" }), change = button("変更", chooseOutput);
    const panel = pc.panel({ always: true, zero: true });
    const start = button("処理開始", process, "start", { id: "start" }), cancel = button("中止", doCancel);
    panel.status(START);
    const note = t => h("div.sub", { text: t });
    root.append(
      h("div", {}, h("div.title", { text: "重複削除・GPS/EXIF削除" }), note("同じ写真を「重複」フォルダへ退避し、GPS・EXIFを消したコピーを作ります（元の写真は削除しません）。")),
      h("fieldset.col.grow", { style: { gap: "6px" } }, legend,
        h("div.row", {}, files, folder, clear, h("span.gap16"), sub),
        note("エクスプローラーから写真やフォルダを、この画面へドラッグ＆ドロップすることもできます（複数まとめて可）。"), list.el,
        h("div", {}, button("写真を探す（ドライブ・SDカード）", openFinder))),
      pc.group("2. 読み込み結果", "", h("div.row", {}, cell("loaded", "読み込み", "枚"), cell("dups", "重複", "枚"), cell("gps", "GPSあり", "枚"), cell("errors", "エラー", "件")),
        h("div.row", { style: { marginTop: "8px" } }, dups, list2, rescan)),
      pc.group("3. 処理内容", "", h("div", { style: { display: "grid", gridTemplateColumns: "max-content 1fr", gap: "4px 12px" } },
        organize, note(`同じフォルダ内の「${st.settings.duplicate_folder_name}」フォルダへ移動します（削除はしません）`), gps, note("削除したコピーを出力先へ保存します（元の写真はそのまま）"), exif, note("撮影日時・機種なども削除します（写真の向きの情報だけ残します）")),
        h("div.row.nowrap", { style: { marginTop: "8px" } }, "出力先：", output, change)),
      h("div.col", {}, panel.el, h("div.row", { style: { position: "relative", justifyContent: "center", marginTop: "10px" } }, start, cancel, h("div", { style: { position: "absolute", right: 0 } }, button("閉じる", () => pc.ui.closing())))));

    const options = () => ({ organize_duplicates: organize.value, remove_gps: gps.value || exif.value, remove_exif: exif.value, output_dir: custom || fallback });
    const cleaning = () => gps.value || exif.value;
    function update() {
      const b = !!busy, ok = !!sum;
      [files, folder, clear].forEach(x => { x.disabled = b; });
      sub.off = organize.off = exif.off = b; gps.off = b || exif.value;
      change.disabled = !cleaning() || b;
      output.value = cleaning() ? custom || fallback : "（GPS・EXIF を削除しない場合は不要）";
      dups.disabled = !(ok && sum.groups); list2.disabled = !issues; rescan.disabled = !sources.length || b;
      start.disabled = !(ok && !stale && !b && sum.loaded > 0 && (organize.value || cleaning()));
      cancel.disabled = !b;
    }
    function showSources() {
      list.set(sources.map(s => `[${s.dir ? "フォルダ" : "ファイル"}] ${s.path}`));
      legend.textContent = "1. 写真・フォルダを指定して下さい" + (sources.length ? `（${comma(sources.length)}件）` : "");
    }
    const showSummary = () => { for (const k in counts) counts[k].textContent = sum ? comma(sum[k]) : "－"; };
    async function pick(name, how) { const v = await call(name); if (v.length) await add(v, how); }
    async function add(paths, how) {
      if (busy === "process") {
        return pc.info(how === "ドラッグ＆ドロップ" ? "処理中のため、ドロップされた写真は受け付けませんでした。\n処理が終わってから、もう一度ドロップしてください。" : "処理中のため、渡された写真は受け付けませんでした。");
      }
      const r = await call("clean.add", { paths, how, fresh: stale }); // 処理済みの状態からは、新しく選び直す
      if (stale) { stale = false; issues = 0; }
      sources = r.sources; fallback = r.output;
      showSources();
      await analyze();
    }
    async function doClear() {
      await call("clean.clear");
      sources = []; sum = null; issues = 0; stale = false; custom = fallback = "";
      showSources(); showSummary(); panel.reset(START); update();
    }
    async function chooseOutput() {
      const r = await call("clean.pick_output", { current: custom || fallback });
      if (r === null) return;
      if (r.same) return pc.warn("元の写真と同じフォルダは出力先にできません。\n別のフォルダを選んでください。");
      custom = r.path; update();
    }
    async function analyze() {
      if (!sources.length) return;
      if (busy) {
        if (busy === "analyze") { restart = true; canceling = true; await call("window.cancel"); panel.status("追加された写真も含めて、読み込み直しています…"); }
        return;
      }
      sum = null; issues = 0; stale = false; showSummary();
      busy = "analyze"; canceling = false;
      panel.begin(ANALYSIS(), sources.length > 1 ? `${comma(sources.length)}件を読み込んでいます…` : "写真を読み込んでいます…");
      update();
      await call("clean.analyze", { recursive: sub.value });
    }
    async function process() {
      if (!sum || busy) return;
      const o = options();
      if (!o.organize_duplicates && !cleaning()) return pc.info("処理内容を 1 つ以上選んでください。");
      if (cleaning() && !o.output_dir) return pc.warn("出力先を指定してください。");
      const c = await call("clean.confirm", o);
      if (!await pc.ask(c.text)) return;
      busy = "process"; canceling = false;
      panel.begin(PROCESS(c.move, c.clean), "処理しています…");
      update();
      await call("clean.process", o);
    }
    async function doCancel() {
      if (!busy) return;
      canceling = true;
      await call("clean.cancel");
      panel.status("中止しています…（処理中の 1 枚が終わるまでお待ちください）");
    }
    async function openFinder() {
      if (busy === "process") return pc.info("処理中です。終わってから写真を追加してください。");
      await call("finder.open", { action: "この写真を追加" });
    }
    on("progress", ([, stage, cur, total, msg]) => { if (busy) panel.update(stage, cur, total, canceling ? "" : msg); });
    on("done", async ([kind, r]) => {
      busy = "";
      if (closing) return pc.close();
      if (kind === "analyze") {
        if (restart) { restart = false; return analyze(); }
        issues = r.issues;
        panel.end(null, !r.cancelled);
        sum = r.cancelled ? null : r;
        showSummary();
        panel.status(r.cancelled ? "読み込みを中止しました。" : !r.loaded ? "対象の写真（JPG / JPEG / HEIC / HEIF / PNG）が見つかりませんでした。"
          : `${comma(r.loaded)}枚を読み込みました。処理内容を確認して「処理開始」を押してください。` + (r.errors ? `（読み込めなかったファイルが${comma(r.errors)}件あります）` : ""));
      } else {
        stale = true; issues = r.issues; fallback = r.next_output; custom = "";
        panel.end(null, !r.cancelled);
        panel.status(r.cancelled ? "処理を中止しました（それまでに処理した分は完了しています）。" : "処理が完了しました。続けて処理する場合は「再読み込み」するか、写真を選び直してください。");
      }
      update();
    });
    on("failed", async ([, i]) => {
      busy = ""; restart = false;
      if (closing) return pc.close();
      panel.end("エラーが発生しました。", false);
      update();
      await pc.error(`処理中にエラーが発生しました。\n\n[${i.code}] ${i.message}\n${i.number_text}\n実行ID：${i.run_id}\n\n詳しくはログフォルダ（${await call("home.logdir")}）にあります。`);
    });
    on("drop", paths => add(paths, "ドラッグ＆ドロップ"));
    on("add", m => add(m.paths, m.how));
    pc.ui.closing = async () => {
      if (busy) {
        if (closing || !await pc.ask("処理中です。中止して閉じますか？\n（処理中の 1 枚が終わってから閉じます）")) return;
        if (busy) { closing = true; return call("window.cancel"); }
      }
      return pc.close();
    };
    update();
    if (p.initial && p.initial.length) await add(p.initial, "起動時の指定");
  });

  /** 一覧（左）と、選んだ写真のプレビュー（右） */
  function listWindow(root, header, columns, rows, describe, extra = []) {
    const view = pc.preview(300);
    const list = pc.tree(columns, { onselect: r => { const [path, lines] = describe(r); return view.show(path, lines); }, onopen: r => r && r.path && pc.openFolder(r.path, true) });
    list.el.classList.add("grow");
    list.set(rows);
    root.append(h("div", { text: header, id: "header" }), h("div.row.nowrap.grow", { style: { alignItems: "stretch" } }, list.el, view.el),
      h("div.row", {}, h("span.sub", { text: "行を選ぶと右にプレビューを表示します。ダブルクリックでファイルの場所を開きます。" }), h("div.end"), extra, button("閉じる", pc.close)));
    return list;
  }

  pc.view("dups", (root, p) => {
    const cols = [["", 110], ["状態", 90], ["ファイル名", 240], ["サイズ", 90], ["フォルダ", 400]].map(([text, width]) => ({ text, width }));
    const rows = [];
    p.groups.forEach((g, i) => {
      rows.push({ key: "g" + i, cells: [`▾ グループ ${i + 1}`, "", `${g.files.length} 枚が同一`, g.size, ""], lines: g.lines, show: g.show });
      g.files.forEach((f, j) => rows.push({ key: `f${i}-${j}`, cells: ["", f.status, f.name, f.size, f.folder], path: f.path, lines: f.lines, show: f.path }));
    });
    const list = listWindow(root, `完全に同じ写真のグループ：${comma(p.groups.length)} 組 ／ 退避の対象：${comma(p.count)} 枚（「残す」写真はそのままの場所に残ります）`, cols, rows, r => [r.show, r.lines]);
    if (rows.length) list.select(rows[0].key); // 最初のグループを選んだ状態で開く
  });

  pc.view("issues", (root, p) => {
    const n = l => p.issues.filter(i => i.level === l).length, order = { エラー: 0, 警告: 1, 対象外: 2 };
    const cols = [["種類", 60], ["コード", 60], ["番号", 130], ["段階", 100], ["ファイル", 280], ["内容", 300]].map(([text, width]) => ({ text, width }));
    const rows = p.issues.map((i, k) => ({ i, k })).sort((a, b) => (order[a.i.level] ?? 3) - (order[b.i.level] ?? 3) || a.k - b.k)
      .map(({ i, k }) => ({ key: k, path: i.path, issue: i, cells: [i.level, i.code, i.event_id, i.stage, i.path, i.message] }));
    const lines = i => [i.code ? `[${i.code}] ${i.title}` : i.level, i.level === "エラー" ? `現象：${i.symptom || i.stage + "に失敗"}` : i.message,
      ...i.whys.map((w, k) => `なぜ${k + 1}：${w}`), ...(i.remedy ? [`対処：${i.remedy}`] : []), ...(i.path ? [`ファイル：${i.path}`] : []),
      ...(i.event_id ? [i.number_text] : []), ...(i.run_id ? [`実行ID：${i.run_id}`] : [])];
    const sheet = p.why && n("エラー") ? [button("なぜなぜ分析シートに出力（CSV）", async () => { const m = await call("why.sheet"); if (m) await pc.error(m); })] : [];
    listWindow(root, `エラー：${comma(n("エラー"))} 件 ／ 警告：${comma(n("警告"))} 件 ／ 対象外：${comma(n("対象外"))} 件`, cols, rows, r => [r.path || null, lines(r.issue)], sheet);
  });

  pc.view("result", (root, p) => {
    const open = path => pc.openFile(path, "レポート");
    root.style.padding = "20px";
    root.append(h("div.title", { text: p.cancelled ? "処理を中止しました" : "処理完了" }),
      h("div", { id: "rows", style: { display: "grid", gridTemplateColumns: "max-content max-content", gap: "2px 24px" } }, p.rows.map(([k, v]) => [h("div", { text: `${k}：` }), h("div.value", { text: v, style: { textAlign: "right" } })])),
      h("div.sub.wrap", { text: p.note }), h("div.grow"),
      h("div.row", {}, p.output ? button("出力フォルダを開く", () => pc.openFolder(p.output)) : null, p.report ? button("レポート（CSV）を開く", () => open(p.report)) : null,
        p.errors ? button("エラー一覧", () => call("result.issues")) : null, p.why ? button("なぜなぜ分析シート", () => open(p.why)) : null, h("div.end"), button("閉じる", pc.close)));
  });
})();
