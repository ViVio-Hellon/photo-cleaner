//! プロセスの起動時刻。Windows は番号を使い回すので、番号と起動時刻を組で見る。

/// OS の値そのまま（連携契約の状態ファイル用）。動いていなければ None
#[cfg(windows)]
pub fn started_raw(pid: u32) -> Option<u64> {
    use std::ffi::c_void;
    #[link(name = "kernel32")]
    extern "system" {
        fn OpenProcess(access: u32, inherit: i32, pid: u32) -> *mut c_void;
        fn GetProcessTimes(h: *mut c_void, c: *mut u64, e: *mut u64, k: *mut u64, u: *mut u64) -> i32;
        fn WaitForSingleObject(h: *mut c_void, ms: u32) -> u32;
        fn CloseHandle(h: *mut c_void) -> i32;
    }
    if pid == 0 { return None; }
    unsafe {
        let h = OpenProcess(0x0010_1000, 0, pid); // SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
        if h.is_null() { return None; }
        let (mut c, mut e, mut k, mut u) = (0u64, 0u64, 0u64, 0u64);
        let ok = GetProcessTimes(h, &mut c, &mut e, &mut k, &mut u) != 0;
        // 終了コードは、錠やファイルを離すより先に付く。すっかり終わったか（WAIT_TIMEOUT でないか）で見る
        let alive = WaitForSingleObject(h, 0) == 258;
        CloseHandle(h);
        (ok && alive).then_some(c)
    }
}

#[cfg(not(windows))]
pub fn started_raw(pid: u32) -> Option<u64> {
    let stat = std::fs::read_to_string(format!("/proc/{pid}/stat")).ok()?;
    let f: Vec<&str> = stat.rsplit_once(')')?.1.split_whitespace().collect();
    if f.first() == Some(&"Z") { return None; }
    f.get(19)?.parse().ok()
}

/// 起動した時刻（エポック秒。前の版の「起動中」の印と同じ値）
pub fn start_time(pid: u32) -> Option<f64> {
    let raw = started_raw(pid)?;
    #[cfg(windows)]
    { Some(raw as f64 / 1e7 - 11_644_473_600.0) }
    #[cfg(not(windows))]
    {
        let boot: f64 = std::fs::read_to_string("/proc/stat").ok()?.lines().find_map(|l| l.strip_prefix("btime ").map(str::to_string))?.trim().parse().ok()?;
        Some(boot + raw as f64 / 100.0)
    }
}
