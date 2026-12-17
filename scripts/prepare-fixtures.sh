#!/usr/bin/env bash
# Run from the repository root. Needs ffmpeg with libx264 and Python 3 + NumPy.
# Replay locally with scripts/prepare-fixtures.sh --play a
set -euo pipefail
if (( $# )); then
    if [[ $# != 2 || $1 != --play || ! ${2:-} =~ ^[abc]$ ]]; then
        echo "Usage: $0 [--play a|b|c]" >&2
        exit 2
    fi
    exec ffplay -loglevel warning -autoexit ".local/fixtures/$2/index.m3u8"
fi
export OPENBLAS_NUM_THREADS=1
python3 - <<'PY'
import hashlib
import json
import math
from pathlib import Path
import subprocess
import tempfile

import numpy as np

root = Path(".local/fixtures")
root.mkdir(parents=True, exist_ok=True)
names = ["index.m3u8"] + [f"seg{i:03d}.ts" for i in range(30)]
w, h = 640, 360
x = np.arange(w, dtype=np.float32)[None, :]
y = np.arange(h, dtype=np.float32)[:, None]
sin, cos, exp = np.sin, np.cos, np.exp


def stars(rng):
    sky = np.zeros((h, w), dtype=np.float32)
    sky[rng.integers(h, size=950), rng.integers(w, size=950)] = rng.uniform(30, 210, 950)
    return sky


def aurora(rng):
    sky = stars(rng)
    ridge = 236 - 23*sin(x/72) - 13*cos(x/38) - 7*sin(x/13) - 4*cos(x/5) - rng.uniform(0, 3, w)
    land = y > ridge
    glow = exp(-((y-235)/75)**2)
    water = y[267:] - 267
    for frame in range(1800):
        t = frame * math.tau / 1800
        edge = 136 + 39*sin(x/92+3*t) + 15*sin(x/48-5*t) + 5*cos(x/19+9*t)
        rays = .78 + .13*sin(x/6+sin(x/20-6*t)*5) + .09*cos(x/1.7+6*t)
        light = exp(-abs(y-edge)/np.where(y < edge, 53., 6.).astype('f')) * rays
        violet = exp(-((y-edge+58)/51)**2) * rays
        star = sky * (.78+.22*sin(9*t+x))
        img = np.stack((9+19*glow+67*violet+star, 14+96*glow+203*light+star,
                        39+118*glow+109*light+100*violet+star), axis=2)
        img[land] = (6, 14, 33)
        ripple = sin(water*2.7 + 37*t + 1.5*sin(x/15+water+7*t))
        src = 223 - water*1.65 + ripple*(3+water*.14)
        img[267:] = img[src.astype(int), np.arange(w)] * (.68+.17*ripple[..., None])
        yield img


def orbit(rng):
    sky = stars(rng)
    nebula = exp(-((y-.35*x-75+21*sin(x/55))/65)**2)
    u, v = x-327, y-179
    r = np.hypot(u, v)
    z = np.sqrt(np.maximum(0, 120**2-r*r))
    shade = np.clip((-.73*u-.55*v+.32*z)/110, 0, 1)
    rim = exp(-abs(r-120)/5)
    lat = v+.22*u+.14*z
    ring = np.hypot(u-.25*v, (v+.25*u)*4.8)
    dust = np.where((ring>159) & (ring<254) & ((ring<219) | (ring>226)),
                    .58+.25*sin(ring*.65)+.16*cos(ring*2.8), 0)
    dust *= (r>120) | (v+.25*u>0)
    for frame in range(1800):
        t = frame * math.tau / 1800
        bands = lat + 4*sin(u/23+lat/20-7*t) + 1.8*cos(lat/4+u/14-12*t)
        stripe = .72+.18*sin(bands/7)+.09*cos(bands/2)+.04*sin(bands)
        d = np.hypot(u-262*cos(4*t), v+65*cos(4*t)-66*sin(4*t))
        moon = (d<10)*np.clip(.6-(u-262*cos(4*t))/14, 0, 1)
        bg = np.roll(sky, frame*w//1800, axis=1)
        channels = []
        for base, haze, sun, ice in [(12, 38, 255, 104), (9, 15, 154, 189), (36, 68, 96, 255)]:
            outside = base+bg+haze*nebula
            planet = base+sun*shade*stripe+ice*.07
            layer = np.where(r<120, planet, outside) + rim*ice*.44
            layer += dust*ice*.95
            channels.append(np.where((d<10) & ((r>120) | (sin(4*t)>0)), base+moon*ice, layer))
        yield np.stack(channels, axis=2)


def surf(rng):
    horizon = 155
    depth = y[horizon:]-horizon
    distance = 850/(depth+18)
    grain = rng.normal(0, 1, (h-horizon, w)).astype('f')
    for frame in range(1800):
        t = frame * math.tau / 1800
        sx, sy = 390+55*sin(t), 107+16*cos(t)
        radius = np.hypot(x-sx, y[:horizon]-sy)
        sky = (y[:horizon]/horizon)**1.2 + exp(-radius/80)*.6
        clouds = sin(y[:horizon]/3+sin(x/47-3*t))*sin(x/97-2*t)
        img = np.empty((h, w, 3), dtype='f')
        for k, (base, gain) in enumerate([(81, 170), (47, 76), (129, -32)]):
            img[:horizon,:,k] = base + gain*sky + clouds*8
        img[:horizon][radius < 36] = (255, 247, 185)
        wave = sin(4*distance+32*t+.8*sin(x/19+depth*.15-5*t))
        ripple = cos(depth*1.8+9*t+2*sin(x/14+depth*.6+7*t))
        foam = np.clip((wave+.18*ripple+.07*grain-.84)*3.2, 0, 1)
        reflection = exp(-((x-sx+15*ripple+18*wave)/(24+.25*depth))**2)
        glint = reflection * (1.2+.65*ripple+.32*wave)
        for k, (base, gain, light) in enumerate([(12, 165, 230), (62, 34, 138), (99, 34, 52)]):
            sea = base + gain*exp(-depth/53) + 14*wave + 8*ripple + light*glint
            img[horizon:,:,k] = sea + foam*(depth/205)*145
        yield img


def registration(folder, video, title):
    files = []
    for name in names:
        data = (folder/name).read_bytes()
        files.append(dict(path=name, size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest()))
    return dict(id=video, title=title, origin_uri=f"origin://{video}", duration_seconds=60,
                profile="hls-720p", files=files)


for video, title, scene in [('a', 'Северное сияние', aurora), ('b', 'Орбита', orbit), ('c', 'Прибой', surf)]:
    dest = root/video
    metadata = dest/'registration.json'
    if metadata.exists() and all((dest/n).is_file() for n in names):
        try:
            previous = json.loads(metadata.read_text())
        except ValueError:
            previous = None
        if previous == registration(dest, video, title):
            print(video, "verified", flush=True)
            continue
    print(video, title, flush=True)
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        folder = Path(tmp)
        # Keep VBV rate control single-threaded for repeatable segment hashes.
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "rawvideo",
               "-pixel_format", "rgb24", "-video_size", f"{w}x{h}", "-framerate", "30",
               "-i", "pipe:0", "-filter_threads", "2", "-vf", "scale=1280:720:flags=lanczos",
               "-pix_fmt", "yuv420p", "-c:v", "libx264", "-threads", "1", "-preset", "veryfast",
               "-b:v", "4M", "-minrate", "4M", "-maxrate", "4M", "-bufsize", "4M",
               "-x264-params", "nal-hrd=cbr", "-g", "60", "-sc_threshold", "0", "-bf", "0",
               "-f", "hls", "-hls_time", "2", "-hls_playlist_type", "vod",
               "-hls_flags", "independent_segments", "-hls_segment_filename", "seg%03d.ts", names[0]]
        with subprocess.Popen(cmd, cwd=folder, stdin=subprocess.PIPE) as encoder:
            for image in scene(np.random.default_rng(42)):
                encoder.stdin.write(np.clip(image, 0, 255).astype('uint8').tobytes())
            encoder.stdin.close()
            if encoder.wait():
                raise SystemExit("FFmpeg encoding failed")
        playlist = (folder/names[0]).read_text().splitlines()
        if ([s for s in playlist if not s.startswith('#')] != names[1:] or
                playlist.count('#EXTINF:2.000000,') != 30 or playlist[-1] != '#EXT-X-ENDLIST'):
            raise SystemExit("unexpected VOD playlist")
        info = registration(folder, video, title)
        (folder/metadata.name).write_text(json.dumps(info, ensure_ascii=False, indent=2)+'\n')
        dest.mkdir(exist_ok=True)
        for name in names + [metadata.name]:
            (folder/name).replace(dest/name)
        print(video, "ready", flush=True)
PY
