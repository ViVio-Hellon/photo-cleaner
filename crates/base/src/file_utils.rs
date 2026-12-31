//! ファイル操作の共通処理（安全な移動・保存・ハッシュ計算・エラー表示）。
//!
//! 「元写真を勝手に削除しない」「既存ファイルを上書きしない」ことを、この層で保証する。
//! 削除は、自分で作った一時ファイルの後片付けに限る。

use std::fs::{File, OpenOptions};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use sha2::{Digest, Sha256};

use crate::errors::{errno, Cancel, Kind, PcError, Result};
use crate::py;

pub const CHUNK_SIZE: usize = 1024 * 1024;

fn hex(d: impl AsRef<[u8]>) -> String { d.as_ref().iter().map(|b| format!("{b:02x}")).collect() }

pub fn sha256_bytes(data: &[u8]) -> String { hex(Sha256::digest(data)) }

pub fn sha256_file(path: &Path, cancel: Option<&Cancel>, chunk: usize) -> Result<String> {
    let mut f = File::open(path).map_err(|e| PcError::open(&e, path))?;
    let mut buf = vec![0u8; chunk.max(1)];
    let mut h = Sha256::new();
    loop {
        if let Some(c) = cancel { c.check()?; }
        let n = f.read(&mut buf).map_err(|e| PcError::open(&e, path))?;
        if n == 0 { break; }
        h.update(&buf[..n]);
    }
    Ok(hex(h.finalize()))
}

/// 先頭部分だけのハッシュ（完全一致の候補を素早く絞り込むため）。
pub fn partial_hash(path: &Path) -> Result<String> { Ok(sha256_bytes(&read_head(path, 64 * 1024)?)) }

/// 先頭 n バイト
pub fn read_head(path: &Path, n: usize) -> Result<Vec<u8>> {
    let f = File::open(path).map_err(|e| PcError::open(&e, path))?;
    let mut v = Vec::new();
    f.take(n as u64).read_to_end(&mut v).map_err(|e| PcError::open(&e, path))?;
    Ok(v)
}

pub fn read_bytes(path: &Path) -> Result<Vec<u8>> { std::fs::read(path).map_err(|e| PcError::open(&e, path)) }

/// 同名ファイルがあれば「名前_1.拡張子」のように番号を付けた、未使用のパスを返す。
pub fn unique_path(target: &Path) -> PathBuf {
    if !target.exists() { return target.to_path_buf(); }
    let (stem, suffix) = (py::stem(target), py::suffix(target));
    (1u64..).map(|n| py::with_name(target, &format!("{stem}_{n}{suffix}"))).find(|p| !p.exists()).unwrap()
}

/// 上書きしない名前の変更。Windows の MoveFile はフラグ無しなら移動先があると失敗する（os.rename と同じ）。
pub fn rename_new(src: &Path, dest: &Path) -> std::io::Result<()> {
    #[cfg(windows)]
    {
        use std::os::windows::ffi::OsStrExt;
        #[link(name = "kernel32")]
        extern "system" { fn MoveFileExW(a: *const u16, b: *const u16, flags: u32) -> i32; }
        let w = |p: &Path| p.as_os_str().encode_wide().chain(std::iter::once(0)).collect::<Vec<u16>>();
        if unsafe { MoveFileExW(w(src).as_ptr(), w(dest).as_ptr(), 0) } == 0 {
            return Err(std::io::Error::last_os_error());
        }
        Ok(())
    }
    #[cfg(not(windows))]
    std::fs::rename(src, dest)
}

/// ファイルを移動する（上書きは絶対にしない）。同じドライブ内の「名前の変更」なので、途中でコピーや削除は発生しない。
pub fn safe_move(src: &Path, dest: &Path) -> Result<()> {
    if dest.exists() {
        return Err(PcError::os_new(errno::EEXIST, "移動先に同名のファイルがあります", dest));
    }
    rename_new(src, dest).map_err(|e| PcError::os(&e, src))
}

pub fn set_times(path: &Path, atime: f64, mtime: f64) -> Result<()> {
    // Python の os.utime と同じく、ナノ秒より下は切り捨てる
    let t = |v: f64| {
        let (s, n) = (v.floor(), ((v - v.floor()) * 1e9).floor() as u64);
        (if s >= 0.0 { UNIX_EPOCH + Duration::from_secs(s as u64) } else { UNIX_EPOCH - Duration::from_secs(-s as u64) }) + Duration::from_nanos(n)
    };
    let f = OpenOptions::new().write(true).open(path).map_err(|e| PcError::os(&e, path))?;
    f.set_times(std::fs::FileTimes::new().set_accessed(t(atime)).set_modified(t(mtime))).map_err(|e| PcError::os(&e, path))
}

/// st_mtime（エポック秒）
pub fn epoch(t: SystemTime) -> f64 {
    match t.duration_since(UNIX_EPOCH) { Ok(d) => d.as_secs() as f64 + 1e-9 * d.subsec_nanos() as f64, Err(e) => -e.duration().as_secs_f64() }
}

pub fn mtime(path: &Path) -> Result<f64> {
    std::fs::metadata(path).and_then(|m| m.modified()).map(epoch).map_err(|e| PcError::os(&e, path))
}

/// 新しいファイルを安全に保存する。
/// 一時ファイルに書き込み → ディスクへ確実に書き出し → 読み直して内容を確認 → 正式な名前に変更、の順。
/// 途中で失敗しても中途半端なファイルは残さない。
pub fn write_new_file(dest: &Path, data: &[u8], expected_sha256: Option<&str>, times: Option<(f64, f64)>) -> Result<()> {
    let taken = || PcError::os_new(errno::EEXIST, "保存先に同名のファイルがあります", dest);
    if dest.exists() { return Err(taken()); }
    let digest = expected_sha256.map(str::to_string).unwrap_or_else(|| sha256_bytes(data));
    let tmp = unique_path(&py::with_name(dest, &format!(".~{}.partial", py::name(dest))));
    let mut f = OpenOptions::new().write(true).create_new(true).open(&tmp).map_err(|e| PcError::open(&e, &tmp))?;
    let r = (|| {
        f.write_all(data).and_then(|_| f.sync_all()).map_err(|e| PcError::open(&e, &tmp))?;
        drop(f);
        if sha256_file(&tmp, None, CHUNK_SIZE)? != digest {
            return Err(PcError::new(Kind::Verification, "保存したファイルの内容が一致しません（ディスクエラーの可能性）"));
        }
        if let Some((a, m)) = times { set_times(&tmp, a, m)?; }
        if dest.exists() { return Err(taken()); }
        rename_new(&tmp, dest).map_err(|e| PcError::os(&e, &tmp))
    })();
    if r.is_err() { let _ = std::fs::remove_file(&tmp); } // この関数で作った一時ファイルだけを片付ける
    r
}

/// 読み込み後にファイルが変更・移動されていないか確認する。
pub fn ensure_unchanged(path: &Path, size: u64, mtime: f64) -> Result<()> {
    let m = std::fs::metadata(path).map_err(|e| {
        let err = PcError::os(&e, path);
        if err.is_not_found() {
            PcError::new(Kind::FileChanged, "ファイルが見つかりません（読み込み後に移動・削除された可能性があります）").from(err)
        } else { err }
    })?;
    if m.len() != size || (m.modified().map(epoch).unwrap_or(0.0) - mtime).abs() > 1e-3 {
        return Err(PcError::new(Kind::FileChanged, "読み込み後にファイルが変更されました。もう一度読み込んでください"));
    }
    Ok(())
}

pub(crate) const WIN_ACCESS_DENIED: i32 = 5;
pub(crate) const WIN_SHARING: [i32; 2] = [32, 33];
pub(crate) const WIN_DISK_FULL: i32 = 112;
pub(crate) const WIN_NOT_SAME_DEVICE: i32 = 17;
pub(crate) const WIN_PATH_TOO_LONG: i32 = 206;

/// 例外を、画面に出す日本語の説明に変換する。
pub fn describe_error(e: &PcError) -> String {
    match &e.kind {
        Kind::Corrupt => format!("画像が壊れている可能性があります（{e}）"),
        // 画像・音声のエラーも PhotoCleanerError の仲間
        Kind::PhotoCleaner | Kind::Unsupported | Kind::MetadataWrite | Kind::Verification | Kind::FileChanged
        | Kind::Conversion | Kind::CodecUnavailable | Kind::ImageDecode | Kind::ImageTooLarge | Kind::Wic
        | Kind::Audio | Kind::AudioCodecUnavailable | Kind::AudioDecode | Kind::AudioEncode => e.message.clone(),
        Kind::Os(i) => {
            let w = i.winerror.unwrap_or(-1);
            if WIN_SHARING.contains(&w) { "ファイルが他のアプリで使用中です".into() }
            else if w == WIN_DISK_FULL || i.errno == Some(errno::ENOSPC) { "保存先の空き容量が不足しています".into() }
            else if w == WIN_NOT_SAME_DEVICE || i.errno == Some(errno::EXDEV) { "別のドライブへは移動できません".into() }
            else if w == WIN_PATH_TOO_LONG || i.errno == Some(errno::ENAMETOOLONG) { "ファイルのパスが長すぎます".into() }
            else if e.is_permission() || w == WIN_ACCESS_DENIED { "アクセス権限がありません（読み取り専用・使用中の可能性があります）".into() }
            else if e.is_not_found() { "ファイルが見つかりません".into() }
            else if e.is_exists() { "同名のファイルが既にあるため、上書きせずに中止しました".into() }
            else { format!("ファイル操作に失敗しました（{}）", if i.strerror.is_empty() { &e.message } else { &i.strerror }) }
        }
        Kind::Memory => "メモリが不足しています".into(),
        _ => format!("予期しないエラー: {}: {e}", e.type_name()),
    }
}

pub fn format_size(mut num: f64) -> String {
    for unit in ["B", "KB", "MB", "GB"] {
        if num < 1024.0 || unit == "GB" {
            return format!("{} {unit}", py::comma_f(num, if unit == "B" { 0 } else { 1 }));
        }
        num /= 1024.0;
    }
    unreachable!()
}

/// 関連付けられたアプリ・エクスプローラーで開く（os.startfile）
fn shell_open(path: &Path) -> Result<()> {
    #[cfg(windows)]
    {
        use std::os::windows::ffi::OsStrExt;
        #[link(name = "shell32")]
        extern "system" { fn ShellExecuteW(h: isize, op: *const u16, file: *const u16, args: *const u16, dir: *const u16, show: i32) -> isize; }
        let w: Vec<u16> = path.as_os_str().encode_wide().chain(std::iter::once(0)).collect();
        let r = unsafe { ShellExecuteW(0, std::ptr::null(), w.as_ptr(), std::ptr::null(), std::ptr::null(), 1) };
        if r <= 32 { return Err(PcError::os(&std::io::Error::from_raw_os_error(r.max(2) as i32), path)); }
        Ok(())
    }
    #[cfg(not(windows))]
    std::process::Command::new(if cfg!(target_os = "macos") { "open" } else { "xdg-open" }).arg(path).spawn()
        .map(|_| ()).map_err(|e| PcError::os(&e, path))
}

/// エクスプローラーでフォルダを開く（select ならファイルを選択状態で表示）。
pub fn open_in_explorer(path: &Path, select: bool) -> Result<()> {
    #[cfg(windows)]
    if select && path.exists() {
        use std::os::windows::process::CommandExt;
        return std::process::Command::new("explorer").raw_arg(format!("/select,\"{}\"", path.display())).spawn()
            .map(|_| ()).map_err(|e| PcError::os(&e, path));
    }
    let _ = select;
    shell_open(if path.is_dir() { path } else { path.parent().unwrap_or(path) })
}

pub fn open_file(path: &Path) -> Result<()> { shell_open(path) }

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn never_overwrites_and_cleans_up() {
        let d = std::env::temp_dir().join(format!("pc-fu-{}", std::process::id()));
        std::fs::create_dir_all(&d).unwrap();
        let p = d.join("a.jpg");
        write_new_file(&p, b"1", None, Some((1000.0, 2000.5))).unwrap();
        assert!((mtime(&p).unwrap() - 2000.5).abs() < 1e-3);
        assert!(write_new_file(&p, b"2", None, None).unwrap_err().is_exists());
        assert_eq!(std::fs::read(&p).unwrap(), b"1");
        assert_eq!(unique_path(&p), d.join("a_1.jpg"));
        std::fs::write(d.join("b.jpg"), b"b").unwrap();
        assert!(safe_move(&p, &d.join("b.jpg")).is_err());
        assert!(write_new_file(&d.join("c.jpg"), b"2", Some("00"), None).is_err());
        assert_eq!(std::fs::read_dir(&d).unwrap().count(), 2); // 書きかけは残らない
        let e = PcError::open(&File::open(d.join("x")).unwrap_err(), &d.join("x"));
        assert_eq!(describe_error(&e), "ファイルが見つかりません");
        assert_eq!(e.type_name(), "FileNotFoundError");
        assert_eq!(format_size(1536.0), "1.5 KB");
        assert_eq!(format_size(3.0 * 1024f64.powi(3)), "3.0 GB");
        std::fs::remove_dir_all(&d).unwrap();
    }
}
