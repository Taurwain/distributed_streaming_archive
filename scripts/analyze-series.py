#!/usr/bin/env python3
"""Check timing, request identity, useful work and CPU accounting before comparing runs."""
import argparse
import csv
import hashlib
import json
from pathlib import Path
import math
from compare import ORDERS, PHASES, stats, require, dump
from observe import _summary

root = Path(__file__).resolve().parents[1]


def read(path):
    return json.loads(path.read_text())


def stream(path):
    return list(map(json.loads, path.read_text().splitlines()))


def memory_window(samples, start, end):
    """Use only the working sets returned in the same kubelet snapshot as its CPU clock.

    Kubelet does not expose a separate timestamp in the saved memory readings.
    A transition within a polling interval makes the aggregate of that interval uncertain.
    """
    coverage = area = peak = 0
    for a,b in zip(samples,samples[1:]):
        span = min(end,b["t"])-max(start,a["t"])
        if span<=0:
            continue
        def delivery(row):
            return {k for k,p in row["pods"].items() if "video" in p}
        ids=delivery(a)
        if ids!=delivery(b):
            continue
        if any("mem" not in a["stats"].get(k,{}) or
               not -2 <= a["t"]-a["stats"][k].get("cpu_t",-math.inf) <= 45 for k in ids):
            continue
        memory=sum(a["stats"][k]["mem"] for k in ids)
        coverage+=span
        area+=span*memory
        peak=max(peak,memory)
    require(coverage>0 and end-start-coverage<=45,"missing working-set coverage")
    return dict(memory_avg_bytes=area/coverage, memory_max_bytes=peak,
                memory_coverage_pct=100*coverage/(end-start))


def cold_check(samples, events):
    # Require at least two observations just before P5 including no NotReady/terminating pods.
    time=events["P5"]["t"]
    last=[s for s in samples if 0<time-s["t"]<8]
    return (len(last)>=2 and time-last[-1]["t"]<4 and events["P5"]["all_cold"] and
            all(not any("video" in p for p in s["pods"].values()) and
                all(s["videos"][k]["state"]=="COLD" for k in "abc") for s in last[-2:]))


def transitions(samples, events):
    """Delays to first observed Ready states, relative to their own phase starts."""
    def delay(phase, reached):
        begin = events[phase]["t"]
        end = events[phase+"_end"]["t"]
        return next((s["t"]-begin for s in samples if begin<=s["t"]<end
                     and reached(s["videos"])), None)
    return dict(p2_three_a_s=delay("P2", lambda v: v["a"]["ready"]==3),
                p3_one_a_s=delay("P3", lambda v: v["a"]["ready"]==1),
                p4_cold_ab_s=delay("P4", lambda v: all(v[k]["state"]=="COLD" for k in "ab")))


def check_scaling(samples, events, cfg, requests):
    """Audit the policy and each termination window, separately from P1 quality."""
    def levels(phase, video):
        begin, end = events[phase]["t"], events[phase+"_end"]["t"]
        return [s["videos"][video]["ready"] for s in samples if begin<=s["t"]<end]
    steady = ("P1","P2","P3")
    if cfg["mode"] == "static":
        correct = all(set(levels(phase, video)) == {3} for video in "ab" for phase in steady)
    else:
        correct = (all(set(levels(p, "b")) == {1} for p in steady)
                   and set(levels("P1", "a")) == {1}
                   and levels("P2", "a")[-1:] == [3]
                   and levels("P3", "a")[-1:] == [1])
    start, end = events["P3"]["t"], events["P3_end"]["t"]
    stopping = {}
    for row in samples:
        for ts, uid, pod in row["events"]:
            if start<=ts<end and pod and pod.get("video")=="a" and pod["terminating"]:
                stopping.setdefault(uid,ts)
    # Each client request is counted once even when both departing pods overlap.
    window = [r for r in requests if r["id"]=="a" and
              any(abs(cfg["epoch"]+r["t"]-at)<=10 for at in stopping.values())]
    return dict(scaling_verified=correct, p3_terminations=len(stopping),
                near_termination_requests=len(window),
                near_termination_errors=sum(not x["ok"] for x in window))


def read_run(folder, index, mode):
    path = folder / f"{index:02d}-{mode}"
    cfg, summary = read(path/"config.json"), read(path/"summary.json")
    rows = stream(path/"requests.jsonl")
    samples = stream(path/"metrics.jsonl")
    events = {x["event"]:x for x in stream(path/"events.jsonl")}
    require(not cfg["smoke"] and cfg["mode"] == mode and cfg["pair"] == (index+1)//2, "wrong protocol")
    require(cfg["phases"] == list(map(list,PHASES)), "unexpected phase schedule")
    require(summary["end"]-summary["start"] >= 1020, "time window shorter than P1..P4")
    require([cfg["idle_s"],cfg["window_s"],cfg["hpa_rps"]]==[180,120,6], "unexpected scaling policy")
    require(len(rows) == 6481 and summary["dropped"] == 0 and summary["retries"] == 0, "not all attempts")
    require(all(x["lag_ms"]<2000 for x in rows), "request dispatched over one client interval late")
    for phase,seconds,a,b in PHASES:
        work = [r for r in rows if r["phase"]==phase]
        require(len(work)==seconds*(a+b)//2, "schedule mismatch "+phase)
        require(abs(events[phase+"_end"]["t"]-events[phase]["t"]-seconds) < 2, "phase duration mismatch")
        require(stats(work)==summary["phases"][phase]["total"],"aggregate mismatch")
        for video, clients in zip("ab",[a,b]):
            part = [r for r in work if r["id"]==video]
            require(len(part)==seconds*clients//2, "missing video requests")
            require(stats(part)==summary["phases"][phase][video],"per-video mismatch")
    require(rows[-1]["phase"]=="P5" and rows[-1]["id"]=="c", "no C request")
    require(rows[-1]["ok"] and events["end"]["segment_ok"], "C did not serve a verified segment")
    warm=summary["phases"]["P5"]["warm_s"]
    require(0<warm<=120, "C timed out")
    require(summary["cooled"] and cold_check(samples,events), "P4 did not release all delivery pods")
    require(summary["bytes"] == sum(x["size"] for x in rows if x["ok"]), "size mismatch")
    calc = _summary(samples,summary["start"],summary["end"])
    for k in ("cpu_req_s","cpu_actual_s","system_cpu_req_s","memory_avg_bytes","pod_s","ready_s"):
        require(math.isclose(calc[k],summary[k],abs_tol=1e-4),"recomputed mismatch "+k)
    require(math.isclose(calc["pod_s"]*.1,calc["cpu_req_s"]), "CPU policy mismatch")
    require(calc["valid"] and summary["valid"], str(calc["issues"]))
    peak = [s for s in samples if events["P2"]["t"]<=s["t"]<events["P3"]["t"]]
    require(len(peak)>=80, "too few samples")
    workload = [(r["phase"],r["id"],r["client"],r["file"],r["ok"],r.get("size")) for r in rows]
    signature = hashlib.sha256(json.dumps(workload).encode()).hexdigest()
    p1=summary["phases"]["P1"]
    quality=all(v["p95_ms"] is not None and v["p95_ms"]<=1000 and v["errors_pct"]<=1 for v in p1.values())
    require(quality==summary["slo_pass"],"quality verdict mismatch")
    r=dict(index=index, pair=cfg["pair"], mode=mode, seed=cfg["seed"], app_commit=cfg["app_commit"],
           workload=signature, attempts=len(rows), errors=sum(not r["ok"] for r in rows),
           **{k:summary[k] for k in ("bytes","pod_s","ready_s","cpu_req_s","cpu_req_per_GiB","cpu_actual_s",
            "system_cpu_req_s","system_cpu_actual_s","memory_avg_bytes","memory_max_bytes",
            "driver_and_observer_cpu_s","max_gap_s","cooled","slo_pass")})
    r.update(p95_ms=p1["total"]["p95_ms"], errors_pct=p1["total"]["errors_pct"],
             a_p95_ms=p1["a"]["p95_ms"], b_p95_ms=p1["b"]["p95_ms"],
             warm_s=summary["phases"]["P5"]["warm_s"], initial_req_s=summary["initial_warming"]["cpu_req_s"],
             cpu_coverage_pct=100*summary["cpu_covered_pod_s"]/summary["pod_s"],
             peak_a=max(s["videos"]["a"]["ready"] for s in peak),
             peak_b=max(s["videos"]["b"]["ready"] for s in peak))
    r.update(memory_window(samples,summary["start"],summary["end"]))
    r.update(transitions(samples,events))
    r.update(check_scaling(samples,events,cfg,rows))
    for phase in ("P2","P3"):
        r[phase.lower()+"_p95_ms"]=summary["phases"][phase]["total"]["p95_ms"]
    r["system_cpu_coverage_pct"]=100*summary["system_cpu_covered_pod_s"]/summary["system_pod_s"]
    r["warm_pass"]=warm<=60
    return r


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--partial", action="store_true", help="check completed runs only")
    parser.add_argument("--dir", type=Path, default=root / "reports/v10/series")
    args = parser.parse_args()
    folder = args.dir
    environment = read(folder/"environment.json")
    for name,digest in environment["driver"].items():
        require(hashlib.sha256((root/"scripts"/name).read_bytes()).hexdigest()==digest,"driver changed "+name)
    rows=[]
    for i,mode in enumerate(m for pair in ORDERS for m in pair):
        if not (folder/f"{i+1:02d}-{mode}"/"summary.json").exists() and args.partial:
            break
        row=read_run(folder,i+1,mode)
        require(row["app_commit"]==environment["app_commit"],"unexpected application revision")
        rows.append(row)
        print(i+1,mode,"p95",row["p95_ms"],"errors",row["errors"],"CPU req",round(row["cpu_req_s"],3),
              "coverage",round(row["cpu_coverage_pct"],2),flush=True)
    if len(rows)<6:
        return
    pairs=[]
    for i in range(3):
        pair=rows[2*i:2*i+2]
        s,d=sorted(pair,key=lambda v:v["mode"],reverse=True)
        same=all(s[k]==d[k] for k in ("bytes","workload","seed","app_commit","attempts"))
        savings=100*(1-d["cpu_req_s"]/s["cpu_req_s"])
        scaled=all(r["scaling_verified"] for r in pair)
        one={"pair":i+1,"savings_pct":savings,"comparable":same,"scaling_verified":scaled,
             "passed":same and scaled and savings>=20 and all(r["slo_pass"] for r in pair)}
        for run in (s,d):
            for k in ("cpu_req_s","cpu_actual_s","p95_ms","errors_pct","slo_pass"):
                one[run["mode"]+"_"+k]=run[k]
        pairs.append(one)
    with (folder/"comparison.csv").open("w") as f:
        writer=csv.DictWriter(f, fieldnames=rows[0].keys(), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    dump(folder/"comparison.json",dict(runs=rows, pairs=pairs, passed=all(p["passed"] for p in pairs),
                                        comparable=all(p["comparable"] for p in pairs)))
    for p in pairs:
        print("Pair",p["pair"],round(p["savings_pct"],2),"%","PASS" if p["passed"] else "not confirmed")


if __name__=="__main__":
    main()
