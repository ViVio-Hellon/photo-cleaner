//! ログの置き場所・前の版のログ・起動中の印（前の版の試験 test_event_log / test_stop と同じ場面）。
//! 状態は 1 つなので、1 本の試験で順に確かめる。
use pc_base::errors::PcError;
use pc_base::event_rules::{self as r, s};
use pc_base::{diagnostics as d, event_log as ev, log, log_names as n, log_writer, models, plog, process};
use serde_json::json;
use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime};

fn names(d: &Path) -> Vec<String> { let mut v: Vec<String> = std::fs::read_dir(d).unwrap().map(|e| e.unwrap().file_name().to_string_lossy().into()).collect(); v.sort(); v }
fn old(p: &Path) { let t = SystemTime::now() - Duration::from_secs(400 * 86400); std::fs::File::options().write(true).open(p).unwrap().set_modified(t).unwrap(); }
fn flush() { log_writer::flush(Duration::from_secs(5)); }

#[test]
fn whole_story() {
    let base = std::env::temp_dir().join(format!("pc-logs-{}", std::process::id()));
    let (shared, local) = (base.join("共有").join("logs"), base.join("この PC"));
    std::fs::create_dir_all(shared.join("nippou")).unwrap();
    std::fs::create_dir_all(&local).unwrap();
    let tag = log::terminal_tag();
    let today = chrono::Local::now().date_naive();
    let ago = today - chrono::Duration::days(400);
    // 前の場所・ほかのツールのファイル
    let legacy = shared.join(format!("出来事_{today}_LINE-PC3.jsonl"));
    let rec = |m: &str, v: &str, sc: &str| json!({"id": format!("E0101-0000-{m}"), "at": r::iso_ms(chrono::Local::now()), "kind": "error", "message": m, "version": v, "screen": sc, "terminal": "LINE-PC3"}).to_string();
    std::fs::write(&legacy, [rec("AAA", "0.1.0", "印刷"), rec("BBB", "", "音声の加工"), rec("CCC", "4.41.0", "メニュー"), rec("DDD", "", ""), "{切れた".into()].join("\n")).unwrap();
    let old_day = chrono::NaiveDate::from_ymd_opt(2020, 1, 1).unwrap();
    let out = shared.join(n::TOOL_ID);
    std::fs::create_dir_all(&out).unwrap();
    let gone = [out.join(n::log_file(old_day, &tag)), out.join(n::record_file(old_day, &tag)), out.join(n::event_file(ago, &tag)),
        shared.join(format!("photo_cleaner_20200101_{tag}.log")), local.join("photo_cleaner_20200101.log")];
    let kept = [out.join(n::log_file(old_day, "LINE-PC2")), out.join(n::log_file(old_day, &format!("{tag}_A"))), out.join(n::event_file(ago, "LINE-PC2")),
        shared.join("photo_cleaner_20200101.log"), shared.join(format!("出来事_{ago}_{tag}.jsonl")), shared.join("nippou").join("nippou_x.log")];
    for p in gone.iter().chain(&kept) { std::fs::write(p, "{}\n").unwrap(); old(p); }

    let folder = log::setup(&shared, "標準", 90, &local, "9.9");
    assert_eq!(folder, out);
    assert!(gone.iter().all(|p| !p.exists()), "この PC の古いものだけ片付ける: {gone:?}");
    assert!(kept.iter().all(|p| p.exists()), "ほかの PC・ほかのツール・前の出来事は消さない");

    // 失敗 1 件：番号・出来事・ログ
    let (issue, run) = {
        let c = log::RunContext::new("process", None);
        (d::record_failure("core.x", Path::new("E:/写真/a.jpg"), "重複の退避", &PcError::os_new(28, "full", Path::new("x"))), c.id.clone())
    };
    for _ in 0..5 { plog!(log::Level::Warning, "t", "プリンターの一覧を読めません: {}", "RPC"); }
    flush();
    let load = || ev::load(today, today);
    let e = load().into_iter().find(|x| s(x, "id") == issue.event_id).unwrap();
    assert!(r::is_id(&issue.event_id));
    assert_eq!([s(&e, "code"), s(&e, "stage"), s(&e, "run_id"), s(&e, "screen"), s(&e, "version"), s(&e, "app")], ["E104", "重複の退避", &run, "重複削除・GPS/EXIF削除", "9.9", "photocleaner"]);
    assert_eq!(load().iter().filter(|x| s(x, "kind") == "warn").count(), 1, "同じ警告は 1 分に 1 度");
    ev::forget_seen_for_test(true);
    plog!(log::Level::Warning, "t", "プリンターの一覧を読めません: {}", "別");
    let _ = r"書式が同じなら値が違っても同じ警告";
    flush();
    let text = std::fs::read_to_string(out.join(n::log_file(today, &tag))).unwrap();
    assert!(text.contains(&format!("[{run}] core.x: [E104] 重複の退避に失敗: {} — ", pc_base::py::disp(Path::new("E:/写真/a.jpg")))) && text.contains(&issue.event_id));
    let messages: Vec<String> = load().iter().map(|x| s(x, "message")).collect();
    assert!(["AAA", "BBB"].iter().all(|m| messages.iter().any(|x| x == m)) && !["CCC", "DDD"].iter().any(|m| messages.iter().any(|x| x == m)), "日報の記録は出さない");
    assert_eq!(names(&shared).into_iter().filter(|x| x.starts_with("photocleaner")).collect::<Vec<_>>(), ["photocleaner"]);

    // なぜなぜは足していく。新しいものが勝つ
    let mut body = r::Rec::new();
    body.insert("status".into(), json!("doing"));
    ev::save_analysis(&issue.event_id, &body);
    body.insert("status".into(), json!("done"));
    ev::save_analysis(&issue.event_id, &body);
    assert_eq!(s(&ev::analyses()[&issue.event_id], "status"), "done");
    let csv = ev::export_csv(&load(), &ev::analyses()).unwrap();
    assert!(std::fs::read(&csv).unwrap().starts_with(b"\xef\xbb\xbf") && csv.parent().unwrap().ends_with("書き出し"));
    let sheet = d::write_why_sheet(&[issue.clone(), models::FileIssue { level: models::WARNING.into(), ..Default::default() }], &out, "").unwrap();
    assert_eq!(std::fs::read_to_string(&sheet).unwrap().lines().count(), 2);

    // 起動中の印：前の異常終了・動いている相手・番号の使い回し
    let marker = local.join(n::TOOL_ID).join(n::running_file(&tag));
    assert!(log::check_previous_run().is_none() && marker.exists());
    log::note_activity("GPS 削除: a.HEIC");
    let m = log::check_previous_run().unwrap();
    assert!(m.contains("正常に終了しませんでした") && m.contains("a.HEIC") && m.contains("番号：E"));
    let mut child = std::process::Command::new(if cfg!(windows) { "ping" } else { "sleep" }).args(if cfg!(windows) { vec!["-n", "30", "127.0.0.1"] } else { vec!["30"] })
        .stdout(std::process::Stdio::null()).spawn().unwrap();
    std::thread::sleep(Duration::from_millis(300));
    let started = process::start_time(child.id()).unwrap();
    let put = |v: serde_json::Value| std::fs::write(&marker, v.to_string()).unwrap();
    put(json!({"pid": child.id(), "process_started": started}));
    let before = std::fs::read(&marker).unwrap();
    assert!(log::check_previous_run().is_none());
    log::note_activity("待機中");
    assert_eq!(std::fs::read(&marker).unwrap(), before, "相手の印は書き換えない");
    put(json!({"pid": child.id(), "process_started": started - 3600.0}));
    assert!(log::check_previous_run().is_some());
    put(json!({"pid": child.id()}));
    old(&marker);
    assert!(log::check_previous_run().is_some(), "起動時刻の無い前の版の印");
    let _ = child.kill();
    let _ = child.wait();
    log::mark_clean_exit();
    assert!(!marker.exists());

    // 書けない保存先：この PC の中へ
    let blocker: PathBuf = base.join("file");
    std::fs::write(&blocker, "x").unwrap();
    log_writer::put("a.txt", "1\n".into(), &blocker.join("logs"), &local);
    flush();
    assert!(local.join("a.txt").exists() && log_writer::status().0.contains("書けません"));
    std::fs::remove_file(&blocker).unwrap();
    log_writer::put("a.txt", "2\n".into(), &blocker.join("logs"), &local);
    flush();
    assert!(!blocker.join("logs").exists(), "5 分たつまでは試さない");
    log_writer::expire_for_test();
    log_writer::put("a.txt", "3\n".into(), &blocker.join("logs"), &local);
    flush();
    assert!(blocker.join("logs").join("a.txt").exists());
    log::shutdown();
    std::fs::remove_dir_all(&base).unwrap();
}
