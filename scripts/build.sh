#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
check_demo_cluster
if (( $# == 0 )); then set -- delivery control; fi
for component in "$@"; do
    [[ $component == delivery || $component == control ]]
    context=$(mktemp -d "$PWD/.local/build.XXXXXXXX")
    CGO_ENABLED=0 go build -mod=vendor -trimpath -ldflags '-s -w' -o "$context/app" "./cmd/$component"
    mkdir -m 1777 "$context/tmp"
    if [[ $component == control ]]; then
      cp -r web "$context/web"
      mkdir -p "$context/web/vendor" "$context/web/posters"
      cp .local/tools/hls.min.js "$context/web/vendor/"
      for id in a b c; do
        ffmpeg -y -v error -i ".local/fixtures/$id/seg004.ts" -frames:v 1 -vf scale=640:360 -q:v 3 "$context/web/posters/$id.jpg"
      done
    fi
    tag=archive-$component:demo
    docker build --network=none --quiet -t "$tag" -f deploy/Dockerfile "$context"
    rm -rf "$context"
    docker save "$tag" | docker exec -i k3d-vlass-server-0 ctr -n k8s.io images import -
done
