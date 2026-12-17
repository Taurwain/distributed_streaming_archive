#!/usr/bin/env python3
"""Check a running local demo, optionally restarting only the control Deployment."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time
import urllib.error
import urllib.request

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--restart", action="store_true")
args = parser.parse_args()
os.chdir(Path(__file__).resolve().parents[1])
os.environ["KUBECONFIG"] = str(Path(".local/kubeconfig").resolve())
base = "http://127.0.0.1:18080"
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
token = next(x.split("=", 1)[1] for x in Path(".local/db.env").read_text().splitlines() if x.startswith("token="))


def api(url, method="GET", expected=(200,), data=None, admin=False):
    headers = {"Content-Type": "application/json"}
    if admin:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(base + url, data, headers, method=method)
    try:
        with opener.open(req, timeout=6) as response:
            result = response.status, response.read()
    except urllib.error.HTTPError as error:
        result = error.code, error.read()
    if result[0] not in expected:
        raise RuntimeError(f"{url} returned {result[0]}")
    return result[1]


def verify_delivery():
    api("/api/videos/c/prepare", "POST", (200, 202))
    deadline = time.monotonic() + 65
    while not json.loads(api("/api/videos/c/status"))["available"]:
        if time.monotonic() > deadline:
            raise TimeoutError("no hot copy")
        time.sleep(.4)
    for name in ("index.m3u8", "seg000.ts", "seg029.ts"):
        if hashlib.sha256(api("/media/c/" + name)).hexdigest() != hashes[name]:
            raise RuntimeError("checksum mismatch: " + name)
    print("PASS  C  manifest + first and last segment SHA-256")


def catalog():
    return [(v["id"], v["title"], v["duration_seconds"]) for v in json.loads(api("/api/videos"))]


before = catalog()
assert {"a", "b", "c"} <= {x[0] for x in before}
api("/api/videos/missing", expected=(404,))
api("/api/admin/policy", expected=(401,))
api("/api/admin/policy", admin=True)
api("/media/c/..%2findex.m3u8", expected=(404,))
registration = Path(".local/fixtures/c/registration.json").read_bytes()
api("/api/videos", "POST", data=registration, admin=True)
edit = json.loads(registration)
edit["title"] += " changed"
api("/api/videos", "POST", (409,), json.dumps(edit).encode(), True)
hashes = {item["path"]: item["sha256"] for item in edit["files"]}
print("PASS  catalog, auth, invalid path, idempotency, ID conflict")
verify_delivery()
if args.restart:
    subprocess.run(["bash","-ec",'source scripts/env.sh; check_demo_cluster; kubectl -n archive rollout restart deploy/control; kubectl -n archive rollout status deploy/control --timeout=90s; scripts/forward.sh'], check=True)
    # A new replay can finish while control is restarting.
    assert set(before) <= set(catalog())
    print("PASS  catalog after control restart")
    verify_delivery()
