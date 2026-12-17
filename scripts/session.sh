#!/usr/bin/env bash
# One short synthetic session. Never start, stop or reload the live server here.
set -euo pipefail
cd -P "$(dirname "$0")/.."
umask 077
state="$PWD/.local/recorder"
incoming="$state/incoming/session"

# The checked-in base is watched by older MediaMTX processes. Compose a
# separate runtime file on the next start, without hot-reloading the base.
if [[ ${1:-} == config ]]; then
  [[ $PWD =~ ^[a-zA-Z0-9_./-]+$ ]] || { echo "Unsupported project path" >&2; exit 1; }
  cat live/mediamtx.yml
  cat <<YAML

  session:
    source: publisher
    overridePublisher: false
    record: true
    recordFormat: fmp4
    recordPath: "$state/incoming/%path/%Y%m%d-%H%M%S-%f_%z"
    recordPartDuration: 1s
    recordSegmentDuration: 1h
    recordDeleteAfter: 0s
    runOnRecordSegmentComplete: "$state/recorder hook"
YAML
  exit 0
fi

seconds=${1:-20}
if (( $# > 1 )) || [[ ! $seconds =~ ^[1-9][0-9]{0,3}$ ]] || (( seconds >= 3600 )); then
  echo "usage: $0 [seconds, 1..3599] | config" >&2
  exit 2
fi
# Do not publish against an unrelated server or one using the old config.
if ! { read -r pid ticks < .local/live/server.pid &&
       [[ $pid =~ ^[1-9][0-9]*$ && $ticks =~ ^[0-9]+$ ]] &&
       awk -v t="$ticks" '$22==t {ok=1} END{exit !ok}' "/proc/$pid/stat" &&
       grep -Fzxq "$state/mediamtx.yml" "/proc/$pid/cmdline" &&
       [[ -x "$state/recorder" && -d "$incoming" ]]; }; then
  echo "MediaMTX with the session hook is not running. See live/recording.md." >&2
  exit 1
fi

exec 8>"$state/session.lock"
flock -n 8 || { echo "Another demo session is running" >&2; exit 1; }
shopt -s nullglob
declare -A before=()
for file in "$incoming"/*.mp4; do before["$file"]=1; done
echo "Publishing a synthetic session for $seconds seconds" >&2
timeout --kill-after=5 "$((seconds+20))" ffmpeg -nostdin -hide_banner -loglevel warning \
  -rw_timeout 5000000 -probesize 64k -analyzeduration 100000 \
  -i rtmp://127.0.0.1:11935/live -map 0:v:0 -an -c:v copy -t "$seconds" \
  -f flv -flvflags no_duration_filesize rtmp://127.0.0.1:11935/session

# Only accept the receipt from this publication. No POST or prepare here.
deadline=$((SECONDS+120))
while (( SECONDS < deadline )); do
  fresh=()
  for file in "$incoming"/*.mp4; do
    if [[ ! ${before["$file"]+exists} ]]; then fresh+=("$file"); fi
  done
  if (( ${#fresh[@]} > 1 )); then
    echo "Ambiguous recording, see $state/recorder.log" >&2
    exit 1
  fi
  if (( ${#fresh[@]} == 1 )) && [[ -s ${fresh[0]}.id ]]; then
    read -r id < "${fresh[0]}.id"
    "$state/recorder" status "$id"
    exit 0
  fi
  sleep .5
done
echo "Missing registration receipt after 120 seconds. Check $state/recorder.log" >&2
exit 1
