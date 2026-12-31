//! 見本（golden）と、Python との突き合わせで共通に使うもの。
//! `answer()` は 1 件の問い（JSON）に答える。同じ問いに答える Python の側は compat/print_cases.py。
#![allow(dead_code)]

use std::cell::{Cell, RefCell};
use std::path::{Path, PathBuf};

use pc_base::file_utils::sha256_bytes;
use pc_base::models::FileIssue;
use pc_base::{Cancel, PcError};
use pc_imaging::converter::SourceInfo;
use pc_print::gdi::{Api, Box4, DibHeader, Font, Handle};
use pc_print::job::{fit_problems, inspect_photos, plan_pages, PagePlan, PrintPhoto};
use pc_print::layout::{self as lay, PageFrame, PrintSettings, Rect};
use pc_print::render::{draw_page, RasterPainter};
use pc_print::win_printer::{self as wp, PrinterChoice, PrinterInfo};
use serde_json::{json, Value};

pub fn int(v: &Value) -> i64 { v.as_i64().unwrap_or_else(|| panic!("数ではありません: {v}")) }
fn num(v: &Value) -> f64 { v.as_f64().unwrap() }
fn pair(v: &Value) -> (i64, i64) { (int(&v[0]), int(&v[1])) }
fn text(v: &Value) -> &str { v.as_str().unwrap() }
fn rect(v: &Value) -> Rect { Rect::new(num(&v[0]), num(&v[1]), num(&v[2]), num(&v[3])) }
fn unrect(r: Rect) -> Value { json!([r.x, r.y, r.w, r.h]) }
fn error(e: &PcError) -> Value { json!({"error": [e.type_name(), e.message]}) }
pub fn hex(b: &[u8]) -> String { b.iter().map(|x| format!("{x:02x}")).collect() }
pub fn unhex(s: &str) -> Vec<u8> { (0..s.len()).step_by(2).map(|i| u8::from_str_radix(&s[i..i + 2], 16).unwrap()).collect() }

/// 番号・時刻（実行ごとに変わる）を除いたエラー
fn issue(i: &FileIssue) -> Value { json!([i.path.rsplit(['/', '\\']).next(), i.stage, i.message, i.code]) }

fn info(v: &Value) -> SourceInfo {
    SourceInfo { path: PathBuf::from(text(&v[0])), format: "jpeg", width: int(&v[1]) as usize, height: int(&v[2]) as usize, orientation: 1,
        stored_size: (0, 0), rotation: 0, file_size: 0, taken: v[3].as_str().map(String::from) }
}
/// [名前, 幅, 高さ, 撮影日]。名前だけなら読めない写真
fn photos(v: &Value) -> Vec<PrintPhoto> {
    v.as_array().unwrap().iter().map(|p| PrintPhoto::new(text(&p[0]), (p.as_array().unwrap().len() > 1).then(|| info(p)))).collect()
}

fn frame_json(f: &PageFrame) -> Value {
    json!({"size": [f.size.0, f.size.1], "slots": f.slots.iter().map(|s| json!([unrect(s.cell), unrect(s.photo), s.caption.map(unrect)])).collect::<Vec<_>>(),
        "title": f.title.map(unrect), "footer": f.footer.map(unrect)})
}
fn plan_json(p: &PagePlan) -> Value {
    json!([p.number, p.total, p.title, p.footer_text(),
        p.placed.iter().map(|x| json!([x.photo.name(), x.rotate, unrect(x.drawn), x.caption])).collect::<Vec<_>>()])
}

fn frame_case(c: &Value) -> Value {
    let mut s = PrintSettings::from_json(&c["settings"]);
    let mut out = json!({});
    let caps = &c["caps"];
    let mut metrics = None;
    if !caps.is_null() {
        match wp::page_metrics(|i| cap(caps, i)) {
            Ok(m) => {
                s.printer_edges_mm = m.edges_mm();
                out["metrics"] = json!([m.edges_mm(), [m.paper_mm().0, m.paper_mm().1], m.orientation()]);
                metrics = Some(m);
            }
            Err(e) => out["metrics"] = error(&e),
        }
    }
    out["margins"] = json!(lay::margins(&s));
    out["widened"] = json!(lay::widened_sides(&s));
    out["inner"] = unrect(lay::inner_area(&s));
    let list = photos(&c["photos"]);
    match lay::page_frame(&s) {
        Err(e) => out["frame"] = error(&e),
        Ok(f) => {
            let pages = plan_pages(&list, &s, Some(&f)).unwrap();
            let count = int(&c["count"]) as usize;
            out["frame"] = frame_json(&f);
            out["describe"] = json!([lay::describe(&s, &f, count), lay::page_count(count, &f), lay::paginate(&vec![0; count.min(99)], &f).iter().map(Vec::len).collect::<Vec<_>>()]);
            out["pages"] = pages.iter().map(plan_json).collect();
            out["problems"] = json!(fit_problems(&pages, &f, &s, None, (0, 0), None));
            // 設定を変えて並べたものを、別の余白・プリンターで確かめる（はみ出しの文を出させる）
            let other = PrintSettings { margin_mm: num(&c["check_margin"]), ..s.clone() };
            let m = metrics.as_ref();
            out["checked"] = json!(fit_problems(&pages, &f, &other, m.map(|m| m.dpi), m.map_or((0, 0), |m| m.offset), m.map(|m| m.printable_px)));
        }
    }
    out
}

fn sizes_case(c: &Value) -> Value {
    let (source, bx, fit, rotate, dpi) = (pair(&c["source"]), rect(&c["box"]), text(&c["fit"]), c["rotate"].as_bool().unwrap(), pair(&c["dpi"]));
    let placed = lay::place(source, bx, fit, rotate);
    let (x, y, w, h) = lay::to_device(&placed, dpi, pair(&c["offset"]));
    let size = lay::decode_size(source, (w, h), (placed.w, placed.h), fit, rotate, int(&c["max_dpi"]), c["upscale"].as_bool().unwrap());
    let taken = c["taken"].as_str();
    json!([lay::should_rotate(source, bx, true), lay::should_rotate(source, bx, false), unrect(placed), [x, y, w, h], [size.0, size.1],
        unrect(bx.inset(num(&c["inset"]))), lay::format_taken(taken), lay::caption_text(text(&c["caption"]), text(&c["name"]), taken)])
}

fn raster_case(c: &Value, dir: &Path) -> Value {
    let s = PrintSettings::from_json(&c["settings"]);
    let paths: Vec<PathBuf> = c["files"].as_array().unwrap().iter().map(|f| dir.join(text(f))).collect();
    let mut looked = vec![];
    let list = inspect_photos(&paths, None, Some(&mut |i, n, name| looked.push(json!([i, n, name])))).unwrap();
    let f = lay::page_frame(&s).unwrap();
    let mut pages = vec![];
    for page in plan_pages(&list, &s, None).unwrap() {
        let mut painter = RasterPainter::new(f.size, int(&c["dpi"]));
        let mut steps = vec![];
        let (drawn, issues) = draw_page(&mut painter, &page, &f, &s, None, Some(&mut |p, part, t| { steps.push(json!([p.photo.name(), part, t])); Ok(()) })).unwrap();
        let four = |r: (i64, i64, i64, i64)| [r.0, r.1, r.2, r.3];
        pages.push(json!({"drawn": drawn, "issues": issues.iter().map(issue).collect::<Vec<_>>(), "steps": steps,
            "texts": painter.texts.iter().map(|t| json!([t.0, four(t.1)])).collect::<Vec<_>>(), "placeholders": painter.placeholders,
            "images": painter.images.iter().map(|i| json!([four(i.0), [i.1.0, i.1.1]])).collect::<Vec<_>>(),
            "size": [painter.width, painter.height], "sha256": sha256_bytes(&painter.raster().unwrap().data)}));
    }
    json!({"looked": looked, "photos": list.iter().map(|p| json!([p.name(), p.ok(), [p.size().0, p.size().1], p.taken(), p.issue.as_ref().map(issue)])).collect::<Vec<_>>(), "pages": pages})
}

/// caps は [dpi x, dpi y, 縁 x, 縁 y, 用紙の幅, 高さ, 印刷できる幅, 高さ]
fn cap(caps: &Value, index: i32) -> i32 {
    [wp::LOGPIXELSX, wp::LOGPIXELSY, wp::PHYSICALOFFSETX, wp::PHYSICALOFFSETY, wp::PHYSICALWIDTH, wp::PHYSICALHEIGHT, wp::HORZRES, wp::VERTRES]
        .iter().position(|i| *i == index).map_or(0, |i| int(&caps[i]) as i32)
}

fn print_case(c: &Value, dir: &Path) -> Value {
    let api = Trace::new(Fake { config: c["printer"].clone(), next: Cell::new(100), draws: Cell::new(0), draw: None });
    let s = PrintSettings::from_json(&c["settings"]);
    let given = c["devmode"].as_str().map(unhex);
    let mut out = run_print(&api, c, &s, given.as_deref(), dir);
    let edges = wp::printable_edges_with(&api, "P1", &s.orientation, given.as_deref());
    out["edges"] = match edges { Ok((e, o)) => json!([e, o]), Err(e) => error(&e) };
    let edited = wp::edit_printer_settings_with(&api, 77, "P1", given.as_deref().unwrap_or_default());
    out["edited"] = match edited { Ok(d) => json!(d.map(|d| hex(&d))), Err(e) => error(&e) };
    out["calls"] = json!(api.log.take());
    out
}

/// prepare() → print_photos() を通しで動かし、結果と進み具合を返す
pub fn run_print(api: &dyn Api, c: &Value, s: &PrintSettings, given: Option<&[u8]>, dir: &Path) -> Value {
    let paths: Vec<PathBuf> = c["files"].as_array().unwrap().iter().map(|f| dir.join(text(f))).collect();
    let list = inspect_photos(&paths, None, None).unwrap();
    let choice = match wp::prepare_with(api, text(&c["device"]), &s.orientation, given, int(&c["from"]), int(&c["to"]), int(&c["copies"]), c["output"].as_str()) {
        Ok(x) => x,
        Err(e) => return json!({"prepare": error(&e)}),
    };
    let PrinterChoice { devmode, copies, repeat, .. } = &choice;
    let mut out = json!({"prepare": [sha256_bytes(devmode), copies, repeat]});
    let cancel = Cancel::new();
    let mut progress = vec![];
    let result = wp::print_photos_with(api, &choice, &list, s, Some(&cancel), Some(&mut |done, total, t| {
        progress.push(json!([done, total, t]));
        if c["cancel_at"].as_u64() == Some(progress.len() as u64) { cancel.set(); }
    }));
    out["outcome"] = match result {
        Ok(o) => json!([o.device, o.pages, o.photos, o.issues.iter().map(issue).collect::<Vec<_>>(), o.notes, o.cancelled]),
        Err(e) => error(&e),
    };
    out["progress"] = json!(progress);
    out
}

pub fn answer(c: &Value, dir: &Path) -> Value {
    match text(&c["op"]) {
        "frame" => frame_case(c),
        "sizes" => sizes_case(c),
        "pages" => match wp::parse_pages(text(&c["text"]), int(&c["count"])) { Ok((a, b)) => json!([a, b]), Err(e) => error(&e) },
        "devmode" => {
            let d = wp::patch_devmode(&unhex(text(&c["data"])), c["orientation"].as_str(), c["a4"].as_bool().unwrap(), c["copies"].as_i64());
            json!([hex(&d), wp::read_devmode(&d), wp::read_devmode(&unhex(text(&c["data"])))])
        }
        "printers" => {
            let api = Fake { config: c.clone(), next: Cell::new(0), draws: Cell::new(0), draw: None };
            match wp::list_printers_with(&api) {
                Ok(p) => json!(p.iter().map(|p: &PrinterInfo| json!([p.name, p.is_default, p.is_pdf(), p.label()])).collect::<Vec<_>>()),
                Err(e) => error(&e),
            }
        }
        "raster" => raster_case(c, dir),
        "print" => print_case(c, dir),
        op => panic!("知らない問い: {op}"),
    }
}

/// `answer` と見本の違い（無ければ None）
pub fn difference(at: &str, a: &Value, b: &Value) -> Option<String> {
    match (a, b) {
        (Value::Array(x), Value::Array(y)) if x.len() == y.len() => x.iter().zip(y).enumerate().find_map(|(i, (x, y))| difference(&format!("{at}[{i}]"), x, y)),
        (Value::Object(x), Value::Object(y)) if x.len() == y.len() => x.iter().find_map(|(k, v)| difference(&format!("{at}.{k}"), v, y.get(k).unwrap_or(&Value::Null))),
        (Value::Number(x), Value::Number(y)) if x.as_f64() == y.as_f64() => None,
        _ if a == b => None,
        _ => Some(format!("{at}: {a} ／ {b}")),
    }
}

// ---------------------------------------------------------------- 見せかけのプリンター

/// 決まった答えを返すプリンター。draw（本物の入り口, 描く先の HDC）を渡すと、描く呼び出しだけは本物へ送る（EMF に描くとき）。
pub struct Fake {
    pub config: Value,
    pub next: Cell<Handle>,
    pub draws: Cell<i64>,
    pub draw: Option<(Box<dyn Api>, Handle)>,
}

impl Fake {
    fn handle(&self) -> Handle { self.next.set(self.next.get() + 1); self.next.get() }
    /// 失敗させる呼び出しなら真
    fn fails(&self, name: &str) -> bool { self.config["fail"] == name }
    fn status(&self, name: &str) -> i32 { if self.fails(name) { 0 } else { 1 } }
    fn names(&self) -> Vec<String> { self.config["names"].as_array().map(|v| v.iter().map(|x| text(x).into()).collect()).unwrap_or_default() }
}

impl Api for Fake {
    fn last_error(&self) -> u32 { self.config["last_error"].as_u64().unwrap_or(0) as u32 }
    fn enum_printers(&self, _flags: u32) -> Result<Vec<String>, u32> { if self.fails("EnumPrintersW") && !self.names().is_empty() { Err(self.last_error()) } else { Ok(self.names()) } }
    fn default_printer(&self) -> String { self.config["default"].as_str().unwrap_or("").into() }
    fn open_printer(&self, _name: &str) -> Option<Handle> { (!self.fails("OpenPrinterW")).then(|| self.handle()) }
    fn close_printer(&self, _printer: Handle) {}
    fn document_properties(&self, _hwnd: Handle, _printer: Handle, _name: &str, output: Option<&mut [u8]>, input: Option<&[u8]>, mode: u32) -> i32 {
        let base = unhex(text(&self.config["devmode"]));
        let Some(out) = output else { return if self.fails("size") { -1 } else { base.len() as i32 } };
        if self.fails("DocumentPropertiesW") { return -2; }
        let source = input.unwrap_or(&base);
        let n = source.len().min(out.len());
        out[..n].copy_from_slice(&source[..n]);
        if mode & 4 != 0 && self.fails("prompt") { 2 } else { 1 }
    }
    fn device_capabilities(&self, _name: &str, _capability: u16, _devmode: Option<&[u8]>) -> i32 { int(&self.config["max_copies"]) as i32 }
    fn create_dc(&self, _device: &str, _devmode: &[u8]) -> Handle {
        if let Some(d) = &self.draw { return d.1; }
        if self.fails("CreateDCW") { 0 } else { self.handle() }
    }
    fn delete_dc(&self, _hdc: Handle) {} // EMF は、呼んだ側が閉じる
    fn get_device_caps(&self, _hdc: Handle, index: i32) -> i32 { cap(&self.config["caps"], index) }
    fn start_doc(&self, _hdc: Handle, _name: &str, _output: Option<&str>) -> i32 { self.status("StartDocW") }
    fn start_page(&self, _hdc: Handle) -> i32 { self.status("StartPage") }
    fn end_page(&self, _hdc: Handle) -> i32 { self.status("EndPage") }
    fn end_doc(&self, _hdc: Handle) -> i32 { self.status("EndDoc") }
    fn abort_doc(&self, _hdc: Handle) -> i32 { 1 }
    fn set_stretch_blt_mode(&self, hdc: Handle, mode: i32) { if let Some((d, _)) = &self.draw { d.set_stretch_blt_mode(hdc, mode) } }
    fn set_brush_org(&self, hdc: Handle, x: i32, y: i32) { if let Some((d, _)) = &self.draw { d.set_brush_org(hdc, x, y) } }
    fn set_bk_mode(&self, hdc: Handle, mode: i32) { if let Some((d, _)) = &self.draw { d.set_bk_mode(hdc, mode) } }
    fn set_text_color(&self, hdc: Handle, color: u32) { if let Some((d, _)) = &self.draw { d.set_text_color(hdc, color) } }
    fn stretch_dibits(&self, hdc: Handle, x: i32, y: i32, w: i32, h: i32, sx: i32, sy: i32, sw: i32, sh: i32, bits: &[u8], header: &DibHeader, usage: u32, rop: u32) -> i32 {
        if let Some((d, _)) = &self.draw { return d.stretch_dibits(hdc, x, y, w, h, sx, sy, sw, sh, bits, header, usage, rop); }
        self.draws.set(self.draws.get() + 1);
        if self.config["fail_draw"].as_i64() == Some(self.draws.get()) { 0 } else { sh }
    }
    fn create_font(&self, font: &Font) -> Handle { self.draw.as_ref().map_or_else(|| self.handle(), |(d, _)| d.create_font(font)) }
    fn create_solid_brush(&self, color: u32) -> Handle { self.draw.as_ref().map_or_else(|| self.handle(), |(d, _)| d.create_solid_brush(color)) }
    fn select_object(&self, hdc: Handle, object: Handle) -> Handle { self.draw.as_ref().map_or(7, |(d, _)| d.select_object(hdc, object)) }
    fn delete_object(&self, object: Handle) { if let Some((d, _)) = &self.draw { d.delete_object(object) } }
    fn draw_text(&self, hdc: Handle, text: &str, rect: Box4, format: u32) { if let Some((d, _)) = &self.draw { d.draw_text(hdc, text, rect, format) } }
    fn fill_rect(&self, hdc: Handle, rect: Box4, brush: Handle) { if let Some((d, _)) = &self.draw { d.fill_rect(hdc, rect, brush) } }
    fn frame_rect(&self, hdc: Handle, rect: Box4, brush: Handle) { if let Some((d, _)) = &self.draw { d.frame_rect(hdc, rect, brush) } }
}

// ---------------------------------------------------------------- 呼び出しの記録

/// 呼び出しを [関数名, 引数…, 戻り値] で記録しながら、中身へ渡す。HDC などの値は、出てきた順の番号にする。
pub struct Trace<A: Api> { pub inner: A, pub log: RefCell<Vec<Value>>, handles: RefCell<Vec<Handle>> }

impl<A: Api> Trace<A> {
    /// 閉じたハンドルの値は Windows が使い回すので、次に出たら新しい番号にする
    fn forget(&self, handle: Handle) { self.handles.borrow_mut().iter_mut().filter(|h| **h == handle).for_each(|h| *h = 0); }
    pub fn new(inner: A) -> Self { Trace { inner, log: RefCell::default(), handles: RefCell::default() } }
    fn h(&self, h: Handle) -> Value {
        if h == 0 { return Value::Null; }
        let mut all = self.handles.borrow_mut();
        let i = all.iter().position(|x| *x == h).unwrap_or_else(|| { all.push(h); all.len() - 1 });
        json!(format!("h{i}"))
    }
    fn put(&self, v: Value) { self.log.borrow_mut().push(v); }
}
fn sha(b: Option<&[u8]>) -> Value { json!(b.map(sha256_bytes)) }
fn four(r: Box4) -> Value { json!([r.left, r.top, r.right, r.bottom]) }

impl<A: Api> Api for Trace<A> {
    fn last_error(&self) -> u32 { self.inner.last_error() }
    fn enum_printers(&self, flags: u32) -> Result<Vec<String>, u32> { self.inner.enum_printers(flags) }
    fn default_printer(&self) -> String { self.inner.default_printer() }
    fn open_printer(&self, name: &str) -> Option<Handle> {
        let r = self.inner.open_printer(name);
        self.put(json!(["OpenPrinterW", name, self.h(r.unwrap_or(0))]));
        r
    }
    fn close_printer(&self, p: Handle) { self.put(json!(["ClosePrinter", self.h(p)])); self.forget(p); self.inner.close_printer(p) }
    fn document_properties(&self, hwnd: Handle, p: Handle, name: &str, output: Option<&mut [u8]>, input: Option<&[u8]>, mode: u32) -> i32 {
        let (hwnd_seen, size) = ((hwnd != 0).then_some(hwnd), output.as_ref().map(|o| o.len()));
        let r = self.inner.document_properties(hwnd, p, name, output, input, mode);
        self.put(json!(["DocumentPropertiesW", hwnd_seen, self.h(p), name, size, sha(input), mode, r]));
        r
    }
    fn device_capabilities(&self, name: &str, capability: u16, devmode: Option<&[u8]>) -> i32 {
        let r = self.inner.device_capabilities(name, capability, devmode);
        self.put(json!(["DeviceCapabilitiesW", name, capability, sha(devmode), r]));
        r
    }
    fn create_dc(&self, device: &str, devmode: &[u8]) -> Handle {
        let r = self.inner.create_dc(device, devmode);
        self.put(json!(["CreateDCW", device, sha(Some(devmode)), self.h(r)]));
        r
    }
    fn delete_dc(&self, hdc: Handle) { self.put(json!(["DeleteDC", self.h(hdc)])); self.forget(hdc); self.inner.delete_dc(hdc) }
    fn get_device_caps(&self, hdc: Handle, index: i32) -> i32 {
        let r = self.inner.get_device_caps(hdc, index);
        self.put(json!(["GetDeviceCaps", self.h(hdc), index, r]));
        r
    }
    fn start_doc(&self, hdc: Handle, name: &str, output: Option<&str>) -> i32 {
        let r = self.inner.start_doc(hdc, name, output);
        self.put(json!(["StartDocW", self.h(hdc), name, output, r > 0]));
        r
    }
    fn start_page(&self, hdc: Handle) -> i32 { let r = self.inner.start_page(hdc); self.put(json!(["StartPage", self.h(hdc), r])); r }
    fn end_page(&self, hdc: Handle) -> i32 { let r = self.inner.end_page(hdc); self.put(json!(["EndPage", self.h(hdc), r])); r }
    fn end_doc(&self, hdc: Handle) -> i32 { let r = self.inner.end_doc(hdc); self.put(json!(["EndDoc", self.h(hdc), r])); r }
    fn abort_doc(&self, hdc: Handle) -> i32 { let r = self.inner.abort_doc(hdc); self.put(json!(["AbortDoc", self.h(hdc), r])); r }
    fn set_stretch_blt_mode(&self, hdc: Handle, mode: i32) { self.put(json!(["SetStretchBltMode", self.h(hdc), mode])); self.inner.set_stretch_blt_mode(hdc, mode) }
    fn set_brush_org(&self, hdc: Handle, x: i32, y: i32) { self.put(json!(["SetBrushOrgEx", self.h(hdc), x, y])); self.inner.set_brush_org(hdc, x, y) }
    fn set_bk_mode(&self, hdc: Handle, mode: i32) { self.put(json!(["SetBkMode", self.h(hdc), mode])); self.inner.set_bk_mode(hdc, mode) }
    fn set_text_color(&self, hdc: Handle, color: u32) { self.put(json!(["SetTextColor", self.h(hdc), color])); self.inner.set_text_color(hdc, color) }
    fn stretch_dibits(&self, hdc: Handle, x: i32, y: i32, w: i32, h: i32, sx: i32, sy: i32, sw: i32, sh: i32, bits: &[u8], d: &DibHeader, usage: u32, rop: u32) -> i32 {
        let r = self.inner.stretch_dibits(hdc, x, y, w, h, sx, sy, sw, sh, bits, d, usage, rop);
        self.put(json!(["StretchDIBits", self.h(hdc), x, y, w, h, sx, sy, sw, sh, sha(Some(bits)), [d.width, d.height, d.planes, d.bit_count], usage, rop, r]));
        r
    }
    fn create_font(&self, f: &Font) -> Handle {
        let r = self.inner.create_font(f);
        self.put(json!(["CreateFontW", f.height, f.weight, f.charset, f.face, self.h(r)]));
        r
    }
    fn create_solid_brush(&self, color: u32) -> Handle {
        let r = self.inner.create_solid_brush(color);
        self.put(json!(["CreateSolidBrush", color, self.h(r)]));
        r
    }
    fn select_object(&self, hdc: Handle, object: Handle) -> Handle {
        let r = self.inner.select_object(hdc, object);
        self.put(json!(["SelectObject", self.h(hdc), self.h(object), self.h(r)]));
        r
    }
    fn delete_object(&self, object: Handle) { self.put(json!(["DeleteObject", self.h(object)])); self.forget(object); self.inner.delete_object(object) }
    fn draw_text(&self, hdc: Handle, text: &str, rect: Box4, format: u32) { self.put(json!(["DrawTextW", self.h(hdc), text, four(rect), format])); self.inner.draw_text(hdc, text, rect, format) }
    fn fill_rect(&self, hdc: Handle, rect: Box4, brush: Handle) { self.put(json!(["FillRect", self.h(hdc), four(rect), self.h(brush)])); self.inner.fill_rect(hdc, rect, brush) }
    fn frame_rect(&self, hdc: Handle, rect: Box4, brush: Handle) { self.put(json!(["FrameRect", self.h(hdc), four(rect), self.h(brush)])); self.inner.frame_rect(hdc, rect, brush) }
}
