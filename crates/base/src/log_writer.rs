//! ログを裏の 1 本のスレッドで書く（共有フォルダに届かなくても、画面や処理を待たせない）。
//! 書けなければこの PC の中（逃げ先）へ書き、5 分たったらもう一度設定のフォルダを試す。

use std::collections::VecDeque;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::{Condvar, Mutex};
use std::time::{Duration, Instant};

use crate::errors::PcError;
use crate::py;

pub const RETRY: Duration = Duration::from_secs(300);
const BATCH: usize = 500;

struct Item { name: String, text: String, want: PathBuf, local: PathBuf }

struct State { queue: VecDeque<Item>, writing: usize, started: bool, reason: String, since: Option<Instant>, dir: String }

static STATE: Mutex<State> = Mutex::new(State { queue: VecDeque::new(), writing: 0, started: false, reason: String::new(), since: None, dir: String::new() });
static WAKE: Condvar = Condvar::new();

fn state() -> std::sync::MutexGuard<'static, State> { STATE.lock().unwrap_or_else(|e| e.into_inner()) }

/// 1 件を列に置く。すぐ戻る。書く先は、列に置いた時点で決める。
pub fn put(name: &str, text: String, want: &Path, local: &Path) {
    let mut s = state();
    s.queue.push_back(Item { name: name.into(), text, want: want.into(), local: local.into() });
    if !s.started {
        s.started = true;
        let _ = std::thread::Builder::new().name("photo-cleaner-log-writer".into()).spawn(drain);
    }
    WAKE.notify_all();
}

/// 列が空になるまで待つ（終わり際・一覧を読む前）。
pub fn flush(timeout: Duration) -> bool {
    let end = Instant::now() + timeout;
    loop {
        {
            let s = state();
            if s.queue.is_empty() && s.writing == 0 { return true; }
        }
        if Instant::now() >= end { return false; }
        std::thread::sleep(Duration::from_millis(5));
    }
}

/// (書けない理由, いま書いている逃げ先)
pub fn status() -> (String, String) {
    let s = state();
    (s.reason.clone(), s.dir.clone())
}

/// 書く先を変えたとき。書けなかった印を消して、すぐ新しい先を試す。
pub fn reset() {
    flush(Duration::from_secs(2));
    clear(&mut state());
}

fn clear(s: &mut State) {
    s.reason.clear();
    s.dir.clear();
    s.since = None;
}

fn drain() {
    loop {
        let items: Vec<Item> = {
            let mut s = state();
            while s.queue.is_empty() { s = WAKE.wait(s).unwrap_or_else(|e| e.into_inner()); }
            let n = s.queue.len().min(BATCH);
            s.writing = n;
            s.queue.drain(..n).collect()
        };
        // 同じファイルへの行は 1 回で書く（順番は保つ）
        let mut groups: Vec<Item> = Vec::new();
        for i in items {
            match groups.iter_mut().find(|g| g.name == i.name && g.want == i.want && g.local == i.local) {
                Some(g) => g.text.push_str(&i.text),
                None => groups.push(i),
            }
        }
        for g in &groups { append(g); } // 逃げ先にも書けないときは捨てる
        state().writing = 0;
    }
}

fn append(i: &Item) {
    if i.want != i.local {
        let stuck = { let s = state(); s.since.is_some_and(|t| t.elapsed() < RETRY) };
        if !stuck {
            match write(&i.want.join(&i.name), &i.text) {
                Ok(()) => { clear(&mut state()); return; }
                Err(e) => {
                    let mut s = state();
                    s.reason = format!("{} に書けません（{e}）", i.want.display());
                    s.since = Some(Instant::now());
                    s.dir = py::disp(&i.local);
                }
            }
        }
    }
    let _ = write(&i.local.join(&i.name), &i.text);
}

fn write(path: &Path, text: &str) -> Result<(), PcError> {
    if let Some(d) = path.parent() { std::fs::create_dir_all(d).map_err(|e| PcError::os(&e, d))?; }
    let mut f = std::fs::OpenOptions::new().append(true).create(true).open(path).map_err(|e| PcError::open(&e, path))?;
    f.write_all(py::text_mode(text).as_bytes()).map_err(|e| PcError::open(&e, path))
}

/// 試験用：5 分たったことにする
#[doc(hidden)]
pub fn expire_for_test() { state().since = None; }
