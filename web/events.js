/* エラーの記録（なぜなぜ）：全 PC の出来事を一覧にし、1 件ずつなぜなぜを書いて残す */
"use strict";
(() => {
  const { h, button, call } = pc;
  const PERIODS = [["1", "今日"], ["3", "この 3 日"], ["7", "この 7 日"], ["30", "この 30 日"], ["180", "この 180 日"]];
  const SCOPES = [["errors", "エラーだけ"], ["problems", "エラーと警告"], ["all", "操作も全部"]];
  const STATUS = [["open", "未着手"], ["doing", "対策中"], ["done", "対策済"]];
  const COLORS = { error: "#b00020", warn: "#8a5a00", op: "#666666", done: "#2e7d32" };

  pc.view("events", async (root, p) => {
    let shown = [], current = null, dirty = false;
    const where = h("div.sub.wrap", { id: "where" }), count = h("div.value", { id: "count" });
    const period = pc.select(PERIODS, "7", () => reload()), scope = pc.select(SCOPES, "errors", () => refilter()), pcs = pc.select([["", "すべての PC"]], "", () => refilter());
    const text = h("input", { type: "text", value: p.find || "", id: "search", style: { width: "190px" }, onkeydown: e => { if (e.key === "Enter") return search(); } });
    const list = pc.tree([["番号", 130], ["日時", 120], ["種類", 60], ["PC", 110], ["画面", 140], ["何をした", 170], ["何と出た", 380], ["なぜなぜ", 70]].map(([t, w]) => ({ text: t, width: w })), { onselect: r => show(r ? r.key : null) });
    const detail = h("div.grow", { id: "detail", style: { background: "#fafafa", padding: "6px 8px", overflow: "auto", whiteSpace: "pre-wrap", overflowWrap: "anywhere", userSelect: "text" } });
    const input = id => h("input", { type: "text", id, style: { width: "100%" }, oninput: () => mark(true) });
    const whys = [1, 2, 3, 4, 5].map(i => input("why" + i)), measure = input("measure"), by = h("input", { type: "text", id: "by", value: p.user, style: { width: "170px" }, oninput: () => mark(true) });
    const status = pc.select(STATUS, "open", () => mark(true)), saved = h("div.sub.wrap", { id: "saved" });
    const hint = button("手がかりをなぜ欄に写す", async () => {
      if (!current) return;
      current.hints.forEach((t, i) => { if (whys[i] && !whys[i].value.trim()) { whys[i].value = [...t].length <= 399 ? t : [...t].slice(0, 399).join("") + "…"; mark(true); } });
    }), save = button("なぜなぜを保存", doSave, "start");
    const field = (t, e) => [h("div", { text: t, style: { paddingTop: "3px" } }), h("div", {}, e)];
    root.append(
      h("div", {}, h("div.title", { text: "エラーの記録（なぜなぜ）" }), where),
      h("div.row", {}, "期間：", period, h("span", { text: "見る範囲：", style: { marginLeft: "8px" } }), scope, h("span", { text: "PC：", style: { marginLeft: "8px" } }), pcs,
        h("span", { text: "探す（番号・文字）：", style: { marginLeft: "8px" } }), text, button("探す", search), button("読み直す", () => reload(), "", { style: { marginLeft: "8px" } })),
      count,
      Object.assign(list.el, { style: "flex: 2 1 0" }),
      h("div.row.nowrap", { style: { flex: "3 1 0", minHeight: 0, alignItems: "stretch", gap: "10px" } },
        h("div.col", { style: { flex: "3 1 0" } }, detail),
        h("div.col", { style: { flex: "2 1 0", gap: "6px", overflow: "auto" } },
          h("div.value", { text: "なぜなぜ（書くのは人。保存すると全 PC から見えます）" }),
          h("div", { style: { display: "grid", gridTemplateColumns: "max-content 1fr", gap: "4px 6px" } }, whys.map((w, i) => field(`なぜ${i + 1}：`, w)), field("対策：", measure), field("状態：", status), field("書いた人：", by)),
          h("div.row", { style: { marginTop: "6px" } }, hint, save), saved)),
      h("div.row", {}, button("表示中の一覧を CSV にする（なぜなぜも一緒に）", doExport), button("ログフォルダを開く", async () => { const d = await call("home.logdir"); if (d) await pc.openFolder(d); }), h("div.end"), button("閉じる", pc.close)));

    const mark = v => { if (dirty !== v) { dirty = v; call("window.dirty", { dirty: v }); } }; // 保存していない入力（ランチャーからの停止で確かめる）
    const showWhere = async () => { where.textContent = await call("events.where"); };
    const filter = () => ({ scope: scope.value, terminal: pcs.value, text: text.value });
    async function apply(r, select) {
      if (r === null) return; // 新しい読み込みに置き換わった
      if (r.not_found) { count.textContent = "その番号の記録は見つかりませんでした"; return; }
      if (r.scope) scope.value = r.scope;
      if (r.terminals) pcs.fill([["", "すべての PC"], ...r.terminals.map(t => [t, t])], r.terminal);
      shown = r.rows;
      list.set(r.rows.map(x => ({ key: x.id, cells: x.cells, color: COLORS[x.tag] })));
      count.textContent = `${pc.comma(r.rows.length)} 件（まだなぜなぜを済ませていないエラー ${pc.comma(r.open)} 件）`;
      if (select && r.rows.some(x => x.id === select)) list.select(select); else await show(null);
    }
    async function load(name, args, select) {
      try { await apply(await call(name, { ...filter(), ...args }), select); } catch (e) { count.textContent = `記録を読めませんでした：${e}`; }
    }
    const isId = t => /^[A-Z]\d{4}-\d{4}-[0-9A-Z]{3}$/.test(t);
    const reload = () => { count.textContent = "読み込んでいます…"; const t = text.value.trim().toUpperCase(); return load("events.load", { days: +period.value, select: t }, t); };
    const refilter = (select = "") => load("events.filter", { select }, select);
    async function search() { // 番号なら、期間の外でもその日を読んで開く。文字なら一覧を絞る
      const t = text.value.trim().toUpperCase();
      if (isId(t) && !await call("events.has", { id: t })) { count.textContent = "番号を探しています…"; return load("events.find", { id: t }, t); }
      return refilter(isId(t) ? t : "");
    }
    const enable = v => { save.disabled = hint.disabled = !v; };
    async function show(id) {
      current = id === null ? null : await call("events.detail", { id });
      mark(false);
      detail.replaceChildren();
      const add = (t, style = {}) => detail.append(h("span", { text: t, style }));
      if (!current) add("一覧から 1 件選ぶと、ここに詳しい内容が出ます。", { color: "#666" });
      else {
        const head = t => detail.append(h("div", { text: `■ ${t}`, style: { fontWeight: 700, marginTop: "6px" } }));
        for (const [t, rows] of current.detail) if (rows.length) { head(t); rows.forEach(([k, v]) => add(`${k}：${v}\n`)); }
        if (current.hints.length) { head("なぜの手がかり（記録から分かること）"); current.hints.forEach((t, i) => add(`${i + 1}. ${t}\n`)); }
        head("それまでの経過（同じ PC の前 30 分・後 5 分）");
        current.steps.forEach(([t, me]) => add(t + "\n", me ? { color: "#b00020" } : {}));
        if (current.trace) { head("通り道（技術情報）"); add(current.trace + "\n", { color: "#666" }); }
        detail.scrollTop = 0;
      }
      const n = (current && current.note) || {};
      whys.forEach((w, i) => { w.value = (n.whys || [])[i] || ""; });
      measure.value = n.measure || ""; status.value = n.status || "open";
      if (n.by) by.value = n.by;
      saved.textContent = (current && current.saved) || "";
      enable(!!current && current.kind !== "op");
    }
    async function doSave() {
      if (!current) return;
      const id = current.id;
      save.disabled = true; saved.textContent = "保存しています…";
      let r;
      try { r = await call("events.save", { id, body: { whys: whys.map(w => w.value), measure: measure.value, status: status.value, by: by.value } }); }
      catch (e) { save.disabled = false; saved.textContent = `保存できませんでした：${e}`; return; }
      mark(false);
      await refilter(id);
      if (current && current.id !== id) await show(id);
      saved.textContent = `保存しました（${r}）。`;
      await showWhere();
    }
    async function doExport() {
      if (!shown.length) return pc.info("一覧に何もありません。");
      let path;
      try { path = await call("events.export"); } catch (e) { return pc.error(`CSV を作れませんでした。\n${e}`); }
      if (await pc.ask(`CSV を作りました（${pc.comma(shown.length)} 件）。\n${path}\n\n置いたフォルダを開きますか？`)) await pc.openFolder(path, true);
    }
    pc.on("find", id => { text.value = id; return search(); });
    enable(false);
    await showWhere();
    await reload();
  });
})();
