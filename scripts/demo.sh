#!/usr/bin/env bash
# One local k3d node. Nothing is pushed to a remote registry.
set -euo pipefail
source "$(dirname "$0")/env.sh"
node=k3d-vlass-server-0
fetch() {
  local url=$1 file=$2 digest=$3
  if [[ ! -s $file ]]; then
    curl -q --proto '=https' --proto-redir '=https' -fLsS --retry 3 "$url" -o "$file.part"
    echo "$digest  $file.part" | sha256sum -c -
    mv "$file.part" "$file"
  fi
  echo "$digest  $file" | sha256sum -c -
}
tools() {
  fetch https://github.com/k3d-io/k3d/releases/download/v5.8.3/k3d-linux-amd64 .local/tools/k3d dbaa79a76ace7f4ca230a1ff41dc7d8a5036a8ad0309e9c54f9bf3836dbe853e
  chmod +x .local/tools/k3d
  fetch https://cdn.jsdelivr.net/npm/hls.js@1.6.13/dist/hls.min.js .local/tools/hls.min.js 7c47cd97d7a6e7b98d9623dd8ed9a6d45af4be4085e0c2001cd7175c2b4cfb07
}
cluster() {
  if ! docker inspect "$node" >/dev/null 2>&1; then
    k3d cluster create vlass --api-port 127.0.0.1:16443 --servers 1 --no-lb \
      --image rancher/k3s:v1.31.5-k3s1 --k3s-arg '--disable=traefik,servicelb,metrics-server@server:0' \
      --kubeconfig-update-default=false --kubeconfig-switch-context=false --timeout 180s
  elif [[ $(docker inspect "$node" -f '{{.State.Running}}') != true ]]; then
    k3d cluster start vlass
  fi
  (umask 077; k3d kubeconfig get vlass > "$KUBECONFIG.tmp" && mv "$KUBECONFIG.tmp" "$KUBECONFIG")
  check_demo_cluster
  kubectl wait --for=condition=Ready node/"$node" --timeout=120s
}
install_demo() {
  for image in postgres:15-alpine prom/prometheus:v3.5.0 registry.k8s.io/prometheus-adapter/prometheus-adapter:v0.12.0; do
    docker image inspect "$image" >/dev/null 2>&1 || docker pull "$image"
    docker save "$image" | docker exec -i "$node" ctr -n k8s.io images import -
  done
  scripts/prepare-fixtures.sh
  scripts/core.sh
  kubectl -n archive wait pod/seed --for=condition=Ready --timeout=180s
  # The original archive is immutable across subsequent runs.
  if ! kubectl -n archive exec seed -- test -f /origin/.seeded; then
    tar --mode='a+rX' -C .local/fixtures -cf - a b c | kubectl -n archive exec -i seed -- tar xf - -C /origin
    kubectl -n archive exec seed -- touch /origin/.seeded
  fi
  kubectl -n archive delete pod seed --wait=true
  kubectl apply -f deploy/metrics.yaml
  scripts/build.sh
  kubectl apply -f deploy/control.yaml
  kubectl -n archive rollout restart deploy/control
}
case ${1:-up} in
  up|install)
    tools
    cluster
    if [[ ${1:-up} == install ]] || ! kubectl -n archive get deploy/control >/dev/null 2>&1; then
      install_demo
    fi
    kubectl -n archive rollout status deploy/control --timeout=120s
    kubectl wait apiservice/v1beta1.custom.metrics.k8s.io --for=condition=Available --timeout=90s
    scripts/live.sh start
    scripts/forward.sh
    ;;
  rebuild)
    tools
    check_demo_cluster
    scripts/build.sh
    changes=$(kubectl apply -f deploy/metrics.yaml)
    printf '%s\n' "$changes"
    if grep -qx "configmap/prom configured" <<< "$changes"; then
      kubectl -n archive rollout restart deploy/prom
      kubectl -n archive rollout status deploy/prom --timeout=90s
    fi
    kubectl apply -f deploy/control.yaml
    kubectl -n archive rollout restart deploy/control
    kubectl -n archive rollout status deploy/control --timeout=120s
    scripts/live.sh start
    scripts/forward.sh
    ;;
  status)
    check_demo_cluster
    kubectl -n archive get deployments,hpa,pvc
    scripts/live.sh status
    curl -fsS --noproxy '*' http://127.0.0.1:18080/api/videos
    ;;
  stop)
    check_demo_cluster
    scripts/forward.sh stop
    scripts/live.sh stop
    k3d cluster stop vlass
    ;;
  *) echo "usage: $0 up|install|rebuild|status|stop"; exit 2 ;;
esac
