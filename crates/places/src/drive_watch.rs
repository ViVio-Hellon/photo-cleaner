//! 「写真を探す」画面の場所の一覧と、ドライブの見張り（画面から離した決まりだけ）。
//!
//! 実機で、ネットワークドライブが 2 秒だけ現れては消えるのをくり返し、そのたびに自動で探し直していた。
//! それを防ぐ決まり:
//!   ・ドライブの並びが変わっても、次の見張りでも同じと確かめるまで受け入れない
//!   ・自分から選んで探し始めるのは、差し込んだカード・USB だけ
//!   ・一覧を作り直しても、前と同じ場所なら探し直さない（見ていたフォルダ・写真はそのまま）
//!
//! 画面の使い方: `load()`（開いたとき first = true・「最新の状態にする」）と、WATCH_MS ごとの `watch()` が
//! 返す Update で一覧を作り直す。Update.message があれば先に出し、Update.select を見て探し始める。
//! 人が場所を選んだら `select()` を呼ぶ。

use std::path::{Path, PathBuf};

use pc_base::log::Level;
use pc_base::{plog, py};
use serde_json::{json, Value};

use crate::drives::{self, Place, KIND_CDROM, KIND_FIXED, KIND_NETWORK, KIND_RAM, KIND_REMOVABLE, KIND_UNKNOWN};

pub const DRIVE_WATCH_MS: u64 = 2000;
/// 自分から選んで探し始めるドライブの種類（差し込んだカード・USB）。ネットワーク・ローカルディスクは選ぶまで探さない
pub const AUTO_SELECT_KINDS: [&str; 1] = [KIND_REMOVABLE];
/// 一覧に並べる種類の順
const ORDER: [&str; 6] = [KIND_REMOVABLE, KIND_FIXED, KIND_NETWORK, KIND_CDROM, KIND_RAM, KIND_UNKNOWN];

/// ドライブの調べ方（試験では差し替える）
pub trait Source {
    fn list_drives(&self) -> Vec<Place> { drives::list_drives() }
    fn drive_mask(&self) -> u32 { drives::drive_mask() }
    fn common_folders(&self) -> Vec<Place> { drives::common_folders() }
}
/// いまのパソコン
#[derive(Default)]
pub struct System;
impl Source for System {}

/// 場所を選んだときに、画面がすること
#[derive(Debug, Clone, PartialEq)]
pub enum Select {
    /// 選ばない（選択なしのまま）
    None,
    /// この場所の行を選んで見せるだけ（探し直さない）
    Keep(PathBuf),
    /// 前の検索を止めて、この場所を探し始める
    Scan(PathBuf),
    /// カード・ディスクが入っていない（文を出すだけ）
    NotReady(PathBuf, String),
}

impl Select {
    pub fn to_json(&self) -> Value {
        match self {
            Select::None => json!({"action": "none"}),
            Select::Keep(p) => json!({"action": "keep", "path": py::disp(p)}),
            Select::Scan(p) => json!({"action": "scan", "path": py::disp(p)}),
            Select::NotReady(p, m) => json!({"action": "not_ready", "path": py::disp(p), "message": m}),
        }
    }
}

/// 一覧の 1 つのまとまり（「SDカード・USB」「よく使う場所」など）
#[derive(Debug, Clone, PartialEq)]
pub struct Group { pub name: &'static str, pub places: Vec<Place> }

/// 一覧に出す文字
pub fn row_text(place: &Place) -> String {
    let mark = if !place.is_drive() { "" } else if place.has_dcim { "　★カメラの写真" } else if !place.ready { "（空）" } else { "" };
    if place.is_drive() { place.short_title() + mark } else { place.title() }
}

/// 作り直した一覧と、選ぶ場所
#[derive(Debug, Clone, PartialEq)]
pub struct Update { pub groups: Vec<Group>, pub select: Select, pub message: Option<String> }

impl Update {
    pub fn to_json(&self) -> Value {
        json!({"groups": self.groups.iter().map(|g| json!({"name": g.name, "places": g.places.iter().map(|p| {
            let mut v = p.to_json();
            v["text"] = json!(row_text(p));
            v
        }).collect::<Vec<_>>()})).collect::<Vec<_>>(), "select": self.select.to_json(), "message": self.message})
    }
}

pub struct DriveWatch<S: Source = System> {
    source: S,
    groups: Vec<Group>,
    /// いま見ている場所（ドライブが外れても覚えている）
    place: Option<Place>,
    drive_mask: Option<u32>,
    /// 変わったばかりのドライブの並び（次の見張りでも同じなら受け入れる）
    pending_mask: Option<u32>,
}

impl Default for DriveWatch { fn default() -> Self { Self::new(System) } }

impl<S: Source> DriveWatch<S> {
    pub fn new(source: S) -> Self { DriveWatch { source, groups: vec![], place: None, drive_mask: None, pending_mask: None } }

    pub fn source_mut(&mut self) -> &mut S { &mut self.source }
    pub fn groups(&self) -> &[Group] { &self.groups }
    pub fn place(&self) -> Option<&Place> { self.place.as_ref() }
    pub fn places(&self) -> impl Iterator<Item = &Place> { self.groups.iter().flat_map(|g| &g.places) }

    /// 一覧を作る（first：画面を開いたとき）。scanning は、いまの場所を探している途中か。
    pub fn load(&mut self, first: bool, scanning: bool) -> Update {
        let found = self.source.list_drives();
        self.drive_mask = Some(self.source.drive_mask());
        self.rebuild(first, &[], found, scanning)
    }

    fn rebuild(&mut self, first: bool, newly: &[String], mut found: Vec<Place>, scanning: bool) -> Update {
        found.sort_by_cached_key(|p| (ORDER.iter().position(|k| *k == p.kind).unwrap_or(99), py::disp(&p.path)));
        self.groups.clear();
        for place in found {
            match self.groups.iter_mut().find(|g| g.name == place.kind_name()) {
                Some(g) => g.places.push(place),
                None => self.groups.push(Group { name: place.kind_name(), places: vec![place] }),
            }
        }
        self.groups.push(Group { name: "よく使う場所", places: self.source.common_folders() });

        // 新しく差し込んだカード・USB（DCIM のあるものを優先）を選ぶ。ネットワークドライブなどは、
        // 現れても勝手に選ばない（付いたり外れたりするドライブを、そのたびに探し直さないように）
        let fresh = |p: &&Place| newly.contains(&py::disp(&p.path)) && p.ready && (AUTO_SELECT_KINDS.contains(&p.kind) || p.has_dcim);
        let target = self.places().filter(fresh).find(|p| p.has_dcim).or_else(|| self.places().find(fresh)).cloned();
        let select = if let Some(target) = target {
            self.choose(&target, scanning)
        } else if let Some(same) = self.place.as_ref().and_then(|c| self.places().find(|p| p.path == c.path)).cloned() {
            // 前と同じ場所を選び直すだけ（探し直さない。見ていたフォルダ・写真はそのまま）
            let path = same.path.clone();
            self.place = Some(same);
            Select::Keep(path)
        } else {
            // カメラのカードが 1 枚だけなら、すぐ探す
            let cameras: Vec<Place> = self.places().filter(|p| first && p.has_dcim && p.ready).cloned().collect();
            if let [only] = &cameras[..] { self.choose(only, scanning) } else { Select::None }
        };
        Update { groups: self.groups.clone(), select, message: None }
    }

    /// カードを差し込んだ・抜いたことに気付いて、一覧を作り直す（DRIVE_WATCH_MS ごとに呼ぶ）。変わりなければ None。
    pub fn watch(&mut self, scanning: bool) -> Option<Update> {
        let mask = Some(self.source.drive_mask());
        if self.drive_mask.is_none() || mask == self.drive_mask {
            self.pending_mask = None;
            return None;
        }
        if mask != self.pending_mask {
            // 変わったのを見つけたら、次の見張り（2 秒後）でも同じかを確かめてから受け入れる。
            // 一瞬だけ現れて消えるネットワークドライブなどで、一覧を作り直し続けないように
            self.pending_mask = mask;
            return None;
        }
        self.pending_mask = None;
        let found = self.source.list_drives();
        let paths = |v: Vec<&Place>| { let mut v: Vec<String> = v.iter().map(|p| py::disp(&p.path)).collect(); v.sort(); v.dedup(); v };
        let before = paths(self.places().filter(|p| p.is_drive()).collect());
        let after = paths(found.iter().collect());
        let minus = |a: &[String], b: &[String]| a.iter().filter(|p| !b.contains(p)).cloned().collect::<Vec<_>>();
        let newly = minus(&after, &before);
        let list = |v: &[String]| format!("[{}]", v.iter().map(|p| py::str_repr(p)).collect::<Vec<_>>().join(", "));
        plog!(Level::Info, "gui.photo_finder_window", "ドライブがつながった・外れた: 追加 {} / 外れた {}", list(&newly), list(&minus(&before, &after)));
        self.drive_mask = mask;
        let mut update = self.rebuild(false, &newly, found, scanning);
        if !newly.is_empty() {
            let mut names: Vec<String> = newly.iter().map(|n| drives::drive_name(Path::new(n))).collect();
            names.sort();
            update.message = Some(format!("新しくつながった {} を見つけました。", names.join(", ")));
        }
        Some(update)
    }

    /// 人が一覧から場所を選んだとき。scanning は、いまの場所を探している途中か。
    pub fn select(&mut self, path: &Path, scanning: bool) -> Select {
        let found = self.places().find(|p| p.path == path).cloned();
        match found {
            Some(place) => self.choose(&place, scanning),
            None => Select::None,
        }
    }

    fn choose(&mut self, place: &Place, scanning: bool) -> Select {
        let path = place.path.clone();
        if !place.ready {
            return Select::NotReady(path, format!("{} にはカード・ディスクが入っていません。", place.title()));
        }
        if scanning && self.place.as_ref().is_some_and(|p| p.path == path) {
            return Select::Keep(path); // いま探しているところ
        }
        self.place = Some(place.clone());
        Select::Scan(path)
    }
}

/// 選んだ場所の下に出す説明
pub fn place_note(place: &Place) -> String {
    let note = place.note();
    if note.is_empty() { py::disp(&place.path) } else { note }
}
