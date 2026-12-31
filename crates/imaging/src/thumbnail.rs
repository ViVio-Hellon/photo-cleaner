//! 写真のプレビュー用の縮小画像づくり（画面の部品から独立させ、テストできるようにしている）。
//!
//! Windows では、エクスプローラーのサムネイルと同じ仕組み（IShellItemImageFactory）に
//! 縮小画像を作ってもらい、画素データ（PPM）に変換して表示する。エクスプローラーで
//! サムネイルが出る写真なら表示できる（HEIC は「HEIF 画像拡張機能」が必要な場合がある）。
//!
//! 写真ファイルは読むだけで、書き換えない。
//! Windows 以外（開発環境など）では、PNG だけを表示する。

use std::path::{Path, PathBuf};

use pc_base::py;

/// 表示する大きさ（長い辺のピクセル数）
pub const PREVIEW_SIZE: usize = 320;

#[derive(Debug, Clone, PartialEq)]
pub enum PreviewImage {
    /// 画素データ
    Ppm(Vec<u8>),
    /// PNG ファイルをそのまま表示する
    Png(PathBuf),
}

/// Windows の 32 ビット画素（青・緑・赤・透明度の順）を PPM に変換する。
///
/// 透明な部分は白の背景に重ねる。透明度がすべて 0 の画像は、
/// 透明度を持たない（不透明な）画像として扱う（Windows のサムネイルでよくある形）。
pub fn bgra_to_ppm(buf: &[u8], width: usize, height: usize) -> Vec<u8> {
    let pixels = || buf.chunks_exact(4).take(width * height);
    let blend = !pixels().all(|p| p[3] == 255) && !pixels().all(|p| p[3] == 0);
    let mut out = format!("P6 {width} {height} 255\n").into_bytes();
    out.extend(pixels().flat_map(|p| {
        let white = if blend { 255 - p[3] } else { 0 }; // 透明度付き（あらかじめ掛け算済み）の画素を白背景に重ねる
        [p[2], p[1], p[0]].map(|v| v.saturating_add(white))
    }));
    out
}

/// size に収まる、整数分の 1 の縮小の倍率。
pub fn shrink_factor(width: usize, height: usize, size: usize) -> usize { width.max(height).div_ceil(size).max(1) }

/// 縦横 factor 画素ごとに 1 画素を取る（画面の部品の縮小と同じ）。rgb は 1 画素 3 バイト。戻り値は（幅, 高さ, 画素）
pub fn subsample(rgb: &[u8], width: usize, factor: usize) -> (usize, usize, Vec<u8>) {
    let rows: Vec<&[u8]> = rgb.chunks_exact((width * 3).max(1)).step_by(factor).collect();
    let data = rows.iter().flat_map(|r| r.chunks_exact(3).step_by(factor).flatten().copied()).collect();
    (width.div_ceil(factor), rows.len(), data)
}

/// プレビュー用の画像を作る。作れないときは理由。
pub fn load_preview(path: &Path, size: usize) -> Result<PreviewImage, String> {
    let suffix = py::suffix(path).to_lowercase();
    #[cfg(windows)]
    {
        match windows_thumbnail(path, size) {
            Ok(ppm) => return Ok(PreviewImage::Ppm(ppm)),
            Err(e) => pc_base::plog!(pc_base::log::Level::Info, "gui.thumbnail", "プレビューを作れませんでした: {} ({})", path.display(), e),
        }
        Err(if matches!(suffix.as_str(), ".heic" | ".heif") {
            "プレビューできません。HEIC を表示するには、Microsoft Store の「HEIF 画像拡張機能」が必要な場合があります。"
        } else {
            "プレビューできません（画像が壊れている可能性があります）。"
        }.into())
    }
    #[cfg(not(windows))]
    {
        let _ = size;
        if suffix == ".png" {
            return Ok(PreviewImage::Png(path.into()));
        }
        Err("この環境では JPEG・HEIC のプレビューはできません（Windows で表示できます）。".into())
    }
}

/// エクスプローラーと同じサムネイル。画像を作れないときに、アイコンで代用しない。
#[cfg(windows)]
fn windows_thumbnail(path: &Path, size: usize) -> Result<Vec<u8>, String> {
    use windows::core::HSTRING;
    use windows::Win32::Foundation::SIZE;
    use windows::Win32::Graphics::Gdi::*;
    use windows::Win32::System::Com::{CoInitializeEx, COINIT_APARTMENTTHREADED};
    use windows::Win32::UI::Shell::{IShellItemImageFactory, SHCreateItemFromParsingName, SIIGBF_THUMBNAILONLY};

    // Path.resolve()：つながったドライブも、たどれる形にする。長いパスの印（\\?\）は、シェルが読めないので外す
    let full = std::fs::canonicalize(path).unwrap_or_else(|_| py::abspath(path));
    let full = py::disp(&full);
    let full = match full.strip_prefix(r"\\?\UNC\") {
        Some(rest) => format!(r"\\{rest}"),
        None => full.strip_prefix(r"\\?\").unwrap_or(&full).to_string(),
    };
    let failed = |what: &'static str| move |e: windows::core::Error| format!("{what} 0x{:08X}", e.code().0);
    unsafe {
        let _ = CoInitializeEx(None, COINIT_APARTMENTTHREADED); // このスレッドで COM を使う（STA）
        let factory: IShellItemImageFactory =
            SHCreateItemFromParsingName(&HSTRING::from(full), None).map_err(failed("SHCreateItemFromParsingName"))?;
        let bitmap = factory.GetImage(SIZE { cx: size as i32, cy: size as i32 }, SIIGBF_THUMBNAILONLY).map_err(failed("GetImage"))?;
        drop(factory);
        let ppm = (|| {
            let mut bmp = BITMAP::default();
            if GetObjectW(bitmap.into(), size_of::<BITMAP>() as i32, Some(&mut bmp as *mut _ as *mut _)) == 0 {
                return Err("GetObject".to_string());
            }
            let (width, height) = (bmp.bmWidth, bmp.bmHeight.abs());
            let mut info = BITMAPINFO::default();
            info.bmiHeader.biSize = size_of::<BITMAPINFOHEADER>() as u32;
            info.bmiHeader.biWidth = width;
            info.bmiHeader.biHeight = -height; // 上から下の順で受け取る
            info.bmiHeader.biPlanes = 1;
            info.bmiHeader.biBitCount = 32;
            let mut pixels = vec![0u8; width as usize * height as usize * 4];
            let hdc = GetDC(None);
            let lines = GetDIBits(hdc, bitmap, 0, height as u32, Some(pixels.as_mut_ptr() as *mut _), &mut info, DIB_RGB_COLORS);
            ReleaseDC(None, hdc);
            if lines != height {
                return Err("GetDIBits".to_string());
            }
            Ok(bgra_to_ppm(&pixels, width as usize, height as usize))
        })();
        let _ = DeleteObject(bitmap.into());
        ppm
    }
}
