"""画像：A4・300dpi 相当（2480×3508）で、Python 版と Rust 版の速さと答えを比べる。
使い方: python3.12 compat/imaging_speed.py [Rust の道具（release）]"""
import hashlib, os, random, subprocess, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.imaging import enhance as en, gif_codec, png_codec, raster as rs, webp_codec
W, H = 2480, 3508
tool = sys.argv[1] if len(sys.argv) > 1 else "target/release/examples/imaging_speed"
rng = random.Random(1)
grain = [bytes(rng.randrange(8) for _ in range(W * 4)) for _ in range(16)]
base = [bytes(min(247, (60 if (x // 9 + y) % 5 == 0 else 190) + x * 30 // W + c * 5) for x in range(W) for c in range(4)) for y in range(5)]
data = bytearray(b"".join(rs.add_bytes(base[y // 12 % 5], grain[y * 7 % 16]) for y in range(H))); data[3::4] = b"\xff" * (W * H)
r = rs.Raster(W, H, bytes(data))
png, gif = png_codec.encode_png(r), gif_codec.encode_gif(r)
jobs = {**{m: (lambda m=m: en.enhance(r, m, scale=4.0).data) for m in ("sharp", "clear", "strong", "smooth")},
        "png_enc": lambda: png_codec.encode_png(r), "png_dec": lambda: png_codec.decode_png(png).data, "gif_enc": lambda: gif_codec.encode_gif(r),
        "gif_dec": lambda: gif_codec.decode_gif(gif).data, "webp_enc": lambda: webp_codec.encode_webp(r), "rot90": lambda: rs.rotate_90(r).data,
        "rot180": lambda: rs.rotate_180(r).data, "flip_h": lambda: rs.flip_horizontal(r).data, "crop": lambda: rs.crop(r, 100, 100, 2000, 3000).data,
        "resize": lambda: rs.resize(r, 620, 877).data}
with tempfile.NamedTemporaryFile(delete=False) as f: f.write(r.data)
lines = subprocess.run([tool, f.name, str(W), str(H)], check=True, capture_output=True, text=True).stdout.splitlines(); os.unlink(f.name)
bad = 0
for line in lines:
    name, seconds, digest = line.split("\t")
    t = time.time(); d = jobs[name](); t = time.time() - t
    same = hashlib.sha256(d).hexdigest() == digest; bad += not same
    print(f"{name:9} Python {t:7.2f} 秒  Rust {float(seconds):6.3f} 秒  {t / float(seconds):6.1f} 倍  {'同じ' if same else '違う'}")
sys.exit(1 if bad else 0)
