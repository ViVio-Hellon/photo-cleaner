//! 見本（golden）と、Python との突き合わせで共通に使うもの。同じ問いに答える Python の側は compat/places_compare.py。
#![allow(dead_code)]

use std::cell::RefCell;
use std::path::{Path, PathBuf};
use std::rc::Rc;
use std::time::{Duration, UNIX_EPOCH};

use pc_base::{py, Cancel, PcError};
use pc_places::drive_watch::{place_note, row_text, DriveWatch, Select, Source, Update};
use pc_places::drives::{self, Place, KIND_NAMES};
use pc_places::photo_finder::{self as pf, PhotoFolder};
use serde_json::{json, Value};

fn text(v: &Value) -> &str { v.as_str().unwrap() }
fn list(v: &Value) -> &[Value] { v.as_array().unwrap() }
fn error(e: &PcError) -> Value { json!({"error": [e.type_name(), e.message]}) }

/// [パス, 種類, ラベル, 容量, 空き, 入っているか, DCIM]
pub fn place(v: &Value) -> Place {
    let kind = KIND_NAMES.iter().find(|k| k.0 == text(&v[1])).unwrap().0;
    Place { label: text(&v[2]).into(), total: v[3].as_u64().unwrap(), free: v[4].as_u64().unwrap(), ready: v[5] == true, has_dcim: v[6] == true,
        ..Place::new(text(&v[0]), kind) }
}

/// [相対パス, 大きさ, 更新日時（秒, ナノ秒）] からフォルダの木を作る（中身は穴あき）
pub fn build(root: &Path, files: &Value) {
    std::fs::create_dir_all(root).unwrap();
    for f in list(files) {
        let path = root.join(text(&f[0]));
        if f[1].is_null() {
            std::fs::create_dir_all(&path).unwrap();
            continue;
        }
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        let file = std::fs::File::create(&path).unwrap();
        file.set_len(f[1].as_u64().unwrap()).unwrap();
        file.set_modified(UNIX_EPOCH + Duration::new(f[2][0].as_u64().unwrap(), f[2][1].as_u64().unwrap() as u32)).unwrap();
    }
}

fn find_case(c: &Value, dir: &Path) -> Value {
    let root = dir.join(text(&c["tree"]));
    let rel = |p: &Path| py::disp(p.strip_prefix(&root).unwrap_or(p)).replace('\\', "/");
    let folder = |f: &PhotoFolder| {
        let period = if c["period"] == true { json!(f.period()) } else { Value::Null };
        json!([rel(&f.path), f.count, f.total_bytes, f.oldest, f.newest, f.raw_count, f.video_count, f.first.as_deref().map(rel), f.is_camera(), period])
    };
    let cancel = Cancel::new();
    let (mut found, mut reports) = (vec![], vec![]);
    let result = pf::find_reporting_every(Duration::ZERO, &root, Some(&cancel), Some(&mut |dirs, photos, path, part| {
        reports.push(json!([dirs, photos, rel(Path::new(path)), part]));
        if c["cancel_at"].as_u64() == Some(dirs) { cancel.set(); }
    }), Some(&mut |f| found.push(folder(f))));
    let photos: Vec<Value> = list(&c["list"]).iter().map(|d| match pf::list_photos(&root.join(text(d))) {
        Ok(v) => v.iter().map(|p| rel(p)).collect(),
        Err(e) => json!(e.type_name()),
    }).collect();
    let result = match result {
        Ok(r) => json!([r.folders.iter().map(folder).collect::<Vec<_>>(), r.scanned_dirs, r.unreadable_dirs, r.cancelled, r.photo_count()]),
        Err(e) => error(&e),
    };
    json!({"result": result, "found": found, "reports": reports, "list": photos})
}

#[derive(Default)]
pub struct State { pub drives: Vec<Place>, pub folders: Vec<Place>, pub mask: u32 }
#[derive(Clone, Default)]
pub struct FakeSource(pub Rc<RefCell<State>>);
impl Source for FakeSource {
    fn list_drives(&self) -> Vec<Place> { self.0.borrow().drives.clone() }
    fn drive_mask(&self) -> u32 { self.0.borrow().mask }
    fn common_folders(&self) -> Vec<Place> { self.0.borrow().folders.clone() }
}

fn select_json(s: &Select) -> Value {
    match s {
        Select::None => json!(["none"]),
        Select::Keep(p) => json!(["keep", py::disp(p)]),
        Select::Scan(p) => json!(["scan", py::disp(p)]),
        Select::NotReady(p, m) => json!(["not_ready", py::disp(p), m]),
    }
}

fn watch_case(c: &Value) -> Value {
    let source = FakeSource::default();
    source.0.borrow_mut().folders = list(&c["folders"]).iter().map(place).collect();
    let mut w = DriveWatch::new(source.clone());
    list(&c["steps"]).iter().map(|s| {
        let scanning = s["scanning"] == true;
        if !s["drives"].is_null() {
            let mut state = source.0.borrow_mut();
            state.drives = list(&s["drives"]).iter().map(place).collect();
            state.mask = s["mask"].as_u64().unwrap() as u32;
        }
        let update = |u: Update| {
            let groups: Vec<Value> = u.groups.iter().map(|g| json!([g.name, g.places.iter().map(row_text).collect::<Vec<_>>()])).collect();
            json!([groups, select_json(&u.select), u.message])
        };
        let answer = match text(&s["do"]) {
            "load" => update(w.load(s["first"] == true, scanning)),
            "watch" => w.watch(scanning).map_or(Value::Null, update),
            _ => select_json(&w.select(Path::new(text(&s["path"])), scanning)),
        };
        json!([answer, w.place().map(|p| py::disp(&p.path))])
    }).collect()
}

pub fn answer(c: &Value, dir: &Path) -> Value {
    match text(&c["op"]) {
        "place" => {
            let p = place(&c["place"]);
            json!([p.title(), p.short_title(), p.note(), p.kind_name(), p.is_drive(), drives::drive_name(&p.path), place_note(&p)])
        }
        "bytes" => json!(drives::format_bytes(c["size"].as_i64().unwrap())),
        "camera" => json!(PhotoFolder::new(text(&c["path"])).is_camera()),
        "sort" => {
            let folders = list(&c["folders"]).iter().map(|f| PhotoFolder { newest: f[1].as_f64().unwrap(), ..PhotoFolder::new(text(&f[0])) }).collect();
            match pf::sort_folders(folders) { Ok(v) => v.iter().map(|f| py::disp(&f.path)).collect(), Err(e) => error(&e) }
        }
        "find" => find_case(c, dir),
        "watch" => watch_case(c),
        op => panic!("知らない問い: {op}"),
    }
}

pub fn temp(name: &str) -> PathBuf {
    let d = std::env::temp_dir().join(format!("pc-places-{name}-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&d);
    std::fs::create_dir_all(&d).unwrap();
    d
}

/// 違い（無ければ None）。数は値で比べる
pub fn difference(at: &str, a: &Value, b: &Value) -> Option<String> {
    match (a, b) {
        (Value::Array(x), Value::Array(y)) if x.len() == y.len() => x.iter().zip(y).enumerate().find_map(|(i, (x, y))| difference(&format!("{at}[{i}]"), x, y)),
        (Value::Object(x), Value::Object(y)) if x.len() == y.len() => x.iter().find_map(|(k, v)| difference(&format!("{at}.{k}"), v, &y[k])),
        (Value::Number(x), Value::Number(y)) if x.as_f64() == y.as_f64() => None,
        _ if a == b => None,
        _ => Some(format!("{at}: {a} ／ {b}")),
    }
}
