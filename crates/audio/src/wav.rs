//! WAV ファイルを少しずつ読み書きする（長い録音でもメモリを使いすぎない）。
//!
//! 読み込み：PCM 8・16・24・32 ビット、浮動小数点 32・64 ビット（WAVE_FORMAT_EXTENSIBLE も）。どれも 16 ビットにして渡す。
//! 書き出し：16 ビット PCM。

use std::fs::{File, OpenOptions};
use std::io::{BufReader, Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};

use pc_base::errors::{PcError, Result};
use pc_base::py;

use crate::errors::{decode, encode, io};
use crate::pcm;

pub const FORMAT_PCM: u16 = 1;
pub const FORMAT_FLOAT: u16 = 3;
pub const FORMAT_EXTENSIBLE: u16 = 0xFFFE;
pub const CHUNK_BYTES: usize = 1 << 20;
/// 扱う周波数（壊れたヘッダーのありえない値を信じない）
pub const RATE_RANGE: (u32, u32) = (1000, 768_000);
pub const MAX_CHANNELS: u32 = 32;
/// WAV に入る大きさ（4GB 弱）
pub const MAX_DATA: u64 = 0xFFFFFFFF - 64;

/// 16 ビットの音を、少しずつ返すもの（チャンネルは交互に並ぶ）
pub type Chunks = Box<dyn Iterator<Item = Result<Vec<u8>>>>;

#[derive(Debug, Clone, PartialEq)]
pub struct WavInfo {
    pub rate: u32,
    pub channels: u32,
    pub bits: u32,
    pub is_float: bool,
    pub data_offset: u64,
    pub data_size: u64,
}

impl WavInfo {
    pub fn frame_bytes(&self) -> u64 { (self.channels * self.bits / 8) as u64 }
    pub fn frames(&self) -> u64 { self.data_size.checked_div(self.frame_bytes()).unwrap_or(0) }
    pub fn seconds(&self) -> f64 { if self.rate == 0 { 0.0 } else { self.frames() as f64 / self.rate as f64 } }
}

pub fn is_wav(head: &[u8]) -> bool { head.starts_with(b"RIFF") && head.get(8..12) == Some(b"WAVE") }

pub fn probe(path: &Path) -> Result<WavInfo> {
    let f = File::open(path).map_err(|e| PcError::open(&e, path))?;
    let size = std::fs::metadata(path).map_err(|e| PcError::os(&e, path))?.len();
    parse(BufReader::new(f), size)
}

/// `f.read(n)`（足りなければ、ある分だけ）
fn read(f: &mut impl Read, n: u64) -> Result<Vec<u8>> {
    let mut v = Vec::new();
    f.take(n).read_to_end(&mut v).map_err(|e| io(&e))?;
    Ok(v)
}

fn parse(mut f: impl Read + Seek, file_size: u64) -> Result<WavInfo> {
    if !is_wav(&read(&mut f, 12)?) {
        return Err(decode("WAV ファイルではありません"));
    }
    let u16_at = |b: &[u8], i: usize| u16::from_le_bytes([b[i], b[i + 1]]);
    let u32_at = |b: &[u8], i: usize| u32::from_le_bytes([b[i], b[i + 1], b[i + 2], b[i + 3]]);
    let mut fmt = None;
    loop {
        let chunk = read(&mut f, 8)?;
        if chunk.len() < 8 {
            return Err(decode("WAV の中に音のデータがありません"));
        }
        let size = u32_at(&chunk, 4) as u64;
        match &chunk[..4] {
            b"fmt " => {
                let body = read(&mut f, size)?;
                if body.len() < 16 {
                    return Err(decode("WAV の形式の情報が壊れています"));
                }
                let (mut tag, channels, rate, bits) = (u16_at(&body, 0), u16_at(&body, 2) as u32, u32_at(&body, 4), u16_at(&body, 14) as u32);
                if tag == FORMAT_EXTENSIBLE && body.len() >= 40 {
                    tag = u16_at(&body, 24);
                }
                let known: &[u32] = match tag {
                    FORMAT_PCM => &[8, 16, 24, 32],
                    FORMAT_FLOAT => &[32, 64],
                    _ => return Err(decode(format!("この WAV の種類（形式番号 {tag}）には対応していません"))),
                };
                if !(1..=MAX_CHANNELS).contains(&channels) || !known.contains(&bits) {
                    return Err(decode(format!("この WAV（{bits} ビット・{channels} チャンネル）には対応していません")));
                }
                if !(RATE_RANGE.0..=RATE_RANGE.1).contains(&rate) {
                    return Err(decode(format!("WAV の周波数（{} Hz）がありえない値です（壊れている可能性があります）", py::comma(rate))));
                }
                fmt = Some((rate, channels, bits, tag == FORMAT_FLOAT));
                if size % 2 == 1 {
                    read(&mut f, 1)?;
                }
            }
            b"data" => {
                let Some((rate, channels, bits, is_float)) = fmt else {
                    return Err(decode("WAV の形式の情報が音のデータより後ろにあります"));
                };
                let data_offset = f.stream_position().map_err(|e| io(&e))?;
                // 録音の途中で切れた WAV も、ある分だけ読む
                let cut = size == 0 || size == 0xFFFFFFFF || data_offset + size > file_size;
                let data_size = if cut { file_size.saturating_sub(data_offset) } else { size };
                return Ok(WavInfo { rate, channels, bits, is_float, data_offset, data_size });
            }
            _ => {
                f.seek(SeekFrom::Current((size + size % 2) as i64)).map_err(|e| io(&e))?;
            }
        }
    }
}

struct Reader { f: File, info: WavInfo, step: u64, left: u64 }

impl Iterator for Reader {
    type Item = Result<Vec<u8>>;
    fn next(&mut self) -> Option<Self::Item> {
        if self.left == 0 {
            return None;
        }
        let want = self.step.min(self.left);
        let mut data = Vec::with_capacity(want as usize);
        if let Err(e) = (&self.f).take(want).read_to_end(&mut data) {
            self.left = 0;
            return Some(Err(io(&e)));
        }
        if data.is_empty() {
            self.left = 0;
            return None;
        }
        data.truncate(data.len() - data.len() % self.info.frame_bytes() as usize);
        self.left -= data.len() as u64;
        Some(Ok(to16(data, &self.info)))
    }
}

/// 16 ビットにした音を、少しずつ返す。start_frame から読む（途中から再生するとき）。
pub fn read_chunks(path: &Path, info: &WavInfo, chunk_bytes: usize, start_frame: i64) -> Result<Chunks> {
    let frame = info.frame_bytes();
    let step = frame.max(chunk_bytes as u64 - chunk_bytes as u64 % frame);
    let start = start_frame.clamp(0, info.frames() as i64) as u64 * frame;
    let mut f = File::open(path).map_err(|e| PcError::open(&e, path))?;
    f.seek(SeekFrom::Start(info.data_offset + start)).map_err(|e| io(&e))?;
    let left = info.data_size - info.data_size % frame - start;
    Ok(Box::new(Reader { f, info: info.clone(), step, left }))
}

fn to16(data: Vec<u8>, info: &WavInfo) -> Vec<u8> {
    match (info.is_float, info.bits) {
        (true, bits) => pcm::from_float(&data, bits as usize / 8),
        (_, 16) => data,
        (_, 8) => pcm::from_u8(&data),
        (_, 24) => pcm::from_s24(&data),
        _ => pcm::from_s32(&data),
    }
}

/// 16 ビット PCM の WAV を書く。閉じるときに大きさを書き込む。
pub struct WavWriter { pub path: PathBuf, rate: u32, channels: u32, size: u64, f: Option<File> }

impl WavWriter {
    pub fn new(path: &Path, rate: u32, channels: u32) -> Result<Self> {
        if !(RATE_RANGE.0..=RATE_RANGE.1).contains(&rate) || !(1..=MAX_CHANNELS).contains(&channels) {
            return Err(encode(format!("この周波数・チャンネル数（{} Hz・{channels}）では WAV にできません", py::comma(rate))));
        }
        let f = OpenOptions::new().write(true).create_new(true).open(path).map_err(|e| PcError::open(&e, path))?;
        let mut w = WavWriter { path: path.into(), rate, channels, size: 0, f: Some(f) };
        if let Err(e) = w.header() { // 書きかけを残さない
            w.abort();
            let _ = std::fs::remove_file(path);
            return Err(e);
        }
        Ok(w)
    }

    fn header(&mut self) -> Result<()> {
        let (size, align) = (self.size as u32, self.channels * 2);
        let mut h = Vec::with_capacity(44);
        h.extend_from_slice(b"RIFF");
        h.extend_from_slice(&(36 + size).to_le_bytes());
        h.extend_from_slice(b"WAVEfmt ");
        h.extend_from_slice(&16u32.to_le_bytes());
        h.extend_from_slice(&FORMAT_PCM.to_le_bytes());
        h.extend_from_slice(&(self.channels as u16).to_le_bytes());
        h.extend_from_slice(&self.rate.to_le_bytes());
        h.extend_from_slice(&(self.rate * align).to_le_bytes());
        h.extend_from_slice(&(align as u16).to_le_bytes());
        h.extend_from_slice(&16u16.to_le_bytes());
        h.extend_from_slice(b"data");
        h.extend_from_slice(&size.to_le_bytes());
        self.raw(&h)
    }

    fn raw(&mut self, data: &[u8]) -> Result<()> {
        match &mut self.f {
            Some(f) => f.write_all(data).map_err(|e| io(&e)),
            None => Err(PcError::value("write to closed file")),
        }
    }

    pub fn write(&mut self, data: &[u8]) -> Result<()> {
        #[cfg(test)]
        fail::check()?;
        if self.size + data.len() as u64 > MAX_DATA {
            return Err(encode("WAV にできる大きさ（4GB）を超えます。M4A か MP3 で保存してください"));
        }
        self.raw(data)?;
        self.size += data.len() as u64;
        Ok(())
    }

    pub fn close(&mut self) -> Result<()> {
        let Some(f) = &mut self.f else { return Ok(()) };
        let r = f.seek(SeekFrom::Start(0)).map_err(|e| io(&e)).and_then(|_| self.header());
        self.f = None;
        r
    }

    pub fn abort(&mut self) { self.f = None; }
}

/// 試験用：n 回目の書き込みを「空き容量が無い」で失敗させる
#[cfg(test)]
pub(crate) mod fail {
    use super::*;
    use std::cell::Cell;
    thread_local! { pub static AT: Cell<i32> = const { Cell::new(0) }; }
    pub fn check() -> Result<()> {
        AT.with(|a| {
            a.set(a.get() - 1);
            if a.get() == 0 { Err(io(&std::io::Error::from_raw_os_error(if cfg!(windows) { 112 } else { 28 }))) } else { Ok(()) }
        })
    }
}
