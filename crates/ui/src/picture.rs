//! 画面に出す画像（プレビュー・縮小画像・加工の見本）を、img に渡せる文字（data:）にする。写真は読むだけ。

use std::path::Path;
use std::sync::Arc;

use pc_imaging::raster::Raster;
use pc_imaging::thumbnail::{load_preview, shrink_factor, subsample, PreviewImage};
use serde_json::{json, Value};

use crate::{App, Args, Win};

/// 縮小画像 1 枚の大きさ
const THUMB: usize = 118;

fn base64(data: &[u8]) -> String {
    const T: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(data.len().div_ceil(3) * 4);
    for c in data.chunks(3) {
        let n = (c[0] as u32) << 16 | (*c.get(1).unwrap_or(&0) as u32) << 8 | *c.get(2).unwrap_or(&0) as u32;
        for i in 0..4 { out.push(if i <= c.len() { T[(n >> (18 - 6 * i) & 63) as usize] as char } else { '=' }); }
    }
    out
}

/// 縮めずに渡す（BMP。画素は 1 つも変わらない）
fn bmp(width: usize, height: usize, bgr: impl Fn(usize, usize) -> [u8; 3]) -> String {
    let stride = (width * 3).div_ceil(4) * 4;
    let size = 54 + stride * height;
    let mut d = Vec::with_capacity(size);
    d.extend(b"BM");
    for v in [size as u32, 0, 54, 40, width as u32, height as u32, 1 | 24 << 16, 0, 0, 0, 0, 0, 0] { d.extend(v.to_le_bytes()); }
    for y in (0..height).rev() {
        for x in 0..width { d.extend(bgr(x, y)); }
        d.resize(d.len() + stride - width * 3, 0);
    }
    format!("data:image/bmp;base64,{}", base64(&d))
}

/// 透明な所は、画面の下地（白）に重ねる
pub fn raster_url(r: &Raster) -> String {
    let blend = !r.data.chunks_exact(4).all(|p| p[3] == 255) && !r.data.chunks_exact(4).all(|p| p[3] == 0);
    bmp(r.width, r.height, |x, y| {
        let p = &r.data[(y * r.width + x) * 4..][..4];
        let white = if blend { 255 - p[3] } else { 0 };
        [p[0], p[1], p[2]].map(|v| v.saturating_add(white))
    })
}

fn url(image: PreviewImage, size: usize) -> Option<String> {
    match image {
        PreviewImage::Ppm(d) => {
            let head = d.iter().position(|b| *b == b'\n')?;
            let mut n = std::str::from_utf8(&d[..head]).ok()?.split(' ').skip(1).map(|x| x.parse::<usize>());
            let (w, h) = (n.next()?.ok()?, n.next()?.ok()?);
            let (w, h, rgb) = subsample(&d[head + 1..], w, shrink_factor(w, h, size));
            Some(bmp(w, h, |x, y| { let p = &rgb[(y * w + x) * 3..][..3]; [p[2], p[1], p[0]] }))
        }
        PreviewImage::Png(p) => Some(format!("data:image/png;base64,{}", base64(&std::fs::read(p).ok()?))),
    }
}

/// 一覧で選んだ写真のプレビュー。続けて別の写真が選ばれたら null
pub fn preview(app: &App, win: &Arc<Win>, a: &Args) -> Value {
    let current = app.latest(&format!("{}/{}", win.label, a.str("id")));
    let size = a.i64("size").clamp(16, 1000) as usize;
    let r = load_preview(&a.path("path"), size);
    if !current() { return Value::Null; }
    match r {
        Ok(i) => url(i, size).map(|u| json!({"url": u})).unwrap_or_else(|| json!({"message": "プレビューできません（画像を読み取れません）。"})),
        Err(m) => json!({"message": m}),
    }
}

pub fn thumb(path: &Path) -> Value { json!(load_preview(path, THUMB).ok().and_then(|i| url(i, THUMB))) }

#[cfg(test)]
mod tests {
    #[test]
    fn base64_matches_known_values() {
        for (a, b) in [("", ""), ("f", "Zg=="), ("fo", "Zm8="), ("foo", "Zm9v"), ("foob", "Zm9vYg==")] { assert_eq!(super::base64(a.as_bytes()), b); }
    }
    #[test]
    fn bmp_rows_are_padded_to_four_bytes() {
        let u = super::bmp(3, 2, |_, _| [1, 2, 3]);
        assert_eq!(u.len(), "data:image/bmp;base64,".len() + (54usize + 12 * 2).div_ceil(3) * 4);
    }
}
