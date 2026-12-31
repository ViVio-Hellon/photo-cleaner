//! パソコンにつながっているドライブ（C: ・SD カード・USB メモリ・ネットワーク）の一覧。
//!
//! カードを入れていないカードリーダーや、ディスクの入っていない CD ドライブで
//! 「ディスクを挿入してください」の画面が出ないよう、エラー表示を止めてから調べる。
//!
//! 注意: スマートフォンや一部のデジタルカメラは「MTP」という方式でつながり、
//! ドライブ文字（E: など）が付かないため、この一覧には出ない。

use std::path::{Path, PathBuf};

use pc_base::log::Level;
use pc_base::{plog_event, py};
use serde_json::{json, Value};

const LOGGER: &str = "core.drives";

pub const KIND_REMOVABLE: &str = "removable";
pub const KIND_FIXED: &str = "fixed";
pub const KIND_NETWORK: &str = "network";
pub const KIND_CDROM: &str = "cdrom";
pub const KIND_RAM: &str = "ram";
/// ドライブではなく「ピクチャ」などのよく使う場所
pub const KIND_FOLDER: &str = "folder";
pub const KIND_UNKNOWN: &str = "unknown";

pub const KIND_NAMES: [(&str, &str); 7] = [
    (KIND_REMOVABLE, "SDカード・USB"),
    (KIND_FIXED, "ローカルディスク"),
    (KIND_NETWORK, "ネットワーク"),
    (KIND_CDROM, "CD・DVD"),
    (KIND_RAM, "RAMディスク"),
    (KIND_FOLDER, "よく使う場所"),
    (KIND_UNKNOWN, "ドライブ"),
];

/// 写真を探す場所（ドライブ、または「ピクチャ」などのフォルダ）。
#[derive(Debug, Clone, PartialEq)]
pub struct Place {
    pub path: PathBuf,
    pub kind: &'static str,
    /// ボリュームのラベル（SD カードなら「CANON_DC」など）
    pub label: String,
    /// 容量（バイト）。分からなければ 0
    pub total: u64,
    pub free: u64,
    /// カードやディスクが入っているか
    pub ready: bool,
    /// 直下に DCIM（デジカメが写真を入れるフォルダ）がある
    pub has_dcim: bool,
}

impl Place {
    pub fn new(path: impl Into<PathBuf>, kind: &'static str) -> Self {
        Place { path: path.into(), kind, label: String::new(), total: 0, free: 0, ready: true, has_dcim: false }
    }

    pub fn kind_name(&self) -> &'static str {
        KIND_NAMES.iter().find(|k| k.0 == self.kind).map_or("ドライブ", |k| k.1)
    }

    pub fn is_drive(&self) -> bool { self.kind != KIND_FOLDER }

    /// 一覧に出す名前。例「E:  SDカード・USB・CANON_DC」。
    pub fn title(&self) -> String {
        if !self.is_drive() {
            return self.folder_name();
        }
        let sep = if self.label.is_empty() { "" } else { "・" };
        format!("{}  {}{sep}{}", drive_name(&self.path), self.kind_name(), self.label)
    }

    /// 種類ごとにまとめて並べるときの名前。例「E:  CANON_DC」。
    pub fn short_title(&self) -> String {
        if !self.is_drive() {
            return self.folder_name();
        }
        let name = drive_name(&self.path);
        if self.label.is_empty() { name } else { format!("{name}  {}", self.label) }
    }

    fn folder_name(&self) -> String { if self.label.is_empty() { py::name(&self.path) } else { self.label.clone() } }

    pub fn note(&self) -> String {
        if !self.ready {
            return "カード・ディスクが入っていません".into();
        }
        let mut parts = vec![];
        if self.has_dcim {
            parts.push("カメラの写真（DCIM）あり".to_string());
        }
        if self.total > 0 {
            parts.push(format!("{} / {} 使用", format_bytes(self.total as i128 - self.free as i128), format_bytes(self.total)));
        }
        parts.join("・")
    }

    pub fn to_json(&self) -> Value {
        json!({"path": py::disp(&self.path), "kind": self.kind, "kind_name": self.kind_name(), "label": self.label,
            "total": self.total, "free": self.free, "ready": self.ready, "has_dcim": self.has_dcim,
            "is_drive": self.is_drive(), "title": self.title(), "short_title": self.short_title(), "note": self.note()})
    }
}

pub fn format_bytes(size: impl Into<i128>) -> String {
    let mut value = size.into() as f64;
    for unit in ["B", "KB", "MB", "GB"] {
        if value < 1024.0 {
            return if matches!(unit, "B" | "KB") { format!("{value:.0}{unit}") } else { format!("{value:.1}{unit}") };
        }
        value /= 1024.0;
    }
    format!("{value:.1}TB")
}

pub fn drive_name(path: &Path) -> String {
    let text = py::disp(path);
    if text.chars().nth(1) == Some(':') { py::head(&text, 2).to_uppercase() } else { text }
}

fn has_dcim(root: &Path) -> bool { root.join("DCIM").is_dir() }

// ---------------------------------------------------------------- Windows

/// つながっているドライブのビット列（A: = 1, B: = 2, C: = 4 …）。変化を見張るのに使う。
pub fn drive_mask() -> u32 {
    #[cfg(windows)]
    return unsafe { windows::Win32::Storage::FileSystem::GetLogicalDrives() };
    #[cfg(not(windows))]
    {
        use std::hash::{DefaultHasher, Hash, Hasher};
        let mut h = DefaultHasher::new();
        os_drives().iter().for_each(|p| p.path.hash(&mut h));
        h.finish() as u32
    }
}

#[cfg(windows)]
fn os_drives() -> Vec<Place> {
    use windows::core::HSTRING;
    use windows::Win32::Storage::FileSystem::{GetDiskFreeSpaceExW, GetDriveTypeW, GetLogicalDrives, GetVolumeInformationW};
    use windows::Win32::System::Diagnostics::Debug::{SetErrorMode, SEM_FAILCRITICALERRORS, SEM_NOOPENFILEERRORBOX};

    let mut places = vec![];
    unsafe {
        // 「ディスクを挿入してください」を出さない
        let previous = SetErrorMode(SEM_FAILCRITICALERRORS | SEM_NOOPENFILEERRORBOX);
        let mask = GetLogicalDrives();
        for i in (0..26u8).filter(|i| mask & (1 << i) != 0) {
            let root = format!("{}:\\", (b'A' + i) as char);
            let wide = HSTRING::from(&root);
            let kind = match GetDriveTypeW(&wide) {
                2 => KIND_REMOVABLE,
                3 => KIND_FIXED,
                4 => KIND_NETWORK,
                5 => KIND_CDROM,
                6 => KIND_RAM,
                _ => KIND_UNKNOWN,
            };
            let mut place = Place::new(root, kind);
            let mut label = [0u16; 261];
            if GetVolumeInformationW(&wide, Some(&mut label), None, None, None, None).is_ok() {
                let n = label.iter().position(|c| *c == 0).unwrap_or(label.len());
                place.label = String::from_utf16_lossy(&label[..n]);
                let (mut total, mut free) = (0, 0);
                if GetDiskFreeSpaceExW(&wide, None, Some(&mut total), Some(&mut free)).is_ok() {
                    (place.total, place.free) = (total, free);
                }
                if kind != KIND_NETWORK { // USB 接続のカードリーダーは「固定」になることもあるので全部見る
                    place.has_dcim = has_dcim(&place.path);
                }
            } else {
                place.ready = false; // カードの入っていないカードリーダーなど
            }
            places.push(place);
        }
        SetErrorMode(previous);
    }
    places
}

/// (画面の名前, 既知のフォルダの番号, 取れないときのフォルダ名)
const KNOWN_FOLDERS: [(&str, u128, &str); 3] = [
    ("ピクチャ", 0x33E28130_4E1E_4676_835A_98395C3BC3BB, "Pictures"),
    ("デスクトップ", 0xB4BFCC3A_DB2C_424C_B029_7FE99A87C641, "Desktop"),
    ("ダウンロード", 0x374DE290_123F_4565_9164_39C4925E467B, "Downloads"),
];

#[cfg(windows)]
fn known_folder(guid: u128) -> Option<PathBuf> {
    use std::os::windows::ffi::OsStringExt;
    use windows::core::GUID;
    use windows::Win32::System::Com::CoTaskMemFree;
    use windows::Win32::UI::Shell::{SHGetKnownFolderPath, KNOWN_FOLDER_FLAG};
    unsafe {
        let out = SHGetKnownFolderPath(&GUID::from_u128(guid), KNOWN_FOLDER_FLAG(0), None).ok()?;
        let path = (!out.is_null()).then(|| PathBuf::from(std::ffi::OsString::from_wide(out.as_wide())));
        CoTaskMemFree(Some(out.0 as *const _));
        path.filter(|p| !p.as_os_str().is_empty())
    }
}
#[cfg(not(windows))]
fn known_folder(_: u128) -> Option<PathBuf> { None }

/// 「ピクチャ」「デスクトップ」「ダウンロード」（OneDrive に移されていても本当の場所を使う）。
pub fn common_folders() -> Vec<Place> {
    let home = PathBuf::from(std::env::var_os(if cfg!(windows) { "USERPROFILE" } else { "HOME" }).unwrap_or_default());
    let mut seen = vec![];
    let mut places = vec![];
    for (name, guid, fallback) in KNOWN_FOLDERS {
        let path = known_folder(guid).unwrap_or_else(|| home.join(fallback));
        let key = py::path_key(&path);
        if seen.contains(&key) || !path.is_dir() {
            continue;
        }
        seen.push(key);
        places.push(Place { label: name.into(), ..Place::new(path, KIND_FOLDER) });
    }
    places
}

// ---------------------------------------------------------------- Windows 以外（開発環境）

#[cfg(not(windows))]
fn os_drives() -> Vec<Place> {
    use std::os::unix::fs::MetadataExt;

    fn children(dir: &Path) -> std::io::Result<Vec<PathBuf>> {
        let mut v = std::fs::read_dir(dir)?.map(|e| e.map(|e| e.path())).collect::<std::io::Result<Vec<_>>>()?;
        v.sort();
        Ok(v)
    }
    fn is_mount(p: &Path) -> bool {
        let (Ok(a), Ok(b)) = (p.symlink_metadata(), p.join("..").symlink_metadata()) else { return false };
        !a.is_symlink() && (a.dev() != b.dev() || a.ino() == b.ino())
    }
    let mut places = vec![Place { label: "ルート".into(), ..Place::new("/", KIND_FIXED) }];
    for base in ["/media", "/mnt", "/run/media", "/Volumes"].map(Path::new) {
        for child in children(base).unwrap_or_default() {
            // /media/ユーザー名/カード のように 1 段深いこともある
            let mut targets = vec![child.clone()];
            if child.is_dir() && !is_mount(&child) && base.ends_with("media") {
                let inner: Vec<_> = children(&child).unwrap_or_default().into_iter().filter(|p| p.is_dir()).collect();
                if !inner.is_empty() {
                    targets = inner;
                }
            }
            for t in targets.into_iter().filter(|t| t.is_dir()) {
                places.push(Place { label: py::name(&t), has_dcim: has_dcim(&t), ..Place::new(t, KIND_REMOVABLE) });
            }
        }
    }
    places
}

/// つながっているドライブの一覧（A: から順）。
pub fn list_drives() -> Vec<Place> {
    let drives = os_drives();
    let text: Vec<String> = drives.iter().map(|p| {
        let note = p.note();
        format!("{}（{}）", p.title(), if note.is_empty() { "-" } else { &note })
    }).collect();
    let event = json!({"type": "drives", "drives": drives.iter().map(|p| json!({"path": py::disp(&p.path), "kind": p.kind,
        "label": p.label, "ready": p.ready, "dcim": p.has_dcim, "total": p.total})).collect::<Vec<_>>()});
    plog_event!(Level::Info, LOGGER, event, "ドライブ: {}", if text.is_empty() { "なし".into() } else { text.join("、") });
    drives
}
