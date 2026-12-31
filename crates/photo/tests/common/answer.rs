//! 種類（0 写真 / 1 TIFF / 2 XMP / 3 IPTC / 4 名前の並べ替え）ごとの答えを JSON にする。見本との比較と、Python との直の比較で使う。
use pc_base::errors::{PcError, Result};
use pc_base::file_utils::sha256_bytes;
use pc_photo::formats::{exif, iptc, xmp};
use pc_photo::metadata_cleaner::{clean_bytes, inspect_bytes, inspect_file, MetadataInfo};
use pc_photo::photo_scanner::natural_sort;
use serde_json::{json, Value};
use std::path::Path;

fn err(e: &PcError) -> Value {
    json!({"error": e.type_name(), "text": e.message, "chain": e.chain().iter().map(|x| format!("{}: {}", x.type_name(), x.message)).collect::<Vec<_>>()})
}
fn marks(v: &[exif::Mark]) -> String {
    let s: String = v.iter().map(|m| match m {
        exif::Mark::BrokenIfd(n) => format!("{n}|broken\n"),
        exif::Mark::Entry(n, t, y, c, raw) => format!("{n}|{t}|{y}|{c}|{}\n", sha256_bytes(raw)),
        exif::Mark::BrokenEntry(n, t) => format!("{n}|{t}|broken\n"),
        exif::Mark::Thumbnail(n, raw) => format!("{n}|thumbnail|{}\n", sha256_bytes(raw)),
    }).collect();
    sha256_bytes(s.as_bytes())
}
fn info(i: &MetadataInfo) -> Value {
    json!({"format": i.format, "width": i.width, "height": i.height, "has_gps": i.has_gps, "places": i.gps_places, "pointer": i.gps_pointer, "has_exif": i.has_exif,
        "orientation": i.orientation, "rotation": i.rotation, "taken": i.taken, "tags": i.other_tag_count, "warnings": i.warnings,
        "marks": i.exif_fingerprints.iter().map(|m| marks(m)).collect::<Vec<_>>()})
}
fn or(r: Result<Value>) -> Value { r.unwrap_or_else(|e| err(&e)) }

/// n は 1 から数えた番号（4 つに 1 つは、ファイルからも読む）
pub fn answer(n: usize, kind: u8, d: &[u8], tmp: &Path) -> Value {
    match kind {
        0 => {
            let clean = |g, x| or(clean_bytes(d, g, x).map(|r| json!({"sha": sha256_bytes(&r.data), "len": r.data.len(), "flags": [r.changed, r.gps_removed, r.exif_removed],
                "before": info(&r.before), "after": info(&r.after)})));
            let mut a = vec![or(inspect_bytes(d).map(|i| info(&i))), clean(true, false), clean(true, true), clean(false, true)];
            if n % 4 == 0 {
                std::fs::write(tmp, d).unwrap();
                a.push(or(inspect_file(tmp).map(|i| info(&i))));
            }
            json!(a)
        }
        1 => {
            let mut a = d.to_vec();
            let gps = or(exif::remove_gps(&mut a).map(|c| json!(c)));
            let gps_ok = gps.is_boolean();
            let mut b = d.to_vec();
            let min = or(exif::minimize(&mut b).map(|_| json!(true)));
            json!([or(exif::summarize(d).map(|s| json!([s.big_endian, s.orientation, s.gps_pointer, s.gps_tags, s.other_tag_count, s.ifd_count, s.warnings]))),
                gps, if gps_ok { sha256_bytes(&a) } else { String::new() }, min, sha256_bytes(&b), or(exif::fingerprint(d).map(|m| json!(marks(&m)))), exif::read_datetime(d)])
        }
        2 => {
            let mut a = d.to_vec();
            let mut b = d.to_vec();
            let x = or(xmp::remove_gps(&mut a).map(|c| json!(c)));
            let y = or(xmp::remove_personal(&mut b).map(|c| json!(c)));
            json!([xmp::has_gps(d), xmp::has_personal(d), xmp::looks_like_xmp(d), if x.is_number() { sha256_bytes(&a) } else { String::new() }, x, if y.is_number() { sha256_bytes(&b) } else { String::new() }, y])
        }
        3 => {
            let mut a = d.to_vec();
            json!([iptc::has_location(d), iptc::remove_location(&mut a), sha256_bytes(&a)])
        }
        _ => {
            let names: Vec<String> = std::str::from_utf8(d).unwrap().split('\n').map(String::from).collect();
            or(natural_sort(names, |s| s.clone()).map(|v| json!(v)))
        }
    }
}

/// [種類 1 バイト][長さ 4 バイト][中身] の並び
pub fn cases(input: &[u8]) -> Vec<(u8, &[u8])> {
    let (mut out, mut p) = (vec![], 0);
    while p < input.len() {
        let len = u32::from_le_bytes(input[p + 1..p + 5].try_into().unwrap()) as usize;
        out.push((input[p], &input[p + 5..p + 5 + len]));
        p += 5 + len;
    }
    out
}
