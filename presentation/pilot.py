"""Populate the 17 December pilot from the checked-in logs. No optical or cost claims."""
import csv
import json
from pathlib import Path

here = Path(__file__).resolve().parent
reports = here.parent / "reports"
archive = reports / "archive" / "pilot"
summary = json.loads((archive / "summary.json").read_text())
points = [json.loads(line) for line in (archive / "timeline.jsonl").read_text().splitlines()]
with (reports / "live" / "pilot.csv").open() as f:
    rows = list(csv.DictReader(f))
whep = json.loads((reports / "live" / "webrtc-2026-12-17T00-06-49-597Z" / "summary.json").read_text())
evidence = {
    "metrics_loss": "reports/archive/metrics-loss.txt",
    "playback": "reports/archive/smoke.txt",
    "restart": "reports/archive/after-restart.txt",
    "hpa": "reports/archive/pilot/timeline.jsonl",
    "cooling": "reports/archive/rewarm.txt",
    "ll_hls": "reports/live/pilot.csv",
    "srt": "reports/live/srt-20261217T000338Z/check.json",
    "webrtc": "reports/live/README.md",
}
for fn in evidence.values():
    assert (here.parent / fn).is_file()
assert 'PASS  Three replicas' in (reports / "archive" / "metrics-loss.txt").read_text()
assert summary['final_state'] == 'COLD' and summary['max_ready'] == 3
assert len(summary['new_pod_bytes']) == 2 and min(summary['new_pod_bytes'].values()) > 0
assert all(summary[k] is not None for k in ('up_s', 'down_s'))
assert len(rows) == 3 and all(r['status']=='pass' for r in rows) and whep['integrity']=='pass'
data = dict(
    archive=dict(
        source='reports/archive/pilot/ · summary.json и timeline.jsonl',
        **{k: summary[k] for k in ('warm_s','segments','p95_ms','errors_pct','up_s','down_s')},
        new_pod_bytes=sum(summary['new_pod_bytes'].values()),
        timeline=[[p['t'], p['desired'], p['ready']] for p in points],
        comparable=False, pairs=[]),
    live=dict(
        source='reports/live/pilot.csv', method='timer', comparable=False,
        runs=[dict(profile='ll', p50_s=float(r['p50_ms'])/1000, p95_s=float(r['p95_ms'])/1000,
                   start_s=float(r['startup_ms'])/1000, stalls_pct=float(r['stall_pct'])) for r in rows],
        webrtc={k: whep[k] for k in ('validFrames', 'seconds', 'p95Ms', 'dropped')}),
    checks={**dict.fromkeys(evidence,'pass'), **dict.fromkeys(('recording','live_hpa'),'not-run')},
    evidence=evidence)
recorded = reports / "recording"
events = {e["event"]:e for e in json.loads((recorded / "events.json").read_text())}
assert events["registered"]["state"] == "COLD" and events["replay"]["state"] == "HOT"
assert events["verified"]["segments"] == 10 and events["idempotent_retry"]["status"] == "pass"
assert "PASS  session VOD" in (recorded / "restart.txt").read_text()
assert "PASS, no horizontal overflow" in (recorded / "srt.txt").read_text()
data["checks"]["recording"]="pass"
data["evidence"]["recording"]="reports/recording/README.md"
long_dir = reports / "long-replay"
if (long_dir/"check/result.json").exists():
    checked=json.loads((long_dir/"check/result.json").read_text())
    session=json.loads((long_dir/"session.json").read_text())
    assert checked["id"]==session["id"] and session["session_duration_s"]==600
    assert set(checked["checks"])=={"source","timeline","catalog","chromium","gateway"}
    assert all(v=="pass" for v in checked["checks"].values())
    assert checked["gateway"]["verified_segments"]==checked["vod"]["segments"]
    data["live"]["long_replay"]=dict(seconds=session["session_duration_s"],segments=checked["vod"]["segments"],
        delay_s=session["last_write_to_registration_s"])
old = reports / "v10/initial"
first = json.loads((old/"comparison.json").read_text())
lost = [r for r in map(json.loads,(old/"06-dynamic/requests.jsonl").read_text().splitlines()) if not r["ok"]]
assert len(lost)==1 and lost[0]["phase"]=="P3" and lost[0]["code"]==503 and lost[0]["file"]=="seg027.ts"
assert not first["comparable"] and not first["passed"]
assert "SuccessfulRescale" in (old/"06-dynamic/scale-down.txt").read_text()
assert (reports/"v10/drain.txt").read_text().count("seg027.ts=200 verified")==6
data["archive"]["initial_series"]=first["pairs"]
comparison = reports / "v10/series/comparison.json"
if comparison.exists():
    results = json.loads(comparison.read_text())
    assert len(results["runs"])==6 and len(results["pairs"])==3
    data["archive"].update(pairs=results["pairs"], comparable=results["comparable"],
                           series_source="reports/v10/series/comparison.csv", observations=results["runs"])
    folder = comparison.parent / "02-dynamic"
    marks = {e["event"]:e["t"] for e in map(json.loads,(folder/"events.jsonl").read_text().splitlines())}
    points = []
    for row in map(json.loads,(folder/"metrics.jsonl").read_text().splitlines()):
        if row["t"] >= marks["P5"]:
            break
        ready = [row["videos"][key]["ready"] for key in ("a","b")]
        if row["t"] <= marks["P1"]:
            points = [[0,*ready]]
        elif ready != points[-1][1:]:
            points.append([round(row["t"]-marks["P1"],3),*ready])
    points.append([1020,*points[-1][1:]])
    data["archive"]["paired_trace"] = points
live_dir = reports / "live-comparison"
if (live_dir/"profiles.csv").exists():
    with (live_dir/"profiles.csv").open() as f:
        samples = list(csv.DictReader(f))
    assert len(samples)==12 and all(row["software_target"] in ("pass","control") for row in samples)
    data["live"]["delivery"] = {name:[{
        k:float(v) for k,v in row.items() if k in ("p95_ms","start_ms","stall_pct","common","common_p95_ms")
    } for row in samples if row["profile"]==name] for name in ("hls4","hls1","ll","rtc")}
    assert all(len(v)==3 for v in data["live"]["delivery"].values())
    data["evidence"]["webrtc"]="reports/live-comparison/profiles.csv"
if (live_dir/"audience.csv").exists():
    with (live_dir/"audience.csv").open() as f:
        phases = list(csv.DictReader(f))
    group=json.loads((live_dir/"load/summary.json").read_text())["audience"]
    data["live"]["load"] = dict(phases=phases,viewers=group["viewers"],parts=group["parts"],
                               errors=group["errors"],size=group["bytes"])
(here / 'data.json').write_text(json.dumps(data, ensure_ascii=False, indent=2)+'\n')
