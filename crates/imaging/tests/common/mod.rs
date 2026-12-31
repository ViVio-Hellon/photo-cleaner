//! 1 件の指示（JSON と画素・ファイルのバイト列）を受けて、答えを 1 行の文字にする。
//! 見本の試験（golden.rs）と、Python と直に比べる道具（examples/imaging_run.rs）で同じものを使う。

use std::path::{Path, PathBuf};

use pc_base::file_utils::sha256_bytes;
use pc_base::Result;
use pc_imaging::batch::{self, BatchOptions, ImageItem, SizeRule};
use pc_imaging::converter::{self, ConvertRequest, ConvertResult, ResizeSpec};
use pc_imaging::enhance::{self as en, Options};
use pc_imaging::raster::{self as rs, Raster, Step};
use pc_imaging::{geometry, gif_codec, png_codec, thumbnail, webp_codec};
use serde_json::{json, Value};

fn n(v: &Value) -> usize { v.as_u64().unwrap() as usize }
fn pair(v: &Value) -> Option<(i64, i64)> { Some((v[0].as_i64()?, v[1].as_i64()?)) }
fn text(v: &Value) -> &str { v.as_str().unwrap() }

pub fn show(r: &Raster) -> String { format!("{}x{} {}", r.width, r.height, sha256_bytes(&r.data)) }

pub fn answer(c: &Value, blob: &[u8]) -> String {
    match run(c, blob) {
        Ok(s) => s,
        Err(e) => format!("{}: {}", e.type_name(), e.message),
    }
}

fn run(c: &Value, blob: &[u8]) -> Result<String> {
    let data = c["data"].as_array().map(|d| &blob[n(&d[0])..n(&d[0]) + n(&d[1])]).unwrap_or_default();
    let image = || Raster::new(n(&c["w"]), n(&c["h"]), data.to_vec());
    let a = &c["args"];
    Ok(match text(&c["op"]) {
        "png_dec" => show(&png_codec::decode_png(data)?),
        "gif_dec" => show(&gif_codec::decode_gif(data)?),
        "sizes" => format!("{:?} {:?} {:?}", png_codec::read_size(data).map_err(|e| e.message), gif_codec::read_size(data).map_err(|e| e.message),
            webp_codec::read_size(data)).replace("\"", "") + &format!(" {:?}", converter::detect(data)),
        "png_enc" => sha256_bytes(&png_codec::encode_png_level(&image()?, n(&a[0]) as u32)?),
        "gif_enc" => sha256_bytes(&gif_codec::encode_gif(&image()?)),
        "webp_enc" => {
            let mut steps = Vec::new();
            let mut f = |a, b| steps.push((a, b));
            let out = webp_codec::encode_webp(&image()?, Some(&mut f))?;
            format!("{} {}", sha256_bytes(&out), json!(steps))
        }
        "lengths" => json!(webp_codec::code_lengths(&a[0].as_array().unwrap().iter().map(|v| v.as_u64().unwrap()).collect::<Vec<_>>(), n(&a[1]) as u32)).to_string(),
        "orient" => show(&rs::apply_orientation(image()?, n(&a[0]) as u32)),
        "step" => show(&rs::apply_step(&image()?, match text(&a[0]) {
            "flip_h" => Step::FlipH, "flip_v" => Step::FlipV, "rot90" => Step::Rot90, "rot180" => Step::Rot180, _ => Step::Rot270 })),
        "crop" => show(&rs::crop(&image()?, n(&a[0]), n(&a[1]), n(&a[2]), n(&a[3]))?),
        "pad" => show(&rs::pad(&image()?, n(&a[0]), n(&a[1]), n(&a[2]), n(&a[3]))?),
        "flatten" => show(&rs::flatten(image()?)),
        "resize" => show(&rs::resize(&image()?, n(&a[0]), n(&a[1]))?),
        "ppm" => sha256_bytes(&thumbnail::bgra_to_ppm(data, n(&c["w"]), n(&c["h"]))),
        "shrink" => thumbnail::shrink_factor(n(&a[0]), n(&a[1]), n(&a[2])).to_string(),
        "enhance" => {
            let mut steps = Vec::new();
            let mut f = |a, b| { steps.push((a, b)); Ok(()) };
            let levels = a[5].as_array().map(|v| std::array::from_fn(|i| pair(&v[i]).map(|p| (p.0 as i32, p.1 as i32)).unwrap()));
            let out = en::enhance(&image()?, text(&a[0]), Options { strength: a[1].as_i64().unwrap(), scale: a[2].as_f64().unwrap(),
                threshold: a[3].as_i64(), band_rows: n(&a[4]), levels, progress: Some(&mut f) })?;
            format!("{} {}", show(&out), json!(steps))
        }
        "measure" => {
            let r = image()?;
            let modes: Vec<i64> = en::MODES.iter().map(|m| en::auto_threshold(&r, m.0)).collect();
            json!([en::estimate_grain(&r), modes, en::measure_levels(&r, a[0].as_f64().unwrap())]).to_string()
        }
        "box" => en::smooth_box(a[0].as_f64().unwrap()).to_string(),
        "ratio" => json!(geometry::parse_ratio(text(&a[0]))?).to_string(),
        "other" => json!(geometry::size_from_ratio(pair(&a[0]), (n(&a[1][0]), n(&a[1][1])), a[2].as_i64(), a[3].as_i64())?).to_string(),
        "plan" => {
            let p = geometry::plan((n(&a[0][0]), n(&a[0][1])), pair(&a[1]), text(&a[2]))?;
            json!([p.crop, p.scaled, p.canvas, p.offset, p.source, p.needs_crop(), p.needs_scale(), p.needs_pad()]).to_string()
        }
        op => panic!("知らない指示: {op}"),
    })
}

// ---------------------------------------------------------------- ファイルの変換

fn result(root: &Path, r: &ConvertResult) -> Value {
    let short = |p: &Path| p.strip_prefix(root).unwrap_or(p).to_string_lossy().replace('\\', "/");
    json!([short(&r.source), short(&r.output), r.width, r.height, r.size_bytes, r.engine, r.notes])
}

/// 1 枚の変換。cwd ではなく root からの名前で答える
pub fn convert(root: &Path, c: &Value) -> Value {
    let request = ConvertRequest { source: root.join(text(&c["source"])), target: text(&c["target"]).into(),
        output_dir: c["out"].as_str().map(|d| root.join(d)), quality: 90,
        resize: pair(&c["size"]).map(|s| ResizeSpec { width: s.0, height: s.1, fit: text(&c["fit"]).into() }) };
    let mut steps = Vec::new();
    let mut f = |s: &str, a: usize, b: usize, t: &str| steps.push(json!([s, a, b, t]));
    match converter::convert(&request, Some(&mut f)) {
        Ok(r) => json!([result(root, &r), steps]),
        Err(e) => json!([format!("{}: {}", e.type_name(), e.message.replace(&*root.to_string_lossy(), "")), steps]),
    }
}

pub fn fitted(root: &Path, c: &Value) -> Value {
    let get = || {
        let info = converter::probe(&root.join(text(&c["source"])))?;
        let r = converter::load_fitted(&info, (n(&c["box"][0]), n(&c["box"][1])), text(&c["fit"]), c["rotate"] == true)?;
        Ok(json!([info.format, info.width, info.height, info.orientation, info.stored_size, info.rotation, info.file_size, info.taken, info.format_name(), show(&r)]))
    };
    get().unwrap_or_else(|e: pc_base::PcError| json!(format!("{}: {}", e.type_name(), e.message)))
}

/// フォルダを集めて、まとめて変換する。
pub fn run_batch(root: &Path, c: &Value) -> Value {
    let short = |p: &str| p.replace('\\', "/").replace(&*root.to_string_lossy().replace('\\', "/"), "");
    let list: Vec<PathBuf> = c["sources"].as_array().unwrap().iter().map(|s| root.join(text(s))).collect();
    let found = match batch::collect_images(&list, c["recursive"] == true, None, None) {
        Ok(f) => f,
        Err(e) => return json!(format!("{}: {}", e.type_name(), e.message)),
    };
    let items: Vec<Value> = found.items.iter().map(|i: &ImageItem| json!([short(&i.path.to_string_lossy()), short(&i.root.to_string_lossy()), i.format, i.relative_folder().to_string_lossy().replace('\\', "/")])).collect();
    let rule = c["rule"].as_object().map(|r| SizeRule { ratio: pair(&r["ratio"]), width: r["width"].as_i64(), height: r["height"].as_i64(), fit: text(&r["fit"]).into() });
    let options = BatchOptions { target: text(&c["target"]).into(), quality: 80, size_rule: rule, output_dir: c["out"].as_str().map(|d| root.join(d)),
        report_dir: Some(root.join("logs")), run_id: "run-1".into() };
    let mut steps = Vec::new();
    let mut f = |s: &str, a: f64, b: usize, t: &str| steps.push(json!([s, a, b, t]));
    let r = batch::convert_many(&found.items, &options, None, Some(&mut f));
    let issues = |v: &[pc_base::models::FileIssue]| v.iter().map(|i| json!([short(&i.path), i.stage, short(&i.message), i.level, i.code, i.whys.iter().map(|w| short(w)).collect::<Vec<_>>(), i.remedy, short(&i.exception), i.symptom])).collect::<Vec<_>>();
    json!([items, issues(&found.issues), found.folders, found.skipped, r.results.iter().map(|x| result(root, x)).collect::<Vec<_>>(),
        issues(&r.issues), r.total, r.cancelled, r.report_path.is_some(), r.why_sheet_path.is_some(), steps])
}
