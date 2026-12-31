//! 試験の橋：窓の代わりにふつうのブラウザで画面を動かす（自動の操作で確かめるため。EXE には入らない）。
//! 使い方: cargo run -p pc-ui --example bridge -- <ポート> [写真・フォルダ…]
//!   窓を開く・閉じる・題名は /windows（JSON）で見られる。ファイルの選択は PC_PICK（改行区切り）で答える。
use pc_ui::{lock, App, Host, Spec};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, OnceLock};

static APP: OnceLock<Arc<App>> = OnceLock::new();
#[derive(Default)]
struct Bridge { streams: Mutex<HashMap<String, TcpStream>>, waiting: Mutex<HashMap<String, Vec<Value>>>, open: Mutex<Vec<(Spec, String)>>, focus: Mutex<Vec<String>>, quit: Mutex<bool> }
struct Handle(Arc<Bridge>);

impl Host for Handle {
    fn emit(&self, label: &str, event: &str, payload: Value) {
        let m = json!({"event": event, "payload": payload});
        let ok = lock(&self.0.streams).get_mut(label).is_some_and(|s| write!(s, "data: {m}\n\n").and_then(|_| s.flush()).is_ok());
        if !ok { lock(&self.0.waiting).entry(label.into()).or_default().push(m); }
    }
    fn open(&self, s: &Spec) { lock(&self.0.open).push((s.clone(), s.title.clone())); }
    fn focus(&self, l: &str) { lock(&self.0.focus).push(l.into()); }
    fn close(&self, l: &str) {
        lock(&self.0.open).retain(|x| x.0.label != l);
        let l = l.to_string();
        std::thread::spawn(move || APP.get().unwrap().closed(&l));
    }
    fn set_title(&self, l: &str, t: &str) { for x in lock(&self.0.open).iter_mut() { if x.0.label == l { x.1 = t.into(); } } }
    fn pick_files(&self, _: &str, _: &str, _: &[(&str, Vec<String>)]) -> Vec<PathBuf> { picks() }
    fn pick_folder(&self, _: &str, _: &str, _: Option<&Path>) -> Option<PathBuf> { picks().pop() }
    fn save_file(&self, _: &str, _: &str, name: &str, _: (&str, Vec<String>)) -> Option<PathBuf> { picks().pop().map(|d| d.join(name)) }
    fn hwnd(&self, _: &str) -> isize { 0 }
    fn quit(&self) { *lock(&self.0.quit) = true; lock(&self.0.open).clear(); }
}
static PICKS: Mutex<Vec<PathBuf>> = Mutex::new(Vec::new());
fn picks() -> Vec<PathBuf> { std::mem::take(&mut *lock(&PICKS)) }

fn serve(mut c: TcpStream, b: Arc<Bridge>, web: PathBuf) -> std::io::Result<()> {
    let mut r = BufReader::new(c.try_clone()?);
    let mut line = String::new();
    r.read_line(&mut line)?;
    let path = line.split(' ').nth(1).unwrap_or("/").to_string();
    let mut len = 0;
    loop {
        let mut h = String::new();
        if r.read_line(&mut h)? == 0 || h.trim().is_empty() { break; }
        if let Some(v) = h.to_lowercase().strip_prefix("content-length:") { len = v.trim().parse().unwrap_or(0); }
    }
    let mut body = vec![0; len];
    r.read_exact(&mut body)?;
    let mut reply = |kind: &str, data: &[u8]| -> std::io::Result<()> {
        write!(c, "HTTP/1.1 200 OK\r\nContent-Type: {kind}\r\nContent-Length: {}\r\nConnection: close\r\nCache-Control: no-store\r\n\r\n", data.len())?;
        c.write_all(data)
    };
    let route = path.split('?').next().unwrap_or("/");
    if let Some(l) = route.strip_prefix("/events/") {
        write!(c, "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-store\r\n\r\n: ok\n\n")?;
        let waiting = lock(&b.waiting).remove(l).unwrap_or_default();
        for m in waiting { write!(c, "data: {m}\n\n")?; }
        lock(&b.streams).insert(l.into(), c);
        return Ok(());
    }
    if let Some(l) = route.strip_prefix("/api/") {
        let v: Value = serde_json::from_slice(&body).unwrap_or_default();
        let out = match APP.get().unwrap().call(l, v["name"].as_str().unwrap_or(""), &v["args"]) { Ok(x) => json!({"ok": x}), Err(e) => json!({"error": e}) };
        return reply("application/json", out.to_string().as_bytes());
    }
    match route {
        "/windows" => reply("application/json", json!({"windows": lock(&b.open).iter().map(|(s, t)| json!({"label": s.label, "kind": s.kind, "title": t, "size": [s.size.0, s.size.1]})).collect::<Vec<_>>(),
            "focus": *lock(&b.focus), "quit": *lock(&b.quit)}).to_string().as_bytes()),
        "/pick" => { *lock(&PICKS) = String::from_utf8_lossy(&body).lines().map(PathBuf::from).collect(); reply("text/plain", b"ok") }
        "/emit" => { let v: Value = serde_json::from_slice(&body).unwrap_or_default(); Handle(b).emit(v["label"].as_str().unwrap_or(""), v["event"].as_str().unwrap_or(""), v["payload"].clone()); reply("text/plain", b"ok") }
        "/exit" => { let _ = reply("text/plain", b"ok"); pc_base::log::mark_clean_exit(); std::process::exit(0) }
        _ => {
            let f = web.join(if route == "/" { "index.html" } else { route.trim_start_matches('/') });
            let kind = match f.extension().and_then(|e| e.to_str()) { Some("html") => "text/html; charset=utf-8", Some("css") => "text/css", _ => "text/javascript" };
            reply(kind, &std::fs::read(&f).unwrap_or_default())
        }
    }
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let (settings, dir, previous) = pc_ui::prepare();
    let b = Arc::new(Bridge::default());
    let app = App::new(Box::new(Handle(b.clone())), settings, dir, previous);
    let _ = APP.set(app.clone());
    pc_ui::home::hold(&app, pc_ui::startup_paths(&args[1..].iter().map(PathBuf::from).collect::<Vec<_>>()), "起動時の指定");
    pc_ui::home::show(&app);
    let l = TcpListener::bind(("127.0.0.1", args[0].parse::<u16>().unwrap())).unwrap();
    println!("http://{}", l.local_addr().unwrap());
    let web = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../web");
    for c in l.incoming().flatten() {
        let (b, web) = (b.clone(), web.clone());
        std::thread::spawn(move || { let _ = serve(c, b, web); });
    }
}
