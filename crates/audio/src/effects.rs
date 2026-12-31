//! 音声の加工（音量・ノイズゲート・無音を詰める・フェード・切り取り・分割・結合・左右）。
//!
//! かける順（いつも同じ）: 結合 → 左右 → 切り取り → 無音を詰める → ノイズゲート → 音量 → フェード → 分割
//!
//! しくみ（ファイルを 2 回読む。長い録音でもメモリを使いすぎない）:
//!   1 回目  約 5 ミリ秒ずつのかたまりで、左右の変換をしてから、いちばん大きい値と音の大きさを測る
//!   計算    かたまりごとに「残すか」と「倍率」を決める（plan.rs）
//!   2 回目  残すかたまりに倍率を掛けて書き出す（分割するときは、決めた長さごとに別のファイルへ。process.rs）

use pc_base::errors::{PcError, Result};
use serde_json::{json, Value};

use crate::pynum::{self, fixed, general, signed};
use crate::{boost, pcm};

pub use crate::plan::{make_plan, Plan};
pub use crate::preview::{gettempdir, make_preview, render_clip, write_clip, Preview, CLIP_READ_LIMIT, PREVIEW_SCAN_SECONDS, PREVIEW_SECONDS};
pub use crate::process::{decide, measure, process, Measured, Output, Settled, Stats};

// --- 音量
pub const VOL_NONE: &str = "none";
pub const VOL_BOOST: &str = "boost";
pub const VOL_NORMALIZE: &str = "normalize";
pub const VOL_GAIN: &str = "gain";
pub const VOLUME_CHOICES: [(&str, &str); 4] =
    [(VOL_NONE, "そのまま"), (VOL_BOOST, "小さい声を聞きやすく"), (VOL_NORMALIZE, "ノーマライズ"), (VOL_GAIN, "dB を指定")];
pub const GAIN_RANGE: (f64, f64) = (-30.0, 30.0);
/// ノーマライズで上げる上限（ほとんど無音の録音で雑音だけが大きくならないように）
pub const NORMALIZE_LIMIT_DB: f64 = 40.0;

// --- 左右
pub const CH_KEEP: &str = "keep";
pub const CH_MONO: &str = "mono";
pub const CH_LEFT: &str = "left";
pub const CH_RIGHT: &str = "right";
pub const CH_SWAP: &str = "swap";
pub const CHANNEL_CHOICES: [(&str, &str); 5] = [(CH_KEEP, "そのまま"), (CH_MONO, "モノラルにする（左右を混ぜる）"),
    (CH_LEFT, "左の音を両耳に"), (CH_RIGHT, "右の音を両耳に"), (CH_SWAP, "左右を入れ替える")];

// --- 無音を詰める
pub const TRIM_NONE: &str = "";
pub const TRIM_ENDS: &str = "ends";
pub const TRIM_PAUSES: &str = "pauses";
pub const TRIM_CHOICES: [(&str, &str); 2] =
    [(TRIM_ENDS, "頭と終わりの無音を切る"), (TRIM_PAUSES, "途中の長い沈黙も短くする（1 秒以上 → 0.5 秒）")];
/// 頭と終わりに残す無音
pub const TRIM_MARGIN: f64 = 0.2;
/// これより長い沈黙を短くする
pub const PAUSE_MIN: f64 = 1.0;
/// 沈黙の前後に残す長さ（合わせて 0.5 秒）
pub const PAUSE_KEEP: f64 = 0.25;

// --- ノイズゲート
pub const GATE_CHOICES: [(f64, &str); 3] = [(-10.0, "少し静かに -10 dB"), (-20.0, "静かに -20 dB"), (-40.0, "ほぼ無音に -40 dB")];
/// 声が始まる少し前から開く
pub const GATE_OPEN_EARLY: f64 = 0.08;
/// 声が終わってもしばらく開いておく（語尾を切らない）
pub const GATE_HOLD: f64 = 0.3;
/// 開く速さ
pub const GATE_OPEN_SECONDS: f64 = 0.02;
/// 閉じる速さ
pub const GATE_CLOSE_SECONDS: f64 = 0.15;

/// 無音・ノイズゲートの判定に使う、音の大きさの幅
pub const FAST_ENV_SECONDS: f64 = 0.05;
/// 無音とみなす大きさを手で決めるときの範囲
pub const QUIET_RANGE: (f64, f64) = (-90.0, -10.0);
/// 無音を詰めたつなぎ目で、前後を絞るかたまりの数
pub const JOIN_RAMP_BLOCKS: usize = 3;
pub const MAX_SEGMENTS: i64 = 999;
pub const SUFFIX: &str = "_加工";

// ---------------------------------------------------------------- 設定

#[derive(Debug, Clone, PartialEq)]
pub struct Effects {
    pub volume: String,
    /// 小さい声を聞きやすく の強さ
    pub level: i64,
    /// dB を指定 のとき
    pub gain_db: f64,
    pub gate: bool,
    pub gate_db: f64,
    pub trim: String,
    /// 秒
    pub fade_in: f64,
    pub fade_out: f64,
    /// 秒（None は最初から）
    pub cut_start: Option<f64>,
    /// 秒（None は最後まで）
    pub cut_end: Option<f64>,
    /// 0 は分けない
    pub split_minutes: f64,
    pub join: bool,
    pub channels: String,
    pub output: String,
    /// 無音とみなす大きさ（dBFS）。None は録音ごとに自動（雑音 + 6 dB）
    pub quiet_db: Option<f64>,
}

impl Default for Effects {
    fn default() -> Self {
        Effects { volume: VOL_BOOST.into(), level: boost::DEFAULT_LEVEL, gain_db: 6.0, gate: false, gate_db: -20.0, trim: TRIM_NONE.into(),
            fade_in: 0.0, fade_out: 0.0, cut_start: None, cut_end: None, split_minutes: 0.0, join: false, channels: CH_KEEP.into(),
            output: boost::SAME.into(), quiet_db: None }
    }
}

fn inside(v: f64, range: (f64, f64)) -> bool { range.0 <= v && v <= range.1 }

impl Effects {
    pub fn validate(&self) -> Result<()> {
        if self.volume == VOL_GAIN && !inside(self.gain_db, GAIN_RANGE) {
            return Err(PcError::value(format!("音量は {}〜{} dB で指定してください", signed(GAIN_RANGE.0, 0), signed(GAIN_RANGE.1, 0))));
        }
        if self.fade_in < 0.0 || self.fade_out < 0.0 || self.fade_in > 600.0 || self.fade_out > 600.0 {
            return Err(PcError::value("フェードの秒数は 0〜600 で指定してください"));
        }
        if let (Some(a), Some(b)) = (self.cut_start, self.cut_end) {
            if b <= a {
                return Err(PcError::value("切り取りの終わりは、始まりより後にしてください"));
            }
        }
        if self.split_minutes != 0.0 && !inside(self.split_minutes, (0.5, 600.0)) {
            return Err(PcError::value("分割は 0.5〜600 分ごとで指定してください"));
        }
        if self.quiet_db.is_some_and(|q| !inside(q, QUIET_RANGE)) {
            return Err(PcError::value(format!("無音とみなす大きさは {}〜{} dB で指定してください", fixed(QUIET_RANGE.0, 0), fixed(QUIET_RANGE.1, 0))));
        }
        Ok(())
    }

    pub fn cutting(&self) -> bool { self.cut_start.is_some() || self.cut_end.is_some() }

    pub fn is_boost_only(&self) -> bool {
        self.volume == VOL_BOOST && !self.gate && self.trim.is_empty() && self.fade_in == 0.0 && self.fade_out == 0.0
            && !self.cutting() && self.split_minutes == 0.0 && !self.join && self.channels == CH_KEEP
    }

    pub fn suffix(&self) -> &'static str { if self.is_boost_only() { boost::SUFFIX } else { SUFFIX } }

    /// 何をしたか（ログ・CSV・画面に出す）。失敗するのは、切り取りの時間が無限大のときだけ。
    pub fn describe(&self) -> Result<String> {
        let mut parts: Vec<String> = vec![];
        if self.join {
            parts.push("結合".into());
        }
        if self.channels != CH_KEEP {
            parts.push(CHANNEL_CHOICES.iter().find(|c| c.0 == self.channels).map_or(self.channels.as_str(), |c| c.1).into());
        }
        if self.cutting() {
            let end = self.cut_end.map_or(Ok("最後".into()), try_format_time)?;
            parts.push(format!("切り取り {}〜{end}", try_format_time(self.cut_start.unwrap_or(0.0))?));
        }
        if !self.trim.is_empty() {
            parts.push(if self.trim == TRIM_PAUSES { "無音を詰める（途中も）" } else { "頭と終わりの無音を切る" }.into());
        }
        if self.gate {
            parts.push(format!("ノイズゲート {} dB", fixed(self.gate_db, 0)));
        }
        if let (true, Some(q)) = (!self.trim.is_empty() || self.gate, self.quiet_db) {
            parts.push(format!("無音とみなす大きさ {} dB", fixed(q, 0)));
        }
        match self.volume.as_str() {
            VOL_BOOST => parts.push(format!("小さい声を聞きやすく（強さ {}）", boost::clamp_level(self.level))),
            VOL_NORMALIZE => parts.push("ノーマライズ".into()),
            VOL_GAIN => parts.push(format!("音量 {} dB", signed(self.gain_db, 1))),
            _ => {}
        }
        if self.fade_in != 0.0 || self.fade_out != 0.0 {
            parts.push(format!("フェード（始め {} 秒・終わり {} 秒）", general(self.fade_in), general(self.fade_out)));
        }
        if self.split_minutes != 0.0 {
            parts.push(format!("{} 分ごとに分割", general(self.split_minutes)));
        }
        Ok(if parts.is_empty() { "加工なし".into() } else { parts.join("・") })
    }

    /// 試しに聴く用（時間を変える加工は外す）。
    pub fn for_preview(&self) -> Effects {
        Effects { trim: TRIM_NONE.into(), fade_in: 0.0, fade_out: 0.0, cut_start: None, cut_end: None, split_minutes: 0.0, join: false,
            output: boost::SAME.into(), ..self.clone() }
    }

    /// ログに残す形（`dataclasses.asdict`）
    pub fn to_json(&self) -> Value {
        json!({"volume": self.volume, "level": self.level, "gain_db": self.gain_db, "gate": self.gate, "gate_db": self.gate_db,
            "trim": self.trim, "fade_in": self.fade_in, "fade_out": self.fade_out, "cut_start": self.cut_start, "cut_end": self.cut_end,
            "split_minutes": self.split_minutes, "join": self.join, "channels": self.channels, "output": self.output, "quiet_db": self.quiet_db})
    }
}

/// このツールが保存したファイルの名前か（次に探すとき対象にしない）。
pub fn is_output_name(stem: &str) -> bool {
    thread_local!(static NAME: regex::Regex = regex::Regex::new(r"_(?:音量アップ|加工)(?:_\d{2,3})?\n?$").unwrap());
    NAME.with(|r| r.is_match(stem))
}

/// 「90」「12:30」「1:02:03」「12:30.5」を秒にする。空なら None。
pub fn parse_time(text: &str) -> Result<Option<f64>> {
    let text = pynum::strip(text).replace('：', ":");
    if text.is_empty() {
        return Ok(None);
    }
    let digits = |s: &str| !s.is_empty() && s.chars().all(|c| pynum::digit(c).is_some());
    let number = |p: &str| {
        let ok = match p.split_once('.') { Some((a, b)) => digits(a) && digits(b), None => digits(p) };
        if ok { pynum::ascii_digits(p).parse::<f64>().ok() } else { None }
    };
    let parts: Vec<Option<f64>> = text.split(':').map(number).collect();
    if parts.len() > 3 || parts.contains(&None) {
        return Err(PcError::value(format!("時間は「12:30」「1:02:03」「90」の形で入力してください（{text}）")));
    }
    Ok(Some(parts.into_iter().flatten().fold(0.0, |s, p| s * 60.0 + p)))
}

/// 秒を「12:30」「1:02:03.5」の形にする。None は空。
pub fn format_time(seconds: impl Into<Option<f64>>) -> String {
    seconds.into().and_then(|s| try_format_time(s).ok()).unwrap_or_default()
}

/// 無限大・NaN のときは、前の版と同じエラーにする
#[track_caller]
pub(crate) fn try_format_time(seconds: f64) -> Result<String> {
    // 0.1 秒に丸めてから分ける（4.99 秒 → 0:05.0。繰り上がりを落とさない）
    let tenths = pynum::round_int(pynum::max(0.0, seconds) * 10.0)?;
    let (whole, tenth) = (tenths / 10, tenths % 10);
    let mut text = if whole >= 3600 {
        format!("{}:{:02}:{:02}", whole / 3600, whole / 60 % 60, whole % 60)
    } else {
        format!("{}:{:02}", whole / 60, whole % 60)
    };
    if tenth != 0 {
        text += &format!(".{tenth}");
    }
    Ok(text)
}

pub fn out_channels(source_channels: u32, mode: &str) -> u32 {
    match mode {
        CH_MONO => 1,
        CH_LEFT | CH_RIGHT | CH_SWAP => if source_channels >= 2 { 2 } else { 1 },
        _ => source_channels,
    }
}

/// 左右の変換をして、target チャンネルにする。
pub fn convert<'a>(block: &'a [u8], channels: u32, mode: &str, target: u32) -> Result<std::borrow::Cow<'a, [u8]>> {
    let n = channels as usize;
    let out = if mode == CH_MONO || (mode == CH_KEEP && target == 1 && channels > 1) {
        pcm::mix_mono(block, n)
    } else if mode == CH_LEFT || mode == CH_RIGHT {
        let mono = pcm::channel(block, n, usize::from(mode == CH_RIGHT && channels != 1));
        if target == 2 { pcm::to_stereo(&mono) } else { mono }
    } else if mode == CH_SWAP && channels >= 2 {
        pcm::first_two(block, n, true)
    } else if channels == target {
        return Ok(block.into());
    } else if channels == 1 && target == 2 {
        pcm::to_stereo(block)
    } else if channels > 2 && target == 2 {
        pcm::first_two(block, n, false)
    } else {
        return Err(crate::errors::decode(format!("{channels} チャンネルの音を {target} チャンネルにできません")));
    };
    Ok(out.into())
}
