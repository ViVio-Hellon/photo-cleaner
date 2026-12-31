//! Win32 の関数の入り口（Python の win_printer._api()）。印刷の手順（win_printer）は、ここを通してだけプリンターに触る。
//! 試験では、呼び出しを記録するだけのものに差し替える。引数の順と値は、Win32 の関数と同じ。

use pc_base::Result;

/// HDC・HFONT・HBRUSH など（NULL は 0）
pub type Handle = isize;

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Box4 { pub left: i32, pub top: i32, pub right: i32, pub bottom: i32 }

/// BITMAPINFOHEADER のうち、使う欄（ほかは 0）
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct DibHeader { pub width: i32, pub height: i32, pub planes: u16, pub bit_count: u16 }

/// CreateFontW の引数
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Font { pub height: i32, pub weight: i32, pub charset: u32, pub face: &'static str }

#[allow(clippy::too_many_arguments)]
pub trait Api {
    /// 直前の winspool・gdi32 の呼び出しのエラー番号（ctypes.get_last_error()）
    fn last_error(&self) -> u32;
    // ---- winspool
    /// EnumPrintersW（レベル 4）のプリンター名
    fn enum_printers(&self, flags: u32) -> std::result::Result<Vec<String>, u32>;
    /// GetDefaultPrinterW。無ければ ""
    fn default_printer(&self) -> String;
    fn open_printer(&self, name: &str) -> Option<Handle>;
    fn close_printer(&self, printer: Handle);
    fn document_properties(&self, hwnd: Handle, printer: Handle, name: &str, output: Option<&mut [u8]>, input: Option<&[u8]>, mode: u32) -> i32;
    fn device_capabilities(&self, name: &str, capability: u16, devmode: Option<&[u8]>) -> i32;
    // ---- gdi32
    fn create_dc(&self, device: &str, devmode: &[u8]) -> Handle;
    fn delete_dc(&self, hdc: Handle);
    fn get_device_caps(&self, hdc: Handle, index: i32) -> i32;
    fn start_doc(&self, hdc: Handle, name: &str, output: Option<&str>) -> i32;
    fn start_page(&self, hdc: Handle) -> i32;
    fn end_page(&self, hdc: Handle) -> i32;
    fn end_doc(&self, hdc: Handle) -> i32;
    fn abort_doc(&self, hdc: Handle) -> i32;
    fn set_stretch_blt_mode(&self, hdc: Handle, mode: i32);
    fn set_brush_org(&self, hdc: Handle, x: i32, y: i32);
    fn set_bk_mode(&self, hdc: Handle, mode: i32);
    fn set_text_color(&self, hdc: Handle, color: u32);
    fn stretch_dibits(&self, hdc: Handle, x: i32, y: i32, w: i32, h: i32, sx: i32, sy: i32, sw: i32, sh: i32, bits: &[u8], header: &DibHeader, usage: u32, rop: u32) -> i32;
    fn create_font(&self, font: &Font) -> Handle;
    fn create_solid_brush(&self, color: u32) -> Handle;
    fn select_object(&self, hdc: Handle, object: Handle) -> Handle;
    fn delete_object(&self, object: Handle);
    // ---- user32
    fn draw_text(&self, hdc: Handle, text: &str, rect: Box4, format: u32);
    fn fill_rect(&self, hdc: Handle, rect: Box4, brush: Handle);
    fn frame_rect(&self, hdc: Handle, rect: Box4, brush: Handle);
}

/// この PC のプリンター。Windows 以外では使えない。
pub fn api() -> Result<Box<dyn Api>> {
    #[cfg(windows)]
    return Ok(Box::new(real::Win32));
    #[cfg(not(windows))]
    Err(pc_base::PcError::new(pc_base::errors::Kind::Other("AttributeError"), "module 'ctypes' has no attribute 'WinDLL'"))
}

#[cfg(windows)]
pub mod real {
    use std::cell::Cell;
    use std::ffi::c_void;

    use windows::core::{HSTRING, PCWSTR, PWSTR};
    use windows::Win32::Foundation::{GetLastError, SetLastError, COLORREF, HWND, RECT, WIN32_ERROR};
    use windows::Win32::Graphics::Gdi::*;
    use windows::Win32::Graphics::Printing::*;
    use windows::Win32::Storage::Xps::{AbortDoc, DeviceCapabilitiesW, EndDoc, EndPage, StartDocW, StartPage, DOCINFOW, PRINTER_DEVICE_CAPABILITIES};

    use super::{Api, Box4, DibHeader, Font, Handle};

    thread_local! { static LAST: Cell<u32> = const { Cell::new(0) }; }

    /// ctypes の use_last_error と同じ：エラー番号を自分用に取っておき、呼ぶ前に戻し、呼んだ直後に控える
    fn call<T>(f: impl FnOnce() -> T) -> T {
        unsafe { SetLastError(WIN32_ERROR(LAST.get())) };
        let r = f();
        LAST.set(unsafe { GetLastError() }.0);
        r
    }

    fn dc(h: Handle) -> HDC { HDC(h as *mut c_void) }
    fn object(h: Handle) -> HGDIOBJ { HGDIOBJ(h as *mut c_void) }
    fn brush(h: Handle) -> HBRUSH { HBRUSH(h as *mut c_void) }
    fn devmode(b: &[u8]) -> *const DEVMODEW { b.as_ptr().cast() }
    fn rect(b: Box4) -> RECT { RECT { left: b.left, top: b.top, right: b.right, bottom: b.bottom } }

    // windows crate の DrawTextW は文字数を渡す形なので、Python と同じ -1（終わりの 0 まで）で直に呼ぶ
    #[link(name = "user32")]
    extern "system" { fn DrawTextW(hdc: HDC, text: *const u16, count: i32, rect: *mut RECT, format: u32) -> i32; }

    pub struct Win32;

    impl Api for Win32 {
        fn last_error(&self) -> u32 { LAST.get() }

        fn enum_printers(&self, flags: u32) -> Result<Vec<String>, u32> {
            let (mut needed, mut count) = (0, 0);
            let _ = call(|| unsafe { EnumPrintersW(flags, PCWSTR::null(), 4, None, &mut needed, &mut count) });
            if needed == 0 {
                return Ok(vec![]);
            }
            let mut buf = vec![0u64; (needed as usize).div_ceil(8)]; // 中に番地が入るので 8 バイトにそろえる
            let bytes = unsafe { std::slice::from_raw_parts_mut(buf.as_mut_ptr().cast::<u8>(), needed as usize) };
            call(|| unsafe { EnumPrintersW(flags, PCWSTR::null(), 4, Some(bytes), &mut needed, &mut count) }).map_err(|_| LAST.get())?;
            let items = unsafe { std::slice::from_raw_parts(buf.as_ptr().cast::<PRINTER_INFO_4W>(), count as usize) };
            Ok(items.iter().filter(|p| !p.pPrinterName.is_null()).map(|p| String::from_utf16_lossy(unsafe { p.pPrinterName.as_wide() }))
                .collect())
        }

        fn default_printer(&self) -> String {
            let mut size = 0;
            let _ = call(|| unsafe { GetDefaultPrinterW(None, &mut size) });
            let mut text = vec![0u16; size as usize];
            if size == 0 || !call(|| unsafe { GetDefaultPrinterW(Some(PWSTR(text.as_mut_ptr())), &mut size) }).as_bool() {
                return String::new();
            }
            String::from_utf16_lossy(text.split(|c| *c == 0).next().unwrap_or_default())
        }

        fn open_printer(&self, name: &str) -> Option<Handle> {
            let mut handle = PRINTER_HANDLE::default();
            call(|| unsafe { OpenPrinterW(&HSTRING::from(name), &mut handle, None) }).ok()?;
            Some(handle.Value as Handle)
        }
        fn close_printer(&self, printer: Handle) {
            let _ = call(|| unsafe { ClosePrinter(PRINTER_HANDLE { Value: printer as *mut c_void }) });
        }
        fn document_properties(&self, hwnd: Handle, printer: Handle, name: &str, output: Option<&mut [u8]>, input: Option<&[u8]>, mode: u32) -> i32 {
            let hwnd = (hwnd != 0).then_some(HWND(hwnd as *mut c_void));
            call(|| unsafe {
                DocumentPropertiesW(hwnd, PRINTER_HANDLE { Value: printer as *mut c_void }, &HSTRING::from(name),
                    output.map(|b| b.as_mut_ptr().cast()), input.map(devmode), mode)
            })
        }
        fn device_capabilities(&self, name: &str, capability: u16, input: Option<&[u8]>) -> i32 {
            call(|| unsafe { DeviceCapabilitiesW(&HSTRING::from(name), PCWSTR::null(), PRINTER_DEVICE_CAPABILITIES(capability as _), None, input.map(devmode)) })
        }

        fn create_dc(&self, device: &str, input: &[u8]) -> Handle {
            call(|| unsafe { CreateDCW(PCWSTR::null(), &HSTRING::from(device), PCWSTR::null(), Some(devmode(input))) }).0 as Handle
        }
        fn delete_dc(&self, hdc: Handle) { let _ = call(|| unsafe { DeleteDC(dc(hdc)) }); }
        fn get_device_caps(&self, hdc: Handle, index: i32) -> i32 { call(|| unsafe { GetDeviceCaps(Some(dc(hdc)), GET_DEVICE_CAPS_INDEX(index as _)) }) }
        fn start_doc(&self, hdc: Handle, name: &str, output: Option<&str>) -> i32 {
            let (name, output) = (HSTRING::from(name), output.map(HSTRING::from));
            let info = DOCINFOW { cbSize: size_of::<DOCINFOW>() as i32, lpszDocName: PCWSTR(name.as_ptr()),
                lpszOutput: output.as_ref().map_or(PCWSTR::null(), |o| PCWSTR(o.as_ptr())), lpszDatatype: PCWSTR::null(), fwType: 0 };
            call(|| unsafe { StartDocW(dc(hdc), &info) })
        }
        fn start_page(&self, hdc: Handle) -> i32 { call(|| unsafe { StartPage(dc(hdc)) }) }
        fn end_page(&self, hdc: Handle) -> i32 { call(|| unsafe { EndPage(dc(hdc)) }) }
        fn end_doc(&self, hdc: Handle) -> i32 { call(|| unsafe { EndDoc(dc(hdc)) }) }
        fn abort_doc(&self, hdc: Handle) -> i32 { call(|| unsafe { AbortDoc(dc(hdc)) }) }
        fn set_stretch_blt_mode(&self, hdc: Handle, mode: i32) { call(|| unsafe { SetStretchBltMode(dc(hdc), STRETCH_BLT_MODE(mode)) }); }
        fn set_brush_org(&self, hdc: Handle, x: i32, y: i32) { let _ = call(|| unsafe { SetBrushOrgEx(dc(hdc), x, y, None) }); }
        fn set_bk_mode(&self, hdc: Handle, mode: i32) { call(|| unsafe { SetBkMode(dc(hdc), BACKGROUND_MODE(mode as _)) }); }
        fn set_text_color(&self, hdc: Handle, color: u32) { call(|| unsafe { SetTextColor(dc(hdc), COLORREF(color)) }); }
        fn stretch_dibits(&self, hdc: Handle, x: i32, y: i32, w: i32, h: i32, sx: i32, sy: i32, sw: i32, sh: i32, bits: &[u8], header: &DibHeader, usage: u32, rop: u32) -> i32 {
            let info = BITMAPINFO { bmiHeader: BITMAPINFOHEADER { biSize: size_of::<BITMAPINFOHEADER>() as u32, biWidth: header.width,
                biHeight: header.height, biPlanes: header.planes, biBitCount: header.bit_count, ..Default::default() }, ..Default::default() };
            call(|| unsafe { StretchDIBits(dc(hdc), x, y, w, h, sx, sy, sw, sh, Some(bits.as_ptr().cast()), &info, DIB_USAGE(usage), ROP_CODE(rop)) })
        }
        fn create_font(&self, f: &Font) -> Handle {
            call(|| unsafe {
                CreateFontW(f.height, 0, 0, 0, f.weight, 0, 0, 0, FONT_CHARSET(f.charset as _), FONT_OUTPUT_PRECISION(0), FONT_CLIP_PRECISION(0),
                    FONT_QUALITY(0), 0, &HSTRING::from(f.face))
            }).0 as Handle
        }
        fn create_solid_brush(&self, color: u32) -> Handle { call(|| unsafe { CreateSolidBrush(COLORREF(color)) }).0 as Handle }
        fn select_object(&self, hdc: Handle, h: Handle) -> Handle { call(|| unsafe { SelectObject(dc(hdc), object(h)) }).0 as Handle }
        fn delete_object(&self, h: Handle) { let _ = call(|| unsafe { DeleteObject(object(h)) }); }

        fn draw_text(&self, hdc: Handle, text: &str, r: Box4, format: u32) {
            let text = HSTRING::from(text);
            unsafe { DrawTextW(dc(hdc), text.as_ptr(), -1, &mut rect(r), format) };
        }
        fn fill_rect(&self, hdc: Handle, r: Box4, b: Handle) { unsafe { FillRect(dc(hdc), &rect(r), brush(b)) }; }
        fn frame_rect(&self, hdc: Handle, r: Box4, b: Handle) { unsafe { FrameRect(dc(hdc), &rect(r), brush(b)) }; }
    }
}
