/* 起動したときのメニューと、設定の画面 */
"use strict";
(() => {
  const { h, button, call, on } = pc;
  const PHOTO = [
    ["print", "印刷", "選んだ写真をA4に並べて印刷します（1〜20枚・L判・2L判など）。PDFにもできます。"],
    ["convert", "変換・修正", "写真の形式を変換（JPG・PNG・GIF・WebP）したり、縦横比を決めてサイズを変えたりします。"],
    ["clean", "重複削除・GPS/EXIF削除", "同じ写真を「重複」フォルダへ退避し、位置情報・撮影情報を消したコピーを作ります（元の写真は削除しません）。"],
  ];
  // 写真の機能とは分けて置く（音声だけを使うときに迷わないように）
  const AUDIO = [["audio", "音声の加工", "音量アップ（小さい声を聞きやすく）・ノーマライズ・無音を詰める・ノイズゲート・フェード・切り取り・分割・結合・モノラル化など（WAV・MP3・M4Aなど）。元のファイルは変えません。"]];
  const STOP_WAIT = 20; // これだけ待っても止まらなければ、強制的に終えるか聞く

  pc.view("home", (root, p) => {
    const tiles = [];
    const tile = ([key, title, note]) => {
      const b = button(title, () => call("home.open", { key }), "tile");
      b.dataset.key = key; tiles.push(b);
      return h("div.row.nowrap", { style: { gap: "12px" } }, b, h("div", { text: note, style: { maxWidth: "350px" } }));
    };
    const pendingText = h("div.value.wrap"), pending = h("div.row", { hidden: true, id: "pending" }, pendingText, button("取り消し", () => call("home.clear")));
    const errors = h("span.alert", { id: "open-errors" });
    root.style.padding = "24px"; root.style.gap = "0";
    root.append(
      h("div.title", { text: "Photo Cleaner" }),
      h("div.sub", { text: "使う機能を選んでください。写真・音声はこのパソコンの中だけで扱い、外部へは送信しません。" }),
      h("div.col", { style: { gap: "24px", marginTop: "24px" } },
        pc.group("写真", "col", h("div.col", { style: { gap: "12px" } }, PHOTO.map(tile),
          h("div.sub", { text: "写真のどの機能の画面にも「写真を探す（ドライブ・SDカード）」があり、デジカメのSDカードなどから写真を選べます。" }))),
        pc.group("音声", "col", AUDIO.map(tile))),
      h("div.col", { style: { gap: "6px", marginTop: "12px" } }, pending, h("div.sub", { text: "写真・音声やフォルダをこの画面に落とすと、預かって、選んだ機能に渡します。" })),
      h("div.grow"),
      h("div.row", { style: { marginBottom: "8px" } }, button("エラーの記録（なぜなぜ）", () => call("home.events", {})), errors),
      h("div.row", {}, h("span.sub", { text: `バージョン ${p.version}` }), h("div.end"),
        button("設定", () => call("home.settings")), button("ログフォルダ", async () => pc.openFolder(await call("home.logdir"))), button("終了", () => pc.ui.closing())));

    const showPending = v => { pending.hidden = !v; pendingText.textContent = v ? `写真・フォルダを${pc.comma(v)}件預かっています。\n使う機能のボタンを押すと渡します。` : ""; };
    showPending(p.pending);
    on("pending", showPending);
    on("drop", paths => call("home.hold", { paths, how: "メニューへのドラッグ＆ドロップ" }));

    // まだなぜなぜを済ませていないエラーの数（共有フォルダを読むので、裏で数える）
    const count = async () => { const n = await call("home.count"); errors.textContent = n ? `なぜなぜが済んでいないエラー ${pc.comma(n)} 件（7 日・全 PC）` : ""; };
    on("recount", count);
    setTimeout(count, 1500);
    setInterval(count, 10 * 60 * 1000);
    if (p.previous_exit) setTimeout(() => pc.guard(async () => {
      if (await pc.ask(`${p.previous_exit}\n\n原因を調べるため、「エラーの記録（なぜなぜ）」でこの記録を開きますか？`)) {
        const m = p.previous_exit.match(/番号：(\S+)/);
        await call("home.events", { find: m ? m[1] : "" });
      }
    }), 600);
    on("saved", m => { count(); return pc.info(m); });

    // 終了：処理中なら止めて待つ。止まらなければ強制的に終えるか聞く
    let closing = false, asking = false, first = 0, since = 0;
    const now = () => performance.now() / 1000, waited = () => pc.round(now() - first);
    const working = () => call("home.working");
    async function askForce() {
      if (asking) return;
      const names = await working();
      if (!names.length) return call("home.quit");
      asking = true;
      let force;
      try {
        force = await pc.ask(`「${names.join("・")}」の処理が、${waited()} 秒たっても止まりません。\n（届かない共有フォルダ・抜けかけた SD カード・応答しないプリンターなどを待っているかもしれません）\n\n強制的に終了しますか？\n・元の写真は変わりません（書きかけの一時ファイル .~名前.partial が残ることがあります）\n・印刷中だったときは、途中までのページが出ることがあります\n\n「いいえ」を選ぶと、もう少し待ちます。`, "warn");
      } finally { asking = false; }
      if (!(await working()).length) return call("home.quit");
      if (force) return call("home.force", { names: names.join("・"), waited: waited() });
      since = now();
    }
    async function waitAndClose() {
      if (!asking) {
        if (!(await working()).length) return call("home.quit");
        pc.title(`${pc.APP_NAME} — 処理が止まるのを待っています（${waited()} 秒）`);
        if (now() - since >= STOP_WAIT) await askForce();
      }
      setTimeout(() => pc.guard(waitAndClose), 200);
    }
    pc.ui.closing = async () => {
      if (closing) return askForce(); // 止めている途中でもう一度「終了」：待たずに聞く
      if ((await working()).length) {
        if (!await pc.ask("処理中の画面があります。中止して終了しますか？\n（処理中の 1 枚が終わってから終了します）")) return;
        closing = true;
        tiles.forEach(b => { b.disabled = true; });
        await call("home.stop_all");
        first = since = now();
        return waitAndClose();
      }
      return call("home.quit");
    };
  });

  pc.view("settings", (root, p) => {
    const st = p.status, sub = (text, id) => h("div.sub.wrap", { text, id: id || "", style: { maxWidth: "560px" } });
    const folder = h("input", { type: "text", value: p.settings.log_dir, id: "log-dir", oninput: () => resolve(), style: { width: "440px" } });
    const resolved = sub("", "resolved");
    const level = pc.select(p.levels, p.settings.log_level), days = h("input.num", { type: "number", min: 0, max: 3650, value: p.settings.log_keep_days, id: "keep-days", style: { width: "80px" } });
    const resolve = async () => { resolved.textContent = await call("settings.resolve", { text: folder.value }); };
    const row = (name, ...kids) => [h("div", { text: name, style: { paddingTop: "3px" } }), h("div.col", { style: { gap: "4px" } }, kids)];
    root.style.padding = "16px";
    root.append(
      h("div.value", { text: "ログ" }),
      h("div", { style: { display: "grid", gridTemplateColumns: "max-content 1fr", gap: "12px 8px", overflow: "auto" } },
        row("ログの出力パス：",
          h("div.row.nowrap", {}, folder, button("参照", async () => { const d = await call("settings.browse", { text: folder.value }); if (d) { folder.value = d; await resolve(); } })),
          h("div", {}, button("空にする（この端末の logs）", async () => { folder.value = ""; await resolve(); })),
          resolved,
          sub(`この中に「photocleaner」フォルダを作り、その中に「photocleaner_」で始まる名前で書きます（出力パスの直下には置きません）。空なら、この端末の logs に書きます。相対パスはアプリのフォルダから。%LOCALAPPDATA% などの環境変数も使えます。\n日報などほかのツールと同じ共有フォルダ（\\\\サーバー\\共有\\logs など）にすると、ツールごとのフォルダ（nippou・photocleaner …）に分かれて並びます。ファイル名に PC の名前（この PC は ${st.terminal}）が入るので、何台で同じフォルダにしても混ざりません。`),
          sub(`いま書いている先：${st.writing_to}` + (st.fallback ? `\n※ ${st.fallback}。いまはこの端末の中に書いていて、5 分ごとに出力パスを試し直します。`
            : `\n出力パスに書けないとき（共有フォルダに届かないなど）は、この端末の中（${st.local_dir}）に書きます。`), "where")),
        row("詳しさ：", h("div", {}, level), sub("「詳細」は1枚ごとの解析結果や重複の判定理由も記録します（ログが大きくなります）。")),
        row("保存日数：", h("div", {}, days), sub("これより古いログとレポート（CSV）は、起動時に削除します（この PC の分だけ。エラーの記録は 180 日より短くはしません）。0にすると削除しません。"))),
      h("div.row", { style: { justifyContent: "flex-end", marginTop: "6px" } }, button("保存", save), button("キャンセル", pc.close)));
    async function save() {
      const keep = days.value.trim();
      if (!/^\+?\d+$/.test(keep)) return pc.warn("保存日数は 0 以上の整数で入力してください。");
      const args = { log_dir: folder.value, log_level: level.value, log_keep_days: parseInt(keep, 10) };
      const problem = await call("settings.check", args);
      // 共有フォルダが一時的に届かないこともあるので、決めるのは人（書けるまではこの端末の中に書く）
      if (problem && !await pc.ask(problem, "warn")) return;
      const failed = await call("settings.save", args);
      if (failed) return pc.error(`設定を保存できませんでした。\n${failed}`);
      await pc.close();
    }
    folder.focus();
    return resolve();
  });
})();
