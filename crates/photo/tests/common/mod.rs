//! 試験の部品：見本の写真（前の版の tests/builders.py で作ったもの）と、使い終わったら消えるフォルダ。
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU32, Ordering};

pub fn golden(name: &str) -> PathBuf { Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/golden").join(name) }
pub fn fixture(name: &str) -> Vec<u8> { std::fs::read(golden("fixtures").join(name)).unwrap_or_else(|e| panic!("{name}: {e}")) }
pub fn has(data: &[u8], word: &str) -> bool { data.windows(word.len()).any(|w| w == word.as_bytes()) }

pub struct Folder(PathBuf);
impl Folder {
    pub fn new(name: &str) -> Self {
        static N: AtomicU32 = AtomicU32::new(0);
        let d = std::env::temp_dir().join(format!("pc-photo-{name}-{}-{}", std::process::id(), N.fetch_add(1, Ordering::SeqCst)));
        let _ = std::fs::remove_dir_all(&d);
        std::fs::create_dir_all(&d).unwrap();
        Folder(d)
    }
    /// 書いて、更新日時を 2023-11-14 にそろえる
    pub fn write(&self, name: &str, data: &[u8]) -> PathBuf {
        let p = name.split('/').fold(self.0.clone(), |d, x| d.join(x));
        std::fs::create_dir_all(p.parent().unwrap()).unwrap();
        std::fs::write(&p, data).unwrap();
        std::fs::File::options().write(true).open(&p).unwrap().set_modified(std::time::UNIX_EPOCH + std::time::Duration::from_secs(1_700_000_000)).unwrap();
        p
    }
}
impl std::ops::Deref for Folder {
    type Target = PathBuf;
    fn deref(&self) -> &PathBuf { &self.0 }
}
impl Drop for Folder {
    fn drop(&mut self) { let _ = std::fs::remove_dir_all(&self.0); }
}

/// 中のファイル（「/」区切りの相対パス）
pub fn names_under(dir: &Path) -> Vec<String> {
    fn walk(d: &Path, prefix: &str, out: &mut Vec<String>) {
        for e in std::fs::read_dir(d).into_iter().flatten().map(Result::unwrap) {
            let name = format!("{prefix}{}", e.file_name().to_string_lossy());
            if e.path().is_dir() { walk(&e.path(), &format!("{name}/"), out) } else { out.push(name) }
        }
    }
    let mut out = vec![];
    walk(dir, "", &mut out);
    out.sort();
    out
}
