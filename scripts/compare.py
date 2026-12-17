#!/usr/bin/env python3
"""Archive validation V-10. Run only on the dedicated instance set up by scripts/lab.sh."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import datetime as dt
import fcntl
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import platform
import random
import resource
import subprocess as sp
import time

ROOT = Path(__file__).resolve().parents[1]
LAB = ROOT / ".local/lab"
NODE = "k3d-vlass-lab-server-0"
BASE = "http://127.0.0.1:18081"
PORT = 18081
PHASES = [("P1", 300, 10, 10), ("P2", 180, 30, 2), ("P3", 300, 2, 2), ("P4", 240, 0, 0)]
ORDERS = [("static", "dynamic"), ("dynamic", "static"), ("static", "dynamic")]
clock = time.monotonic
now = lambda: dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")
os.environ["KUBECONFIG"] = str(LAB / "kubeconfig")
os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"


def dump(path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")
    tmp.replace(path)


def kubectl(*args, data=None, timeout=90):
    return sp.check_output(["kubectl", "-n", "archive", *args], text=True, timeout=timeout, input=data).strip()


def require(value, message):
    if not value:
        raise RuntimeError(message)


def guard():
    require(kubectl("config", "current-context") == "k3d-vlass-lab", "unexpected context")
    url = kubectl("config", "view", "--minify", "-o", "jsonpath={.clusters[0].cluster.server}")
    require(url == "https://127.0.0.1:16444", "unexpected cluster")
    require(kubectl("get", "nodes", "-o", "name") == "node/" + NODE, "unexpected node")


def get(url, method="GET", timeout=5):
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=timeout)
    try:
        conn.request(method, url, headers={"Connection": "close"})
        res = conn.getresponse()
        return res.status, res.read()
    finally:
        conn.close()


def videos():
    code, data = get("/api/videos")
    require(code == 200, "catalog unavailable")
    return {r["id"]: r for r in json.loads(data)}


def until(test, seconds, msg):
    end = clock() + seconds
    while clock() < end:
        if test():
            return
        time.sleep(.25)
    raise RuntimeError(msg)


@contextmanager
def control(folder, mode, rps):
    # Shut down only our disposable lab's controller and delivery workloads.
    guard()
    kubectl("delete", "deployment/control", "--ignore-not-found", "--wait=true")
    kubectl("delete", "hpa,deploy,svc", "-l", "app=delivery", "--ignore-not-found", "--wait=true")
    until(lambda: not kubectl("get", "pod", "-l", "app=delivery", "-o", "name"), 50, "old delivery pods")
    schema = "trial_" + os.urandom(8).hex()
    kubectl("exec", "deploy/postgres", "--", "psql", "-U", "archive", "-v", "ON_ERROR_STOP=1",
            "-c", "CREATE SCHEMA " + schema)
    spec = (LAB / "src/deploy/control.yaml").read_text()
    spec = spec.replace(":demo", ":lab").replace("name: DATABASE_URL", "name: BASE_DATABASE_URL")
    spec = spec.replace("        - name: OPERATOR_TOKEN",
                        '        - {name: DATABASE_URL, value: "$(BASE_DATABASE_URL)&search_path=' + schema + '"}\n'
                        '        - name: OPERATOR_TOKEN')
    spec = spec.replace("MODE, value: dynamic", "MODE, value: "+mode)
    spec = spec.replace('HPA_RPS, value: "5"', f'HPA_RPS, value: "{rps}"')
    spec = spec.replace('HPA_WINDOW, value: "20"', 'HPA_WINDOW, value: "120"')
    spec = spec.replace('IDLE_SECONDS, value: "75"', 'IDLE_SECONDS, value: "180"')
    kubectl("apply", "-f", "-", data=spec)
    kubectl("rollout", "status", "deploy/control", "--timeout=80s")
    with (folder / "forward.txt").open("w") as stream:
        process = sp.Popen(["kubectl", "-n", "archive", "port-forward", "--address", "127.0.0.1",
                            "service/control", f"{PORT}:8080"], stdout=stream, stderr=sp.STDOUT)
        try:
            until(lambda: process.poll() is not None or "Forwarding from" in (folder / "forward.txt").read_text(),
                  12, "port-forward not started")
            require(process.poll() is None, "port-forward failed")
            items = videos()
            require(sorted(items) == list("abc") and all(v["mode"] == mode and v["state"] == "COLD"
                                                        for v in items.values()), "catalog not reset")
            yield items
        finally:
            process.terminate()
            process.wait(timeout=10)


def prepare(ids, replicas):
    for vid in ids:
        require(get(f"/api/videos/{vid}/prepare", "POST")[0] in (200, 202), "prepare failed")
    def ready():
        data = videos()
        return all(data[v]["available"] and data[v]["ready"] == replicas for v in ids)
    until(ready, 120, "warming deadline")
    for vid in ids:
        code, manifest = get(f"/media/{vid}/index.m3u8")
        require(code == 200 and b"#EXT-X-ENDLIST" in manifest, "manifest missing")


def load_assets():
    fixtures = {v:json.loads((ROOT / ".local/fixtures" / v / "registration.json").read_text()) for v in "abc"}
    manifest = {(v, f["path"]): f for v, reg in fixtures.items() for f in reg["files"]}
    return fixtures, manifest


def request(phase, vid, client, n, due, epoch, assets):
    name = f"seg{n%30:03d}.ts"
    start = clock()
    r = dict(phase=phase, id=vid, client=client, file=name, utc=now(), t=round(start-epoch, 4),
             lag_ms=round((start-due)*1000, 2), ok=False)
    try:
        status, content = get(f"/media/{vid}/{name}")
        elapsed = clock() - start
        r.update(ms=round(elapsed*1000, 3), code=status, size=len(content))
        f = assets[vid, name]
        r["ok"] = (status == 200 and f["size_bytes"] == len(content)
                   and hashlib.sha256(content).hexdigest() == f["sha256"])
    except (OSError, http.client.HTTPException) as exc:
        r.update(error=str(exc), ms=round((clock()-start)*1000, 3))
    return r


def stats(rows):
    good = sorted(r["ms"] for r in rows if r["ok"])
    return dict(attempts=len(rows), errors=len(rows)-len(good),
                errors_pct=100*(len(rows)-len(good))/len(rows) if rows else None,
                p95_ms=good[math.ceil(.95*len(good))-1] if good else None,
                bytes=sum(r["size"] for r in rows if r["ok"]),
                max_lag_ms=max((r["lag_ms"] for r in rows), default=0))


def phase_load(pool, output, phase, start, epoch, seconds, a, b, seed, assets):
    # Open-loop with a fixed, staggered phase offset. Never drop a scheduled request.
    clients = [(v, i) for v, count in (("a",a), ("b",b)) for i in range(count)]
    random.Random(seed).shuffle(clients)
    jobs, rows = [], []
    def collect(job):
        row = job.result()
        rows.append(row)
        output.write(json.dumps(row, separators=(",",":"))+"\n")
    for n in range(seconds//2):
        while jobs and jobs[0].done():
            collect(jobs.pop(0))
        output.flush()
        for j, (vid, client) in enumerate(clients):
            due = start + 2*n + j*2/len(clients)
            time.sleep(max(0, due-clock()))
            jobs.append(pool.submit(request, phase, vid, client, n, due, epoch, assets))
    time.sleep(max(0, start+seconds-clock()))
    for job in jobs:
        collect(job)
    output.flush()
    return rows


def calibrate(out, assets):
    # Observe the exact steady and peak rates on a single replica. A high HPA target
    # keeps that replica alone. The 2x peak is an additional headroom check.
    with control(out,"dynamic",1000), ThreadPoolExecutor(48) as pool, (out/"requests.jsonl").open("w") as f:
        prepare("a", 1)
        stages = []
        epoch = clock()
        for rate in (5, 15, 30):
            start = clock()
            rows = phase_load(pool, f, f"{rate}rps", start, epoch, 20, rate*2, 0, 1, assets)
            current = videos()["a"]
            entry = dict(rps=rate, duration_s=20, ready=current["ready"], **stats(rows))
            stages.append(entry)
            print(now(), entry, flush=True)
            dump(out/"calibration.json", stages)
            require(current["ready"] == current["desired"] == 1, "calibration lost the single replica")


def cpu_used():
    return sum(r.ru_utime + r.ru_stime for r in
               (resource.getrusage(resource.RUSAGE_SELF), resource.getrusage(resource.RUSAGE_CHILDREN)))


def stages_for_count(stages):
    return sum(s["total"]["attempts"] for s in stages.values())


def trial(out, mode, assets, pair, target, smoke=False):
    from observe import Observer
    out.mkdir()
    seed = 261217 + pair
    phases = PHASES if not smoke else [("P1", 10, 10, 10), ("P2", 30, 30, 2),
                                       ("P3", 10, 2, 2), ("P4", 10, 0, 0)]
    with control(out, mode, target) as initial, ThreadPoolExecutor(48) as pool, \
            (out/"requests.jsonl").open("x") as records, (out/"events.jsonl").open("x") as log:
        epoch = clock()
        def mark(name, **extra):
            row = dict(event=name, utc=now(), t=clock(), **extra)
            print(row["utc"], out.name, name, flush=True)
            print(json.dumps(row, separators=(",",":")), file=log, flush=True)
            return row["t"]

        config = dict(app_commit=(LAB/"version").read_text().strip(), pair=pair, mode=mode, seed=seed,
                      epoch=epoch, start=now(), initial=initial, hpa_rps=target, window_s=120,
                      idle_s=180, smoke=smoke, phases=phases, requests_per_client_s=.5, timeout_s=5,
                      control_port=PORT, delivery_cpu_request_cores=.1)
        dump(out/"config.json", config)
        obs = Observer(out, NODE, BASE)
        obs.start()
        phases_summary = {}
        try:
            begin = mark("warm_AB")
            replicas = 3 if mode=="static" else 1
            prepare("ab", replicas)
            mark("ready_AB", videos=videos())
            # Rate window, adapter discovery and new pod counters before the SLO clock.
            time.sleep(20 if not smoke else 6)
            initial_hot = videos()
            require(all(initial_hot[v]["ready"] == initial_hot[v]["desired"] == replicas for v in "ab")
                    and initial_hot["c"]["state"] == "COLD", "bad starting capacity")
            if mode == "dynamic":
                def metrics_ready():
                    data = json.loads(kubectl("get","--raw",
                        "/apis/custom.metrics.k8s.io/v1beta1/namespaces/archive/services/*/archive_segment_rps"))
                    return {"delivery-a","delivery-b"} <= {x["describedObject"]["name"] for x in data["items"]}
                until(metrics_ready, 25, "custom metric not ready")
            mark("stable", videos=initial_hot)
            work_start = cpu_used()
            start = clock()
            due = start
            for phase, seconds, a, b in phases:
                mark(phase, scheduled=due, a=a, b=b, duration_s=seconds)
                rows = phase_load(pool, records, phase, due, epoch, seconds, a, b, seed, assets)
                stages = dict(total=stats(rows), **{v:stats([r for r in rows if r["id"]==v]) for v in "ab"})
                phases_summary[phase] = stages
                due += seconds
                mark(phase+"_end", stats=stages, videos=videos())
            before_c = videos()
            final_cold = all(v["state"] == "COLD" for v in before_c.values())
            require(before_c["c"]["state"]=="COLD","unexpected activity on C")
            p5 = mark("P5", all_cold=final_cold)
            require(get("/api/videos/c/prepare","POST")[0] in (200,202), "C refused")
            until(lambda: videos()["c"]["available"], 120, "C warming deadline")
            code, manifest = get("/media/c/index.m3u8")
            require(code==200 and b"#EXT-X-ENDLIST" in manifest, "C manifest failure")
            c = request("P5","c",0,0,clock(),epoch,assets)
            records.write(json.dumps(c)+"\n")
            records.flush()
            end = clock()
            used = cpu_used()-work_start
            phases_summary["P5"] = dict(total=stats([c]), warm_s=end-p5, hot=videos()["c"])
            mark("end", warm_s=end-p5, segment_ok=c["ok"])
            time.sleep(16)  # allow a post-P5 kubelet counter without charging this time
        finally:
            obs.stop()
        result = obs.summary(start, end)
        result.update(mode=mode, pair=pair, smoke=smoke, start=start, end=end, UTC_end=now(), phases=phases_summary,
                      initial_warming=obs.summary(begin, start), driver_and_observer_cpu_s=used, cooled=final_cold,
                      dropped=0, retries=0)
        size = sum(x["total"]["bytes"] for x in phases_summary.values())
        result["bytes"] = size
        result["cpu_req_per_GiB"] = result["cpu_req_s"]*(1<<30)/size if size else None
        result["slo_pass"] = all(st["p95_ms"] is not None and st["p95_ms"] <= 1000 and st["errors_pct"] <= 1
                                 for st in phases_summary["P1"].values())
        require(stages_for_count(phases_summary) == sum((a+b)*secs//2 for _,secs,a,b in phases)+1,
                "request schedule mismatch")
        result["valid"] = result["valid"] and not smoke
        dump(out/"summary.json", result)
        print(now(), out.name, "end", result["valid"], result["issues"], "C_req", result["cpu_req_s"], flush=True)
        return result


def meta():
    info = os.uname()
    return dict(utc=now(), app_commit=(LAB/"version").read_text().strip(),
                driver={p:hashlib.sha256((ROOT/"scripts"/p).read_bytes()).hexdigest()
                        for p in ("lab.sh", "compare.py", "observe.py")},
                cpu=next(row.split(":")[-1].strip() for row in Path("/proc/cpuinfo").read_text().splitlines()
                         if row.startswith("model name")),
                logical_cpus=os.cpu_count(), ram=Path("/proc/meminfo").read_text().splitlines()[0],
                os=info.sysname+" "+info.release, python=platform.python_version(),
                k8s=json.loads(kubectl("version", "-o","json"))["serverVersion"]["gitVersion"],
                disk=sp.check_output(["df","-T","."],text=True).splitlines()[1].split()[:2],
                local="host HTTP via kubectl port-forward, 127.0.0.1:18081, k3d lab. OS page cache retained",
                load="one connection and a whole segment per request, SHA-256 after timer, no retries")


def run():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("action", choices=["calibrate","smoke","full"])
    ap.add_argument("out", type=Path)
    ap.add_argument("--target", type=float, default=6)
    ap.add_argument("--from-run",type=int,choices=range(1,7),default=1)
    args = ap.parse_args()
    require(0 < args.target <= 1000, "invalid target")
    guard()
    fixtures, assets = load_assets()
    out = args.out
    with (LAB/"experiment.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        out.mkdir(parents=True, exist_ok=args.from_run > 1)
        if args.action == "calibrate":
            return calibrate(out, assets)
        if args.from_run == 1:
            dump(out/"environment.json", meta())
            dump(out/"fixture-manifest.json", fixtures)
        else:
            require(json.loads((out/"fixture-manifest.json").read_text()) == fixtures, "different fixtures")
            previous = json.loads((out/"environment.json").read_text())
            require(previous["driver"]==meta()["driver"] and previous["app_commit"]==meta()["app_commit"],
                    "versions changed")
        if args.action == "smoke":
            return trial(out/"test", "dynamic", assets, 0, args.target, True)
        for i, mode in enumerate(m for pair in ORDERS for m in pair):
            if i+1 < args.from_run:
                continue
            folder = out/f"{i+1:02d}-{mode}"
            result = trial(folder, mode, assets, i//2+1, args.target)
            require(result["valid"], "missing observations, retained for review")
            require(result["cooled"], "unexpected P4 state, inspect before continuing")


if __name__ == "__main__":
    run()
