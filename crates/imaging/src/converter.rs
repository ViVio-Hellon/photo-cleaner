//! 画像 1 枚の形式変換・サイズ変更（JPG / JPEG / GIF / PNG / WebP へ）。
//!
//! 流れ:
//!   1. 元の画像を調べる（形式・大きさ・向き）
//!   2. 読み込みながら、向きを直す → 切り抜く → 拡大縮小する
//!      （Windows では Windows の画像機能、それ以外では自前で行う）
//!   3. 余白を付ける（比率を合わせる方法で「余白」を選んだとき）
//!   4. 書き出す（JPEG・PNG・GIF は Windows の機能、WebP は自前の書き出し）
//!   5. 書き出したファイルの形式と大きさを確かめてから保存する
//!
//! 元の画像は読むだけで、書き換えない。同じ名前のファイルがあれば番号を付け、上書きしない。
//! 変換後の画像には EXIF（撮影日時・GPS など）を入れない。

use std::path::{Path, PathBuf};
use std::time::Instant;

use pc_base::errors::Kind;
use pc_base::file_utils::{epoch, read_bytes, read_head, unique_path, write_new_file};
use pc_base::log::Level;
use pc_base::{plog_event, py, PcError, Result};
use pc_photo::formats::{base::BytesSource, jpeg};
use pc_photo::metadata_cleaner::inspect_file;
use serde_json::json;

use crate::geometry::{self, Plan, Size};
use crate::raster::{self as rs, Raster, Step};
use crate::{gif_codec, png_codec, webp_codec, wic};

const LOGGER: &str = "core.imaging.converter";

/// 変換後の形式（選ぶときの名前, 画面の表示名, 中身の形式, 拡張子）
pub const OUTPUT_FORMATS: [(&str, &str, &str, &str); 5] = [
    ("jpg", "JPG", "jpeg", ".jpg"),
    ("jpeg", "JPEG", "jpeg", ".jpeg"),
    ("gif", "GIF", "gif", ".gif"),
    ("png", "PNG", "png", ".png"),
    ("webp", "WebP（可逆）", "webp", ".webp"),
];
pub const INPUT_EXTENSIONS: [&str; 10] = [".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif", ".bmp", ".tif", ".tiff"];

/// （段階 "decode"・"encode", 済んだ数, 全体, 説明）
pub type Progress<'a> = &'a mut dyn FnMut(&str, usize, usize, &str);

#[derive(Debug, Clone)]
pub struct SourceInfo {
    pub path: PathBuf,
    /// jpeg / png / gif / webp / heif / bmp / tiff
    pub format: &'static str,
    /// 向きを直した後の大きさ（見た目どおり）
    pub width: usize,
    pub height: usize,
    /// EXIF の向き（1〜8）。HEIF は irot から換算
    pub orientation: u32,
    /// ファイルに記録された（向きを直す前の）大きさ
    pub stored_size: Size,
    /// HEIF の irot
    pub rotation: u32,
    pub file_size: u64,
    /// 撮影日時（EXIF。無ければ None）
    pub taken: Option<String>,
}

impl SourceInfo {
    pub fn format_name(&self) -> &'static str {
        match self.format { "jpeg" => "JPEG", "png" => "PNG", "gif" => "GIF", "webp" => "WebP", "heif" => "HEIC/HEIF", "bmp" => "BMP", "tiff" => "TIFF", f => f }
    }
}

#[derive(Debug, Clone)]
pub struct ResizeSpec { pub width: i64, pub height: i64, pub fit: String }

#[derive(Debug, Clone)]
pub struct ConvertRequest {
    pub source: PathBuf,
    /// OUTPUT_FORMATS の名前
    pub target: String,
    /// 省略時は元の画像と同じフォルダ
    pub output_dir: Option<PathBuf>,
    /// JPEG の画質（1〜100。ふつうは 90）
    pub quality: i64,
    pub resize: Option<ResizeSpec>,
}

#[derive(Debug, Clone)]
pub struct ConvertResult {
    pub source: PathBuf,
    pub output: PathBuf,
    pub width: usize,
    pub height: usize,
    pub size_bytes: usize,
    pub engine: &'static str,
    pub seconds: f64,
    pub notes: Vec<String>,
}

// ---------------------------------------------------------------- 元の画像を調べる

pub fn detect(head: &[u8]) -> Option<&'static str> {
    let at = |i: usize, s: &[u8]| head.get(i..i + s.len()) == Some(s);
    if at(0, b"\xff\xd8\xff") { Some("jpeg") }
    else if at(0, png_codec::SIGNATURE) { Some("png") }
    else if at(0, b"GIF87a") || at(0, b"GIF89a") { Some("gif") }
    else if at(0, b"RIFF") && at(8, b"WEBP") { Some("webp") }
    else if at(4, b"ftyp") { Some("heif") }
    else if at(0, b"BM") { Some("bmp") }
    else if at(0, b"II*\x00") || at(0, b"MM\x00*") { Some("tiff") }
    else { None }
}

pub fn probe(path: &Path) -> Result<SourceInfo> {
    let head = read_head(path, 64)?;
    let file_size = std::fs::metadata(path).map_err(|e| PcError::os(&e, path))?.len();
    let format = detect(&head).ok_or_else(|| png_codec::decode_error("画像の形式を判別できません（JPG / PNG / GIF / WebP / HEIC / BMP / TIFF に対応）"))?;
    let (mut orientation, mut rotation, mut stored, mut taken) = (1, 0, (0, 0), None);
    match format {
        "jpeg" | "png" | "heif" => {
            let info = inspect_file(path)?;
            stored = (info.width.unwrap_or(0) as usize, info.height.unwrap_or(0) as usize);
            taken = info.taken;
            if format == "heif" {
                rotation = info.rotation as u32;
                // HEIF の irot（反時計回り）を、EXIF の向きの番号に換算する
                orientation = match rotation { 1 => 8, 2 => 3, 3 => 6, _ => 1 };
            } else {
                orientation = info.orientation.map_or(1, |o| o as u32).max(1);
            }
        }
        "gif" => stored = gif_codec::read_size(&head)?.unwrap_or((0, 0)),
        "webp" => stored = webp_codec::read_size(&head).unwrap_or((0, 0)),
        "bmp" if head.len() >= 26 => {
            let side = |i: usize| i32::from_le_bytes([head[i], head[i + 1], head[i + 2], head[i + 3]]).unsigned_abs() as usize;
            stored = (side(18), side(22));
        }
        _ => {}
    }
    let unknown = |s: Size| s.0 == 0 || s.1 == 0;
    if unknown(stored) && wic::is_available() {
        stored = wic::decode_size(path)?;
    }
    if unknown(stored) {
        return Err(PcError::new(Kind::CodecUnavailable, format!("この環境では {} の大きさを読み取れません", format.to_uppercase())));
    }
    let (width, height) = rs::oriented_size(stored.0, stored.1, orientation);
    Ok(SourceInfo { path: path.into(), format, width, height, orientation, stored_size: stored, rotation, file_size, taken })
}

// ---------------------------------------------------------------- 変換

/// `Path.resolve()`（たどれないときは、そのままの絶対パス）で比べる鍵
fn resolved(p: &Path) -> String { py::path_key(&std::fs::canonicalize(p).unwrap_or_else(|_| p.into())) }

pub fn output_path(request: &ConvertRequest, ext: &str, size: Size) -> PathBuf {
    let folder = request.output_dir.clone().unwrap_or_else(|| request.source.parent().unwrap_or(Path::new("")).into());
    let mut stem = py::stem(&request.source);
    if request.resize.is_some() {
        stem += &format!("_{}x{}", size.0, size.1);
    }
    let mut target = folder.join(format!("{stem}{ext}"));
    if resolved(&target) == resolved(&request.source) {
        target = folder.join(format!("{stem}_変換{ext}"));
    }
    unique_path(&target)
}

fn decode_with_wic(info: &SourceInfo, plan: &Plan, notes: &mut Vec<String>, extra: &[Step]) -> Result<Raster> {
    let mut steps = rs::orientation_steps(info.orientation);
    if info.format == "heif" && matches!(info.rotation, 1 | 3) {
        // Windows の HEIF 読み込みが回転を済ませているか、大きさで見分ける
        if wic::decode_size(&info.path)? != info.stored_size {
            steps = &[];
            notes.push("HEIC の回転は Windows の読み込みで反映済み".into());
        }
    } else if info.format == "heif" && info.rotation == 2 {
        steps = &[]; // 180 度は大きさで見分けられないため、Windows の読み込みに任せる
        notes.push("HEIC の 180 度回転は Windows の読み込みに任せました（向きが違う場合はログを添えて相談してください）".into());
    }
    wic::decode(&info.path, &[steps, extra].concat(), Some(plan.crop), Some(plan.scaled))
}

fn decode_pure(info: &SourceInfo, plan: &Plan, extra: &[Step]) -> Result<Raster> {
    let data = read_bytes(&info.path)?;
    let image = match info.format {
        "png" => png_codec::decode_png(&data)?,
        "gif" => gif_codec::decode_gif(&data)?,
        _ => return Err(PcError::new(Kind::CodecUnavailable, format!("この環境では {} を読み込めません（Windows では読み込めます）", info.format_name()))),
    };
    let mut image = extra.iter().fold(rs::apply_orientation(image, info.orientation), |r, s| rs::apply_step(&r, *s));
    if plan.needs_crop() {
        let (x, y, w, h) = plan.crop;
        image = rs::crop(&image, x, y, w, h)?;
    }
    if plan.needs_scale() {
        image = rs::resize(&image, plan.scaled.0, plan.scaled.1)?;
    }
    Ok(image)
}

fn encode(image: &Raster, kind: &str, quality: i64, progress: &mut Option<Progress>) -> Result<(Vec<u8>, &'static str)> {
    if kind == "webp" {
        let mut report = |done: usize, total: usize| {
            if let Some(f) = progress.as_mut() {
                f("encode", done, total, "WebP に書き出しています");
            }
        };
        return Ok((webp_codec::encode_webp(image, Some(&mut report))?, "標準ライブラリ（WebP 可逆）"));
    }
    if wic::is_available() {
        return Ok((wic::encode(image, kind, quality)?, "Windows の画像機能"));
    }
    match kind {
        "png" => Ok((png_codec::encode_png(image)?, "標準ライブラリ")),
        "gif" => Ok((gif_codec::encode_gif(image), "標準ライブラリ（決まった 252 色）")),
        _ => Err(PcError::new(Kind::CodecUnavailable, "この環境では JPEG に書き出せません（Windows では書き出せます）")),
    }
}

/// 書き出したファイルの形式と大きさを、ファイルの先頭から確かめる。
pub fn read_output_size(kind: &str, data: &[u8]) -> Result<Option<Size>> {
    match kind {
        "png" => png_codec::read_size(data),
        "gif" => gif_codec::read_size(data),
        "webp" => Ok(webp_codec::read_size(data)),
        "jpeg" => Ok(jpeg::parse(&BytesSource(data)).ok().and_then(|l| Some((l.width.filter(|w| *w > 0)? as usize, l.height? as usize)))),
        _ => Ok(None),
    }
}

pub fn convert(request: &ConvertRequest, mut progress: Option<Progress>) -> Result<ConvertResult> {
    let started = Instant::now();
    let conversion = |m: String| PcError::new(Kind::Conversion, m);
    let &(_, label, kind, ext) = OUTPUT_FORMATS.iter().find(|f| f.0 == request.target)
        .ok_or_else(|| conversion(format!("変換後の形式が不正です: {}", request.target)))?;
    let info = probe(&request.source)?;
    let target = request.resize.as_ref().map(|r| (r.width, r.height));
    let plan = geometry::plan((info.width, info.height), target, request.resize.as_ref().map_or(geometry::FIT_CROP, |r| &r.fit))?;
    plog_event!(Level::Info, LOGGER, json!({"type": "convert_start", "source": py::disp(&request.source), "format": info.format,
        "size": [info.width, info.height], "stored_size": info.stored_size, "orientation": info.orientation, "rotation": info.rotation,
        "target": request.target, "quality": request.quality,
        "plan": {"crop": plan.crop, "scaled": plan.scaled, "canvas": plan.canvas, "offset": plan.offset, "source": plan.source}}),
        "変換開始: {}（{} {}×{}・向き {}）→ {} {}×{}", request.source.display(), info.format_name(), info.width, info.height,
        info.orientation, label, plan.canvas.0, plan.canvas.1);
    let mut notes = Vec::new();
    if let Some(f) = progress.as_mut() {
        f("decode", 0, 1, &format!("{} を読み込んでいます", py::name(&request.source)));
    }
    let mut image = if wic::is_available() { decode_with_wic(&info, &plan, &mut notes, &[])? } else { decode_pure(&info, &plan, &[])? };
    if (image.width, image.height) != plan.scaled {
        return Err(conversion(format!("読み込んだ画像の大きさが想定と違います（{}×{}）", image.width, image.height)));
    }
    if plan.needs_pad() {
        image = rs::pad(&image, plan.canvas.0, plan.canvas.1, plan.offset.0, plan.offset.1)?;
    }
    if matches!(kind, "jpeg" | "gif") && !image.is_opaque() {
        image = rs::flatten(image);
        notes.push("透明な部分は白にしました".into());
    }
    if let Some(f) = progress.as_mut() {
        f("encode", 0, 1, &format!("{label} に書き出しています"));
    }
    let (data, engine) = encode(&image, kind, request.quality, &mut progress)?;
    let size = read_output_size(kind, &data)?;
    if size != Some((image.width, image.height)) {
        let size = size.map_or("None".into(), |s| format!("({}, {})", s.0, s.1));
        return Err(conversion(format!("書き出した画像を確認できません（形式または大きさが違います: {size}）")));
    }
    let dest = output_path(request, ext, plan.canvas);
    let folder = dest.parent().unwrap_or(Path::new(""));
    std::fs::create_dir_all(folder).map_err(|e| PcError::os(&e, folder))?;
    let st = std::fs::metadata(&request.source).map_err(|e| PcError::os(&e, &request.source))?;
    let time = |t: std::io::Result<std::time::SystemTime>| t.map(epoch).map_err(|e| PcError::os(&e, &request.source));
    write_new_file(&dest, &data, None, Some((time(st.accessed())?, time(st.modified())?)))?;
    let result = ConvertResult { source: request.source.clone(), output: dest, width: image.width, height: image.height,
        size_bytes: data.len(), engine, seconds: started.elapsed().as_secs_f64(), notes };
    plog_event!(Level::Info, LOGGER, json!({"type": "convert_end", "output": py::disp(&result.output), "size": [image.width, image.height],
        "bytes": data.len(), "engine": engine, "notes": result.notes}),
        "変換終了: {}（{}×{}・{} バイト・{}・{:.1} 秒）", result.output.display(), image.width, image.height, data.len(), engine, result.seconds);
    Ok(result)
}

// ---------------------------------------------------------------- 枠に合わせて読み込む（印刷・プレビュー用）

/// 写真を size（幅, 高さ）の枠に合わせた大きさで読み込む。
///
/// fit=FIT_PAD  … 写真全体が枠に収まる大きさ（枠より小さくなる側がある）
/// fit=FIT_CROP … 枠いっぱい（はみ出す部分は中央を残して切る）
/// rotate=true  … 時計回りに 90 度回してから合わせる（横長の写真を縦長の枠に入れるときなど）
pub fn load_fitted(info: &SourceInfo, size: Size, fit: &str, rotate: bool) -> Result<Raster> {
    let source = if rotate { (info.height, info.width) } else { (info.width, info.height) };
    let mut p = geometry::plan(source, Some((size.0.max(1) as i64, size.1.max(1) as i64)), fit)?;
    if fit == geometry::FIT_PAD { // 余白は付けない（紙の白がそのまま余白になる）
        p.canvas = p.scaled;
        p.offset = (0, 0);
    }
    let extra: &[Step] = if rotate { &[Step::Rot90] } else { &[] };
    let image = if wic::is_available() { decode_with_wic(info, &p, &mut Vec::new(), extra)? } else { decode_pure(info, &p, extra)? };
    Ok(rs::flatten(image))
}
