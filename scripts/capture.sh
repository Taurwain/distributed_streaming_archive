#!/usr/bin/env bash
# Save a bounded replay without modifying the three registered test assets.
set -euo pipefail
cd "$(dirname "$0")/.."
dest=${1:-.local/replays/$(date -u +%Y%m%dT%H%M%SZ)}
duration=${2:-20}
[[ "$duration" =~ ^[1-9][0-9]?$ ]] || { echo "duration must be 1..99 seconds" >&2; exit 2; }
[[ ! -e "$dest" ]] || { echo "Refusing existing replay directory" >&2; exit 2; }
scripts/live.sh status
mkdir -p "$dest"
cd "$dest"
timeout "$((duration+25))" ffmpeg -y -nostdin -loglevel error -i rtmp://127.0.0.1:11935/live \
  -t "$duration" -map 0:v:0 -an -c copy -movflags +empty_moov+frag_keyframe+default_base_moof recording.mp4
ffmpeg -nostdin -loglevel error -i recording.mp4 -map 0:v:0 -c copy -f hls -hls_time 2 \
  -hls_flags independent_segments -hls_playlist_type vod -hls_segment_filename 'seg%03d.ts' index.m3u8
grep -qx '#EXT-X-ENDLIST' index.m3u8
ffmpeg -nostdin -v error -xerror -i index.m3u8 -f null -
sha256sum index.m3u8 seg*.ts recording.mp4 > SHA256SUMS
sha256sum -c SHA256SUMS
printf 'Replay: %s/index.m3u8\n' "$dest"
