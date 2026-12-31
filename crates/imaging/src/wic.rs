//! Windows の画像機能（WIC：Windows Imaging Component）。
//!
//! 読み込み：JPEG・PNG・GIF・BMP・TIFF・HEIC（HEIF 画像拡張機能が必要）・WebP（WebP 画像拡張機能が必要）
//! 書き出し：JPEG・PNG・GIF
//! 拡大縮小・回転・切り抜きも、Windows の高画質な処理で行う。
//!
//! 呼び出しに失敗したときは HRESULT（Windows のエラー番号）をそのままログに残し、
//! 分かるものは日本語の説明に置き換える。
//! 呼ぶ関数・引数・順は前の版（ctypes）と同じ（出力をバイトまで同じにするため）。

use std::sync::atomic::{AtomicBool, Ordering};

/// 試験用：Windows でも、自前の読み書きを使う
#[doc(hidden)]
pub static DISABLED: AtomicBool = AtomicBool::new(false);

pub fn is_available() -> bool { cfg!(windows) && !DISABLED.load(Ordering::Relaxed) }

#[cfg(windows)]
pub use imp::{decode, decode_size, encode};
#[cfg(not(windows))]
pub use missing::{decode, decode_size, encode};

/// Windows 以外では呼ばれない（is_available を先に見る）
#[cfg(not(windows))]
mod missing {
    use crate::{geometry::Size, raster::Step, Raster};
    use pc_base::{errors::Kind, PcError, Result};
    use std::path::Path;

    fn none<T>() -> Result<T> { Err(PcError::new(Kind::CodecUnavailable, "この環境では Windows の画像機能を使えません")) }
    pub fn decode_size(_: &Path) -> Result<Size> { none() }
    pub fn decode(_: &Path, _: &[Step], _: Option<(usize, usize, usize, usize)>, _: Option<Size>) -> Result<Raster> { none() }
    pub fn encode(_: &Raster, _: &str, _: i64) -> Result<Vec<u8>> { none() }
}

#[cfg(windows)]
mod imp {
    use std::path::Path;

    use pc_base::errors::Kind;
    use pc_base::{py, PcError, Result};
    use windows::core::{Interface, GUID, HRESULT, HSTRING, PWSTR};
    use windows::Win32::Foundation::{GENERIC_READ, HGLOBAL};
    use windows::Win32::Graphics::Imaging::*;
    use windows::Win32::System::Com::StructuredStorage::{CreateStreamOnHGlobal, GetHGlobalFromStream, IPropertyBag2, PROPBAG2};
    use windows::Win32::System::Com::{CoCreateInstance, CoInitializeEx, CoUninitialize, IStream, CLSCTX_INPROC_SERVER, COINIT_APARTMENTTHREADED, STREAM_SEEK_END};
    use windows::Win32::System::Memory::{GlobalLock, GlobalUnlock};
    use windows::Win32::System::Variant::{VARIANT, VT_R4};

    use crate::geometry::Size;
    use crate::raster::{check_size, to_bgr, Raster, Step};

    const CODEC_MISSING: [u32; 3] = [0x88982F50, 0x88982F07, 0xC00D5212];

    /// よくある HRESULT の説明（ログには番号も残す）
    fn text(hresult: u32) -> &'static str {
        match hresult {
            0x88982F50 => "この形式を扱う Windows の機能（コーデック）が見つかりません",
            0x88982F07 => "画像の形式を判別できません（対応する機能が入っていない可能性）",
            0x88982F60 => "画像のヘッダーが壊れています",
            0x88982F61 => "画像のデータが壊れています",
            0x88982F81 => "画像のデータが途中で終わっています",
            0x88982F04 => "この操作には対応していません",
            0x88982F0C => "パレットがありません",
            0x8007000E => "メモリが足りません",
            0x80070002 => "ファイルが見つかりません",
            0x80070005 => "アクセスが拒否されました",
            0x80070020 => "ファイルが他のアプリで使用中です",
            0xC00D5212 => "動画の機能（HEVC ビデオ拡張機能）が見つかりません",
            _ => "Windows の画像機能でエラーが起きました",
        }
    }

    #[track_caller]
    fn wic_error(action: &str, code: HRESULT) -> PcError {
        let hr = code.0 as u32;
        PcError::new(Kind::Wic, format!("{}（{action}・HRESULT 0x{hr:08X}）", text(hr)))
    }

    /// （どの呼び出しか, HRESULT）
    type Failure = (&'static str, HRESULT);

    /// 読み込みの失敗：機能が無いのか、画像が悪いのかを分ける
    #[track_caller]
    fn decode_failure((action, code): Failure) -> PcError {
        let kind = if CODEC_MISSING.contains(&(code.0 as u32)) { Kind::CodecUnavailable } else { Kind::ImageDecode };
        let cause = wic_error(action, code);
        PcError::new(kind, cause.message.clone()).from(cause)
    }

    trait Named<T> {
        /// 失敗したら、どの呼び出しだったかを添える
        fn named(self, action: &str) -> Result<T>;
    }
    impl<T> Named<T> for windows::core::Result<T> {
        #[track_caller]
        fn named(self, action: &str) -> Result<T> {
            match self { Ok(v) => Ok(v), Err(e) => Err(wic_error(action, e.code())) }
        }
    }

    /// COM の準備と後片付け（S_OK / S_FALSE のときだけ後で CoUninitialize する）
    struct Com(bool);
    impl Drop for Com {
        fn drop(&mut self) {
            if self.0 {
                unsafe { CoUninitialize() };
            }
        }
    }

    /// factory を先に解放してから、COM を片付ける（欄の順）
    struct Session { factory: IWICImagingFactory, _com: Com }

    impl Session {
        fn new() -> Result<Session> {
            unsafe {
                let com = Com(CoInitializeEx(None, COINIT_APARTMENTTHREADED).is_ok());
                let factory = CoCreateInstance(&CLSID_WICImagingFactory, None, CLSCTX_INPROC_SERVER).named("CoCreateInstance(WICImagingFactory)")?;
                Ok(Session { factory, _com: com })
            }
        }

        /// 失敗は WicError のまま返す（読み込みでは decode_failure で分ける）
        fn open_frame(&self, path: &Path) -> std::result::Result<IWICBitmapSource, Failure> {
            unsafe {
                let decoder = self.factory.CreateDecoderFromFilename(&HSTRING::from(path), None, GENERIC_READ, WICDecodeMetadataCacheOnDemand)
                    .map_err(|e| ("ImagingFactory.CreateDecoder", e.code()))?;
                let frame = decoder.GetFrame(0).map_err(|e| ("Decoder.GetFrame", e.code()))?;
                frame.cast().map_err(|e| ("FrameDecode.QueryInterface", e.code()))
            }
        }

        fn convert(&self, source: &IWICBitmapSource, format: &GUID, palette: Option<&IWICPalette>, dither: WICBitmapDitherType) -> Result<IWICBitmapSource> {
            unsafe {
                let c = self.factory.CreateFormatConverter().named("ImagingFactory.CreateFormatConverter")?;
                c.Initialize(source, format, dither, palette, 0.0, WICBitmapPaletteTypeCustom).named("FormatConverter.Initialize")?;
                c.cast().named("FormatConverter.QueryInterface")
            }
        }
    }

    fn source_size(source: &IWICBitmapSource) -> Result<Size> {
        let (mut w, mut h) = (0, 0);
        unsafe { source.GetSize(&mut w, &mut h) }.named("GetSize")?;
        Ok((w as usize, h as usize))
    }

    /// 画像の大きさだけを読む（向きの補正前）。
    pub fn decode_size(path: &Path) -> Result<Size> {
        let session = Session::new()?;
        let frame = session.open_frame(path).map_err(|(action, code)| wic_error(action, code))?;
        source_size(&frame)
    }

    /// 画像を読み込み、向きの補正 → 切り抜き → 拡大縮小 をして、BGRA の画素で返す。
    ///
    /// crop    … 向きを直した後の画像から使う範囲 (x, y, 幅, 高さ)
    /// scaled  … 拡大縮小後の大きさ
    pub fn decode(path: &Path, steps: &[Step], crop: Option<(usize, usize, usize, usize)>, scaled: Option<Size>) -> Result<Raster> {
        let session = Session::new()?;
        let f = &session.factory;
        unsafe {
            let mut source: IWICBitmapSource = session.open_frame(path).map_err(decode_failure)?;
            for step in steps {
                let rotator = f.CreateBitmapFlipRotator().named("ImagingFactory.CreateFlipRotator")?;
                let transform = match step {
                    Step::Rot90 => WICBitmapTransformRotate90,
                    Step::Rot180 => WICBitmapTransformRotate180,
                    Step::Rot270 => WICBitmapTransformRotate270,
                    Step::FlipH => WICBitmapTransformFlipHorizontal,
                    Step::FlipV => WICBitmapTransformFlipVertical,
                };
                rotator.Initialize(&source, transform).named("FlipRotator.Initialize")?;
                source = rotator.cast().named("FlipRotator.QueryInterface")?;
            }
            if let Some((x, y, w, h)) = crop {
                let (width, height) = source_size(&source)?;
                if (x, y, w, h) != (0, 0, width, height) {
                    let clipper = f.CreateBitmapClipper().named("ImagingFactory.CreateBitmapClipper")?;
                    let rect = WICRect { X: x as i32, Y: y as i32, Width: w as i32, Height: h as i32 };
                    clipper.Initialize(&source, &rect).named("BitmapClipper.Initialize")?;
                    source = clipper.cast().named("BitmapClipper.QueryInterface")?;
                }
            }
            if let Some((w, h)) = scaled {
                if (w, h) != source_size(&source)? {
                    // 透明度のある画像で縁が黒ずまないよう、透明度を掛けた形式で拡大縮小する
                    source = session.convert(&source, &GUID_WICPixelFormat32bppPBGRA, None, WICBitmapDitherTypeNone)?;
                    let new = || f.CreateBitmapScaler().named("ImagingFactory.CreateBitmapScaler");
                    let mut scaler = new()?;
                    if scaler.Initialize(&source, w as u32, h as u32, WICBitmapInterpolationModeHighQualityCubic).is_err() {
                        scaler = new()?; // 古い Windows では高画質バイキュービックが無い
                        scaler.Initialize(&source, w as u32, h as u32, WICBitmapInterpolationModeFant).named("BitmapScaler.Initialize")?;
                    }
                    source = scaler.cast().named("BitmapScaler.QueryInterface")?;
                }
            }
            source = session.convert(&source, &GUID_WICPixelFormat32bppBGRA, None, WICBitmapDitherTypeNone)?;
            let (width, height) = source_size(&source)?;
            check_size(width, height)?;
            let mut data = Vec::new();
            if data.try_reserve_exact(width * height * 4).is_err() {
                let (w, h) = (py::comma(width as i128), py::comma(height as i128));
                return Err(PcError::new(Kind::ImageTooLarge, format!("画像が大きすぎてメモリに読み込めません（{w} × {h}）")).from(PcError::new(Kind::Memory, "")));
            }
            data.resize(width * height * 4, 0);
            source.CopyPixels(std::ptr::null(), width as u32 * 4, &mut data).map_err(|e| decode_failure(("FormatConverter.CopyPixels", e.code())))?;
            Raster::new(width, height, data)
        }
    }

    // ---------------------------------------------------------------- 書き出し

    /// JPEG・PNG・GIF に書き出し、ファイルの中身（バイト列）を返す。
    pub fn encode(raster: &Raster, format: &str, quality: i64) -> Result<Vec<u8>> {
        let container = match format {
            "jpeg" => GUID_ContainerFormatJpeg,
            "png" => GUID_ContainerFormatPng,
            "gif" => GUID_ContainerFormatGif,
            _ => return Err(PcError::new(Kind::CodecUnavailable, format!("{format} は Windows の機能では書き出せません"))),
        };
        let session = Session::new()?;
        let (width, height) = (raster.width as u32, raster.height as u32);
        unsafe {
            let stream = CreateStreamOnHGlobal(HGLOBAL::default(), true).named("CreateStreamOnHGlobal")?;
            let encoder = session.factory.CreateEncoder(&container, std::ptr::null()).named("ImagingFactory.CreateEncoder")?;
            encoder.Initialize(&stream, WICBitmapEncoderNoCache).named("Encoder.Initialize")?;
            let (mut frame, mut bag): (Option<IWICBitmapFrameEncode>, Option<IPropertyBag2>) = (None, None);
            encoder.CreateNewFrame(&mut frame, &mut bag).named("Encoder.CreateNewFrame")?;
            let frame = frame.ok_or_else(|| PcError::new(Kind::Conversion, "Windows の画像機能でエラーが起きました（Encoder.CreateNewFrame）"))?;
            if let ("jpeg", Some(bag)) = (format, &bag) {
                let mut name: Vec<u16> = "ImageQuality\0".encode_utf16().collect();
                let option = PROPBAG2 { pstrName: PWSTR(name.as_mut_ptr()), ..Default::default() };
                let mut value = VARIANT::default();
                let inner = &mut *value.Anonymous.Anonymous;
                inner.vt = VT_R4;
                inner.Anonymous.fltVal = (quality as f64 / 100.0).clamp(0.01, 1.0) as f32;
                bag.Write(1, &option, &value).named("PropertyBag2.Write(ImageQuality)")?;
            }
            frame.Initialize(bag.as_ref()).named("FrameEncode.Initialize")?;
            frame.SetSize(width, height).named("FrameEncode.SetSize")?;
            frame.SetResolution(72.0, 72.0).named("FrameEncode.SetResolution")?;
            if format == "gif" {
                write_indexed(&session, &encoder, &frame, raster)?;
            } else {
                let bgr;
                let (pixel_format, data, stride) = if format == "jpeg" || raster.is_opaque() {
                    bgr = to_bgr(raster);
                    (GUID_WICPixelFormat24bppBGR, &bgr, width * 3)
                } else {
                    (GUID_WICPixelFormat32bppBGRA, &raster.data, width * 4)
                };
                let mut requested = pixel_format;
                frame.SetPixelFormat(&mut requested).named("FrameEncode.SetPixelFormat")?;
                if requested != pixel_format {
                    return Err(PcError::new(Kind::Conversion, "Windows の機能が、この色の形式での書き出しに対応していません"));
                }
                frame.WritePixels(height, stride, data).named("FrameEncode.WritePixels")?;
            }
            frame.Commit().named("FrameEncode.Commit")?;
            encoder.Commit().named("Encoder.Commit")?;
            stream_bytes(&stream)
        }
    }

    /// GIF：Windows に 256 色を選ばせ、ディザをかけて書き出す。
    unsafe fn write_indexed(session: &Session, encoder: &IWICBitmapEncoder, frame: &IWICBitmapFrameEncode, raster: &Raster) -> Result<()> {
        let f = &session.factory;
        let source: IWICBitmapSource = f.CreateBitmapFromMemory(raster.width as u32, raster.height as u32, &GUID_WICPixelFormat32bppBGRA, raster.width as u32 * 4, &raster.data)
            .named("ImagingFactory.CreateBitmapFromMemory")?.cast().named("Bitmap.QueryInterface")?;
        let palette = f.CreatePalette().named("ImagingFactory.CreatePalette")?;
        palette.InitializeFromBitmap(&source, 256, false).named("Palette.InitializeFromBitmap")?;
        let indexed = session.convert(&source, &GUID_WICPixelFormat8bppIndexed, Some(&palette), WICBitmapDitherTypeErrorDiffusion)?;
        let _ = encoder.SetPalette(&palette); // 全体の色表（対応しない場合もある）
        frame.SetPalette(&palette).named("FrameEncode.SetPalette")?;
        let mut requested = GUID_WICPixelFormat8bppIndexed;
        frame.SetPixelFormat(&mut requested).named("FrameEncode.SetPixelFormat")?;
        frame.WriteSource(&indexed, std::ptr::null()).named("FrameEncode.WriteSource")
    }

    unsafe fn stream_bytes(stream: &IStream) -> Result<Vec<u8>> {
        let mut size = 0u64;
        stream.Seek(0, STREAM_SEEK_END, Some(&mut size)).named("Stream.Seek")?; // 末尾へ移動して、大きさを知る
        let memory = GetHGlobalFromStream(stream).named("GetHGlobalFromStream")?;
        let pointer = GlobalLock(memory) as *const u8;
        if pointer.is_null() {
            return Err(PcError::new(Kind::Conversion, "書き出した画像のメモリを読めません"));
        }
        let data = std::slice::from_raw_parts(pointer, size as usize).to_vec();
        let _ = GlobalUnlock(memory);
        Ok(data)
    }
}
