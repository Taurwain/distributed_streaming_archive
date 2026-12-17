#!/usr/bin/env python3
"""Isolated loopback RTMP source and four simultaneous MediaMTX readers."""
from binascii import crc_hqx
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess as sp
import sys
import time

import cairo

ROOT = Path(__file__).resolve().parents[1]
LAB = ROOT / ".local/live-comparison"
MTX = ROOT / ".local/live/mediamtx"
PUBLISH = "rtmp://127.0.0.1:12935/live"
FF = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-filter_threads", "1"]
COMMON = """logLevel: info
rtsp: false
srt: false
moq: false
"""
PULL = "paths:\n  live:\n    source: " + PUBLISH + "\n"
CONFIG = {
    "origin": COMMON + """hls: false
webrtc: false
rtmpAddress: 127.0.0.1:12935
paths:
  live:
    source: publisher
    overridePublisher: false
""",
    "rtc": COMMON + """rtmp: false
hls: false
webrtcAddress: 127.0.0.1:19884
webrtcLocalUDPAddress: 127.0.0.1:19189
webrtcAllowOrigins: ["http://127.0.0.1:19884"]
webrtcIPsFromInterfaces: false
webrtcAdditionalHosts: ["127.0.0.1"]
webrtcICEServers2: []
""" + PULL,
}
for name, port, seconds, variant in [('hls4',19881,4,'fmp4'),('hls1',19882,1,'fmp4'),('ll',19883,1,'lowLatency')]:
    CONFIG[name] = COMMON + f"""rtmp: false
webrtc: false
hlsAddress: 127.0.0.1:{port}
hlsAllowOrigins: ["http://127.0.0.1:{port}"]
hlsAlwaysRemux: true
hlsVariant: {variant}
hlsSegmentCount: 7
hlsSegmentDuration: {seconds}s
hlsPartDuration: 200ms
""" + PULL


def frames():
    # A single encoder consumes paced, locally decoded fixtures. The timestamp is
    # taken after decoding and before the overlay and live H.264 encode.
    idx = 0
    start = None
    while True:
        for clip in "abc":
            path = ROOT/".local/fixtures"/clip/"index.m3u8"
            cmd = FF+["-threads","2","-i",str(path),"-an","-pix_fmt","bgr0","-f","rawvideo","pipe:1"]
            with sp.Popen(cmd, stdout=sp.PIPE) as reader:
                try:
                    for _ in range(1800):
                        pixels = bytearray(1280*720*4)
                        if reader.stdout.readinto(pixels) != len(pixels):
                            raise RuntimeError("Short fixture "+clip)
                        surface = cairo.ImageSurface.create_for_data(pixels,cairo.FORMAT_RGB24,1280,720)
                        c = cairo.Context(surface)
                        c.set_source_rgba(.02,.05,.11,.93)
                        c.rectangle(0,610,1280,110)
                        c.fill()
                        if start is None:
                            start = time.monotonic()
                        time.sleep(max(0,start+idx/30-time.monotonic()))
                        now = time.time_ns()//1_000_000
                        code = (now<<16) | crc_hqx(now.to_bytes(6,"big"),0xffff)
                        for i in range(64):
                            c.set_source_rgb(*((.25,1,.82) if code&(1<<(63-i)) else (.12,.22,.29)))
                            c.rectangle(64+i*18,632,15,23)
                            c.fill()
                        c.set_source_rgb(.9,.95,1)
                        c.select_font_face("Noto Sans Mono",0,1)
                        c.set_font_size(20)
                        c.move_to(64,694)
                        c.show_text(time.strftime("UTC   %H:%M:%S",time.gmtime(now//1000))+f".{now%1000:03}")
                        c.move_to(882,694)
                        c.show_text(f"ЭФИР   /   {clip.upper()}   /   720p  30 FPS")
                        surface.flush()
                        sys.stdout.buffer.write(pixels)
                        idx+=1
                finally:
                    reader.stdout.close()
                    if reader.poll() is None:
                        reader.terminate()


def serve():
    import fcntl
    LAB.mkdir(parents=True, exist_ok=True)
    lock = (LAB/"lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX|fcntl.LOCK_NB)
    children = {}
    def start(name, cmd, stdin=sp.DEVNULL, stdout=None):
        with (LAB/(name+".log")).open('wb') as log:
            children[name] = sp.Popen(cmd, stdin=stdin, stdout=stdout or log, stderr=log,
                                      env={"PATH":os.environ["PATH"],"HOME":os.environ["HOME"]},
                                      start_new_session=True)
        return children[name]
    def server(name):
        config = LAB/(name+".yml")
        config.write_text(CONFIG[name])
        start(name,[MTX,config])
    def check():
        for key,p in children.items():
            if p.poll() is not None:
                raise RuntimeError(key+" exited, see "+str(LAB/(key+".log")))
    def stop(*_):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM,stop)
    encode = FF + ["-probesize","32","-analyzeduration","0","-f","rawvideo","-pixel_format","bgr0",
                   "-video_size","1280x720","-framerate","30","-i","pipe:0","-an","-c:v","libx264",
                   "-threads","3","-preset","veryfast","-tune","zerolatency","-pix_fmt","yuv420p",
                   "-profile:v","baseline","-level","3.1","-g","30","-keyint_min","30","-sc_threshold","0",
                   "-bf","0","-b:v","4M","-maxrate","4M","-bufsize","2M","-flush_packets","1",
                   "-f","flv","-flvflags","no_duration_filesize",PUBLISH]
    try:
        paths = [ROOT/".local/fixtures"/name/"registration.json" for name in "abc"]
        meta = dict(profiles=CONFIG, encoder=encode, created_ms=time.time_ns()//1_000_000,
                    fixtureManifests=[hashlib.sha256(p.read_bytes()).hexdigest() for p in paths],
                    sourceCode=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
        (LAB/"environment.json").write_text(json.dumps(meta,indent=2)+"\n")
        server("origin")
        time.sleep(.5)
        check()
        source = start("frames",[sys.executable,__file__,"frames"],stdout=sp.PIPE)
        start("encode",encode,stdin=source.stdout)
        source.stdout.close()
        for _ in range(120):
            check()
            if "is publishing to path" in (LAB/"origin.log").read_text():
                break
            time.sleep(.1)
        else:
            raise RuntimeError("RTMP origin failed to publish")
        for name in ("hls4","hls1","ll","rtc"):
            server(name)
        while True:
            time.sleep(1)
            check()
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        for p in reversed(list(children.values())):
            if p.poll() is None:
                os.killpg(p.pid,signal.SIGTERM)
        for p in children.values():
            try:
                p.wait(timeout=2)
            except sp.TimeoutExpired:
                os.killpg(p.pid,signal.SIGKILL)
                p.wait()


if __name__=="__main__":
    if sys.argv[1:]==["frames"]:
        frames()
    elif sys.argv[1:]==["serve"]:
        serve()
    else:
        raise SystemExit("usage: python3 live/lab.py serve")
