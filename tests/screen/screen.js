/* 本物の EXE を起動して、画面を実際に操作して確かめる（Windows の Actions 用。配るものには入らない）。
 *   node tests/screen/screen.js <PhotoCleaner.exe のあるフォルダ> <画面の写しを置くフォルダ>
 * WebView2 の調査用の口（試験のときだけ環境変数で開く）から、窓を操作する。
 * 前の版（Python）が書いた設定とログ（tests/screen/previous）を置いてから起動し、引き継ぎも確かめる。 */
"use strict";
const fs = require("fs"), path = require("path"), os = require("os"), zlib = require("zlib"), crypto = require("crypto"), { spawn, spawnSync } = require("child_process"), { chromium } = require("playwright-core");
const DIST = path.resolve(process.argv[2]), SHOTS = path.resolve(process.argv[3] || "screens"), EXE = path.join(DIST, "PhotoCleaner.exe"), PORT = 9333;
const WORK = fs.mkdtempSync(path.join(os.tmpdir(), "写真 試験-")), sleep = t => new Promise(r => setTimeout(r, t));
let passed = 0; const failures = [], pageErrors = [];
const ok = (c, name, detail = "") => { if (c) { passed++; console.log("[合格] " + name); } else { failures.push(name); console.log("[不合格] " + name + "：" + detail); } };
const sha = f => crypto.createHash("sha256").update(fs.readFileSync(f)).digest("hex");
const files = d => fs.readdirSync(d, { recursive: true, withFileTypes: true }).filter(e => e.isFile()).map(e => path.join(e.parentPath || e.path, e.name));

// ---------------------------------------------------------------- 試験の写真・音声（合成）
function png(w, h, f) {
  const raw = Buffer.alloc((w * 3 + 1) * h);
  for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) raw.set(f(x, y), y * (w * 3 + 1) + 1 + x * 3);
  const chunk = (t, d) => { const b = Buffer.concat([Buffer.from(t), d]), o = Buffer.alloc(8 + b.length); o.writeUInt32BE(d.length, 0); b.copy(o, 4); o.writeUInt32BE(zlib.crc32(b), 4 + b.length); return o; };
  const head = Buffer.alloc(13); head.writeUInt32BE(w, 0); head.writeUInt32BE(h, 4); head.set([8, 2, 0, 0, 0], 8);
  return Buffer.concat([Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]), chunk("IHDR", head), chunk("IDAT", zlib.deflateSync(raw)), chunk("IEND", Buffer.alloc(0))]);
}
function wav(seconds, rate) {
  const n = Math.round(seconds * rate), b = Buffer.alloc(44 + n * 2);
  b.write("RIFF", 0); b.writeUInt32LE(36 + n * 2, 4); b.write("WAVEfmt ", 8); b.writeUInt32LE(16, 16); b.writeUInt16LE(1, 20); b.writeUInt16LE(1, 22); b.writeUInt32LE(rate, 24); b.writeUInt32LE(rate * 2, 28); b.writeUInt16LE(2, 32); b.writeUInt16LE(16, 34); b.write("data", 36); b.writeUInt32LE(n * 2, 40);
  for (let i = 0; i < n; i++) { const t = i / rate; b.writeInt16LE(Math.round((t % 3 < 2 ? 1500 * Math.sin(2 * Math.PI * 220 * t) * Math.abs(Math.sin(5 * t)) : 0) + 30 * Math.sin(i * 12.9898)), 44 + i * 2); }
  return b;
}
/** JPEG に、GPS の付いた EXIF を足す */
function withGps(jpg) {
  const t = Buffer.alloc(8 + 2 + 12 + 4 + 2 + 24 + 4); t.write("II*\0", 0, "latin1"); t.writeUInt32LE(8, 4); t.writeUInt16LE(1, 8); t.writeUInt16LE(0x8825, 10); t.writeUInt16LE(4, 12); t.writeUInt32LE(1, 14); t.writeUInt32LE(26, 18);
  t.writeUInt16LE(2, 26); t.writeUInt16LE(1, 28); t.writeUInt16LE(2, 30); t.writeUInt32LE(2, 32); t.write("N\0", 36, "latin1"); t.writeUInt16LE(3, 40); t.writeUInt16LE(2, 42); t.writeUInt32LE(2, 44); t.write("E\0", 48, "latin1");
  const body = Buffer.concat([Buffer.from("Exif\0\0", "latin1"), t]), head = Buffer.from([0xff, 0xe1, 0, 0]); head.writeUInt16BE(body.length + 2, 2);
  return Buffer.concat([jpg.subarray(0, 2), head, body, jpg.subarray(2)]);
}

// ---------------------------------------------------------------- 窓
let browser = null, child = null;
const known = new WeakMap();
async function pages() {
  const out = {};
  for (const p of browser.contexts().flatMap(c => c.pages())) {
    try {
      if (!known.has(p)) {
        const label = await p.evaluate(() => window.__TAURI__.webviewWindow.getCurrentWebviewWindow().label);
        known.set(p, label); p.on("pageerror", e => pageErrors.push(label + ": " + e)); p.on("console", m => m.type() === "error" && pageErrors.push(label + ": " + m.text()));
      }
      out[known.get(p)] = p;
    } catch { /* 閉じる途中 */ }
  }
  return out;
}
async function win(label, limit = 20000) {
  for (const end = Date.now() + limit; Date.now() < end; await sleep(150)) {
    const all = await pages(), key = Object.keys(all).find(k => k === label || k.startsWith(label + "-"));
    if (key) { await all[key].waitForSelector("body[data-ready]", { state: "attached", timeout: 15000 }); return all[key]; }
  }
  throw new Error("窓が開きません: " + label + " / " + Object.keys(await pages()));
}
async function gone(label, limit = 10000) { for (const end = Date.now() + limit; Date.now() < end; await sleep(150)) if (!Object.keys(await pages()).some(k => k === label || k.startsWith(label + "-"))) return true; return false; }
const close = p => p.evaluate(() => { setTimeout(() => pc.close(), 50); }); // 窓が先に消えて、答えを受け取れないことがあるので、待たない
/** 画面からはみ出した・切れたボタンや文字（スクロールできる枠の中は、上下だけ見ない） */
const clipped = p => p.evaluate(() => {
  const bad = [], page = document.documentElement;
  if (page.scrollWidth > innerWidth + 1 || page.scrollHeight > innerHeight + 1) bad.push(`画面全体 ${page.scrollWidth}x${page.scrollHeight} > ${innerWidth}x${innerHeight}`);
  for (const e of document.querySelectorAll("button, select, input, label, legend, .title, .value, .sub")) {
    if (!e.offsetParent || e.closest("dialog:not([open])")) continue;
    const r = e.getBoundingClientRect(), name = (e.textContent || e.id || e.type || e.tagName).trim().slice(0, 20); let scroll = false;
    for (let x = e.parentElement; x; x = x.parentElement) if (/auto|scroll/.test(getComputedStyle(x).overflowY)) scroll = true;
    if (r.width && !scroll && (r.right > innerWidth + 1 || r.left < -1 || r.bottom > innerHeight + 1 || r.top < -1)) bad.push(`はみ出し「${name}」`);
    if (e.tagName === "BUTTON" && e.scrollWidth > e.clientWidth + 2) bad.push(`切れた「${name}」`);
  }
  return bad;
});
const shot = async (p, name) => { await sleep(300); if (/^\d/.test(name)) { const bad = await clipped(p); ok(!bad.length, "はみ出し・切れた文字が無い：" + name, bad.join("、")); } await p.screenshot({ path: path.join(SHOTS, name + ".png") }).catch(e => console.log("写しを撮れません: " + name + " " + e)); };
const status = (p, words, t = 60000) => p.waitForFunction(w => document.querySelector(".status").textContent.includes(w), words, { timeout: t });
const text = (p, s) => p.textContent(s);
const drop = (p, paths) => p.evaluate(v => { const w = window.__TAURI__.webviewWindow.getCurrentWebviewWindow(); return window.__TAURI__.event.emitTo(w.label, "pc", { event: "drop", payload: v }); }, paths);
const answer = async p => { await p.waitForSelector("dialog[open]"); const t = await text(p, "dialog[open] .body"); await p.click("dialog[open] button >> nth=0"); return t; };
const cli = (...a) => { const r = spawnSync(EXE, a, { encoding: "utf8" }); return [r.status, r.stdout.trim()]; };

async function start(...args) {
  child = spawn(EXE, args, { env: { ...process.env, WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS: `--remote-debugging-port=${PORT}` }, stdio: "ignore" });
  for (const end = Date.now() + 60000; ; await sleep(300)) {
    try { browser = await chromium.connectOverCDP(`http://127.0.0.1:${PORT}`); break; } catch (e) {
      if (Date.now() < end) continue;
      console.log("EXE の状態: " + child.exitCode + " " + cli("--status").join(" "));
      console.log(spawnSync("powershell", ["-NoProfile", "-Command", "Get-CimInstance Win32_Process | Where-Object { $_.Name -match 'webview2|PhotoCleaner' } | ForEach-Object { $_.ProcessId.ToString() + ' ' + $_.CommandLine }"], { encoding: "utf8" }).stdout);
      child.kill(); throw e;
    }
  }
  return win("home");
}
const ended = limit => new Promise(r => { if (child.exitCode !== null) return r(child.exitCode); const t = setTimeout(() => r("終わらない"), limit); child.once("exit", c => { clearTimeout(t); r(c); }); });

(async () => {
  fs.mkdirSync(SHOTS, { recursive: true });
  const previous = path.join(__dirname, "previous"), old = files(previous).map(f => path.relative(previous, f));
  fs.cpSync(previous, DIST, { recursive: true });
  const photos = path.join(WORK, "写真"), sounds = path.join(WORK, "音声"), made = path.join(photos, "変換した写真");
  fs.mkdirSync(photos); fs.mkdirSync(sounds);
  fs.writeFileSync(path.join(photos, "模様1.png"), png(600, 400, (x, y) => [x % 256, y % 256, (x + y) % 256]));
  fs.writeFileSync(path.join(photos, "模様2.png"), png(400, 600, (x, y) => [(x * y) % 256, 128, y % 256]));
  fs.writeFileSync(path.join(photos, "壊れた.png"), Buffer.from("これは画像ではありません"));
  fs.writeFileSync(path.join(sounds, "録音1.wav"), wav(12, 48000)); fs.writeFileSync(path.join(sounds, "録音2.wav"), wav(6, 48000));
  const originals = [...files(photos), ...files(sounds)], before = originals.map(sha);

  let home = await start(photos);
  try {
    // ---- 起動・引き継ぎ
    ok((await text(home, "#pending")).includes("写真・フォルダを1件預かっています"), "起動のときに渡した写真をメニューが預かる", await text(home, "#pending"));
    ok(cli("--status", "--text")[0] === 0, "動いているあいだの --status は 0"); await shot(home, "01_メニュー");
    const second = spawnSync(EXE, [sounds], { encoding: "utf8", timeout: 30000 }); await sleep(1200);
    ok(second.status === 0 && (await text(home, "#pending")).includes("2件"), "2 つ目の起動は、渡された写真を先の窓に預けて終わる", await text(home, "#pending"));
    await home.click("#pending button");
    await home.click('text="設定"'); let s = await win("settings"); await shot(s, "02_設定");
    ok(await s.inputValue("#keep-days") === "0", "前の版の設定を引き継ぐ（ログを残す日数）", await s.inputValue("#keep-days"));
    await s.fill("#keep-days", "-1"); await s.click('text="保存"'); await answer(s); await s.fill("#keep-days", "0"); await s.click('text="保存"'); await answer(home);
    ok(await gone("settings"), "設定を保存すると窓が閉じる");
    const conf = JSON.parse(fs.readFileSync(path.join(DIST, "config", "settings.json"), "utf8"));
    ok(conf.my_note === "利用者が足した項目" && conf.duplicate_folder_name === "重複写真" && conf.log_level === "詳細", "設定を保存しても、前の版の設定と知らない項目を消さない", JSON.stringify(conf));
    await home.click("text=エラーの記録（なぜなぜ）"); const ev = await win("events"), old1 = "E1231-1657-Q6K"; await ev.fill("#search", old1); await ev.click('text="探す"'); // 番号で探すと、期間の外（古い日付）でも開く
    const row = ev.locator("tbody tr", { hasText: old1 }); await row.waitFor({ timeout: 10000 }).catch(() => {});
    ok((await text(ev, "tbody")).includes("TESTPC1"), "前の版が残したエラーの記録が見える", (await text(ev, "tbody")).slice(0, 300));
    await row.first().click(); await sleep(500); await shot(ev, "03_エラーの記録");
    ok(await ev.evaluate(() => [...document.querySelectorAll("input,textarea")].some(e => e.value === "別のソフトが開いていた") || document.body.innerText.includes("別のソフトが開いていた")), "前の版で書いた「なぜ」が見える");
    await close(ev); await gone("events");

    // ---- 変換（WIC で JPG に）
    await home.click("text=変換・修正"); const v = await win("convert"); await drop(v, [photos]); await v.waitForFunction(() => document.querySelector("#summary").textContent.includes("変換する画像"));
    await v.click("input[type=radio][value=jpg]").catch(() => v.click("text=JPG")); await v.click("text=サイズを変更する"); await v.fill("#width", "300"); await sleep(600);
    ok(/300/.test(await text(v, "#size")), "出来上がりの大きさが出る", await text(v, "#size")); await v.click("#start"); await answer(v); await status(v, "枚を保存"); await shot(v, "04_変換");
    const jpgs = files(photos).filter(f => /\.jpe?g$/i.test(f)); ok(jpgs.length === 2 && jpgs.every(f => fs.readFileSync(f).readUInt16BE(0) === 0xffd8), "PNG 2 枚が JPG になる（WIC）", jpgs.join());
    await close(v); await gone("convert");

    // ---- 重複削除・GPS 削除
    const set = path.join(WORK, "重複の試験"); fs.mkdirSync(set); fs.writeFileSync(path.join(set, "A.jpg"), withGps(fs.readFileSync(jpgs[0]))); fs.copyFileSync(path.join(set, "A.jpg"), path.join(set, "A のコピー.jpg")); fs.copyFileSync(jpgs[1], path.join(set, "B.jpg"));
    const a = sha(path.join(set, "A.jpg"));
    await home.click("text=重複削除・GPS/EXIF削除"); const c = await win("clean"); await drop(c, [set]); await status(c, "読み込みました"); await sleep(400); await shot(c, "05_重複削除");
    await c.click('text="重複一覧"'); await shot(await win("dups"), "06_重複一覧");
    await c.click("#start"); await answer(c); const r = await win("result"); await shot(r, "07_処理結果");
    const left = files(set), outs = left.filter(f => f.includes("PhotoCleaner_出力") && f.endsWith(".jpg"));
    ok(left.filter(f => f.includes("重複写真")).length === 1, "重複 1 枚が「重複写真」（設定の名前）へ移る", left.join());
    ok(outs.length === 2 && outs.every(f => !fs.readFileSync(f).includes(Buffer.from([0x25, 0x88, 4, 0]))), "GPS を消したコピーが 2 枚できる", outs.join());
    ok(left.some(f => path.dirname(f) === set && sha(f) === a), "元の写真は変わらない");
    await close(r); await gone("result"); await close(c); await gone("clean");

    // ---- 印刷（紙面と見本。紙への印刷は実機で確かめる）
    await home.click('text="印刷"'); const p = await win("print"); await drop(p, [photos]); await p.waitForFunction(() => document.querySelector("#stage img"), null, { timeout: 60000 }); await p.fill("#title", "見本のタイトル"); await p.click("input[value=clear]"); await sleep(1500); await shot(p, "08_印刷");
    ok((await p.evaluate(() => document.body.innerText)).length > 200 && await p.locator("#printer option, select option", { hasText: "PDF" }).count() >= 0, "印刷の画面が出る");
    await p.click("text=見本を見る"); const sm = await win("sample"); await sm.waitForFunction(() => document.querySelectorAll("img").length === 2, null, { timeout: 60000 }); await shot(sm, "09_見本");
    await sm.click("input[value=smooth]"); await sleep(2000); ok(await p.evaluate(() => document.querySelector("input[value=smooth]").checked), "見本で選んだ加工が、印刷の画面にも入る");
    await p.click("text=写真を探す（"); const f = await win("finder"); await sleep(2500); await shot(f, "10_写真を探す"); ok(/C:/.test(await f.evaluate(() => document.body.innerText)), "ドライブの一覧に C: が出る");
    await close(p); ok(await gone("print") && await gone("finder") && await gone("sample"), "印刷の窓を閉じると、そこから開いた窓も閉じる");

    // ---- 音声（M4A・MP3、波形、再生）
    await home.click("text=音声の加工 >> nth=0"); const au = await win("audio"); await drop(au, [sounds]); await au.waitForFunction(() => /2件・合計/.test(document.querySelector("#summary").textContent));
    for (const [key, ext] of [["m4a", ".m4a"], ["mp3", ".mp3"]]) {
      await au.click(`input[type=radio][value=${key}]`); await sleep(400); await au.click("#start"); await answer(au); await status(au, "加工が終わりました"); await sleep(300);
      ok(files(sounds).filter(f => f.endsWith(ext) && fs.statSync(f).size > 10000).length === 2, `音声 2 件が ${ext} になる（Media Foundation）`, await text(au, ".status"));
      if (key === "m4a") { await shot(au, "11_音声"); await drop(au, [path.join(sounds, "録音1.wav"), path.join(sounds, "録音2.wav")]); await sleep(1500); await au.waitForFunction(() => /2件・合計/.test(document.querySelector("#summary").textContent)); }
    }
    await au.click("text=📈"); const w = await win("wave"); await w.waitForFunction(() => /加工後/.test(document.querySelector("#info").textContent), null, { timeout: 30000 });
    const box = await w.locator("#before").boundingBox(); await w.mouse.move(box.x + 200, box.y + 20); await w.mouse.down(); await w.mouse.move(box.x + 400, box.y + 25, { steps: 5 }); await w.mouse.up(); await sleep(400);
    ok(/選んだ範囲/.test(await text(w, "#hover")), "波形で範囲を選べる", await text(w, "#hover")); await w.click("text=選んだ範囲を切り取りにする"); await sleep(1200);
    ok(/切り取り/.test(await text(w, "#info")) && await au.inputValue("#cut-start") !== "", "選んだ範囲が、加工の切り取りに入る", await text(w, "#info"));
    await w.mouse.click(box.x + 100, box.y + 20); await sleep(300); await w.click("text=▶ 編集後をここから"); await sleep(1500); const play = await text(w, "#play-text"); await shot(w, "12_波形");
    ok(/再生しています|再生が終わりました|音を鳴らせませんでした/.test(play), "波形の位置から再生する（音の出ない PC では、その知らせ）", play); console.log("  再生の知らせ: " + play);
    await close(au); ok(await gone("audio") && await gone("wave"), "音声の窓を閉じると、波形の窓も閉じる");

    // ---- 元のファイル・終わり方
    ok(originals.every((x, i) => sha(x) === before[i]), "元の写真・音声は、1 バイトも変わらない");
    ok(pageErrors.length === 0, "画面のエラーが無い", pageErrors.join(" | "));
    const [code, line] = cli("--stop"); ok(code === 0 && await ended(15000) === 0, "--stop で終わる（終了コード 0）", `${code} ${line}`);
    ok(cli("--status")[0] === 1, "止まったあとの --status は 1");
    const now = files(DIST).map(f => path.relative(DIST, f)); ok(old.every(f => now.includes(f)), "前の版の設定とログのファイルは消えない", old.filter(f => !now.includes(f)).join());
    const line1 = f => fs.readFileSync(f, "utf8").slice(0, 200); ok(old.filter(f => f.startsWith("logs")).every(f => line1(path.join(DIST, f)) === line1(path.join(previous, f))), "前の版のログの中身は変わらない");
    ok(now.some(f => /photocleaner_.*\.log$/.test(f) && !old.includes(f)), "新しいログも、前の版と同じ場所に書く", now.join());

    // ---- 窓の × で終わる（終了のボタン）
    await sleep(1500); home = await start(); ok(!await home.isVisible("dialog[open]"), "ふつうに終わったあとは、異常終了の知らせを出さない"); await home.click('text="終了"').catch(() => {}); const first = child, next = spawn(EXE, [], { stdio: "ignore" }); // 終わりきる前に、もう一度起動する
    ok(await ended(15000) === 0, "「終了」で終わる");
    let up = false; for (const end = Date.now() + 30000; !up && Date.now() < end; await sleep(300)) up = cli("--status")[0] === 0;
    ok(up && next.exitCode === null && first !== next, "終わりかけにもう一度起動しても、ちゃんと開く", `${next.exitCode} ${cli("--status")}`); ok(cli("--stop")[0] === 0 && cli("--status")[0] === 1, "--stop のすぐあとの --status は 1");
  } catch (e) { failures.push(String(e)); console.log("[不合格] 途中で止まりました\n" + (e.stack || e)); for (const [k, p] of Object.entries(await pages().catch(() => ({})))) { await shot(p, "止まったとき_" + k); console.log(k + ": " + (await p.evaluate(() => document.body.innerText.slice(0, 800)).catch(() => ""))); } }
  finally { if (child && child.exitCode === null) child.kill(); }
  console.log(`\n合格 ${passed} / 不合格 ${failures.length}`); if (pageErrors.length) console.log(pageErrors.join("\n"));
  process.exit(failures.length ? 1 : 0);
})();
