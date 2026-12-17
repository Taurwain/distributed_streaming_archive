#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
check_demo_cluster
umask 077
if ! kubectl -n archive get secret app >/dev/null 2>&1; then
    kubectl create namespace archive --dry-run=client -o yaml | kubectl apply -f -
    password=$(openssl rand -hex 24)
    token=$(openssl rand -hex 24)
    printf 'password=%s\ntoken=%s\nurl=postgres://archive:%s@postgres:5432/archive?sslmode=disable\n' "$password" "$token" "$password" > .local/db.env
    kubectl -n archive create secret generic app --from-env-file=.local/db.env
fi
kubectl apply -f deploy/core.yaml
kubectl apply -f deploy/seed.yaml
