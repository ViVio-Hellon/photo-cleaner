//! 1 台の PC（利用者）で 1 つだけ動かす錠。OS の名前付きミューテックス（Windows 以外は、試験のためのファイルの錠）。

use pc_base::config::APP_ID;

/// 握っている錠（落とすと離す）
pub struct Held(#[allow(dead_code)] sys::Lock);

/// 錠を取る。もう動いていれば None
pub fn acquire() -> Option<Held> { sys::create(&format!("{APP_ID}.instance")).map(Held) }
/// 動いているか（錠を握らずに見る）
pub fn running() -> bool { sys::exists(&format!("{APP_ID}.instance")) }

#[cfg(windows)]
mod sys {
    use std::ffi::c_void;
    #[link(name = "kernel32")]
    extern "system" {
        fn CreateMutexW(attrs: *mut c_void, owner: i32, name: *const u16) -> *mut c_void;
        fn OpenMutexW(access: u32, inherit: i32, name: *const u16) -> *mut c_void;
        fn CloseHandle(h: *mut c_void) -> i32;
        fn GetLastError() -> u32;
    }
    pub struct Lock(*mut c_void);
    impl Drop for Lock {
        fn drop(&mut self) { unsafe { CloseHandle(self.0) }; }
    }
    fn wide(name: &str) -> Vec<u16> { format!("Local\\{name}").encode_utf16().chain([0]).collect() }
    pub fn create(name: &str) -> Option<Lock> {
        let w = wide(name);
        unsafe {
            let h = CreateMutexW(std::ptr::null_mut(), 0, w.as_ptr());
            let existed = GetLastError() == 183; // ERROR_ALREADY_EXISTS
            if h.is_null() { return None; }
            let lock = Lock(h);
            (!existed).then_some(lock)
        }
    }
    pub fn exists(name: &str) -> bool {
        let w = wide(name);
        unsafe {
            let h = OpenMutexW(0x0010_0000, 0, w.as_ptr()); // SYNCHRONIZE
            if h.is_null() { return false; }
            CloseHandle(h);
            true
        }
    }
}

#[cfg(not(windows))]
mod sys {
    use std::fs::File;
    use std::os::fd::AsRawFd;
    extern "C" { fn flock(fd: i32, op: i32) -> i32; }
    pub struct Lock(#[allow(dead_code)] File);
    pub fn create(name: &str) -> Option<Lock> {
        let d = pc_base::log::local_data_dir();
        let _ = std::fs::create_dir_all(&d);
        let f = File::create(d.join(name)).ok()?;
        (unsafe { flock(f.as_raw_fd(), 2 | 4) } == 0).then_some(Lock(f)) // LOCK_EX | LOCK_NB
    }
    pub fn exists(name: &str) -> bool { create(name).is_none() }
}
