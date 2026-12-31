//! 音声の加工（Python の core/audio と、音声の画面の「画面でない計算」）。
//! 標準ライブラリと Windows の音声機能だけで動く。
pub mod batch;
pub mod boost;
pub mod effects;
pub mod form;
pub mod mf;
pub mod pcm;
mod plan;
mod preview;
mod process;
pub mod pynum;
#[cfg(test)]
mod robust;
pub mod view;
pub mod wav;
pub mod waveform;
pub mod winsound;

/// 音声のエラー（種類は pc_base の Kind::Audio・AudioCodecUnavailable・AudioDecode・AudioEncode）
pub mod errors {
    pub use pc_base::errors::{Kind, PcError, Result};

    #[track_caller]
    pub fn decode(m: impl Into<String>) -> PcError { PcError::new(Kind::AudioDecode, m) }
    #[track_caller]
    pub fn encode(m: impl Into<String>) -> PcError { PcError::new(Kind::AudioEncode, m) }
    #[track_caller]
    pub fn codec_unavailable(m: impl Into<String>) -> PcError { PcError::new(Kind::AudioCodecUnavailable, m) }

    /// `except AudioError`
    pub fn is_audio_error(e: &PcError) -> bool {
        matches!(e.kind, Kind::Audio | Kind::AudioCodecUnavailable | Kind::AudioDecode | Kind::AudioEncode)
    }

    /// 開いたあとの read・write・seek の失敗（Python ではファイル名が付かない）
    #[track_caller]
    pub fn io(e: &std::io::Error) -> PcError {
        let named = PcError::open(e, std::path::Path::new(""));
        let mut info = named.os_info().cloned().unwrap_or_default();
        info.filename = None;
        PcError::os_raw(info)
    }
}

/// 進み具合（0〜1 と、いましていること）を受け取る関数
pub type Step<'a> = Option<&'a dyn Fn(f64, &str)>;
