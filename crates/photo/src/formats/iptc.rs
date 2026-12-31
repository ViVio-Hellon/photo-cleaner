//! JPEG の APP13（Photoshop 情報）に含まれる IPTC の地名を空白にする。
//!
//! IPTC は編集ソフトが書き込む情報で、iPhone の写真には通常含まれないが、
//! 都市名・国名などの位置情報が入ることがあるため GPS 削除の対象にする。

use super::raw::{find, strip, u16_of, u32_of};

pub const PHOTOSHOP_ID: &[u8] = b"Photoshop 3.0\0";
const RESOURCE_IPTC: u16 = 0x0404;
/// IPTC のレコード 2 のうち位置に関わる項目（90: 都市 / 92: 地区 / 95: 都道府県 / 100: 国コード / 101: 国名）
const LOCATION_DATASETS: [u8; 5] = [90, 92, 95, 100, 101];

/// APP13 セグメント内の IPTC データの（開始位置, 長さ）
fn iptc_blocks(seg: &[u8]) -> Vec<(usize, usize)> {
    let mut out = vec![];
    let Some(start) = find(seg, PHOTOSHOP_ID, 0) else { return out };
    let mut pos = start + PHOTOSHOP_ID.len();
    while pos + 12 <= seg.len() && &seg[pos..pos + 4] == b"8BIM" {
        let name_total = (seg[pos + 6] as usize + 1).next_multiple_of(2);
        let size_pos = pos + 6 + name_total;
        if size_pos + 4 > seg.len() { break; }
        let size = u32_of(&seg[size_pos..], true) as usize;
        let data = size_pos + 4;
        if data + size > seg.len() { break; }
        if u16_of(&seg[pos + 4..], true) == RESOURCE_IPTC { out.push((data, size)); }
        pos = data + size + size % 2;
    }
    out
}

fn location_values(seg: &[u8]) -> Vec<(usize, usize)> {
    let mut out = vec![];
    for (start, size) in iptc_blocks(seg) {
        let (mut pos, end) = (start, start + size);
        while pos + 5 <= end && seg[pos] == 0x1c {
            let length = u16_of(&seg[pos + 3..], true) as usize;
            let value = pos + 5;
            // 拡張長形式（非常にまれ）は扱わない
            if length & 0x8000 != 0 || value + length > end { return out; }
            if seg[pos + 1] == 2 && LOCATION_DATASETS.contains(&seg[pos + 2]) && length > 0 { out.push((value, length)); }
            pos = value + length;
        }
    }
    out
}

pub fn has_location(seg: &[u8]) -> bool {
    location_values(seg).iter().any(|&(s, n)| !strip(&seg[s..s + n], |b| b == b' ' || b == 0).is_empty())
}

/// 地名の値を同じ長さの空白で塗りつぶす。塗りつぶした項目数を返す。
pub fn remove_location(seg: &mut [u8]) -> usize {
    let found = location_values(seg);
    for &(s, n) in &found { seg[s..s + n].fill(b' '); }
    found.len()
}
