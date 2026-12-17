#!/usr/bin/env python3
"""Check withdrawal and HTTP shutdown on the locally built lab binary."""
from http.client import HTTPConnection
from pathlib import Path
import hashlib
import os
import subprocess
import time

root = Path(__file__).resolve().parents[1]
env = dict(os.environ, VIDEO_ID="a", ORIGIN_DIR=str(root/".local/fixtures"),
           LISTEN_ADDR="127.0.0.1:0", CACHE_DIR=str(root/".local"))
segment = (root/".local/fixtures/a/seg027.ts").read_bytes()
app = root/".local/lab/delivery/app"


def get(addr, name):
    c = HTTPConnection(addr, timeout=1)
    try:
        c.request("GET", "/"+name)
        r = c.getresponse()
        return r.status, r.read()
    finally:
        c.close()


with subprocess.Popen([app], env=env, stderr=subprocess.PIPE, text=True) as process:
    try:
        msg = process.stderr.readline()
        assert "ready files=" in msg and "addr=127.0.0.1:" in msg, msg
        addr = msg.split("addr=")[-1].strip()
        assert get(addr, "readyz")[0] == 200
        assert get(addr, "seg027.ts") == (200,segment)
        start = time.monotonic()
        process.terminate()
        while get(addr, "readyz")[0] != 503:
            assert time.monotonic()-start < 1
            time.sleep(.02)
        print("SIGTERM, ready=503, segment SHA-256",hashlib.sha256(segment).hexdigest())
        for at in (.1, 1, 2, 3, 4, 4.5):
            time.sleep(max(0,at-(time.monotonic()-start)))
            assert get(addr, "healthz")[0] == 200
            assert get(addr, "seg027.ts") == (200,segment)
            print(f"PASS +{time.monotonic()-start:.3f}s health=200 seg027.ts=200 verified")
        assert process.wait(timeout=4)==0
        print(f"PASS +{time.monotonic()-start:.3f}s clean exit")
    finally:
        if process.poll() is None:
            process.kill()
