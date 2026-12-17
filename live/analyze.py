#!/usr/bin/env python3
"""Offline verification of paired browser frame samples and an LL-HLS load step."""
import argparse
import csv
import json
import math
from pathlib import Path
import re

PROFILES = ('hls4', 'hls1', 'll', 'rtc')


def require(condition, detail):
    if not condition:
        raise ValueError(detail)


def read(path):
    return json.loads(path.read_text())


def q(values, p=.95):
    return sorted(values)[math.ceil(len(values)*p)-1]


def save(path, records):
    with path.open('w') as f:
        writer = csv.DictWriter(f, fieldnames=records[0], lineterminator='\n')
        writer.writeheader()
        writer.writerows(records)


def video(directory, row, duration):
    name = row["name"]
    target = directory / name
    require(read(target.with_suffix(".json")) == row, f"{target} inconsistent report")
    require(row["seconds"] == duration and row["width"] == 1280 and row["height"] == 720, name)
    require(not row["fatal"] and not row["failures"] and row["check"] == "pass",
            f"{target} check failed, inspect raw evidence")
    require(abs(row["clockEnd"]-row["clockStart"]) < 5 and row["playMs"] >= 1000*duration, name)
    t = row["transport"]
    if name == "rtc":
        require(t["loopback"] and t["codec"]=="video/H264" and t["state"]=="connected" and
                t["protocol"]=="udp" and t["bytes"]>0, "missing local WHEP transport")
    else:
        manifest = target.with_suffix(".m3u8").read_text()
        durations = [float(s) for s in re.findall(r"^#EXTINF:([\d.]+)", manifest, re.M)]
        parts = [float(s) for s in re.findall(r"^#EXT-X-PART:DURATION=([\d.]+)", manifest, re.M)]
        require(len(durations)>=3 and set(durations)=={4 if name=="hls4" else 1}, name)
        require((name=="ll" and set(parts)=={.2} and t["parts"]>0) or
                (name!="ll" and not parts and t["parts"]==0 and t["segments"]>0), name)
    with target.with_suffix(".csv").open() as f:
        rows = [{k:float(v) for k,v in x.items()} for x in csv.DictReader(f)]
    require(len(rows) == row["validFrames"] == row["frames"] and len(rows) >= .9*duration*30, name)
    require(all(b["readout_ms"]>=a["readout_ms"] for a,b in zip(rows,rows[1:])), "clock reversal")
    require(all(r["latency_ms"]>=0 and abs(
        r["readout_ms"]-r["source_ms"]-r["latency_ms"])<.001 for r in rows), "invalid pixel clock")
    latencies = [r["latency_ms"] for r in rows]
    require(q(latencies)==row["p95Ms"] and q(latencies,.5)==row["p50Ms"], name)
    return rows


def compare(folder):
    base = folder/"series"
    report = read(base/"summary.json")
    require(report["mode"]=="compare" and len(report["rounds"])==3, "need three complete rounds")
    results = []
    matched = []
    for i,rs in enumerate(report["rounds"],1):
        require(tuple(r["name"] for r in rs)==PROFILES, "incorrect profiles")
        all_frames = {r["name"]:video(base/f"round-{i}", r,60) for r in rs}
        # Pair by the same decoded UTC + CRC. For a repeated code, use first readout.
        samples = {}
        for name,rows in all_frames.items():
            samples[name] = {}
            for r in rows:
                samples[name].setdefault(r["source_ms"],r["latency_ms"])
        common = set.intersection(*(set(xs) for xs in samples.values()))
        require(common, "no common source frames")
        for slow,fast in (("hls4","hls1"),("hls1","ll"),("ll","rtc")):
            diffs=[round(samples[slow][k]-samples[fast][k],1) for k in common]
            matched.append(dict(round=i,first=slow,second=fast,common=len(common),
                                median_delta_ms=q(diffs,.5),p95_delta_ms=q(diffs)))
        for r in rs:
            name=r["name"]
            frames=all_frames[name]
            paired=[samples[name][k] for k in common]
            timing=[round(f["readout_ms"]-f["display_ms"],1) for f in frames]
            threshold={"hls4":r["p95Ms"]>10000, "hls1":None,
                       "ll":r["p95Ms"]<=5000 and r["startupMs"]<=3000 and r["stallPct"]<=1,
                       "rtc":r["p95Ms"]<=500}[name]
            results.append(dict(round=i,profile=name,frames=r["frames"],unique=len(samples[name]),
                                common=len(common),p50_ms=r["p50Ms"],p95_ms=r["p95Ms"],
                                frames_vs_nominal_pct=round(100*len(frames)/1800,2),
                                shared_pct=round(100*len(common)/len(samples[name]),2),
                                common_p50_ms=q(paired,.5),readout_minus_display_p95_ms=q(timing),
                                freezes=r["transport"].get("freezes"),
                                software_target="control" if threshold is None else ("pass" if threshold else "fail"),
                                common_p95_ms=q(paired),start_ms=round(r["startupMs"],1),
                                stall_pct=round(r["stallPct"],4),dropped=r["dropped"],
                                gaps_250ms=r["gapsOver250"],max_gap_ms=r["maxGapMs"],
                                player_errors=len(r["errors"]),
                                backwards=sum(b["source_ms"]<a["source_ms"] for a,b in zip(frames,frames[1:]))))
    save(folder/"profiles.csv",results)
    save(folder/"matched.csv",matched)
    return results


def audience(folder):
    base=folder/"load"
    report=read(base/"summary.json")
    group=report["audience"]
    require(report["mode"]=="load" and len(group["perViewer"])==group["viewers"]==12, "invalid load")
    require(59_900<=group["durationMs"]<61_000, "incorrect load interval")
    require(sum(len(x["errors"]) for x in group["perViewer"])==group["errors"], "incorrect error count")
    for viewer in group["perViewer"]:
        h=viewer["history"]
        require(sum(p["bytes"] for p in h)==viewer["bytes"] and len(h)==viewer["parts"], "viewer bytes")
        require(len({(p["epoch"],p["part"]) for p in h})==len(h), "duplicate media part")
    for k in ("bytes","parts"):
        require(sum(v[k] for v in group["perViewer"])==group[k], "incorrect total "+k)
    session=report["rounds"][0][0]
    rows=video(base/"step",session,120)
    a,b=report["loadStartMs"],report["loadEndMs"]
    windows=[("before",[r for r in rows if r["readout_ms"]<a]),
             ("during",[r for r in rows if a<=r["readout_ms"]<b]),
             ("after",[r for r in rows if r["readout_ms"]>=b])]
    results = []
    for phase,xs in windows:
        values = [r["latency_ms"] for r in xs]
        results.append(dict(phase=phase,readers=13 if phase=="during" else 1,frames=len(xs),
                           span_s=round((xs[-1]["readout_ms"]-xs[0]["readout_ms"])/1000,2),
                           p50_ms=q(values,.50),p95_ms=q(values),max_ms=max(values)))
    save(folder/"audience.csv",results)
    return results


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--folder",type=Path,default=Path(__file__).resolve().parents[1]/"reports/live-comparison")
    parser.add_argument("--only-series",action="store_true")
    args=parser.parse_args()
    for r in compare(args.folder):
        print(r["round"],r["profile"],r["p95_ms"],r["common_p95_ms"],r["common"])
    if not args.only_series:
        for r in audience(args.folder):
            print(r["phase"],r["frames"],r["p95_ms"])
