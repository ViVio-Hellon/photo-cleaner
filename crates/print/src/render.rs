//! 1 ページ分を描く手順（プリンターでも、確認用の画像でも同じ手順を使う）。

use pc_base::diagnostics::record_failure;
use pc_base::models::FileIssue;
use pc_base::{py, PcError, Result};
use pc_imaging::raster::{self as rs, Raster};
use pc_imaging::{converter, enhance as en};

use crate::job::{PagePlan, Placed};
use crate::layout::{self as lay, PageFrame, PrintSettings, Rect};

const LOGGER: &str = "core.printing.render";

#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Align { Left, Center }

/// 描く先。rect はミリ。
pub trait Painter {
    /// 1 インチあたりの点の数
    fn dpi(&self) -> (i64, i64);
    /// 写真を rect に描く。描く先（プリンター）の失敗は、写真 1 枚の問題ではないので印刷全体を止める
    fn image(&mut self, raster: &Raster, rect: &Rect) -> Result<()>;
    fn text(&mut self, text: &str, rect: &Rect, height_mm: f64, align: Align, bold: bool);
    /// 読めない写真の代わりの灰色の枠
    fn placeholder(&mut self, rect: &Rect, message: &str);
    /// 写真を読み込む（試験では差し替える）
    fn load(&mut self, placed: &Placed, settings: &PrintSettings, step: Step) -> Result<Raster> { load_for_print(placed, settings, self.dpi(), step) }
}

/// 写真 1 枚に取りかかるとき
pub type OnPhoto<'a> = &'a mut dyn FnMut(&Placed) -> Result<()>;
/// その 1 枚の中の進み具合 (写真, 割合, 説明)（読み込み → 加工 → プリンターへ送る）。Err を返すと止まる
pub type OnStep<'a> = &'a mut dyn FnMut(&Placed, f64, &str) -> Result<()>;
/// 1 枚分の OnStep
pub type Step<'a> = &'a mut dyn FnMut(f64, &str) -> Result<()>;

/// 1 ページを描く。戻り値は (描けた写真の枚数, 読めなかった写真のエラー)。
pub fn draw_page(painter: &mut dyn Painter, page: &PagePlan, frame: &PageFrame, settings: &PrintSettings, mut on_photo: Option<OnPhoto>,
                 mut on_step: Option<OnStep>) -> Result<(usize, Vec<FileIssue>)> {
    let (mut drawn, mut issues) = (0, vec![]);
    if let Some(r) = frame.title.filter(|_| !page.title.is_empty()) {
        painter.text(&page.title, &r, lay::TITLE_TEXT_MM, Align::Left, true);
    }
    for placed in &page.placed {
        if let Some(f) = on_photo.as_mut() { f(placed)?; }
        let mut step = |part: f64, text: &str| on_step.as_mut().map_or(Ok(()), |f| f(placed, part, text));
        match draw_photo(painter, placed, settings, &mut step)? {
            None => drawn += 1,
            Some(issue) => issues.push(issue),
        }
        if let Some(r) = placed.slot.caption.filter(|_| !placed.caption.is_empty()) {
            painter.text(&placed.caption, &r, lay::CAPTION_TEXT_MM, Align::Center, false);
        }
    }
    if let Some(r) = frame.footer {
        painter.text(&page.footer_text(), &r, lay::FOOTER_TEXT_MM, Align::Center, false);
    }
    Ok((drawn, issues))
}

/// 写真 1 枚を描く。読めなければ灰色の枠を描いて、そのエラーを返す。
pub fn draw_photo(painter: &mut dyn Painter, placed: &Placed, settings: &PrintSettings, step: Step) -> Result<Option<FileIssue>> {
    let photo = &placed.photo;
    let message = format!("読み込めません：{}", photo.name());
    if !photo.ok() {
        painter.placeholder(&placed.slot.photo, &message);
        return Ok(Some(photo.issue.clone().unwrap_or_else(|| record_failure(LOGGER, &photo.path, "印刷", &PcError::value("写真を読み込めません")))));
    }
    let image = match painter.load(placed, settings, step) {
        Ok(image) => image,
        Err(e) if e.is_cancelled() => return Err(e), // 中止は、写真のエラーではない
        Err(e) => {
            painter.placeholder(&placed.slot.photo, &message);
            return Ok(Some(record_failure(LOGGER, &photo.path, "印刷", &e)));
        }
    };
    step(0.9, "プリンターへ送っています")?;
    painter.image(&image, &placed.drawn)?; // 描く先の失敗は、そのまま上へ
    Ok(None)
}

/// 印刷する大きさで写真を読み込み、選ばれていれば文字をくっきりさせる加工をする。
///
/// step(割合, 説明) で 1 枚の中の進み具合を知らせる（読み込み 0〜4 割、加工 4〜9 割）。
pub fn load_for_print(placed: &Placed, settings: &PrintSettings, dpi: (i64, i64), step: Step) -> Result<Raster> {
    let photo = &placed.photo;
    let info = photo.info.as_ref().ok_or_else(|| PcError::value("写真を読み込めません"))?;
    step(0.0, "読み込んでいます")?;
    let (_, _, w, h) = lay::to_device(&placed.drawn, dpi, (0, 0));
    let size = lay::decode_size(photo.size(), (w, h), (placed.drawn.w, placed.drawn.h), &settings.fit, placed.rotate, lay::MAX_PRINT_DPI,
        en::needs_upscale(&settings.enhance));
    let image = converter::load_fitted(info, (size.0 as usize, size.1 as usize), &settings.fit, placed.rotate)?;
    if settings.enhance == en::NONE {
        return Ok(image);
    }
    let mode = en::mode_name(&settings.enhance).unwrap_or("");
    let working = format!("「{mode}・強さ{}」の加工をしています", en::clamp_level(settings.enhance_level));
    step(0.4, &working)?;
    let (sw, sh) = if placed.rotate { (photo.size().1, photo.size().0) } else { photo.size() };
    // 元の写真から何倍に拡大したか（滑らかに用）
    let ratio = |a: i64, b: i64| a as f64 / b.max(1) as f64;
    let scale = ratio(size.0, sw).max(ratio(size.1, sh));
    let mut report = |done: usize, total: usize| step(0.4 + 0.5 * done as f64 / total as f64, &working);
    let options = en::Options { strength: settings.enhance_level, scale, progress: Some(&mut report), ..Default::default() };
    en::enhance(&image, &settings.enhance, options)
}

type DotRect = (i64, i64, i64, i64);

/// 確認用：ページを画像（BGRA）に描く。文字は描かず、何を書いたかを記録する。
pub struct RasterPainter {
    pub dpi: (i64, i64),
    pub width: usize,
    pub height: usize,
    pub data: Vec<u8>,
    pub texts: Vec<(String, DotRect)>,
    pub placeholders: Vec<String>,
    /// (描いた範囲, 読み込んだ大きさ)
    pub images: Vec<(DotRect, (usize, usize))>,
}

impl RasterPainter {
    pub fn new(page_mm: (f64, f64), dpi: i64) -> Self {
        let dots = |mm: f64| py::round(mm / 25.4 * dpi as f64).max(1) as usize;
        let (width, height) = (dots(page_mm.0), dots(page_mm.1));
        RasterPainter { dpi: (dpi, dpi), width, height, data: vec![0xff; width * height * 4], texts: vec![], placeholders: vec![], images: vec![] }
    }

    /// 紙の中に入る分だけ、1 行ずつ row(行, 左から何点目) → 画素 で埋める
    fn put(&mut self, (x, y, w, h): DotRect, pixel: impl Fn(usize, usize) -> [u8; 4]) {
        let (x0, x1) = (x.max(0), (x + w).min(self.width as i64));
        for yy in y.max(0)..(y + h).min(self.height as i64) {
            for xx in x0..x1 {
                let at = (yy as usize * self.width + xx as usize) * 4;
                self.data[at..at + 4].copy_from_slice(&pixel((yy - y) as usize, (xx - x) as usize));
            }
        }
    }

    pub fn raster(&self) -> Result<Raster> { Raster::new(self.width, self.height, self.data.clone()) }
}

impl Painter for RasterPainter {
    fn dpi(&self) -> (i64, i64) { self.dpi }

    fn image(&mut self, raster: &Raster, rect: &Rect) -> Result<()> {
        let at = lay::to_device(rect, self.dpi, (0, 0));
        let (w, h) = (at.2 as usize, at.3 as usize);
        self.images.push((at, (raster.width, raster.height)));
        let resized;
        let src = if (raster.width, raster.height) == (w, h) { raster } else { // プリンターが拡大・縮小するのと同じ
            resized = rs::resize(raster, w, h)?;
            &resized
        };
        self.put(at, |row, col| src.data[(row * w + col) * 4..][..4].try_into().unwrap());
        Ok(())
    }

    fn text(&mut self, text: &str, rect: &Rect, _height_mm: f64, _align: Align, _bold: bool) {
        self.texts.push((text.into(), lay::to_device(rect, self.dpi, (0, 0))));
    }

    fn placeholder(&mut self, rect: &Rect, message: &str) {
        self.put(lay::to_device(rect, self.dpi, (0, 0)), |_, _| [0xe6, 0xe6, 0xe6, 0xff]);
        self.placeholders.push(message.into());
    }
}
