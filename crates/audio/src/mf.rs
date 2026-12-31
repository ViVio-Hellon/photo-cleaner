//! Windows の音声機能（Media Foundation）を使う。
//!
//! 読み込み：MP3・M4A（AAC）・AAC・WMA・FLAC・3GP・WAV など、Windows が読める音声（16 ビット PCM にして受け取る）
//! 書き出し：M4A（AAC）・MP3
//!
//! 呼び出しに失敗したときは HRESULT（Windows のエラー番号）をそのまま文に残し、分かるものは日本語の説明に置き換える。

use std::path::Path;

use pc_base::errors::{PcError, Result};
#[cfg(any(windows, test))]
use crate::errors::{codec_unavailable, decode, encode};

/// 書き出しで使える周波数（Windows の AAC・MP3 の書き出し機能が受け付けるもの）
pub fn encoder_rates(kind: &str) -> Option<&'static [u32]> {
    match kind {
        "m4a" => Some(&[44100, 48000]),
        "mp3" => Some(&[32000, 44100, 48000, 16000, 22050, 24000]),
        _ => None,
    }
}

pub fn is_available() -> bool { cfg!(windows) }

#[cfg(any(windows, test))]
fn hresult_text(code: u32) -> &'static str {
    match code {
        0xC00D36C4 => "この形式の音声を読む Windows の機能がありません",
        0xC00D5212 => "この形式を扱う Windows の機能（コーデック）が見つかりません",
        0xC00D36B4 => "この組み合わせ（周波数・チャンネル数）には対応していません",
        0xC00D36E5 => "この操作には対応していません",
        0xC00D36B2 => "音声の機能の呼び出し方が正しくありません",
        0xC00D3E85 => "この形式では書き出せません（保存の形式を変えてください）",
        0x8007000E => "メモリが足りません",
        0x80070002 => "ファイルが見つかりません",
        0x80070003 => "フォルダが見つかりません",
        0x80070005 => "アクセスが拒否されました",
        0x80070020 => "ファイルが他のアプリで使用中です",
        0x80070070 => "保存先の空き容量が不足しています",
        _ => "Windows の音声機能でエラーが起きました",
    }
}

#[cfg(any(windows, test))]
#[track_caller]
fn error(action: &str, hr: i32, writing: bool) -> PcError {
    let code = hr as u32;
    let text = format!("{}（{action}・HRESULT 0x{code:08X}）", hresult_text(code));
    if matches!(code, 0xC00D36C4 | 0xC00D5212) { codec_unavailable(text) } else if writing { encode(text) } else { decode(text) }
}

/// 音声の長さ（秒）。読めなければ None。書き出したファイルの確かめにも使う。
pub fn probe_seconds(path: &Path) -> Result<Option<f64>> {
    match Reader::new(path, None) {
        Ok(r) => Ok(Some(r.seconds)),
        Err(e) if crate::errors::is_audio_error(&e) => Ok(None),
        Err(e) => Err(e),
    }
}

pub use imp::{Reader, Writer};

#[cfg(not(windows))]
mod imp {
    use super::*;
    use crate::wav::Chunks;
    use pc_base::errors::Kind;

    /// Windows 以外では使えない（呼ぶ前に is_available を確かめる）
    pub struct Reader { pub rate: u32, pub channels: u32, pub seconds: f64 }
    pub struct Writer;

    fn missing<T>() -> Result<T> { Err(PcError::new(Kind::Other("AttributeError"), "module 'ctypes' has no attribute 'WinDLL'")) }

    impl Reader {
        pub fn new(_path: &Path, _rate: Option<u32>) -> Result<Self> { missing() }
        pub fn seek(&self, _seconds: f64) -> Result<()> { missing() }
        pub fn chunks(self, _start_seconds: Option<f64>) -> Chunks { Box::new(std::iter::empty()) }
    }
    impl Writer {
        pub fn new(_path: &Path, _kind: &str, _rate: u32, _channels: u32) -> Result<Self> { missing() }
        pub fn write(&mut self, _data: &[u8]) -> Result<()> { missing() }
        pub fn close(&mut self) -> Result<()> { missing() }
        pub fn abort(&mut self) {}
    }
}

#[cfg(windows)]
mod imp {
    use std::ffi::c_void;

    use pc_base::errors::Kind;
    use pc_base::py;
    use windows::core::{s, w, Interface, GUID, HRESULT, HSTRING, PCSTR, PCWSTR};
    use windows::Win32::Foundation::HMODULE;
    use windows::Win32::Media::MediaFoundation::{IMFAttributes, IMFMediaBuffer, IMFMediaType, IMFSample, IMFSinkWriter, IMFSourceReader};
    use windows::Win32::System::Com::StructuredStorage::PROPVARIANT;
    use windows::Win32::System::Com::{CoInitializeEx, CoUninitialize, COINIT_APARTMENTTHREADED};
    use windows::Win32::System::LibraryLoader::{GetProcAddress, LoadLibraryExW, LOAD_LIBRARY_SEARCH_SYSTEM32};

    use super::*;
    use crate::pynum;
    use crate::wav::Chunks;

    const MF_VERSION: u32 = 0x00020070;
    const MFSTARTUP_FULL: u32 = 0;
    const FIRST_AUDIO_STREAM: u32 = 0xFFFFFFFD;
    const ALL_STREAMS: u32 = 0xFFFFFFFE;
    const MEDIASOURCE: u32 = 0xFFFFFFFF;
    const READERF_ERROR: u32 = 0x1;
    const READERF_ENDOFSTREAM: u32 = 0x2;
    const VT_I8: u16 = 20;
    const VT_UI8: u16 = 21;

    const MT_MAJOR_TYPE: GUID = GUID::from_u128(0x48eba18e_f8c9_4687_bf11_0a74c9f96a8f);
    const MT_SUBTYPE: GUID = GUID::from_u128(0xf7e34c9a_42e8_4714_b74b_cb29d72c35e5);
    const MT_NUM_CHANNELS: GUID = GUID::from_u128(0x37e48bf5_645e_4c5b_89de_ada9e29b696a);
    const MT_SAMPLES_PER_SECOND: GUID = GUID::from_u128(0x5faeeae7_0290_4c31_9e8a_c534f68d9dba);
    const MT_BITS_PER_SAMPLE: GUID = GUID::from_u128(0xf2deb57f_40fa_4764_aa33_ed4f2d1ff669);
    const MT_BLOCK_ALIGNMENT: GUID = GUID::from_u128(0x322de230_9eeb_43bd_ab7a_ff412251541d);
    const MT_AVG_BYTES_PER_SECOND: GUID = GUID::from_u128(0x1aab75c8_cfef_451c_ab95_ac034b8e1731);
    const MT_ALL_SAMPLES_INDEPENDENT: GUID = GUID::from_u128(0xc9173739_5e56_461c_b713_46fb995cb95f);
    const PD_DURATION: GUID = GUID::from_u128(0x6c990d33_bb8e_477a_8598_0d5d96fcd88a);
    const TYPE_AUDIO: GUID = GUID::from_u128(0x73647561_0000_0010_8000_00aa00389b71);
    const FORMAT_PCM: GUID = GUID::from_u128(0x00000001_0000_0010_8000_00aa00389b71);
    const FORMAT_AAC: GUID = GUID::from_u128(0x00001610_0000_0010_8000_00aa00389b71);
    const FORMAT_MP3: GUID = GUID::from_u128(0x00000055_0000_0010_8000_00aa00389b71);
    /// 1 秒あたりのバイト数（128kbps。話し声には十分）
    const BITRATE_BYTES: u32 = 16000;

    /// 時刻を渡す・受け取る箱（中身は 64 ビットの数だけなので、後片付けは要らない）
    #[repr(C)]
    #[derive(Default)]
    struct Variant { vt: u16, r: [u16; 3], value: u64, extra: usize }

    type Out = *mut *mut c_void;

    /// mfplat.dll・mfreadwrite.dll の関数。無い PC（N エディション）でも起動できるよう、使うときに読み込む。
    #[derive(Clone, Copy)]
    struct Functions {
        startup: unsafe extern "system" fn(u32, u32) -> HRESULT,
        shutdown: unsafe extern "system" fn() -> HRESULT,
        create_media_type: unsafe extern "system" fn(Out) -> HRESULT,
        create_sample: unsafe extern "system" fn(Out) -> HRESULT,
        create_buffer: unsafe extern "system" fn(u32, Out) -> HRESULT,
        create_reader: unsafe extern "system" fn(PCWSTR, *mut c_void, Out) -> HRESULT,
        create_writer: unsafe extern "system" fn(PCWSTR, *mut c_void, *mut c_void, Out) -> HRESULT,
    }

    impl Functions {
        fn load() -> Result<Self> {
            let dll = |name: PCWSTR, label: &str| unsafe { LoadLibraryExW(name, None, LOAD_LIBRARY_SEARCH_SYSTEM32) }.map_err(|_| {
                codec_unavailable("Windows の音声機能（Media Foundation）が見つかりません。Windows の N エディションでは「メディア機能パック」を入れてください")
                    .from(PcError::new(Kind::Other("FileNotFoundError"), format!("Could not find module '{label}' (or one of its dependencies). Try using the full path with constructor syntax.")))
            });
            /// 名前から関数を探し、決まった型の関数として使う
            unsafe fn find<F: Copy>(dll: HMODULE, name: PCSTR) -> Result<F> {
                match GetProcAddress(dll, name) {
                    Some(f) => Ok(std::mem::transmute_copy::<_, F>(&f)),
                    None => Err(PcError::new(Kind::Other("AttributeError"), format!("function '{}' not found", name.display()))),
                }
            }
            let plat = dll(w!("mfplat.dll"), "mfplat")?;
            let rw = dll(w!("mfreadwrite.dll"), "mfreadwrite")?;
            unsafe {
                Ok(Functions {
                    startup: find(plat, s!("MFStartup"))?,
                    shutdown: find(plat, s!("MFShutdown"))?,
                    create_media_type: find(plat, s!("MFCreateMediaType"))?,
                    create_sample: find(plat, s!("MFCreateSample"))?,
                    create_buffer: find(plat, s!("MFCreateMemoryBuffer"))?,
                    create_reader: find(rw, s!("MFCreateSourceReaderFromURL"))?,
                    create_writer: find(rw, s!("MFCreateSinkWriterFromURL"))?,
                })
            }
        }
    }

    /// 作る関数を呼んで、できた部品を受け取る
    #[track_caller]
    fn create<T: Interface>(action: &str, writing: bool, call: impl FnOnce(Out) -> HRESULT) -> Result<T> {
        let mut ptr = std::ptr::null_mut();
        let hr = call(&mut ptr);
        if hr.0 < 0 || ptr.is_null() { Err(error(action, hr.0, writing)) } else { Ok(unsafe { T::from_raw(ptr) }) }
    }

    /// 部品の関数の結果を、日本語の説明つきのエラーにする
    trait Named<T> { fn named(self, action: &str, writing: bool) -> Result<T>; }
    impl<T> Named<T> for windows::core::Result<T> {
        #[track_caller]
        fn named(self, action: &str, writing: bool) -> Result<T> {
            match self { Ok(v) => Ok(v), Err(e) => Err(error(action, e.code().0, writing)) }
        }
    }

    /// COM と Media Foundation の準備と後片付け。部品を全部片付けたあとに drop する。
    struct Session { f: Functions, uninit: bool }

    impl Session {
        fn new() -> Result<Self> {
            let f = Functions::load()?;
            let uninit = unsafe { CoInitializeEx(None, COINIT_APARTMENTTHREADED) }.0 >= 0;
            let hr = unsafe { (f.startup)(MF_VERSION, MFSTARTUP_FULL) };
            if hr.0 < 0 {
                if uninit { unsafe { CoUninitialize() } }
                return Err(error("MFStartup", hr.0, false));
            }
            Ok(Session { f, uninit })
        }
        fn media_type(&self, writing: bool) -> Result<IMFMediaType> {
            create("MFCreateMediaType", writing, |p| unsafe { (self.f.create_media_type)(p) })
        }
    }
    impl Drop for Session {
        fn drop(&mut self) {
            unsafe {
                let _ = (self.f.shutdown)();
                if self.uninit { CoUninitialize() }
            }
        }
    }

    fn set_u32(m: &IMFMediaType, key: GUID, value: u32, writing: bool) -> Result<()> {
        unsafe { m.SetUINT32(&key, value) }.named("MediaType.SetUINT32", writing)
    }
    fn set_guid(m: &IMFMediaType, key: GUID, value: GUID, writing: bool) -> Result<()> {
        unsafe { m.SetGUID(&key, &value) }.named("MediaType.SetGUID", writing)
    }
    fn get_u32(m: &IMFMediaType, key: GUID) -> Result<u32> { unsafe { m.GetUINT32(&key) }.named("MediaType.GetUINT32", false) }

    /// 音声を 16 ビット PCM で少しずつ読む。drop すると Windows の部品を片付ける（下の並びの順に片付く）。
    pub struct Reader { _types: [IMFMediaType; 2], reader: IMFSourceReader, _session: Session, pub rate: u32, pub channels: u32, pub seconds: f64 }

    impl Reader {
        pub fn new(path: &Path, rate: Option<u32>) -> Result<Self> {
            let session = Session::new()?;
            let url = HSTRING::from(path.as_os_str());
            let reader: IMFSourceReader = create("MFCreateSourceReaderFromURL", false, |p| unsafe {
                (session.f.create_reader)(PCWSTR(url.as_ptr()), std::ptr::null_mut(), p)
            })?;
            unsafe { reader.SetStreamSelection(ALL_STREAMS, false) }.named("SourceReader.SetStreamSelection", false)?;
            unsafe { reader.SetStreamSelection(FIRST_AUDIO_STREAM, true) }.named("SourceReader.SetStreamSelection", false)?;
            let wanted = session.media_type(false)?;
            set_guid(&wanted, MT_MAJOR_TYPE, TYPE_AUDIO, false)?;
            set_guid(&wanted, MT_SUBTYPE, FORMAT_PCM, false)?;
            set_u32(&wanted, MT_BITS_PER_SAMPLE, 16, false)?;
            if let Some(r) = rate.filter(|r| *r != 0) {
                set_u32(&wanted, MT_SAMPLES_PER_SECOND, r, false)?;
            }
            unsafe { reader.SetCurrentMediaType(FIRST_AUDIO_STREAM, None, &wanted) }.named("SourceReader.SetCurrentMediaType", false)?;
            let media = unsafe { reader.GetCurrentMediaType(FIRST_AUDIO_STREAM) }.named("SourceReader.GetCurrentMediaType", false)?;
            let rate = get_u32(&media, MT_SAMPLES_PER_SECOND)?;
            let channels = get_u32(&media, MT_NUM_CHANNELS)?;
            if get_u32(&media, MT_BITS_PER_SAMPLE)? != 16 || rate == 0 || channels == 0 {
                return Err(decode("音声を 16 ビットで読み込めません"));
            }
            let seconds = duration(&reader);
            Ok(Reader { _types: [media, wanted], reader, _session: session, rate, channels, seconds })
        }

        /// 読む位置を、seconds 秒の所に移す（途中から再生するとき）。
        pub fn seek(&self, seconds: f64) -> Result<()> {
            let value = pynum::int(seconds * 10_000_000.0)?.max(0) as u64; // 100 ナノ秒単位
            let position = Variant { vt: VT_I8, value, ..Default::default() };
            let hr = unsafe {
                (self.reader.vtable().SetCurrentPosition)(self.reader.as_raw(), &GUID::zeroed(), (&position as *const Variant).cast::<PROPVARIANT>())
            };
            if hr.0 < 0 { Err(error("SourceReader.SetCurrentPosition", hr.0, false)) } else { Ok(()) }
        }

        /// 16 ビットの音を、少しずつ返す（チャンネルは交互に並ぶ）。
        /// start_seconds を渡すと、それより前の分は捨てる（seek は少し手前から読み始めることがあるため）。
        pub fn chunks(self, start_seconds: Option<f64>) -> Chunks { Box::new(Samples { reader: self, start: start_seconds, end: false }) }
    }

    fn duration(reader: &IMFSourceReader) -> f64 {
        let mut value = Variant::default();
        let hr = unsafe {
            (reader.vtable().GetPresentationAttribute)(reader.as_raw(), MEDIASOURCE, &PD_DURATION, (&mut value as *mut Variant).cast::<PROPVARIANT>())
        };
        if hr.0 >= 0 && value.vt == VT_UI8 { value.value as f64 / 10_000_000.0 } else { 0.0 }
    }

    struct Samples { reader: Reader, start: Option<f64>, end: bool }

    impl Samples {
        /// 1 回ぶん読む（音が無い回は空）
        fn read(&mut self) -> Result<Vec<u8>> {
            let (mut index, mut flags, mut stamp, mut sample) = (0u32, 0u32, 0i64, None::<IMFSample>);
            unsafe { self.reader.reader.ReadSample(FIRST_AUDIO_STREAM, 0, Some(&mut index), Some(&mut flags), Some(&mut stamp), Some(&mut sample)) }
                .named("SourceReader.ReadSample", false)?;
            if flags & READERF_ERROR != 0 {
                return Err(decode("音声の読み込みの途中でエラーが起きました（壊れている可能性があります）"));
            }
            self.end = flags & READERF_ENDOFSTREAM != 0;
            let Some(sample) = sample else { return Ok(Vec::new()) };
            let mut data = sample_bytes(&sample)?;
            if let Some(start) = self.start {
                let early = pynum::int((start - stamp as f64 / 10_000_000.0) * self.reader.rate as f64)?;
                if early > 0 {
                    let cut = (early as u128 * 2 * self.reader.channels as u128).min(data.len() as u128) as usize;
                    data.drain(..cut);
                }
                if !data.is_empty() {
                    self.start = None;
                }
            }
            Ok(data)
        }
    }

    impl Iterator for Samples {
        type Item = Result<Vec<u8>>;
        fn next(&mut self) -> Option<Self::Item> {
            while !self.end {
                match self.read() {
                    Ok(d) if d.is_empty() => {}
                    Err(e) => {
                        self.end = true;
                        return Some(Err(e));
                    }
                    ok => return Some(ok),
                }
            }
            None
        }
    }

    fn sample_bytes(sample: &IMFSample) -> Result<Vec<u8>> {
        let buffer = unsafe { sample.ConvertToContiguousBuffer() }.named("Sample.ConvertToContiguousBuffer", false)?;
        let (mut data, mut max, mut len) = (std::ptr::null_mut::<u8>(), 0u32, 0u32);
        unsafe { buffer.Lock(&mut data, Some(&mut max), Some(&mut len)) }.named("MediaBuffer.Lock", false)?;
        let out = if len > 0 { unsafe { std::slice::from_raw_parts(data, len as usize) }.to_vec() } else { Vec::new() };
        unsafe { buffer.Unlock() }.named("MediaBuffer.Unlock", false)?;
        Ok(out)
    }

    /// 16 ビット PCM を受け取り、M4A（AAC）か MP3 に書く。close() で書き終える。
    pub struct Writer { open: Option<Open>, rate: u32, channels: u32, frames: i64 }
    /// 上から順に片付く（作ったのと逆の順）
    struct Open { _types: [IMFMediaType; 2], writer: IMFSinkWriter, index: u32, session: Session }

    impl Writer {
        pub fn new(path: &Path, kind: &str, rate: u32, channels: u32) -> Result<Self> {
            let upper = kind.to_uppercase();
            let Some(rates) = encoder_rates(kind) else { return Err(encode(format!("この形式では書き出せません: {kind}"))) };
            if !rates.contains(&rate) {
                return Err(encode(format!("{upper} にできない周波数です（{} Hz）", py::comma(rate))));
            }
            if !(1..=2).contains(&channels) {
                return Err(encode(format!("{upper} にできないチャンネル数です（{channels}）")));
            }
            let session = Session::new()?;
            let url = HSTRING::from(path.as_os_str());
            let writer: IMFSinkWriter = create("MFCreateSinkWriterFromURL", true, |p| unsafe {
                (session.f.create_writer)(PCWSTR(url.as_ptr()), std::ptr::null_mut(), std::ptr::null_mut(), p)
            })?;
            let out = session.media_type(true)?;
            set_guid(&out, MT_MAJOR_TYPE, TYPE_AUDIO, true)?;
            set_guid(&out, MT_SUBTYPE, if kind == "m4a" { FORMAT_AAC } else { FORMAT_MP3 }, true)?;
            set_u32(&out, MT_SAMPLES_PER_SECOND, rate, true)?;
            set_u32(&out, MT_NUM_CHANNELS, channels, true)?;
            set_u32(&out, MT_AVG_BYTES_PER_SECOND, BITRATE_BYTES, true)?;
            if kind == "m4a" {
                set_u32(&out, MT_BITS_PER_SAMPLE, 16, true)?;
            }
            let index = unsafe { writer.AddStream(&out) }.named("SinkWriter.AddStream", true)?;
            let inp = session.media_type(true)?;
            set_guid(&inp, MT_MAJOR_TYPE, TYPE_AUDIO, true)?;
            set_guid(&inp, MT_SUBTYPE, FORMAT_PCM, true)?;
            set_u32(&inp, MT_BITS_PER_SAMPLE, 16, true)?;
            set_u32(&inp, MT_SAMPLES_PER_SECOND, rate, true)?;
            set_u32(&inp, MT_NUM_CHANNELS, channels, true)?;
            set_u32(&inp, MT_BLOCK_ALIGNMENT, 2 * channels, true)?;
            set_u32(&inp, MT_AVG_BYTES_PER_SECOND, 2 * channels * rate, true)?;
            set_u32(&inp, MT_ALL_SAMPLES_INDEPENDENT, 1, true)?;
            unsafe { writer.SetInputMediaType(index, &inp, None::<&IMFAttributes>) }.named("SinkWriter.SetInputMediaType", true)?;
            unsafe { writer.BeginWriting() }.named("SinkWriter.BeginWriting", true)?;
            Ok(Writer { open: Some(Open { _types: [inp, out], writer, index, session }), rate, channels, frames: 0 })
        }

        pub fn write(&mut self, data: &[u8]) -> Result<()> {
            let Some(o) = &self.open else { return Err(PcError::value("write to closed file")) };
            if data.is_empty() {
                return Ok(());
            }
            let f = o.session.f;
            let buffer: IMFMediaBuffer = create("MFCreateMemoryBuffer", true, |p| unsafe { (f.create_buffer)(data.len() as u32, p) })?;
            let mut target = std::ptr::null_mut::<u8>();
            unsafe { buffer.Lock(&mut target, None, None) }.named("MediaBuffer.Lock", true)?;
            unsafe { std::ptr::copy_nonoverlapping(data.as_ptr(), target, data.len()) };
            unsafe { buffer.Unlock() }.named("MediaBuffer.Unlock", true)?;
            unsafe { buffer.SetCurrentLength(data.len() as u32) }.named("MediaBuffer.SetCurrentLength", true)?;
            let sample: IMFSample = create("MFCreateSample", true, |p| unsafe { (f.create_sample)(p) })?;
            unsafe { sample.AddBuffer(&buffer) }.named("Sample.AddBuffer", true)?;
            let frames = data.len() as i64 / (2 * self.channels as i64);
            let start = self.frames * 10_000_000 / self.rate as i64;
            let end = (self.frames + frames) * 10_000_000 / self.rate as i64;
            unsafe { sample.SetSampleTime(start) }.named("Sample.SetSampleTime", true)?;
            unsafe { sample.SetSampleDuration(end - start) }.named("Sample.SetSampleDuration", true)?;
            unsafe { o.writer.WriteSample(o.index, &sample) }.named("SinkWriter.WriteSample", true)?;
            self.frames += frames;
            Ok(())
        }

        /// 書き終える（ファイルの最後の情報を書く）。
        pub fn close(&mut self) -> Result<()> {
            let Some(o) = self.open.take() else { return Ok(()) };
            unsafe { o.writer.Finalize() }.named("SinkWriter.Finalize", true)
        }

        pub fn abort(&mut self) { self.open = None; }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hresult_becomes_a_japanese_message() {
        let e = error("SourceReader.ReadSample", 0xC00D36B4u32 as i32, false);
        assert_eq!(e.message, "この組み合わせ（周波数・チャンネル数）には対応していません（SourceReader.ReadSample・HRESULT 0xC00D36B4）");
        assert_eq!(pc_base::diagnostics::classify(&e), "E502");
        assert_eq!(pc_base::diagnostics::classify(&error("x", 0xC00D5212u32 as i32, true)), "E501");
        assert_eq!(pc_base::diagnostics::classify(&error("x", -1, true)), "E503");
    }
}
