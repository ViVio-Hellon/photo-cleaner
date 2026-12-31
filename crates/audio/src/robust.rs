//! 失敗をわざと起こす試験（書き込みの失敗・確かめの失敗）と、ゲートの計算の試験。
use std::path::{Path, PathBuf};

use pc_base::errors::Cancel;

use crate::effects::{self as fx, Effects};
use crate::{boost, plan, wav};

fn setup(name: &str) -> (PathBuf, PathBuf, Vec<u8>) {
    let dir = std::env::temp_dir().join(format!("pc-audio-{name}-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    let src = dir.join("会議.wav");
    let sound: Vec<u8> = (0..16000 * 60).flat_map(|i: i32| if i % 160_000 < 64_000 { ((i % 80 - 40) * 70) as i16 } else { (i % 7) as i16 }.to_le_bytes()).collect();
    let mut w = wav::WavWriter::new(&src, 16000, 1).unwrap();
    w.write(&sound).unwrap();
    w.close().unwrap();
    let bytes = std::fs::read(&src).unwrap();
    (dir, src, bytes)
}

fn files(folder: &Path) -> Vec<String> {
    std::fs::read_dir(folder).map(|d| d.map(|e| e.unwrap().file_name().into_string().unwrap()).collect()).unwrap_or_default()
}

#[test]
fn write_failure_leaves_no_partial_and_keeps_original() {
    let (dir, src, bytes) = setup("full");
    let items = [boost::probe(&src, None).unwrap()];
    let fails = |at: i32, folder: &str, e: Effects| {
        wav::fail::AT.with(|a| a.set(at));
        let e = fx::process(&items, &dir.join(folder), &Effects { output: boost::WAV.into(), ..e }, &Cancel::new(), None).unwrap_err();
        wav::fail::AT.with(|a| a.set(0));
        assert_eq!(e.type_name(), "OSError");
    };
    fails(20, "full", Effects::default());
    assert!(files(&dir.join("full")).is_empty());
    // 分割の 2 つ目で失敗：1 つ目は完成品のまま、書きかけは残さない
    fails(70, "split", Effects { volume: fx::VOL_NONE.into(), split_minutes: 0.5, ..Default::default() });
    assert_eq!(files(&dir.join("split")), ["会議_加工_01.wav"]);
    assert_eq!(wav::probe(&dir.join("split").join("会議_加工_01.wav")).unwrap().seconds(), 30.0);
    assert_eq!(std::fs::read(&src).unwrap(), bytes);
    std::fs::remove_dir_all(&dir).unwrap();
}

#[test]
fn failed_check_leaves_no_partial() {
    let (dir, src, _) = setup("verify");
    boost::VERIFY_FAILS.with(|v| v.set(true));
    let r = fx::process(&[boost::probe(&src, None).unwrap()], &dir.join("v"), &Effects { output: boost::WAV.into(), ..Default::default() }, &Cancel::new(), None);
    boost::VERIFY_FAILS.with(|v| v.set(false));
    assert_eq!(r.unwrap_err().message, "長さが合いません");
    assert!(files(&dir.join("v")).is_empty());
    std::fs::remove_dir_all(&dir).unwrap();
}

#[test]
fn gate_curve_is_the_same_as_the_simple_way() {
    let mut x = 4u64;
    let silent: Vec<bool> = (0..3000).map(|_| {
        x = x.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
        (x >> 33) % 10 < 7
    }).collect();
    let (block, n) = (0.005, silent.len());
    let (early, hold) = ((fx::GATE_OPEN_EARLY / block) as usize, (fx::GATE_HOLD / block) as usize);
    let mut simple = vec![-20.0f64; n];
    for k in (0..n).filter(|&k| !silent[k]) {
        simple[k.saturating_sub(early)..n.min(k + hold + 1)].fill(0.0);
    }
    let (up, down) = (20.0 / f64::max(1.0, fx::GATE_OPEN_SECONDS / block), 20.0 / f64::max(1.0, fx::GATE_CLOSE_SECONDS / block));
    for k in (0..n - 1).rev() {
        simple[k] = simple[k].max(simple[k + 1] - up);
    }
    for k in 1..n {
        simple[k] = simple[k].max(simple[k - 1] - down);
    }
    assert_eq!(plan::gate_curve(&silent, block, -20.0), simple);
}
