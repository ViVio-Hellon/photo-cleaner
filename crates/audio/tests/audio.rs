//! 前の版の tests/test_audio.py の場面（画面のものを除く）。書き込みの失敗・確かめの失敗・ゲートの計算は src/robust.rs。
use std::cell::RefCell;
use std::f64::consts::PI;
use std::path::{Path, PathBuf};

use pc_audio::boost::{self, AudioInfo};
use pc_audio::effects::{self as fx, Effects, Plan, Stats};
use pc_audio::errors::{codec_unavailable, decode, Kind, PcError, Result};
use pc_audio::waveform::{self as wf, Waveform};
use pc_audio::{batch, mf, pcm, view, wav};
use pc_base::diagnostics as dg;
use pc_base::errors::Cancel;
use pc_base::file_utils::sha256_file;

const RATE: usize = 16000;

/// 終わったら消える作業フォルダ
struct Dir(PathBuf);

impl Dir {
    fn new(name: &str) -> Dir {
        let d = std::env::temp_dir().join(format!("pc-audio-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&d);
        std::fs::create_dir_all(&d).unwrap();
        Dir(d)
    }
    fn join(&self, p: &str) -> PathBuf { self.0.join(p) }
}

impl Drop for Dir {
    fn drop(&mut self) { let _ = std::fs::remove_dir_all(&self.0); }
}

/// 種を決めた乱数（0〜1）と、正規分布に近い雑音
struct Rng(u64);

impl Rng {
    fn unit(&mut self) -> f64 {
        self.0 = self.0.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
        (self.0 >> 11) as f64 / (1u64 << 53) as f64
    }
    fn int(&mut self, a: i64, b: i64) -> i64 { a + (self.unit() * (b - a + 1) as f64) as i64 }
    fn gauss(&mut self, s: f64) -> f64 { s * ((0..12).map(|_| self.unit()).sum::<f64>() - 6.0) }
}

fn clip(v: f64) -> i16 { v.clamp(-32768.0, 32767.0) as i16 }

/// 話す（小さい声・大きい声）・黙るをくり返す音。たまに大きな「ドン」も入る。
fn tone(seconds: f64, rate: usize, channels: usize, seed: u64) -> Vec<i16> {
    let mut r = Rng(seed);
    let amp = |db: f64| 32768.0 * 10f64.powf(db / 20.0);
    let n = (seconds * rate as f64) as usize;
    let mut out = vec![];
    for i in 0..n {
        let t = i as f64 / rate as f64;
        let mut v = r.gauss(amp(-65.0));
        if (t * 2.0) as i64 % 3 != 0 {
            v += amp(-40.0) * 2f64.sqrt() * if (t / 2.0) as i64 % 2 != 0 { 1.0 } else { 0.4 } * (2.0 * PI * 200.0 * t).sin();
        }
        if i == (seconds * rate as f64 * 0.6) as usize {
            v = 30000.0;
        }
        out.extend(std::iter::repeat_n(clip(v), channels));
    }
    out
}

/// 4 秒話して 6 秒黙る、をくり返す音
fn speak_and_pause(seconds: usize, amp: f64, seed: u64) -> Vec<i16> {
    let mut r = Rng(seed);
    (0..seconds * RATE).map(|i| {
        let t = i as f64 / RATE as f64;
        let voice = if t % 10.0 < 4.0 { amp * (2.0 * PI * 200.0 * t).sin() } else { 0.0 };
        clip(r.gauss(20.0) + voice)
    }).collect()
}

fn write_wav(path: PathBuf, values: &[i16], rate: usize, channels: u32) -> PathBuf {
    let mut w = wav::WavWriter::new(&path, rate as u32, channels).unwrap();
    w.write(&pcm::to_bytes(values)).unwrap();
    w.close().unwrap();
    path
}

fn read_values(path: &Path) -> Vec<i16> {
    let info = wav::probe(path).unwrap();
    pcm::to_array(&wav::read_chunks(path, &info, wav::CHUNK_BYTES, 0).unwrap().flat_map(Result::unwrap).collect::<Vec<u8>>())
}

fn rms_db(v: &[i16]) -> f64 {
    let mean = v.iter().map(|&v| (v as f64).powi(2)).sum::<f64>() / v.len() as f64;
    10.0 * (mean.max(1e-9) / 32768f64.powi(2)).log10()
}

fn peak(v: &[i16]) -> i32 { v.iter().map(|&v| (v as i32).abs()).max().unwrap() }

fn near(a: f64, b: f64, delta: f64) { assert!((a - b).abs() <= delta, "{a} と {b} が {delta} より離れている"); }

fn probe(p: &Path) -> AudioInfo { boost::probe(p, None).unwrap() }

fn run(items: &[AudioInfo], folder: PathBuf, e: &Effects) -> Result<Vec<fx::Output>> { fx::process(items, &folder, e, &Cancel::new(), None) }

fn none() -> Effects { Effects { volume: fx::VOL_NONE.into(), ..Default::default() } }

fn planned(items: &[AudioInfo], e: &Effects) -> (Vec<Option<u32>>, Stats, Plan, Waveform) {
    let m = fx::measure(items, e, &Cancel::new(), None, 1.0).unwrap();
    let plan = fx::make_plan(&m.stats.peaks, &m.stats.squares, &m.stats.frames, m.stats.rate, e).unwrap();
    let wave = wf::build(&m.stats, &plan);
    (m.rates, m.stats, plan, wave)
}

fn files(folder: &Path) -> Vec<String> {
    let mut v: Vec<String> = std::fs::read_dir(folder).map(|d| d.map(|e| e.unwrap().file_name().into_string().unwrap()).collect()).unwrap_or_default();
    v.sort();
    v
}

/// 会議.wav を 1 つ置いた作業フォルダ
fn meeting(name: &str, seconds: usize) -> (Dir, Vec<i16>, AudioInfo) {
    let d = Dir::new(name);
    let v = speak_and_pause(seconds, 3000.0, 5);
    let info = probe(&write_wav(d.join("会議.wav"), &v, RATE, 1));
    (d, v, info)
}

fn digest(p: &Path) -> String { sha256_file(p, None, 1 << 20).unwrap() }

// ---------------------------------------------------------------- PCM・WAV

#[test]
fn gain_matches_simple_calculation_and_never_clips() {
    let mut r = Rng(3);
    for _ in 0..200 {
        let n = [1, 2, 7, 160, 999][r.int(0, 4) as usize];
        let amp = [5, 300, 12000, 32767][r.int(0, 3) as usize];
        let mut v: Vec<i16> = (0..n).map(|_| r.int(-amp, amp) as i16).collect();
        if r.unit() < 0.2 {
            v[0] = -32768;
        }
        let gain = r.int(0, 60 * pcm::GAIN_ONE as i64) as i32;
        let safe = pcm::safe_gain(gain, peak(&v));
        let want: Vec<i16> = v.iter().map(|&v| ((v as i64 * safe as i64 + 2048) >> 12) as i16).collect();
        assert_eq!(pcm::to_array(&pcm::apply_gain(&pcm::to_bytes(&v), gain, peak(&v)).unwrap()), want);
    }
    assert!(pcm::apply_gain(b"", 9000, 0).unwrap().is_empty());
}

#[test]
fn conversions_to_16_bit() {
    let arr = |b: Vec<u8>| pcm::to_array(&b);
    assert_eq!(arr(pcm::from_u8(&[0, 128, 255])), [-32768, 0, 32512]);
    let s24: Vec<u8> = [-32768i32, 0, 1234].iter().flat_map(|v| (v << 8).to_le_bytes()[..3].to_vec()).collect();
    assert_eq!(arr(pcm::from_s24(&s24)), [-32768, 0, 1234]);
    let s32: Vec<u8> = [-32768i32, 5, 32767].iter().flat_map(|v| (v << 16).to_le_bytes()).collect();
    assert_eq!(arr(pcm::from_s32(&s32)), [-32768, 5, 32767]);
    let f32s = |v: &[f32]| v.iter().flat_map(|v| v.to_le_bytes()).collect::<Vec<u8>>();
    assert_eq!(arr(pcm::from_float(&f32s(&[-2.0, 0.0, 0.5, 1.5]), 4)), [-32768, 0, 16384, 32767]);
    // NaN・無限大でも落ちない
    assert_eq!(arr(pcm::from_float(&f32s(&[0.5, f32::NAN, f32::INFINITY, -f32::INFINITY, -0.25]), 4)), [16384, 0, 32767, -32768, -8192]);
}

fn raw_wav(path: PathBuf, tag: u16, bits: u16, body: &[u8], extensible: bool, extra: &[u8]) -> PathBuf {
    let align = bits / 8;
    let mut fmt = vec![];
    for v in [if extensible { 0xFFFE } else { tag }, 1] { fmt.extend(v.to_le_bytes()); }
    for v in [8000u32, 8000 * align as u32] { fmt.extend(v.to_le_bytes()); }
    for v in [align, bits] { fmt.extend(v.to_le_bytes()); }
    if extensible {
        for v in [22, bits, 0, 0, tag] { fmt.extend(v.to_le_bytes()); }
        fmt.extend([0; 14]);
    }
    let size = |n: usize| (n as u32).to_le_bytes();
    let chunks = [b"fmt ", &size(fmt.len())[..], &fmt, extra, b"data", &size(body.len()), body].concat();
    std::fs::write(&path, [b"RIFF", &size(4 + chunks.len())[..], b"WAVE", &chunks].concat()).unwrap();
    path
}

#[test]
fn wav_round_trip_and_kinds() {
    let d = Dir::new("kinds");
    let v = tone(1.0, RATE, 1, 1);
    let p = write_wav(d.join("a.wav"), &v, RATE, 1);
    let i = wav::probe(&p).unwrap();
    assert_eq!((i.rate, i.channels, i.bits, i.frames()), (16000, 1, 16, v.len() as u64));
    assert_eq!(read_values(&p), v);
    let body: Vec<u8> = [100i32, -200].iter().flat_map(|v| (v << 8).to_le_bytes()[..3].to_vec()).collect();
    assert_eq!(read_values(&raw_wav(d.join("b.wav"), 1, 24, &body, false, b"LIST\x03\0\0\0abc\0")), [100, -200]); // 奇数の大きさの付属情報
    let body: Vec<u8> = [0.25f32, -0.25].iter().flat_map(|v| v.to_le_bytes()).collect();
    assert_eq!(read_values(&raw_wav(d.join("c.wav"), 3, 32, &body, true, b"")), [8192, -8192]);
}

#[test]
fn broken_and_unsupported() {
    let d = Dir::new("broken");
    let bad = d.join("bad.wav");
    std::fs::write(&bad, b"RIFF\0\0\0\0WAVEjunk").unwrap();
    assert_eq!(wav::probe(&bad).unwrap_err().kind, Kind::AudioDecode);
    assert_eq!(wav::probe(&raw_wav(d.join("adpcm.wav"), 2, 4, &[0; 10], false, b"")).unwrap_err().kind, Kind::AudioDecode);
    assert_eq!(dg::classify(&decode("x")), "E502");
    assert_eq!(dg::classify(&codec_unavailable("x")), "E501");
}

#[test]
fn cut_off_recording_reads_what_is_there() {
    let d = Dir::new("cut");
    let p = write_wav(d.join("cut.wav"), &tone(0.5, RATE, 1, 1), RATE, 1);
    let data = std::fs::read(&p).unwrap();
    std::fs::write(&p, &data[..data.len() - 101]).unwrap(); // 録音の途中で切れた（大きさの欄は元のまま）
    assert_eq!(read_values(&p).len(), (data.len() - 101 - 44) / 2);
}

#[test]
fn absurd_header_values_are_refused_and_leave_nothing() {
    let (d, _, info) = meeting("absurd", 1);
    let mut data = std::fs::read(&info.path).unwrap();
    data[24..28].copy_from_slice(&0x7FFFFFFFu32.to_le_bytes()); // 周波数がありえない値
    let bad = d.join("壊れた.wav");
    std::fs::write(&bad, data).unwrap();
    assert_eq!(wav::probe(&bad).unwrap_err().kind, Kind::AudioDecode);
    assert_eq!(wav::WavWriter::new(&d.join("x.wav"), 0x7FFFFFFF, 1).err().unwrap().kind, Kind::AudioEncode);
    assert!(!d.join("x.wav").exists());
}

#[test]
fn detect_by_content() {
    let cases: [(&[u8], Option<&str>); 9] = [(b"RIFF\0\0\0\0WAVEfmt ", Some("wav")), (b"ID3\x04", Some("mp3")), (&[0xFF, 0xFB, 0x90], Some("mp3")),
        (&[0xFF, 0xF1, 0x50], Some("aac")), (b"\0\0\0\x20ftypM4A ", Some("m4a")), (b"\0\0\0\x20ftyp3gp4", Some("3gp")),
        (&[0x30, 0x26, 0xb2, 0x75, 0x8e, 0x66, 0xcf, 0x11], Some("wma")), (b"fLaC", Some("flac")), (b"\x89PNG\r\n", None)];
    for (head, want) in cases {
        assert_eq!(boost::detect(head), want);
    }
    for (source, choice, want) in [("wav", "same", "wav"), ("mp3", "same", "mp3"), ("wma", "same", "m4a"), ("wav", "mp3", "mp3")] {
        assert_eq!(boost::output_kind(source, choice), want);
    }
}

// ---------------------------------------------------------------- 小さい声を聞きやすく

#[test]
fn quiet_voice_is_raised_and_loud_sound_is_limited() {
    let data = pcm::to_bytes(&tone(8.0, RATE, 1, 1));
    let size = boost::block_frames(RATE as u32) as usize * 2;
    let (peaks, squares): (Vec<i32>, Vec<f64>) = data.chunks(size).map(pcm::block_stats).unzip();
    let frames: Vec<u32> = data.chunks(size).map(|c| c.len() as u32 / 2).collect();
    let block = boost::block_seconds(RATE as u32);
    let ceiling = 32768.0 * 10f64.powf(boost::CEILING_DB / 20.0);
    let mut last = 6.0;
    for level in boost::LEVELS {
        let plan = fx::make_plan(&peaks, &squares, &frames, RATE as u32, &Effects { level, ..Default::default() }).unwrap();
        for (&p, &g) in peaks.iter().zip(&plan.gains) {
            assert!(p as f64 * g as f64 / 4096.0 <= (ceiling + 1.0).max(p as f64)); // どこも割れない（元より上げて超えない）
        }
        for w in plan.gains_db.windows(2) {
            assert!(w[1] - w[0] <= 2.0 * boost::RELEASE_DB_PER_SECOND * block + 1e-6); // ゆっくり上げる
            assert!(w[1] - w[0] >= -2.0 * boost::ATTACK_DB_PER_SECOND * block - 1e-6); // 少しずつ下げる
        }
        assert!(plan.typical_gain_db() > 6.0 && plan.typical_gain_db() >= last); // 強いほど大きく
        last = plan.typical_gain_db();
    }
    let silence = fx::make_plan(&[0; 50], &[0.0; 50], &[80; 50], RATE as u32, &Effects { level: 5, ..Default::default() }).unwrap();
    assert!(silence.gains_db.iter().all(|&g| g == 0.0)); // 無音はそのまま
}

#[test]
fn louder_same_length_original_untouched() {
    let d = Dir::new("boost");
    let src = write_wav(d.join("会議.wav"), &tone(8.0, RATE, 1, 1), RATE, 1);
    let (before, info, steps) = (digest(&src), probe(&src), RefCell::new(vec![]));
    let step = |p: f64, _: &str| steps.borrow_mut().push(p);
    let r = boost::boost_file(&info, &d.join("out"), boost::SAME, 3, &Cancel::new(), Some(&step)).unwrap();
    assert_eq!(r.output, d.join("out").join("会議_音量アップ.wav"));
    assert_eq!(digest(&src), before); // 元は変えない
    let (out, original) = (read_values(&r.output), read_values(&src));
    assert_eq!(out.len(), original.len());
    // 割れない：上げた所は -1 dB まで。元から -1 dB を超えていた所（ドンという音）は元の大きさのまま
    let ceiling = 32768.0 * 10f64.powf(boost::CEILING_DB / 20.0);
    assert!(peak(&out) as f64 <= (ceiling + 1.0).max(peak(&original) as f64));
    assert!(original.iter().zip(&out).all(|(&a, &b)| (a as f64).abs() <= ceiling || a == b));
    assert!(rms_db(&out) > rms_db(&original) + 10.0 && r.after_db > r.before_db + 10.0);
    assert!(steps.borrow().is_sorted()); // 進み具合は戻らない
    assert_eq!(files(&d.join("out")), ["会議_音量アップ.wav"]);
    let again = boost::boost_file(&info, &d.join("out"), boost::SAME, 3, &Cancel::new(), None).unwrap(); // 上書きせず、番号を付ける
    assert_ne!(again.output, r.output);
    assert!(r.output.exists());

    // 小さい声と大きい声が近づく
    let strong = read_values(&boost::boost_file(&info, &d.0, boost::WAV, 5, &Cancel::new(), None).unwrap().output);
    let gap = |v: &[i16]| rms_db(&v[41600..46400]) - rms_db(&v[17600..22400]);
    assert!(gap(&strong) < gap(&original) - 4.0);
}

#[test]
fn stereo_other_formats_and_mp3() {
    let d = Dir::new("stereo");
    let src = write_wav(d.join("stereo.wav"), &tone(2.0, 22050, 2, 1), 22050, 2);
    let r = boost::boost_file(&probe(&src), &d.0, boost::M4A, 3, &Cancel::new(), None).unwrap();
    let fake = d.join("a.mp3");
    std::fs::write(&fake, [&b"ID3\x04"[..], &[0; 100]].concat()).unwrap();
    if !mf::is_available() { // Windows の音声機能が無いときは WAV にして、知らせる
        assert_eq!(r.kind, boost::WAV);
        assert!(!r.notes.is_empty());
        assert_eq!(wav::probe(&r.output).unwrap().channels, 2);
        assert_eq!(boost::probe(&fake, None).unwrap_err().kind, Kind::AudioCodecUnavailable);
    }
}

#[test]
fn preview_is_15_seconds_with_voice() {
    let d = Dir::new("preview");
    let src = write_wav(d.join("long.wav"), &tone(30.0, RATE, 1, 4), RATE, 1);
    let p = boost::make_preview(&probe(&src), 3, Some(&d.0), &Cancel::new(), None).unwrap();
    near(p.seconds, fx::PREVIEW_SECONDS, 0.1);
    assert!(rms_db(&read_values(&p.processed)) > rms_db(&read_values(&p.original)) + 10.0);
    assert!(p.after_db > p.before_db);
    // 試聴に使うのは、音量と左右だけ
    let e = Effects { volume: fx::VOL_GAIN.into(), gain_db: 6.0, trim: fx::TRIM_PAUSES.into(), ..Default::default() };
    let (d, _, info) = meeting("preview2", 40);
    let p = fx::make_preview(&info, &e, Some(&d.0), &Cancel::new(), None).unwrap();
    near(p.after_db - p.before_db, 6.0, 0.3);
}

// ---------------------------------------------------------------- フォルダごと

#[test]
fn collect_and_boost_folder() {
    let top = Dir::new("batch");
    let dir = top.join("録音");
    std::fs::create_dir_all(dir.join("sub")).unwrap();
    write_wav(dir.join("a.wav"), &tone(2.0, RATE, 1, 1), RATE, 1);
    write_wav(dir.join("sub").join("b.wav"), &tone(2.0, RATE, 1, 2), RATE, 1);
    std::fs::write(dir.join("メモ.txt"), "x").unwrap();
    std::fs::write(dir.join("偽物.mp3"), b"not audio at all").unwrap();
    let collect = || batch::collect_audio(std::slice::from_ref(&dir), true, &Cancel::new(), None).unwrap();
    let names = |c: &batch::Collection| c.items.iter().map(|i| i.path().file_name().unwrap().to_str().unwrap().to_owned()).collect::<Vec<_>>();
    let found = collect();
    assert_eq!(names(&found), ["a.wav", "b.wav"]);
    assert_eq!(found.skipped, 1);
    assert_eq!(found.issues.iter().map(|i| i.code.as_str()).collect::<Vec<_>>(), [dg::W_NOT_AUDIO]);
    let out = batch::default_output_dir(std::slice::from_ref(&dir), None).unwrap();
    assert!(out.file_name().unwrap().to_str().unwrap().starts_with(batch::OUTPUT_PREFIX));
    let r = batch::process_many(&found.items, &Effects::default(), Some(&out), &Cancel::new(), None, Some(&top.join("logs")), "RUN").unwrap();
    assert_eq!(r.results.len(), 2);
    assert!(out.join("sub").join("b_音量アップ.wav").exists()); // 元のフォルダ構成のまま
    assert!(r.report_path.unwrap().exists());
    assert_eq!(names(&collect()), ["a.wav", "b.wav"]); // 保存したものは、次に探したときに対象にしない

    std::fs::write(dir.join("壊れた.wav"), b"RIFF\x24\0\0\0WAVEfmt \x10\0\0\0").unwrap(); // 1 件壊れていても、残りは続ける
    let found = collect();
    assert!(found.issues.iter().any(|i| i.code == "E502"));
    assert_eq!(found.items.len(), 2);
}

#[test]
fn batch_join_and_output_names_are_skipped_next_time() {
    let (d, v, info) = meeting("join-batch", 40);
    let second = write_wav(d.join("続き.wav"), &v[..RATE * 5], RATE, 1);
    let collect = || batch::collect_audio(std::slice::from_ref(&d.0), true, &Cancel::new(), None).unwrap();
    let r = batch::process_many(&collect().items, &Effects { join: true, ..none() }, Some(&d.join("out")), &Cancel::new(), None, None, "").unwrap();
    assert_eq!((r.jobs, r.results.len()), (1, 1));
    let mut sources = r.results[0].sources.clone();
    sources.sort();
    assert_eq!(sources, [info.path, second]);
    assert_eq!(collect().items.len(), 2); // 保存した「_結合_加工」は対象にしない
    assert!(fx::is_output_name("会議_加工_03") && !fx::is_output_name("加工前の会議"));
}

#[test]
fn leftover_partial_files_are_not_used_as_input() {
    let (d, _, info) = meeting("partial", 1);
    std::fs::write(d.join(".~会議_加工.partial.wav"), &std::fs::read(&info.path).unwrap()[..5000]).unwrap();
    let found = batch::collect_audio(std::slice::from_ref(&d.0), true, &Cancel::new(), None).unwrap();
    assert_eq!(found.items.iter().map(|i| i.path().to_path_buf()).collect::<Vec<_>>(), [info.path]);
    assert!(found.issues.iter().any(|i| i.code == dg::S_PARTIAL));
}

// ---------------------------------------------------------------- 加工

#[test]
fn nothing_changes_when_nothing_is_chosen_and_gain() {
    let (d, v, info) = meeting("gain", 40);
    let go = |e: &Effects, n: &str| run(std::slice::from_ref(&info), d.join(n), e).unwrap().swap_remove(0).output;
    let same = go(&none(), "out");
    assert_eq!(read_values(&same), v); // 1 つの値も変わらない
    assert_eq!(same.file_name().unwrap(), "会議_加工.wav");
    let gain = |gain_db| Effects { volume: fx::VOL_GAIN.into(), gain_db, ..Default::default() };
    near(rms_db(&read_values(&go(&gain(6.0), "g"))) - rms_db(&v), 6.0, 0.2);
    assert!(peak(&read_values(&go(&gain(30.0), "h"))) as f64 <= 32768.0 * 10f64.powf(boost::CEILING_DB / 20.0) + 1.0);
    let norm = read_values(&go(&Effects { volume: fx::VOL_NORMALIZE.into(), ..Default::default() }, "n"));
    near(20.0 * (peak(&norm) as f64 / 32768.0).log10(), boost::CEILING_DB, 0.1);
    assert_eq!(gain(99.0).validate().unwrap_err().kind, Kind::Value);
}

#[test]
fn noise_gate_quiets_pauses_only() {
    let (d, v, info) = meeting("gate", 40);
    let out = read_values(&run(&[info], d.join("out"), &Effects { gate: true, gate_db: -20.0, ..none() }).unwrap()[0].output);
    let r = RATE;
    assert!(rms_db(&out[6 * r..8 * r]) < rms_db(&v[6 * r..8 * r]) - 15.0); // 黙っている所
    near(rms_db(&out[r..3 * r]), rms_db(&v[r..3 * r]), 0.1); // 声はそのまま
    near(rms_db(&out[r / 20..r * 3 / 20]), rms_db(&v[r / 20..r * 3 / 20]), 0.5); // 声の頭を切らない
}

#[test]
fn trim_ends_and_pauses() {
    let (d, v, info) = meeting("trim", 40);
    let quiet = [&vec![0; RATE * 2][..], &v[..RATE * 10], &vec![0; RATE * 3]].concat();
    let src = probe(&write_wav(d.join("頭と終わり.wav"), &quiet, RATE, 1));
    let ends = run(&[src], d.join("e"), &Effects { trim: fx::TRIM_ENDS.into(), ..none() }).unwrap();
    near(ends[0].seconds, 4.0 + 2.0 * fx::TRIM_MARGIN, 0.1); // 話している 4 秒と、余白 0.2 秒ずつ
    let pauses = run(&[info], d.join("p"), &Effects { trim: fx::TRIM_PAUSES.into(), ..none() }).unwrap();
    near(pauses[0].seconds, 4.0 * 4.0 + 3.0 * fx::PAUSE_KEEP * 2.0 + fx::TRIM_MARGIN, 0.3); // 沈黙は 0.5 秒に
    assert!(pauses[0].notes.iter().any(|n| n.contains("詰めました")));
}

#[test]
fn cut_fade_and_split() {
    let (d, v, info) = meeting("cut-fade", 40);
    let go = |e: &Effects, n: &str| run(std::slice::from_ref(&info), d.join(n), e).unwrap();
    let cut = go(&Effects { cut_start: fx::parse_time("0:12").unwrap(), cut_end: fx::parse_time("20.5").unwrap(), ..none() }, "c");
    near(cut[0].seconds, 8.5, 0.01);
    assert_eq!(read_values(&cut[0].output)[..100], v[12 * RATE..12 * RATE + 100]);
    let fade = read_values(&go(&Effects { fade_in: 1.0, ..none() }, "f")[0].output);
    assert!(rms_db(&fade[..RATE / 10]) < rms_db(&v[..RATE / 10]) - 15.0); // 始めは小さく
    near(rms_db(&fade[2 * RATE..3 * RATE]), rms_db(&v[2 * RATE..3 * RATE]), 0.1);
    let parts = go(&Effects { split_minutes: 0.5, ..none() }, "s");
    assert_eq!(files(&d.join("s")), ["会議_加工_01.wav", "会議_加工_02.wav"]);
    assert_eq!(parts.iter().map(|p| p.seconds).collect::<Vec<_>>(), [30.0, 10.0]);
    assert_eq!([read_values(&parts[0].output), read_values(&parts[1].output)].concat(), v); // つなげば元どおり
    assert_eq!(fx::parse_time("12分").unwrap_err().kind, Kind::Value);
    assert_eq!([4.99, 59.96, 3600.0, 12.5, 0.0].map(fx::format_time), ["0:05", "1:00", "1:00:00", "0:12.5", "0:00"]);
}

#[test]
fn join_and_channels() {
    let (d, v, info) = meeting("join", 40);
    let stereo: Vec<i16> = v[..RATE * 2].iter().flat_map(|&v| [v, v.div_euclid(2)]).collect();
    let st = probe(&write_wav(d.join("ステレオ.wav"), &stereo, RATE, 2));
    let go = |mode: &str| read_values(&run(std::slice::from_ref(&st), d.join(mode), &Effects { channels: mode.into(), ..none() }).unwrap()[0].output);
    assert_eq!(go(fx::CH_MONO)[..5].to_vec(), v[..5].iter().map(|&v| ((v as i32 + (v as i32).div_euclid(2)) >> 1) as i16).collect::<Vec<_>>());
    assert_eq!(go(fx::CH_SWAP)[..4], [stereo[1], stereo[0], stereo[3], stereo[2]]);
    assert_eq!(go(fx::CH_RIGHT)[..4], [stereo[1], stereo[1], stereo[3], stereo[3]]);
    let joined = run(&[info.clone(), st], d.join("j"), &Effects { join: true, ..none() }).unwrap();
    assert_eq!(files(&d.join("j")), ["会議_結合_加工.wav"]);
    near(joined[0].seconds, 42.0, 0.01);
    assert_eq!(wav::probe(&joined[0].output).unwrap().channels, 2); // モノラルは両耳にしてつなぐ
    let other = probe(&write_wav(d.join("8k.wav"), &[0; 8000], 8000, 1));
    let e = run(&[info, other], d.join("x"), &Effects { join: true, ..Default::default() }).unwrap_err();
    assert_eq!(e.kind, Kind::AudioDecode); // 周波数の違う WAV はつなげない
}

// ---------------------------------------------------------------- 波形・途中からの再生

#[test]
fn after_matches_what_is_saved() {
    let (d, _, info) = meeting("wave", 40);
    let items = [info];
    let e = Effects { trim: fx::TRIM_PAUSES.into(), gate: true, fade_in: 1.0, ..Default::default() };
    let (rates, stats, plan, wave) = planned(&items, &e);
    let out = run(&items, d.join("out"), &e).unwrap();
    // 編集後の長さ・いちばん大きい所が、保存したファイルと同じ（見たとおりに保存される）
    near(wave.after_blocks() as f64 * wave.block_seconds, out[0].seconds, wave.block_seconds);
    let saved = read_values(&out[0].output);
    // 波形は切り捨て、保存は四捨五入なので、音によっては 1 だけ違う（前の版も、この音で 7235 と 7236 になる）
    near(*wave.after_peaks.iter().max().unwrap() as f64, peak(&saved) as f64, 1.0);
    assert_eq!(wave.after_blocks(), plan.kept_blocks() as i64);
    assert_eq!(*wave.keep_prefix.last().unwrap() as i64, wave.after_blocks());
    assert!((0..wave.blocks()).all(|k| wave.removed(k) == (plan.keep[k as usize] == 0)));
    assert_eq!(wave.after_range(0, wave.blocks()), (0, wave.after_blocks()));
    assert_eq!(wave.kept_part(0, wave.blocks()), wave.after_blocks() as f64 / wave.blocks() as f64);
    // 編集後の途中からの再生も、保存した音の同じ所
    let bf = boost::block_frames(RATE as u32) as usize;
    for j in [0, 1000, wave.after_blocks() as usize - 300] {
        let clip = fx::render_clip(&items, &rates, &stats, &plan, &e.channels, wave.after_index[j] as i64, 1.0, true, &Cancel::new()).unwrap();
        let clip = pcm::to_array(&clip);
        assert_eq!(clip, saved[j * bf..j * bf + clip.len()]);
        assert_eq!(clip.len(), RATE.min(saved.len() - j * bf));
    }
}

#[test]
fn before_clip_is_the_original_even_across_files() {
    let (d, v, info) = meeting("clip", 40);
    let v2 = speak_and_pause(10, 3000.0, 8);
    let items = [info, probe(&write_wav(d.join("続き.wav"), &v2, RATE, 1))];
    let bf = boost::block_frames(RATE as u32) as usize;
    let clip = |items: &[AudioInfo], e: &Effects, k: usize, seconds: f64| {
        let (rates, stats, plan, _) = planned(items, e);
        pcm::to_array(&fx::render_clip(items, &rates, &stats, &plan, fx::CH_KEEP, k as i64, seconds, false, &Cancel::new()).unwrap())
    };
    assert_eq!(clip(&items[..1], &none(), 1234, 2.0), v[1234 * bf..1234 * bf + 2 * RATE]);
    let join = Effects { join: true, ..none() };
    let start = planned(&items, &join).1.starts[1];
    assert_eq!(clip(&items, &join, start + 100, 1.0), v2[100 * bf..100 * bf + RATE]); // 2 つ目のファイルの 0.5 秒の所
    assert_eq!(clip(&items, &join, start - 100, 1.0), [&v[v.len() - 100 * bf..], &v2[..RATE - 100 * bf]].concat()); // つなぎ目をまたぐ
}

#[test]
fn columns_and_scales() {
    let (peaks, squares) = ([1, 5, 2, 8, 3, 0], [1.0, 3.0, 5.0, 7.0, 9.0, 11.0]);
    assert_eq!(wf::columns(&peaks, &squares, 0, 6, 3), (vec![5, 8, 3], vec![2.0, 6.0, 10.0]));
    assert_eq!(wf::columns(&peaks, &squares, 0, 2, 4).0, [1, 1, 5, 5]); // 拡大したときは同じかたまりをくり返す
    for scale in ["db", "amp"] {
        for db in [-50.0, -20.0, -3.0] {
            near(wf::db_from_height(wf::height(db, scale), scale), db, 1e-6);
        }
    }
    assert_eq!(wf::height(-90.0, "db"), 0.0);
    assert_eq!(wf::tick_step(70.0, 8), 10.0);
}

#[test]
fn manual_quiet_level_changes_what_counts_as_silence() {
    let d = Dir::new("quiet");
    // 大きい声の 20 秒と、小さい声（ささやき・遠くの声）の 20 秒
    let mixed = [speak_and_pause(20, 3000.0, 5), speak_and_pause(20, 200.0, 6)].concat();
    let items = [probe(&write_wav(d.join("大小.wav"), &mixed, RATE, 1))];
    let plan = |quiet_db| planned(&items, &Effects { trim: fx::TRIM_PAUSES.into(), quiet_db, ..none() }).2;
    let (auto, line, all) = (plan(None), plan(Some(-38.0)), plan(Some(-12.0)));
    assert!(auto.quiet_db < -40.0);
    assert_eq!(line.quiet_db, -38.0);
    assert!(line.kept_blocks() < auto.kept_blocks()); // 小さい声も「無音」とみなして、もっと詰める
    assert!(all.keep.iter().all(|&k| k == 1)); // 全部が無音になるときは詰めない
    assert!(all.notes.iter().any(|n| n == "無音だけのため、無音を詰めませんでした"));
    assert_eq!(Effects { quiet_db: Some(5.0), ..Default::default() }.validate().unwrap_err().kind, Kind::Value);
}

#[test]
fn dragging_on_the_waveform_gives_the_cut_range() {
    let (_d, _, info) = meeting("drag", 20);
    let (_, _, _, wave) = planned(&[info], &Effects { trim: fx::TRIM_PAUSES.into(), ..Default::default() });
    let all = (0, wave.blocks());
    let at = |x: f64| view::block_at(all, 800, x) as f64 * wave.block_seconds;
    near(at(200.0), 5.0, 0.3);
    near(at(400.0), 10.0, 0.3);
    // 編集後の波形の端をクリックすると、編集前の残す所になる
    let (k, _) = view::after_click(&wave, all, 800, 5.0).unwrap();
    assert!(!wave.removed(k));
}

// ---------------------------------------------------------------- 突然死しない・壊さない

#[test]
fn cancel_leaves_no_partial() {
    let (d, _, info) = meeting("cancel", 60);
    let cancel = Cancel::new();
    let stop = |part: f64, _: &str| if part > 0.6 { cancel.set() };
    let e = fx::process(&[info], &d.join("c"), &Effects { output: boost::WAV.into(), ..Default::default() }, &cancel, Some(&stop)).unwrap_err();
    assert!(e.is_cancelled());
    assert!(files(&d.join("c")).is_empty());
}

/// 自分をもう 1 つ起動して、書いている最中に強制終了する。
#[test]
fn killed_while_writing_never_leaves_a_broken_finished_file() {
    const CHILD: &str = "PC_AUDIO_KILL_TEST";
    let e = Effects { output: boost::WAV.into(), ..Default::default() };
    if let Some(dir) = std::env::var_os(CHILD) { // 子：半分まで書いたら知らせて、止められるのを待つ
        let dir = PathBuf::from(dir);
        let wait = |part: f64, _: &str| if part >= 0.5 {
            std::fs::write(dir.join("half"), b"").unwrap();
            std::thread::sleep(std::time::Duration::from_secs(60));
        };
        let _ = fx::process(&[probe(&dir.join("会議.wav"))], &dir.join("killed"), &e, &Cancel::new(), Some(&wait));
        return;
    }
    let (d, _, info) = meeting("kill", 60);
    let before = digest(&info.path);
    let mut child = std::process::Command::new(std::env::current_exe().unwrap())
        .args(["--exact", "killed_while_writing_never_leaves_a_broken_finished_file"]).env(CHILD, &d.0)
        .stdout(std::process::Stdio::null()).spawn().unwrap();
    for _ in 0..600 {
        if d.join("half").exists() { break; }
        std::thread::sleep(std::time::Duration::from_millis(50));
    }
    child.kill().unwrap();
    child.wait().unwrap();
    assert!(d.join("half").exists());
    let left = files(&d.join("killed"));
    assert!(!left.is_empty() && left.iter().all(|n| n.starts_with(".~") && n.contains(".partial")), "{left:?}"); // 完成品の名前では残らない
    assert_eq!(digest(&info.path), before);
}

/// 画面の側で、別のスレッドへ渡せること
#[test]
fn types_can_be_cloned_and_sent() {
    fn ok<T: Clone + Send + Sync + 'static>() {}
    ok::<(AudioInfo, Effects, Plan, Stats)>();
    ok::<(Waveform, fx::Output, fx::Preview, fx::Measured, fx::Settled)>();
    ok::<(batch::Collection, batch::BatchResult, pc_audio::form::Form, wav::WavInfo)>();
    fn send<T: Send + 'static>() {}
    send::<(PcError, wav::WavWriter)>();
}
