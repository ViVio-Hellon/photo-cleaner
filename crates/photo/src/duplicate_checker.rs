//! 完全一致（画像データが同一）の重複写真を見つける。
//!
//! 判定はファイルの中身だけで行い、ファイル名は一切使わない。
//!     1. ファイルサイズが同じものだけを候補にする（サイズが違えば一致しない）
//!     2. 先頭 64KB のハッシュで候補をさらに絞る
//!     3. ファイル全体の SHA-256 が一致したものを重複とする
//!
//! HEIC と JPEG のように形式が違う「同じ写真」は、ここでは重複としない。

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::OnceLock;

use pc_base::diagnostics::record_failure;
use pc_base::errors::{Cancel, PcError, Result};
use pc_base::file_utils::{partial_hash, sha256_file};
use pc_base::log::Level;
use pc_base::models::{FileIssue, PhotoFile};
use pc_base::{plog_event, py};
use regex::Regex;
use serde_json::json;

use crate::metadata_cleaner::MetadataInfo;
use crate::photo_scanner::{check, Progress};

const LOGGER: &str = "core.duplicate_checker";

/// 解析の結果（鍵は写真のパス）
pub type Infos = HashMap<PathBuf, MetadataInfo>;

#[derive(Debug, Clone)]
pub struct DuplicateGroup { pub sha256: String, pub size: u64, pub representative: PhotoFile, pub duplicates: Vec<PhotoFile> }

impl DuplicateGroup {
    pub fn all_files(&self) -> impl Iterator<Item = &PhotoFile> { std::iter::once(&self.representative).chain(&self.duplicates) }
}

#[derive(Default)]
pub struct DuplicateResult { pub groups: Vec<DuplicateGroup>, pub issues: Vec<FileIssue> }

impl DuplicateResult {
    pub fn duplicate_count(&self) -> usize { self.groups.iter().map(|g| g.duplicates.len()).sum() }
}

/// 「IMG_0001 - コピー.HEIC」「IMG_0001 (1).HEIC」「IMG_0001 copy.HEIC」などのコピーらしい名前
fn is_copy_name(stem: &str) -> bool {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i)コピー|複製|copy|\(\d+\)|（\d+）").unwrap()).is_match(stem)
}

/// 代表写真（残す 1 枚）を選ぶための並び順。小さいほど優先。
///
/// 1. 解像度が高い
/// 2. ファイルサイズが大きい
/// 3. メタデータ（EXIF など）が残っている
/// 4. 「重複」フォルダの中にないもの
/// 5. 「コピー」「(1)」などが付いていない名前
/// 6. 同じ条件なら先に見つけたもの
///
/// 完全一致の重複は中身が同じなので 1〜3 は同点になり、実際には 4〜6 で決まる。
pub fn representative_key(photo: &PhotoFile, info: Option<&MetadataInfo>, duplicate_folder_name: &str) -> [i128; 6] {
    [
        -(info.map_or(0, MetadataInfo::pixels) as i128),
        -(photo.size as i128),
        -(info.is_some_and(|i| i.has_exif) as i128),
        photo.path.parent().is_some_and(|d| py::name(d) == duplicate_folder_name) as i128,
        is_copy_name(&py::stem(&photo.path)) as i128,
        photo.index as i128,
    ]
}

/// 同じ鍵のものをまとめる（見つけた順を保つ）
struct Groups<K> { index: HashMap<K, usize>, list: Vec<(K, Vec<PhotoFile>)> }
impl<K: std::hash::Hash + Eq + Clone> Groups<K> {
    fn new() -> Self { Groups { index: HashMap::new(), list: vec![] } }
    fn push(&mut self, key: K, p: &PhotoFile) {
        let i = *self.index.entry(key.clone()).or_insert_with(|| { self.list.push((key, vec![])); self.list.len() - 1 });
        self.list[i].1.push(p.clone());
    }
}

pub fn find_exact_duplicates(files: &[PhotoFile], infos: &Infos, duplicate_folder_name: &str, cancel: Option<&Cancel>,
    progress: Progress, chunk_size: usize) -> Result<DuplicateResult> {
    let mut result = DuplicateResult::default();
    let mut by_size = Groups::new();
    for p in files.iter().filter(|p| p.size > 0) { by_size.push(p.size, p); }
    let candidates: Vec<_> = by_size.list.into_iter().map(|g| g.1).filter(|g| g.len() > 1).collect();
    let total = candidates.iter().map(Vec::len).sum::<usize>() as u64;
    let mut done = 0u64;
    // 読めないファイルは記録して続ける（中止などはそのまま返す）
    let failed = |issues: &mut Vec<FileIssue>, p: &PhotoFile, e: PcError| {
        if e.os_info().is_none() { return Err(e); }
        issues.push(record_failure(LOGGER, &p.path, "重複チェック", &e));
        Ok(())
    };

    for same_size in &candidates {
        let mut by_head = Groups::new();
        for p in same_size {
            check(cancel)?;
            match partial_hash(&p.path) { Ok(h) => by_head.push(h, p), Err(e) => failed(&mut result.issues, p, e)? }
        }
        for (_, same_head) in &by_head.list {
            if same_head.len() < 2 { done += 1; continue; }
            let mut by_hash = Groups::new();
            for p in same_head {
                check(cancel)?;
                progress("hash", done, total, &format!("{}（{}／{}枚）", p.name(), py::comma((done + 1).min(total)), py::comma(total)));
                match sha256_file(&p.path, cancel, chunk_size) { Ok(h) => by_hash.push(h, p), Err(e) => failed(&mut result.issues, p, e)? }
                done += 1;
            }
            for (sha256, mut same) in by_hash.list {
                if same.len() < 2 { continue; }
                let key = |p: &PhotoFile| representative_key(p, infos.get(&p.path), duplicate_folder_name);
                same.sort_by_cached_key(key);
                let keys: serde_json::Map<_, _> = same.iter()
                    .map(|p| (py::disp(&p.path), json!(key(p).map(|v| v as i64)))).collect();
                let representative = same.remove(0);
                let moved: Vec<String> = same.iter().map(|p| py::disp(&p.path)).collect();
                plog_event!(Level::Debug, LOGGER, json!({"type": "duplicate_group", "sha256": sha256,
                    "keep": py::disp(&representative.path), "move": moved, "keys": keys}),
                    "重複グループ {}…: 残す={} / 退避=[{}]", &sha256[..12], representative.path.display(),
                    moved.iter().map(|m| py::str_repr(m)).collect::<Vec<_>>().join(", "));
                result.groups.push(DuplicateGroup { sha256, size: representative.size, representative, duplicates: same });
            }
        }
        done = done.min(total);
    }
    result.groups.sort_by_key(|g| g.representative.index);
    Ok(result)
}
