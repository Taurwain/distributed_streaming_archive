#!/usr/bin/env bash
set -euo pipefail
cd -P "$(dirname "$0")/.."
state="$PWD/.local/live"
recorder="$PWD/.local/recorder"
mkdir -p "$state"
exec 9>"$state/lock"
flock -w 20 9
url=http://127.0.0.1:18888/live/index.m3u8
archive=mediamtx_v1.22.1_linux_amd64.tar.gz
sha=654fefeaefacec7af6b439ab918cddef24189111a50a6df23ee29aa0c0c31d13

prepare_recorder() (
  umask 077
  mkdir -p "$recorder/incoming/session"
  chmod 0700 "$recorder"
  GOTOOLCHAIN=local GOPROXY=off GOTELEMETRY=off CGO_ENABLED=0 \
    go build -mod=vendor -trimpath -o "$recorder/recorder" ./cmd/recorder
  GOTOOLCHAIN=local GOPROXY=off GOTELEMETRY=off CGO_ENABLED=0 \
    go build -mod=vendor -trimpath -o "$recorder/sessiondemo" ./cmd/sessiondemo
  scripts/session.sh config > "$recorder/mediamtx.yml.tmp"
  mv "$recorder/mediamtx.yml.tmp" "$recorder/mediamtx.yml"
)

install_media() {
  [[ $(uname -sm) == 'Linux x86_64' ]] || { echo 'Requires Linux x86_64'; exit 1; }
  if [[ ! -s "$state/$archive" ]]; then
    curl -q -fsSL --retry 2 --max-time 150 -o "$state/$archive.part" \
      "https://github.com/bluenviron/mediamtx/releases/download/v1.22.1/$archive"
    mv "$state/$archive.part" "$state/$archive"
  fi
  (cd "$state" && echo "$sha  $archive" | sha256sum -c - &&
    tar xzf "$archive" mediamtx && ./mediamtx --version)
}

# Check both PID and /proc start time before signalling a process group.
running() {
  local pid ticks
  [[ -s "$state/$1.pid" ]] && read -r pid ticks < "$state/$1.pid" &&
    [[ $pid =~ ^[1-9][0-9]*$ && $ticks =~ ^[0-9]+$ ]] &&
    awk -v t="$ticks" -v p="$pid" 'END{exit !($22==t && $5==p && $3!="Z")}' "/proc/$pid/stat" 2>/dev/null
}

spawn() {
  local name=$1 pid
  shift
  setsid "$@" </dev/null >"$state/$name.log" 2>&1 9>&- &
  pid=$!
  echo "$pid $(awk '{print $22}' "/proc/$pid/stat")" > "$state/$name.pid"
}

stop_live() {
  local name pid ticks
  for name in sessiondemo encoder server; do
    if running "$name"; then
      read -r pid ticks < "$state/$name.pid"
      kill -TERM -- "-$pid" || true
      for _ in {1..30}; do running "$name" || break; sleep .1; done
      if running "$name"; then kill -KILL -- "-$pid"; fi
    fi
    rm -f "$state/$name.pid"
  done
}

ready() {
  running server && running encoder && running sessiondemo &&
    curl -q -fsL --noproxy '*' --max-time 2 "$url" | grep -q '^#EXT-X-STREAM-INF'
}

case ${1:-} in
  start)
    if ready; then echo "ready $url"; exit 0; fi
    stop_live
    python3 -c 'import cairo'
    command -v ffmpeg >/dev/null
    prepare_recorder
    install_media
    trap 'stop_live' EXIT
    spawn server env -i PATH="$PWD/.local/tools:$PATH" HOME="$recorder" ARCHIVE_ROOT="$PWD" \
      "$state/mediamtx" "$recorder/mediamtx.yml"
    sleep .3
    if running server; then
      spawn sessiondemo env -i PATH="$PWD/.local/tools:$PATH" HOME="$recorder" "$recorder/sessiondemo"
      spawn encoder bash -o pipefail -c '
        python3 live/telemetry.py |
          ffmpeg -nostdin -hide_banner -loglevel warning -filter_threads 1 \
            -probesize 32 -analyzeduration 0 -f rawvideo -pixel_format bgr0 -video_size 1280x720 -framerate 30 -i pipe:0 \
            -an -c:v libx264 -threads 3 -preset veryfast -tune zerolatency \
            -pix_fmt yuv420p -profile:v baseline -level 3.1 -g 30 -keyint_min 30 \
            -sc_threshold 0 -bf 0 -crf 20 -maxrate 4M -bufsize 2M -flush_packets 1 \
            -f flv -flvflags no_duration_filesize rtmp://127.0.0.1:11935/live'
      for _ in {1..80}; do
        sleep .25
        if ready; then trap - EXIT; echo "ready $url"; exit 0; fi
        running encoder && running server && running sessiondemo || break
      done
    fi
    tail -n 15 "$state/server.log" "$state/encoder.log" "$state/sessiondemo.log" >&2
    exit 1 ;;
  status)
    if ready; then echo "ready $url"; else echo 'live is not ready'; exit 1; fi ;;
  stop) stop_live ;;
  *) echo "usage: $0 start|stop|status" >&2; exit 2 ;;
esac
