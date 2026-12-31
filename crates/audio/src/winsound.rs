//! WAV を鳴らす・止める（Python の winsound.PlaySound と同じ呼び出し）。鳴らせるのは Windows だけ。

use std::path::Path;

use pc_base::errors::Result;

/// この環境で鳴らせるか（`winsound is not None`）
pub fn is_available() -> bool { cfg!(windows) }

/// 鳴らし始めてすぐ戻る。`PlaySound(path, SND_FILENAME | SND_ASYNC)`
pub fn play(path: &Path) -> Result<()> { imp::play_sound(Some(path)) }

/// 鳴っている音を止める。`PlaySound(None, 0)`（失敗は気にしない）
pub fn stop() { let _ = imp::play_sound(None); }

#[cfg(windows)]
mod imp {
    use super::*;
    use pc_base::errors::{Kind, PcError};
    use windows::core::{HSTRING, PCWSTR};
    use windows::Win32::Media::Audio::{PlaySoundW, SND_ASYNC, SND_FILENAME, SND_FLAGS};

    pub fn play_sound(path: Option<&Path>) -> Result<()> {
        let name = path.map(|p| HSTRING::from(p.as_os_str()));
        let (ptr, flags) = match &name {
            Some(n) => (PCWSTR(n.as_ptr()), SND_FILENAME | SND_ASYNC),
            None => (PCWSTR::null(), SND_FLAGS(0)),
        };
        if unsafe { PlaySoundW(ptr, None, flags) }.as_bool() { Ok(()) } else {
            Err(PcError::new(Kind::Other("RuntimeError"), "Failed to play sound"))
        }
    }
}

#[cfg(not(windows))]
mod imp {
    use super::*;
    use pc_base::errors::{Kind, PcError};
    pub fn play_sound(_: Option<&Path>) -> Result<()> { Err(PcError::new(Kind::Other("RuntimeError"), "再生は Windows だけです")) }
}
