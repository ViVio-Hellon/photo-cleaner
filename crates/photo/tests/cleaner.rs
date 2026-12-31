//! GPS / EXIF の確認・削除と、「写真を壊さない」ための安全策（前の版の test_metadata_cleaner・test_corruption_safety）。
#[allow(dead_code)]
mod common;

use common::{fixture, has};
use pc_base::errors::Kind;
use pc_photo::formats::base::BytesSource;
use pc_photo::formats::{exif, png, xmp};
use pc_photo::metadata_cleaner::{clean_bytes, detect_format, inspect_bytes, CleanResult};

fn gps(name: &str) -> CleanResult { clean_bytes(&fixture(name), true, false).unwrap() }
fn all(name: &str) -> CleanResult { clean_bytes(&fixture(name), true, true).unwrap() }
fn kind(name: &str) -> Kind { clean_bytes(&fixture(name), true, false).unwrap_err().kind }

#[test]
fn exif_remove_gps_keeps_other_tags() {
    for name in ["tiff_be", "tiff_le"] {
        let mut t = fixture(name);
        let before = exif::summarize(&t).unwrap();
        assert!(before.has_gps());
        assert!(exif::remove_gps(&mut t).unwrap());
        let after = exif::summarize(&t).unwrap();
        assert!(!after.gps_pointer);
        assert_eq!((after.other_tag_count, after.orientation, after.ifd_count), (before.other_tag_count, Some(6), 2));
        assert!(!has(&t, "2024:05:01\0")); // GPS の日付の値が消えている
        assert_eq!(exif::read_datetime(&t).unwrap(), "2024:05:01 12:34:56");
    }
}

#[test]
fn exif_minimize_keeps_only_orientation() {
    let mut t = fixture("tiff_o8");
    let n = t.len();
    exif::minimize(&mut t).unwrap();
    let s = exif::summarize(&t).unwrap();
    assert_eq!((t.len(), s.orientation, s.other_tag_count, s.gps_pointer), (n, Some(8), 0, false));
    assert!(!has(&t, "Apple"));
}

#[test]
fn exif_broken() {
    let mut t = fixture("tiff_bad_gps");
    assert!(exif::summarize(&t).unwrap().gps_pointer);
    exif::remove_gps(&mut t).unwrap();
    assert!(!exif::summarize(&t).unwrap().gps_pointer);
    for bad in [b"XX\x00\x2a\x00\x00\x00\x08", b"MM\x00\x2a\x00\x00\xff\xff"] {
        assert_eq!(exif::summarize(bad).unwrap_err().kind, Kind::Corrupt);
    }
}

#[test]
fn xmp_blanks_only_what_it_should() {
    let packet = fixture("xmp");
    let mut a = packet.clone();
    assert!(xmp::has_gps(&a));
    assert!(xmp::remove_gps(&mut a).unwrap() >= 4);
    assert_eq!(a.len(), packet.len());
    assert!(!xmp::has_gps(&a) && !has(&a, "Tokyo") && !has(&a, "139,46") && has(&a, "CreateDate")); // GPS モードでは日時は残す
    let mut b = packet;
    xmp::remove_personal(&mut b).unwrap();
    assert!(!xmp::has_gps(&b) && !xmp::has_personal(&b) && !has(&b, "Taro") && !has(&b, "CreateDate"));
    assert!(has(&b, "hdrgm:Version=\"1.0\"") && has(&b, "tiff:Orientation=\"6\""));
}

#[test]
fn jpeg() {
    let data = fixture("jpeg_full");
    let r = gps("jpeg_full");
    let i = &r.before;
    assert_eq!((i.format, i.width, i.height, i.orientation), ("jpeg", Some(4032), Some(3024), Some(6)));
    assert_eq!(i.gps_places, ["EXIF", "XMP"]);
    assert!(r.gps_removed && !r.after.has_gps && r.after.has_exif); // 機種などは残る
    assert!(has(&r.data, "iPhone 15 Pro") && has(&r.data, "hello") && r.data.len() == data.len());
    let sos = data.windows(2).position(|w| w == [0xff, 0xda]).unwrap();
    assert_eq!(r.data[sos..], data[sos..]); // 画像データは完全に同じ

    let r = all("jpeg_secret");
    assert!(r.exif_removed && r.data.len() == fixture("jpeg_secret").len() && r.after.orientation == Some(6));
    for w in ["Apple", "iPhone", "2024:05:01", "secret", "Osaka", "Taro", "Tokyo"] { assert!(!has(&r.data, w), "{w}"); }
    assert!(has(&r.data, "ICC_PROFILE")); // 色の情報は残す

    let r = gps("jpeg_iptc");
    assert!(r.before.has_gps && r.before.gps_places.contains(&"IPTC（地名）".to_string()));
    assert!(!has(&r.data, "Osaka") && has(&r.data, "Photoshop 3.0"));

    let r = gps("jpeg_le");
    assert!(r.gps_removed && r.after.orientation == Some(6));

    let r = gps("jpeg_embedded");
    assert_eq!(r.before.gps_places, ["埋め込み画像2のEXIF"]);
    assert!(!r.after.has_gps && r.data.len() == fixture("jpeg_embedded").len());

    let r = all("jpeg_plain");
    assert!(!r.changed && r.data == fixture("jpeg_plain"));

    let r = gps("jpeg_empty_gps");
    assert!(!r.before.has_gps && r.before.gps_pointer && !r.after.gps_pointer && !r.gps_removed); // 位置情報は元々なかった

    assert_eq!(inspect_bytes(&data[..40]).unwrap_err().kind, Kind::Corrupt);
}

#[test]
fn heif() {
    for name in ["heic_full", "heic_idat", "heic_split", "heic_no_header"] {
        let r = gps(name);
        assert_eq!((r.before.format, r.before.has_gps, r.gps_removed), ("heif", true, true));
        assert!(r.data.len() == fixture(name).len() && !r.after.has_gps && r.after.orientation == Some(6) && has(&r.data, "iPhone 15 Pro"));
    }
    let r = gps("heic_full");
    assert_eq!((r.before.width, r.before.height), (Some(4032), Some(3024)));
    assert_eq!(r.before.gps_places, ["EXIF", "XMP"]);
    assert!(!has(&r.data, "Tokyo") && has(&gps("heic_split").data, "GAPGAPGAP"));
    assert_eq!(inspect_bytes(&fixture("heic_rotated")).unwrap().rotation, 3);

    let (data, r) = (fixture("heic_full"), all("heic_full"));
    assert!(r.data.len() == data.len() && r.after.orientation == Some(6));
    for w in ["Apple", "iPhone", "2024:05:01", "Taro", "Tokyo"] { assert!(!has(&r.data, w), "{w}"); }
    assert_eq!(r.data[data.len() - 300..], data[data.len() - 300..]); // 主画像（mdat の末尾）

    assert!(!gps("heic_plain").before.has_gps && !gps("heic_plain").changed);
    assert_eq!(inspect_bytes(b"\0\0\0\x18ftypmp42\0\0\0\0mp42isom").unwrap_err().kind, Kind::Unsupported);
}

#[test]
fn png_chunks() {
    let data = fixture("png_full");
    let r = gps("png_full");
    assert_eq!((r.before.has_gps, r.before.width, r.before.height), (true, Some(8), Some(6)));
    assert!(r.gps_removed && !r.after.has_gps && r.after.orientation == Some(6));
    assert_eq!(png::image_chunks(&r.data).unwrap(), png::image_chunks(&data).unwrap());
    assert!(has(&r.data, "Author")); // GPS モードでは他の情報は残す

    let r = gps("png_raw");
    assert_eq!(r.before.gps_places, ["EXIF（埋め込みプロファイル）"]);
    assert!(!r.after.has_gps);

    let r = all("png_all");
    assert!(r.exif_removed && !r.after.has_exif && r.after.orientation == Some(6));
    for w in ["Author", "Taro", "tIME", "Apple", "Tokyo"] { assert!(!has(&r.data, w), "{w}"); }
    assert_eq!(png::image_chunks(&r.data).unwrap(), png::image_chunks(&fixture("png_all")).unwrap());

    let out = gps("png_tail").data;
    assert!(out.ends_with(b"TRAILING-DATA"));
    for c in png::parse_chunks(&BytesSource(&out)).unwrap() { // CRC が正しい
        assert_eq!(out[c.offset..c.end()], png::make_chunk(&c.typ, &out[c.data_start()..c.data_start() + c.length]));
    }
}

#[test]
fn detection() {
    assert_eq!(inspect_bytes(&[&b"GIF89a"[..], &[0; 100]].concat()).unwrap_err().kind, Kind::Unsupported);
    for (f, want) in [("jpeg_plain", "jpeg"), ("png_plain", "png"), ("heic_plain", "heif")] {
        assert_eq!(detect_format(&fixture(f)[..32]), Some(want));
    }
}

/// GPS と GPS 以外が場所を共有している壊れ方（実在のカメラ写真で見つかった形）では、ポインタだけを消す
#[test]
fn shared_exif_data_is_kept() {
    for name in ["jpeg_shared_ifd", "jpeg_shared_thumb"] {
        let r = gps(name);
        assert!(!r.after.gps_pointer);
        assert_eq!(r.after.exif_fingerprints, r.before.exif_fingerprints);
        assert!(has(&r.data, "iPhone 15 Pro back triple camera"));
    }
}

#[test]
fn dangerous_files_are_refused() {
    let info = inspect_bytes(&fixture("jpeg_mpf_inside")).unwrap();
    assert!(info.warnings.iter().any(|w| w.contains("重なっています")));
    for name in ["jpeg_mpf_inside", "jpeg_bad_marker", "jpeg_mpf_cut"] { assert_eq!(kind(name), Kind::MetadataWrite, "{name}"); }
    for name in ["heic_overlap", "heic_into_meta", "heic_bad_iinf"] { assert_eq!(kind(name), Kind::Corrupt, "{name}"); }
}

/// 最後の 1 バイトが 0xFF で切れたファイル（前の版は止まらなくなった）でも、必ず終わる
#[test]
fn cut_at_ff_ends() {
    let d = fixture("jpeg_embedded");
    let eoi = d.windows(2).position(|w| w == [0xff, 0xd9]).unwrap();
    let mut cut = d[..=eoi].to_vec();
    // 2 枚目の位置と長さを、ファイルの中に収める
    let mp = cut.windows(4).position(|w| w == b"MPF\0").unwrap() + 4;
    cut[mp + 70..mp + 78].copy_from_slice(&[0, 0, 0, 1, 0, 0, 0, 1]);
    assert!(inspect_bytes(&cut).unwrap().warnings[0].contains("EOI"));
}
