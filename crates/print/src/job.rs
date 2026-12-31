//! 印刷する写真の下調べと、ページごとの置き場所（プレビューと印刷で同じ計算を使う）。

use std::path::{Path, PathBuf};

use pc_base::diagnostics::record_failure;
use pc_base::models::FileIssue;
use pc_base::{py, Cancel, PcError, Result};
use pc_imaging::converter::{self, SourceInfo};
use serde_json::{json, Value};

use crate::layout::{self as lay, PageFrame, PrintSettings, Rect, Slot};

const LOGGER: &str = "core.printing.job";

#[derive(Debug, Clone)]
pub struct PrintPhoto {
    pub path: PathBuf,
    /// 読めなかった写真は None
    pub info: Option<SourceInfo>,
    pub issue: Option<FileIssue>,
}

impl PrintPhoto {
    pub fn new(path: impl Into<PathBuf>, info: Option<SourceInfo>) -> Self { PrintPhoto { path: path.into(), info, issue: None } }
    pub fn ok(&self) -> bool { self.info.is_some() }
    pub fn size(&self) -> (i64, i64) { self.info.as_ref().map_or((0, 0), |i| (i.width as i64, i.height as i64)) }
    pub fn name(&self) -> String { py::name(&self.path) }
    pub fn taken(&self) -> Option<&str> { self.info.as_ref()?.taken.as_deref() }
    pub fn to_json(&self) -> Value {
        json!({"path": py::disp(&self.path), "name": self.name(), "ok": self.ok(), "size": [self.size().0, self.size().1],
            "taken": self.taken(), "issue": self.issue.as_ref().map(FileIssue::to_json)})
    }
}

/// ページの上の 1 枚。
#[derive(Debug, Clone)]
pub struct Placed {
    pub photo: PrintPhoto,
    pub slot: Slot,
    /// 90 度回して入れるか
    pub rotate: bool,
    /// 写真が実際に描かれる範囲（ミリ）
    pub drawn: Rect,
    pub caption: String,
}

impl Placed {
    pub fn to_json(&self) -> Value {
        json!({"photo": self.photo.to_json(), "slot": self.slot.to_json(), "rotate": self.rotate,
            "drawn": self.drawn.to_json(), "caption": self.caption})
    }
}

#[derive(Debug, Clone, Default)]
pub struct PagePlan {
    /// 1 から
    pub number: usize,
    pub total: usize,
    pub placed: Vec<Placed>,
    pub title: String,
}

impl PagePlan {
    pub fn footer_text(&self) -> String { format!("{} / {}", self.number, self.total) }
    /// 画面の見本用（ミリの位置をそのまま）
    pub fn to_json(&self) -> Value {
        json!({"number": self.number, "total": self.total, "title": self.title, "footer_text": self.footer_text(),
            "placed": self.placed.iter().map(Placed::to_json).collect::<Vec<_>>()})
    }
}

/// 写真の大きさ・向き・撮影日を調べる（中身は読まない）。読めない写真もエラーとして一覧に残す。
pub fn inspect_photos(paths: &[PathBuf], cancel: Option<&Cancel>, mut progress: Option<&mut dyn FnMut(usize, usize, &str)>) -> Result<Vec<PrintPhoto>> {
    let mut photos = vec![];
    for (i, path) in paths.iter().enumerate() {
        if let Some(c) = cancel { c.check()?; }
        if let Some(p) = progress.as_mut() { p(i, paths.len(), &py::name(path)); }
        photos.push(match converter::probe(path) {
            Ok(info) => PrintPhoto::new(path, Some(info)),
            Err(e) => PrintPhoto { issue: Some(failed(path, "印刷（写真を調べる）", &e)), ..PrintPhoto::new(path, None) },
        });
    }
    Ok(photos)
}

fn failed(path: &Path, stage: &str, e: &PcError) -> FileIssue { record_failure(LOGGER, path, stage, e) }

/// 写真を順にページへ割り付ける。読めない写真も場所を取り、印刷では「読めません」と描く。
pub fn plan_pages(photos: &[PrintPhoto], settings: &PrintSettings, frame: Option<&PageFrame>) -> Result<Vec<PagePlan>> {
    let made;
    let frame = match frame {
        Some(f) => f,
        None => { made = lay::page_frame(settings)?; &made }
    };
    let total = lay::page_count(photos.len(), frame);
    Ok(photos.chunks(frame.per_page()).enumerate().map(|(index, group)| PagePlan {
        number: index + 1,
        total,
        title: lay::strip(&settings.title).into(),
        placed: group.iter().zip(&frame.slots).map(|(photo, slot)| {
            let rotate = photo.ok() && lay::should_rotate(photo.size(), slot.photo, settings.auto_rotate);
            let drawn = if photo.ok() { lay::place(photo.size(), slot.photo, &settings.fit, rotate) } else { slot.photo };
            let caption = lay::caption_text(&settings.caption, &photo.name(), photo.taken());
            Placed { photo: photo.clone(), slot: slot.clone(), rotate, drawn, caption }
        }).collect(),
    }).collect())
}

const EPS: f64 = 1e-6;

fn inside(outer: &Rect, r: &Rect) -> bool {
    r.x >= outer.x - EPS && r.y >= outer.y - EPS && r.right() <= outer.right() + EPS && r.bottom() <= outer.bottom() + EPS
        && r.w > 0.0 && r.h > 0.0
}

/// 描くものすべてが余白の内側に収まるかを確かめる。はみ出すものの説明を返す（空なら全部収まる）。
///
/// 確かめること:
///   ・タイトル・ページ番号・写真の枠・写真の下の文字・各写真の描く範囲が、余白の内側にある（ミリ）
///   ・写真は自分の枠の中にある。文字は 1 行の高さが枠に入る
///   ・dpi を渡したときは、点（ドット）に直した範囲でも余白の内側にある
///   ・printable_px（プリンターが印刷できる範囲の幅・高さ。点）を渡したときは、その中にある
pub fn fit_problems(pages: &[PagePlan], frame: &PageFrame, settings: &PrintSettings, dpi: Option<(i64, i64)>, offset: (i64, i64),
                    printable_px: Option<(i64, i64)>) -> Vec<String> {
    let inner = lay::inner_area(settings);
    let check = |name: &str, r: &Rect, text_mm: Option<f64>, problems: &mut Vec<String>| {
        if !inside(&inner, r) {
            problems.push(format!("{name}が余白の内側に収まりません（{:.2}, {:.2} 〜 {:.2}, {:.2} mm・余白の内側は {:.2}, {:.2} 〜 {:.2}, {:.2} mm）",
                r.x, r.y, r.right(), r.bottom(), inner.x, inner.y, inner.right(), inner.bottom()));
            return;
        }
        if let Some(t) = text_mm.filter(|t| t * lay::TEXT_LINE > r.h + EPS) {
            problems.push(format!("{name}の文字（{t:.1}mm）が枠の高さ（{:.1}mm）に入りません", r.h));
        }
        let Some(dpi) = dpi else { return };
        let (x, y, w, h) = lay::to_device(r, dpi, offset);
        // 点にした範囲を用紙の上のミリに戻して、余白の内側か確かめる
        let mm = |dots: i64, d: i64| dots as f64 * 25.4 / d as f64;
        let (left, top) = (mm(x + offset.0, dpi.0), mm(y + offset.1, dpi.1));
        let (right, bottom) = (mm(x + offset.0 + w, dpi.0), mm(y + offset.1 + h, dpi.1));
        if !inside(&inner, &Rect::new(left, top, right - left, bottom - top)) {
            problems.push(format!("{name}が、点（{}dpi）に直すと余白からはみ出します", dpi.0));
        } else if let Some((pw, ph)) = printable_px.filter(|p| x < 0 || y < 0 || x + w > p.0 || y + h > p.1) {
            problems.push(format!("{name}が、プリンターの印刷できる範囲からはみ出します（点 {x}, {y} 〜 {}, {}・印刷できる範囲 {pw}×{ph}）", x + w, y + h));
        }
    };

    let mut problems = vec![];
    if let Some(r) = &frame.title { check("タイトル", r, Some(lay::TITLE_TEXT_MM), &mut problems); }
    if let Some(r) = &frame.footer { check("ページ番号", r, Some(lay::FOOTER_TEXT_MM), &mut problems); }
    for (i, slot) in frame.slots.iter().enumerate() {
        check(&format!("{}番目の写真の枠", i + 1), &slot.photo, Some(lay::PLACEHOLDER_TEXT_MM), &mut problems);
        if let Some(r) = &slot.caption {
            check(&format!("{}番目の写真の下の文字", i + 1), r, Some(lay::CAPTION_TEXT_MM), &mut problems);
        }
    }
    for page in pages {
        for placed in &page.placed {
            let name = format!("{}ページ目の「{}」", page.number, placed.photo.name());
            if !inside(&placed.slot.photo, &placed.drawn) {
                problems.push(format!("{name}が自分の枠からはみ出します"));
            }
            check(&name, &placed.drawn, None, &mut problems);
        }
    }
    problems
}
