#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
check_demo_cluster
pidfile=.local/forward.pid
running(){
  local pid ticks
  [[ -f $pidfile ]] && read -r pid ticks < "$pidfile" && [[ $pid =~ ^[0-9]+$ ]] &&
    awk -v t="$ticks" -v p="$pid" 'END{exit !($22==t && $5==p && $3!="Z")}' "/proc/$pid/stat" 2>/dev/null
}
if [[ ${1:-} == serve ]]; then
  echo "$$ $(awk '{print $22}' /proc/$$/stat)" > "$pidfile"
  until false; do
    kubectl -n archive port-forward --address 127.0.0.1 service/control 18080:8080 >.local/logs/port-forward.log 2>&1 || true
    sleep 2
  done
elif [[ ${1:-} == stop ]]; then
  if running; then read -r pid ticks < "$pidfile"; kill -- "-$pid"; fi
  rm -f "$pidfile"
else
  if ! running; then
    setsid -f bash scripts/forward.sh serve </dev/null >.local/logs/forward.log 2>&1
  fi
  for _ in {1..60}; do
    if running && curl -fsS --noproxy '*' --max-time 1 http://127.0.0.1:18080/readyz >/dev/null 2>&1; then
      echo 'http://127.0.0.1:18080'
      exit 0
    fi
    sleep .5
  done
  tail -n 10 .local/logs/port-forward.log >&2
  exit 1
fi
