//! Windows の画像機能・サムネイルを Python 版と突き合わせる道具の、Rust 側（compat/wic_compare.py が呼ぶ）。
//! 使い方: wic_run 指示.jsonl 答え.jsonl
use std::path::Path;

use pc_base::file_utils::sha256_bytes;
use pc_base::{py, Result};
use pc_imaging::converter::{self, ConvertRequest, ResizeSpec};
use pc_imaging::raster::{Raster, Step};
use pc_imaging::thumbnail::{load_preview, PreviewImage};
use pc_imaging::wic;
use serde_json::{json, Value};

fn n(v: &Value) -> usize { v.as_u64().unwrap() as usize }
fn show(r: Raster) -> String { format!("{}x{} {}", r.width, r.height, sha256_bytes(&r.data)) }

fn run(c: &Value) -> Result<Value> {
    let path = Path::new(c["path"].as_str().unwrap());
    let pair = |v: &Value| v.as_array().map(|a| (n(&a[0]), n(&a[1])));
    Ok(match c["op"].as_str().unwrap() {
        "size" => json!(wic::decode_size(path)?),
        "decode" => {
            let steps: Vec<Step> = c["steps"].as_array().unwrap().iter().map(|s| match s.as_str().unwrap() {
                "flip_h" => Step::FlipH, "flip_v" => Step::FlipV, "rot90" => Step::Rot90, "rot180" => Step::Rot180, _ => Step::Rot270 }).collect();
            let crop = c["crop"].as_array().map(|a| (n(&a[0]), n(&a[1]), n(&a[2]), n(&a[3])));
            json!(show(wic::decode(path, &steps, crop, pair(&c["scaled"]))?))
        }
        "encode" => { // path は BGRA の画素のファイル
            let r = Raster::new(n(&c["w"]), n(&c["h"]), std::fs::read(path).unwrap())?;
            let data = wic::encode(&r, c["format"].as_str().unwrap(), c["quality"].as_i64().unwrap())?;
            json!(format!("{} {}", data.len(), sha256_bytes(&data)))
        }
        "convert" => {
            let resize = pair(&c["scaled"]).map(|s| ResizeSpec { width: s.0 as i64, height: s.1 as i64, fit: c["fit"].as_str().unwrap().into() });
            let r = converter::convert(&ConvertRequest { source: path.into(), target: c["target"].as_str().unwrap().into(),
                output_dir: Some(Path::new(c["out"].as_str().unwrap()).join("rust")), quality: c["quality"].as_i64().unwrap(), resize }, None)?;
            json!([py::name(&r.output), r.width, r.height, r.size_bytes, r.engine, r.notes, sha256_bytes(&std::fs::read(&r.output).unwrap())])
        }
        "fitted" => {
            let i = converter::probe(path)?;
            let r = converter::load_fitted(&i, pair(&c["scaled"]).unwrap(), c["fit"].as_str().unwrap(), c["rotate"] == true)?;
            json!([i.format, i.width, i.height, i.orientation, i.stored_size, i.rotation, show(r)])
        }
        "thumb" => json!(match load_preview(path, n(&c["size"])) {
            Ok(PreviewImage::Ppm(p)) => format!("{} {}", String::from_utf8_lossy(p.split(|b| *b == b'\n').next().unwrap()), sha256_bytes(&p)),
            Ok(PreviewImage::Png(_)) => "png".into(),
            Err(m) => m,
        }),
        op => panic!("知らない指示: {op}"),
    })
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let out: String = std::fs::read_to_string(&args[1]).unwrap().lines().map(|line| {
        let c: Value = serde_json::from_str(line).unwrap();
        let v = run(&c).unwrap_or_else(|e| {
            let chain: Vec<String> = e.chain().iter().map(|x| format!("{}: {}", x.type_name(), x.message)).collect();
            json!(chain.join(" ← "))
        });
        py::json_dumps(&v) + "\n"
    }).collect();
    std::fs::write(&args[2], out).unwrap();
}
