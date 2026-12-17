#!/usr/bin/env bash
# Standalone k3d lab for V-10. No use of the demo kubeconfig or its namespace.
set -euo pipefail
source "$(dirname "$0")/env.sh"
lab=$PWD/.local/lab
mkdir -p "$lab"
export KUBECONFIG="$lab/kubeconfig"
node=k3d-vlass-lab-server-0
base=${LAB_REVISION:-893eb7bf3c350e2ebd08a55525ca48d12ef64c74}
guard() {
  [[ $(kubectl config current-context) == k3d-vlass-lab ]]
  [[ $(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}') == https://127.0.0.1:16444 ]]
  test "$(kubectl get nodes -o name)" = "node/$node"
}
case ${1:-status} in
  up)
    if ! docker inspect "$node" >/dev/null 2>&1; then
      k3d cluster create vlass-lab --api-port 127.0.0.1:16444 --servers 1 --no-lb \
        --image rancher/k3s:v1.31.5-k3s1 --k3s-arg '--disable=traefik,servicelb,metrics-server@server:0' \
        --kubeconfig-update-default=false --kubeconfig-switch-context=false --timeout 180s
    elif [[ $(docker inspect "$node" -f '{{.State.Running}}') != true ]]; then
      k3d cluster start vlass-lab
    fi
    (umask 077; k3d kubeconfig get vlass-lab > "$KUBECONFIG")
    guard
    kubectl wait --for=condition=Ready node/"$node" --timeout=120s
    [[ $(git rev-parse --verify "$base^{commit}") == "$base" ]]
    [[ ! -e $lab/version || $(cat "$lab/version") == "$base" ]]
    mkdir -p "$lab/src"
    git archive "$base" -- cmd deploy internal migrations vendor go.mod go.sum web | tar xf - -C "$lab/src"
    echo "$base" > "$lab/version"
    for component in control delivery; do
      build="$lab/$component"
      mkdir -p "$build/tmp"
      chmod 1777 "$build/tmp"
      (cd "$lab/src"; CGO_ENABLED=0 GOPROXY=off go build -mod=vendor -trimpath -ldflags '-s -w' -o "$build/app" "./cmd/$component")
      if [[ $component == control ]]; then cp -r "$lab/src/web" "$build/"; fi
      docker build --network=none --quiet -t "archive-$component:lab" -f "$lab/src/deploy/Dockerfile" "$build"
    done
    for image in archive-control:lab archive-delivery:lab postgres:15-alpine prom/prometheus:v3.5.0 registry.k8s.io/prometheus-adapter/prometheus-adapter:v0.12.0; do
      docker save "$image" | docker exec -i "$node" ctr -n k8s.io images import -
    done
    kubectl create namespace archive --dry-run=client -o yaml | kubectl apply -f -
    if ! kubectl -n archive get secret app >/dev/null 2>&1; then
      (umask 077; password=$(openssl rand -hex 24); printf 'password=%s\ntoken=%s\nurl=postgres://archive:%s@postgres:5432/archive?sslmode=disable\n' "$password" "$(openssl rand -hex 24)" "$password" > "$lab/db.env")
      kubectl -n archive create secret generic app --from-env-file="$lab/db.env"
    fi
    scripts/prepare-fixtures.sh
    kubectl apply -f "$lab/src/deploy/core.yaml"
    kubectl apply -f "$lab/src/deploy/seed.yaml"
    kubectl -n archive wait pod/seed --for=condition=Ready --timeout=120s
    if ! kubectl -n archive exec seed -- test -e /origin/.seeded; then
      tar --mode='a+rX' -C .local/fixtures -cf - a b c | kubectl -n archive exec -i seed -- tar xf - -C /origin
      kubectl -n archive exec seed -- touch /origin/.seeded
    fi
    (cd .local/fixtures; sha256sum {a,b,c}/*) | kubectl -n archive exec -i seed -- sh -ec 'cd /origin; sha256sum -c -'
    kubectl -n archive delete pod seed --wait=true
    kubectl apply -f "$lab/src/deploy/metrics.yaml"
    kubectl -n archive rollout status deploy/postgres --timeout=100s
    kubectl wait apiservice/v1beta1.custom.metrics.k8s.io --for=condition=Available --timeout=100s
    ;;
  stop) guard; k3d cluster stop vlass-lab ;;
  status) guard; kubectl -n archive get deploy,hpa,pods ;;
  *) echo "Use up, status, stop"; exit 2 ;;
esac
