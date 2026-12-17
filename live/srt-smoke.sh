#!/usr/bin/env bash
# Mirror this host's synthetic RTMP track to an independent SRT ingest path.
set -euo pipefail
cd "$(dirname "$0")/.."
scripts/live.sh status
out="reports/live/srt-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir "$out"
echo "$out"
log=.local/live/server.log
first=$(( $(wc -l < "$log") + 1 ))
ffmpeg -nostdin -hide_banner -loglevel warning -rw_timeout 5000000 -probesize 64k -analyzeduration 100000 \
  -i rtmp://127.0.0.1:11935/live -map 0:v:0 -an -c:v copy -t 12 -f mpegts \
  'srt://127.0.0.1:18890?mode=caller&streamid=publish:live-srt&pkt_size=1316' \
  2>"$out/ffmpeg.txt" &
pid=$!
finish() {
  if kill -0 "$pid" 2>/dev/null; then kill "$pid" || true; wait "$pid" || true; fi
  tail -n "+$first" "$log" | grep -E 'SRT|live-srt' > "$out/ingest.txt" || true
}
trap finish EXIT
for _ in {1..30}; do
  kill -0 "$pid" 2>/dev/null || { cat "$out/ffmpeg.txt"; exit 1; }
  if tail -n "+$first" "$log" | grep -q 'muxer live-srt.*converting'; then break; fi
  sleep .25
done
sleep 5
node <<'JS' > "$out/check.json"
const probe = require('./live/probe.cjs');
(async () => {
  const report = {};
  for (const path of ['live-srt', 'live']) {
    const url = 'http://127.0.0.1:18888/' + path + '/index.m3u8';
    report[path] = await probe(url, 'http://127.0.0.1:18080');
    if (report[path].status !== 'pass') process.exitCode = 1;
  }
  console.log(JSON.stringify(report, null, 2));
})();
JS
cat "$out/check.json"
wait "$pid"
scripts/live.sh status
