//! 音声の加工の画面（gui/audio_window.py）の、画面でない計算：入力欄 → 加工の設定、時刻の書き方。

use pc_base::errors::{PcError, Result};

use crate::boost::{M4A, MP3, SAME, WAV};
use crate::effects::*;
use crate::{mf, pynum};

/// 画面の入力（選択肢は、画面に出ている文字のまま）
#[derive(Debug, Clone, Default)]
pub struct Form {
    pub volume: String,
    pub level: i64,
    pub gain: String,
    pub gate: bool,
    pub gate_db: String,
    pub trim_on: bool,
    pub trim: String,
    pub fade: bool,
    pub fade_in: String,
    pub fade_out: String,
    pub cut: bool,
    pub cut_start: String,
    pub cut_end: String,
    pub split: bool,
    pub split_minutes: String,
    pub join: bool,
    pub channels: String,
    pub quiet: String,
    pub format: String,
}

fn number(text: &str, what: &str) -> Result<f64> {
    pynum::float(&pynum::strip(text).replace('＋', "+").replace(['－', '−'], "-"))
        .ok_or_else(|| PcError::value(format!("{what}は数字で入力してください（{text}）")))
}

/// 選択肢の文字 → 値
fn chosen<T: Copy>(choices: &[(T, &str)], label: &str) -> Result<T> {
    choices.iter().find(|c| c.1 == label).map(|c| c.0).ok_or_else(|| PcError::new(pc_base::errors::Kind::Other("StopIteration"), ""))
}

impl Form {
    /// 画面の選択から加工の設定を作る（入力がおかしければ Kind::Value）。
    pub fn effects(&self) -> Result<Effects> {
        let mut e = Effects { volume: self.volume.clone(), level: self.level, output: self.format.clone(),
            channels: chosen(&CHANNEL_CHOICES, &self.channels)?.into(), join: self.join, ..Default::default() };
        if e.volume == VOL_GAIN {
            e.gain_db = number(&self.gain, "音量（dB）")?;
        }
        if self.gate {
            e.gate = true;
            e.gate_db = chosen(&GATE_CHOICES, &self.gate_db)?;
        }
        if self.trim_on {
            e.trim = chosen(&TRIM_CHOICES, &self.trim)?.into();
        }
        if self.fade {
            let or_zero = |t: &str| number(if t.is_empty() { "0" } else { t }, "フェードの秒数");
            e.fade_in = or_zero(&self.fade_in)?;
            e.fade_out = or_zero(&self.fade_out)?;
        }
        if self.cut {
            e.cut_start = parse_time(&self.cut_start)?;
            e.cut_end = parse_time(&self.cut_end)?;
            if !e.cutting() {
                return Err(PcError::value("切り取りの始まりか終わりを入力してください"));
            }
        }
        if self.split {
            e.split_minutes = number(&self.split_minutes, "分割の長さ（分）")?;
        }
        if !pynum::strip(&self.quiet).is_empty() {
            e.quiet_db = Some(number(&self.quiet, "無音とみなす大きさ（dB）")?);
        }
        e.validate()?;
        Ok(e)
    }
}

/// 「1:02:03」「12:30」（秒の小数は丸める）
pub fn clock(seconds: f64) -> String {
    let s = seconds.round_ties_even() as i64;
    if s >= 3600 { format!("{}:{:02}:{:02}", s / 3600, s / 60 % 60, s % 60) } else { format!("{}:{:02}", s.div_euclid(60), s.rem_euclid(60)) }
}

/// 保存の形式を選んだときの説明
pub fn format_note(key: &str) -> String {
    let mut note = match key {
        SAME => "WAV・FLAC は WAV に、MP3 は MP3 に、M4A・AAC・WMA・3GP は M4A にします。",
        M4A => "iPhone・Android で再生しやすい形式です（128kbps）。",
        MP3 => "多くの機器で再生できる形式です（128kbps）。",
        WAV => "音を劣化させない形式です。ファイルは大きくなります。",
        _ => "",
    }.to_string();
    if [M4A, MP3, SAME].contains(&key) {
        if !mf::is_available() {
            note += "\nこの環境（Windows 以外）では WAV で保存します。";
        } else if key == M4A {
            note += "\nM4A にできない周波数（44.1kHz・48kHz 以外）の WAV は、WAV で保存します。";
        }
    }
    note
}

/// 音声の一覧の「周波数・左右」の欄（48 kHz・モノラル）
pub fn quality_text(rate: u32, channels: u32) -> String {
    let ch = match channels { 1 => "モノラル".into(), 2 => "ステレオ".into(), n => format!("{n}ch") };
    format!("{} kHz・{ch}", pynum::general(rate as f64 / 1000.0))
}
