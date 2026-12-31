//! 速さを測る（A4・300dpi 相当 2480×3508）。compat/imaging_speed.py が画素と一緒に呼ぶ。
//! 使い方: imaging_speed 画素.bin 幅 高さ
use pc_base::file_utils::sha256_bytes;
use pc_imaging::enhance::{enhance, Options};
use pc_imaging::{gif_codec, png_codec, raster as rs, webp_codec, Raster};
use std::time::Instant;

fn main() {
    let a: Vec<String> = std::env::args().collect();
    let r = Raster::new(a[2].parse().unwrap(), a[3].parse().unwrap(), std::fs::read(&a[1]).unwrap()).unwrap();
    let show = |name: &str, f: &dyn Fn() -> Vec<u8>| {
        let t = Instant::now();
        let out = f();
        println!("{name}\t{:.3}\t{}", t.elapsed().as_secs_f64(), sha256_bytes(&out));
    };
    for mode in ["sharp", "clear", "strong", "smooth"] {
        show(mode, &|| enhance(&r, mode, Options { scale: 4.0, ..Default::default() }).unwrap().data);
    }
    let png = png_codec::encode_png(&r).unwrap();
    let gif = gif_codec::encode_gif(&r);
    show("png_enc", &|| png_codec::encode_png(&r).unwrap());
    show("png_dec", &|| png_codec::decode_png(&png).unwrap().data);
    show("gif_enc", &|| gif_codec::encode_gif(&r));
    show("gif_dec", &|| gif_codec::decode_gif(&gif).unwrap().data);
    show("webp_enc", &|| webp_codec::encode_webp(&r, None).unwrap());
    show("rot90", &|| rs::rotate_90(&r).data);
    show("rot180", &|| rs::rotate_180(&r).data);
    show("flip_h", &|| rs::flip_horizontal(&r).data);
    show("crop", &|| rs::crop(&r, 100, 100, 2000, 3000).unwrap().data);
    show("resize", &|| rs::resize(&r, 620, 877).unwrap().data);
}
