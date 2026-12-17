"""Read-only, one-node V-10 observer. Inherits KUBECONFIG. No Python dependencies.

metrics.jsonl: t and all *_t values are monotonic seconds, utc is the wall clock.
pods and stats are keyed by pod UID (not reusable names). req is cores, cpu_ns
is the cumulative pod counter, mem is working set bytes. events are [t, UID,
new state or null on DELETED]. videos and hpa are diagnostics, never the basis
for charging pod time. system_* covers the archive namespace, not kube-system.
"""
import datetime as dt
import http.client
import json
import math
import re
import subprocess
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

PERIOD = 2.0
PODS = "/api/v1/namespaces/archive/pods"
HPA = "/apis/autoscaling/v2/namespaces/archive/horizontalpodautoscalers"
RPS = "/apis/custom.metrics.k8s.io/v1beta1/namespaces/archive/services/*/archive_segment_rps"


def _get(path):
    # Raw GET avoids discovery/cache writes. Never put stderr or response bodies in logs.
    raw = subprocess.check_output(
        ["kubectl", "--request-timeout=2s", "get", "--raw", path],
        stderr=subprocess.DEVNULL, timeout=3)
    return json.loads(raw)


def _quantity(value):
    text = str(value)
    units = {"n": 1e-9, "u": 1e-6, "m": 1e-3, "k": 1000}
    return float(text[:-1]) * units[text[-1]] if text[-1] in units else float(text)


def _request(spec):
    def cpu(container):
        return _quantity(container.get("resources", {}).get("requests", {}).get("cpu", 0))

    # Concurrent application containers plus persistent init sidecars. Other
    # init containers run sequentially, so Kubernetes reserves the larger peak.
    sidecars = peak = 0.0
    for init in spec.get("initContainers", []):
        peak = max(peak, sidecars + cpu(init))
        if init.get("restartPolicy") == "Always":
            sidecars += cpu(init)
    total = max(peak, sidecars + sum(cpu(c) for c in spec["containers"]))
    reserved = spec.get("resources", {}).get("requests", {}).get("cpu", total)
    return _quantity(reserved) + _quantity(spec.get("overhead", {}).get("cpu", 0))


def _pod(p):
    meta, status = p["metadata"], p.get("status", {})
    labels = meta.get("labels", {})
    info = dict(name=meta["name"], req=_request(p["spec"]),
                ready=any(c["type"] == "Ready" and c["status"] == "True"
                          for c in status.get("conditions", [])),
                terminating=bool(meta.get("deletionTimestamp")))
    if labels.get("app") == "delivery":
        info["video"] = labels.get("video_id", "?")
    return info


def _stats(node):
    data = _get(f"/api/v1/nodes/{node}/proxy/stats/summary")
    result = {}
    offset = time.monotonic() - time.time()
    for p in data["pods"]:
        ref = p["podRef"]
        if ref["namespace"] != "archive":
            continue
        cpu = p.get("cpu") or {}
        v = {}
        if cpu.get("usageCoreNanoSeconds") is not None and cpu.get("time"):
            stamp = dt.datetime.fromisoformat(cpu["time"].replace("Z", "+00:00"))
            v.update(cpu_ns=cpu["usageCoreNanoSeconds"], cpu_t=round(stamp.timestamp()+offset, 3))
        mem = (p.get("memory") or {}).get("workingSetBytes")
        if mem is not None:
            v["mem"] = mem
        result[ref["uid"]] = v
    return result


def _hpa():
    result = {}
    for h in _get(HPA)["items"]:
        name = h["spec"]["scaleTargetRef"]["name"]
        if not name.startswith("delivery-"):
            continue
        st = h.get("status", {})
        result[name[9:]] = dict(desired=st.get("desiredReplicas"), current=st.get("currentReplicas"),
                                conditions={c["type"]: [c["status"], c.get("reason")]
                                            for c in st.get("conditions", [])})
    return result


def _rps():
    return {i["describedObject"]["name"][9:]: _quantity(i["value"])
            for i in _get(RPS)["items"] if i["describedObject"]["name"].startswith("delivery-")}


def _videos(base):
    conn = http.client.HTTPConnection(base.hostname, base.port, timeout=2)
    try:
        conn.request("GET", "/api/videos")
        response = conn.getresponse()
        if response.status != 200:  # no redirects or environment proxy
            raise ValueError("unexpected status")
        return {v["id"]: {k: v.get(k) for k in ("state", "desired", "ready", "rps", "mode")}
                for v in json.load(response)}
    finally:
        conn.close()


class Observer:
    """Start before recording start, stop after recording end, then call summary."""

    def __init__(self, out_dir: Path, node: str, base: str):
        self.base = urlsplit(base)
        if self.base.scheme != "http" or self.base.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("expected local HTTP base")
        if not re.fullmatch(r"[a-z0-9.-]+", node):
            raise ValueError("invalid node name")
        self.node = node
        self.path = Path(out_dir) / "metrics.jsonl"
        self._rows = []
        self._done = threading.Event()
        self._started = threading.Event()
        self._thread = threading.Thread(target=self._run, name="v10-observer", daemon=True)
        self._lock = threading.Lock()
        self._events = []
        self._failure = None
        self._proc = None

    def start(self):
        if self._thread.ident is not None:
            raise RuntimeError("use a new observer for each run")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._file = self.path.open("x", encoding="utf-8")
        self._thread.start()
        self._started.wait()  # first baseline is already on disk
        if self._failure:
            self.stop()

    def stop(self):
        self._done.set()
        self._thread.join()
        if self._failure:
            raise RuntimeError("observer failed") from self._failure

    def summary(self, start: float, end: float) -> dict:
        return _summary(self._rows.copy(), start, end)

    def _watch(self, proc):
        # Track even pods born and deleted between polls. Count terminating
        # objects until actual DELETED, not the scheduled deletionTimestamp.
        try:
            for line in proc.stdout:
                event = json.loads(line)
                if event["type"] not in ("ADDED", "MODIFIED", "DELETED"):
                    break
                obj = event["object"]
                pod = None if event["type"] == "DELETED" else _pod(obj)
                with self._lock:
                    self._events.append([time.monotonic(), obj["metadata"]["uid"], pod])
        except (ValueError, KeyError, OSError):
            pass  # exit detected on next poll

    def _close_watch(self):
        if self._proc is not None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait()
            self._reader.join()
            self._proc.stdout.close()
            self._proc = None

    def _sample(self, pool):
        queries = {"pods": lambda: _get(PODS), "stats": lambda: _stats(self.node),
                   "videos": lambda: _videos(self.base), "hpa": _hpa, "rps": _rps}
        tasks = {k: pool.submit(fn) for k, fn in queries.items()}
        row = {"errors": []}
        for key, task in tasks.items():
            try:
                row[key] = task.result()
            except Exception as exc:
                row["errors"].append(key + ":" + type(exc).__name__)
            if key == "pods":
                # Align the full list and watch queue before waiting for slower
                # diagnostics. Later transitions belong to the next tick.
                with self._lock:
                    row["t"] = time.monotonic()
                    row["utc"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")
                    row["events"], self._events = self._events, []
        if self._proc and not self._reader.is_alive():
            # A normal watch EOF is not a failed sample. Re-list each tick and
            # resume from its resourceVersion, including on an early timeout.
            row["watch_restart"] = True
            if self._proc.poll() != 0:
                row["errors"].append("watch:interrupted")
            self._close_watch()
        if "pods" in row:
            listing = row["pods"]
            row["pods"] = {p["metadata"]["uid"]: _pod(p) for p in listing["items"]}
            if not row["pods"]:
                row["errors"].append("pods:empty namespace")
            if not self._proc and not self._done.is_set():
                path = PODS + "?watch=true&timeoutSeconds=1800&resourceVersion=" + listing["metadata"]["resourceVersion"]
                self._proc = subprocess.Popen(["kubectl", "get", "--raw", path],
                                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                self._reader = threading.Thread(target=self._watch, args=(self._proc,), daemon=True)
                self._reader.start()
        self._file.write(json.dumps(row, separators=(",", ":"), allow_nan=False) + "\n")
        self._file.flush()
        self._rows.append(row)

    def _run(self):
        try:
            with self._file, ThreadPoolExecutor(max_workers=5) as pool:
                deadline = time.monotonic()
                while not self._done.is_set():
                    self._sample(pool)
                    self._started.set()
                    deadline += PERIOD
                    self._done.wait(max(0, deadline - time.monotonic()))
                self._sample(pool)  # bracket the caller's end even between regular ticks
        except Exception as exc:
            self._failure = exc
        finally:
            self._started.set()
            self._close_watch()


def _summary(rows, start, end):
    """Integrate observed step functions over [start,end), including partial ticks.

    Kubelet refreshes more slowly than polling. Interpolate counter differences
    at the actual kubelet timestamps. Never extrapolate past the last counter
    (notably at deletion). cpu_covered_pod_s quantifies the observed portion.
    """
    if not (math.isfinite(start) and math.isfinite(end) and start < end):
        raise ValueError("expected finite start < end")
    issues = set()
    if not rows or rows[0]["t"] > start or rows[-1]["t"] < end:
        issues.add("window not bracketed by samples")
    out = dict(pod_s=0., ready_s=0., terminating_s=0., cpu_req_s=0., cpu_actual_s=0.,
               system_pod_s=0., system_cpu_req_s=0., system_cpu_actual_s=0.,
               cpu_covered_pod_s=0., system_cpu_covered_pod_s=0.,
               memory_max_bytes=0, memory_covered_s=0., samples=0, max_gap_s=0.,
               short_pods_missing_stats=0, watch_restarts=0)
    pods = {}
    born, delivery, memory = {}, {}, {}
    lifetimes = defaultdict(float)
    counter = defaultdict(list)
    memory_area = 0.
    cursor = rows[0]["t"] if rows else start

    def advance(t):
        nonlocal cursor, memory_area
        seconds = min(t, end) - max(cursor, start)
        cursor = t
        if seconds <= 0:
            return
        total = 0
        complete = True
        for uid, p in pods.items():
            lifetimes[uid] += seconds
            out["system_pod_s"] += seconds
            out["system_cpu_req_s"] += seconds * p["req"]
            if "video" not in p:
                continue
            out["pod_s"] += seconds
            out["cpu_req_s"] += seconds * p["req"]
            out["ready_s"] += seconds * p["ready"]
            out["terminating_s"] += seconds * p["terminating"]
            if uid in memory:
                total += memory[uid]
            else:
                complete = False
        # Do not silently substitute zero for an unavailable working set.
        if complete:
            memory_area += total * seconds
            out["memory_covered_s"] += seconds
            out["memory_max_bytes"] = max(out["memory_max_bytes"], total)

    def update(uid, pod):
        if pod is None:
            pods.pop(uid, None)
        else:
            if uid not in born:
                # The first snapshot may contain long-lived pods with nonzero
                # counters. Only subsequent births have a known zero baseline.
                born[uid] = cursor if index else None
                delivery[uid] = "video" in pod
            pods[uid] = pod

    for index, row in enumerate(rows):
        t = row["t"]
        prev = rows[index-1]["t"] if index else t
        following = rows[index+1]["t"] if index+1 < len(rows) else t
        if prev < end and following > start:
            out["samples"] += 1
            out["watch_restarts"] += int(row.get("watch_restart", False))
            issues.update(row["errors"])
        if prev < end and t > start:
            out["max_gap_s"] = max(out["max_gap_s"], t-prev)
            if t-prev > PERIOD * 2:
                issues.add("sampling gap > 4s")
        for when, uid, pod in row["events"]:
            advance(when)
            update(uid, pod)
        advance(t)
        if "pods" in row:
            # Periodic full lists also reconcile the watch after reconnects.
            for uid in pods.keys() - row["pods"].keys():
                update(uid, None)
            for uid, p in row["pods"].items():
                update(uid, p)
        for uid, values in row.get("stats", {}).items():
            if uid not in born:
                continue
            if "mem" in values:
                memory[uid] = values["mem"]
            if "cpu_ns" in values:
                point = (values["cpu_t"], values["cpu_ns"])
                last = counter[uid][-1] if counter[uid] else None
                if last is None or point[1] != last[1] or abs(point[0]-last[0]) > 0.01:
                    counter[uid].append(point)
                if start <= t <= end and uid in pods and t-point[0] > 45:
                    issues.add("stale kubelet CPU > 45s")

    for uid, seconds in lifetimes.items():
        series = counter[uid]
        # A newly born P5 pod can overlap the window for only a few seconds,
        # shorter than one kubelet refresh. Its requests are still fully charged.
        if not series or uid not in memory:
            if born[uid] is not None and born[uid] >= start and seconds <= 2 * PERIOD:
                out["short_pods_missing_stats"] += 1
            else:
                issues.add("missing kubelet CPU or memory for observed pod")
        if born[uid] is not None and series:
            # Kubelet timestamps can be truncated to seconds, preceding the
            # watch event slightly. Keep that initial counter increment.
            birth = born[uid]
            series = [(birth, 0)] + [(max(birth + 1e-6, t), v) for t, v in series]
        actual = covered = 0.
        for (a, v), (b, w) in zip(series, series[1:]):
            if b <= start or a >= end:
                continue
            if w < v or b <= a:
                issues.add("kubelet counter or timestamp reset")
                continue
            span = max(0., min(end, b) - max(start, a))
            actual += (w-v) * 1e-9 * span / (b-a)
            covered += span
        if seconds-covered > 45:
            issues.add("missing kubelet CPU coverage > 45 pod-s")
        out["system_cpu_actual_s"] += actual
        out["system_cpu_covered_pod_s"] += covered
        if delivery[uid]:
            out["cpu_actual_s"] += actual
            out["cpu_covered_pod_s"] += covered

    out["memory_avg_bytes"] = (memory_area / out["memory_covered_s"]
                               if out["memory_covered_s"] else None)
    if end-start-out["memory_covered_s"] > 45:
        issues.add("missing delivery working set > 45s")
    out.update(valid=not issues, issues=sorted(issues))
    return out
