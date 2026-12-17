#!/usr/bin/env python3
"""One real archival scale-up, scale-down and idle cycle on a local k3d demo."""
import argparse
import concurrent.futures as cf
import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import threading
import time
import urllib.parse
import urllib.request

root = Path(__file__).resolve().parents[1]
os.chdir(root)
os.environ["KUBECONFIG"] = str(root / ".local/kubeconfig")
BASE = "http://127.0.0.1:18080"
ap = argparse.ArgumentParser(description=__doc__)
ap.add_argument("--out", default=".local/pilot")
ap.add_argument("--id", default="a", choices=["a","b","c"])
ap.add_argument("--seconds", type=int, default=60)
ap.add_argument("--viewers", type=int, default=30)
args = ap.parse_args()
assert 1 <= args.viewers <= 60 and 10 <= args.seconds <= 600
out = Path(args.out)
out.mkdir(parents=True, exist_ok=True)
if (out / "timeline.jsonl").exists():
    raise SystemExit("use a fresh --out directory")
vid = args.id
endpoint = f"/api/videos/{vid}"
assets = json.loads((root / ".local/fixtures" / vid / "registration.json").read_text())
hashes = {x["path"]: x["sha256"] for x in assets["files"]}
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def get(path, method="GET"):
    with opener.open(urllib.request.Request(BASE + path, method=method), timeout=5) as r:
        return r.status, r.read()


def status():
    return json.loads(get(endpoint + "/status")[1])


def kube(*args):
    return json.loads(subprocess.check_output(["kubectl", "--request-timeout=4s", "-n", "archive", *args], timeout=6))


def samples():
    query = urllib.parse.urlencode(dict(query=f'{{__name__=~"delivery_segments_total|delivery_bytes_total",service="delivery-{vid}"}}'))
    data = kube("get", "--raw", "/api/v1/namespaces/archive/services/prom:9090/proxy/api/v1/query?" + query)
    values = {}
    for series in data["data"]["result"]:
        tags = series["metric"]
        values.setdefault(tags["pod"], {})[tags["__name__"]] = int(float(series["value"][1]))
    return values


def segment(number):
    filename = f"seg{number % 30:03d}.ts"
    start = time.monotonic()
    record = dict(t=round(start - epoch, 3), file=filename, ok=False)
    try:
        code, data = get(f"/media/{vid}/{filename}")
        elapsed = (time.monotonic() - start) * 1000
        record.update(ms=round(elapsed, 2), code=code, size=len(data),
                      ok=code == 200 and hashes[filename] == hashlib.sha256(data).hexdigest())
    except Exception as exc:
        record["error"] = str(exc)
    return record


def write_json(path, obj):
    (out / path).write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n")


def sample_loop():
    while not done.is_set():
        try:
            s = status()
            point = dict(t=round(time.monotonic() - epoch, 2), phase=phase, state=s["state"],
                         ready=s["ready"], desired=s["desired"], rps=s["rps"], pods=samples())
            timeline.append(point)
            with (out / "timeline.jsonl").open("a") as f:
                print(json.dumps(point), file=f)
            print(point["t"], point["phase"], point["state"], point["ready"], point["rps"], flush=True)
        except Exception as exc:
            with (out / "sampling-errors.log").open("a") as f:
                print(str(exc), file=f)
        done.wait(2)


if __name__ == "__main__":
    initial = status()
    if initial["state"] != "COLD" or initial["mode"] != "dynamic":
        raise SystemExit(f"Start with a cold recording in dynamic mode: {initial}")
    epoch = time.monotonic()
    done = threading.Event()
    timeline = []
    phase = "prepare"
    write_json("config.json", dict(started=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                                   profile="one-node local k3d, host loopback via kubectl port-forward",
                                   video=vid, viewers=args.viewers, peak_seconds=args.seconds,
                                   interval_seconds=2, sha256=hashes, initial=initial))
    thread = threading.Thread(target=sample_loop, daemon=True)
    thread.start()
    with cf.ThreadPoolExecutor(max_workers=10) as pool:
        prepare = list(pool.map(lambda _: get(endpoint + "/prepare", "POST")[0], range(10)))
    assert set(prepare) <= {200, 202}
    while not status()["available"]:
        if time.monotonic() - epoch > 125:
            raise TimeoutError(status())
        time.sleep(.15)
    assert b"#EXTM3U" in get(f"/media/{vid}/index.m3u8")[1]
    first = segment(0)
    assert first["ok"]
    warm = time.monotonic() - epoch
    phase = "single"
    for i in range(5):
        assert segment(i)["ok"]
        time.sleep(2)
    before = samples()
    phase = "peak"
    peak = time.monotonic()
    futures = []
    with cf.ThreadPoolExecutor(max_workers=args.viewers) as pool:
        for i in range(args.seconds * args.viewers // 2):
            target = peak + i*2/args.viewers
            time.sleep(max(0, target - time.monotonic()))
            futures.append(pool.submit(segment, i//args.viewers + i%args.viewers))
        rows = [f.result() for f in futures]
    end = time.monotonic()
    phase = "idle"
    with (out / "requests.jsonl").open("w") as f:
        for row in rows:
            print(json.dumps(row), file=f)
    while time.monotonic()-end < 100 and status()["state"] != "COLD":
        time.sleep(1)
    time.sleep(3)
    done.set()
    thread.join(timeout=8)
    peak_t, end_t = peak-epoch, end-epoch
    up = next((p for p in timeline if p["t"] >= peak_t and p["ready"] >= 2), None)
    down = next((p for p in timeline if p["t"] >= end_t and p["ready"] == 1), None)
    valid = sorted(r["ms"] for r in rows if r["ok"])
    new_bytes = {pod: max(s["pods"].get(pod,{}).get("delivery_bytes_total", 0) for s in timeline)
                 for pod in {k for s in timeline for k in s["pods"]} if pod not in before}
    summary = dict(prepare_codes=prepare, warm_s=round(warm,3), segments=len(rows),
                   p95_ms=valid[math.ceil(.95*len(valid))-1] if valid else None,
                   errors_pct=round(100*(len(rows)-len(valid))/len(rows),3),
                   peak_start_s=round(peak_t,2), peak_end_s=round(end_t,2),
                   up_s=round(up["t"]-peak_t,2) if up else None,
                   down_s=round(down["t"]-end_t,2) if down else None,
                   max_ready=max(p["ready"] for p in timeline), before=before,
                   new_pod_bytes=new_bytes, final_state=status()["state"])
    write_json("summary.json", summary)
    print(json.dumps(summary, indent=2))
    if not (up and down and before and sum(new_bytes.values()) > 0 and summary["final_state"] == "COLD" and len(valid) == len(rows)):
        raise SystemExit("incomplete or failed pilot, inspect raw files")
