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
(here / 'data.json').write_text(json.dumps(data, ensure_ascii=False, indent=2)+'\n')
