#!/usr/bin/env bash
# Reversible fault injection inside the standalone vlass demo only.
set -euo pipefail
source "$(dirname "$0")/env.sh"
check_demo_cluster
kube() { kubectl --request-timeout=8s -n archive "$@"; }
demo() { curl -q --max-time 6 --noproxy '*' -fsS "http://127.0.0.1:18080/api/$1" "${@:2}"; }
load() { demo demo/load -H 'Content-Type: application/json' --data "{\"id\":\"b\",\"viewers\":$1}"; }
status() { demo videos/b/status | python3 -c 'import json,sys;r=json.load(sys.stdin);print(r["state"],r["desired"],r["ready"])'; }
test "$(kube exec deploy/prom -- cat /proc/1/comm)" = prometheus
demo demo/load | python3 -c 'import json,sys; assert not json.load(sys.stdin)["viewers"], "Load in progress"'
demo videos/b/prepare -X POST >/dev/null
for i in {1..50}; do [[ $(status) = "HOT "* ]] && break; sleep 1; done
[[ $(status) == "HOT "* ]]
trap 'load 0 >/dev/null || true' EXIT
load 30
for i in {1..68}; do [[ $(status) == "HOT 3 3" ]] && break; sleep 1; done
[[ $(status) == "HOT 3 3" ]]
echo "Before loss: $(status)"
# Hold only the Prometheus container in this k3d sandbox, preserving its local history.
cid=$(kube get pods -l app=prom -o 'jsonpath={.items[0].status.containerStatuses[0].containerID}')
cid=${cid#containerd://}
[[ $cid =~ ^[a-f0-9]{64}$ ]]
task() { docker exec k3d-vlass-server-0 ctr -n k8s.io tasks "$@"; }
trap 'task resume "$cid" || true; load 0 >/dev/null || true' EXIT
task pause "$cid"
task ls | awk -v id="$cid" '$1==id && $3=="PAUSED"{print "Prometheus PAUSED"; ok=1} END{exit !ok}'
load 0
start=$SECONDS
while (( SECONDS - start <= 87 )); do
    current=$(status)
    echo "Outage +$((SECONDS-start))s: $current"
    [[ $current == "HOT 3 3" ]]
    sleep 5
done
kube get hpa delivery-b
task resume "$cid"
trap - EXIT
kubectl -n archive rollout status deploy/prom --timeout=45s
for i in {1..60}; do [[ $(status) == "COLD 0 0" ]] && break; sleep 1; done
[[ $(status) == "COLD 0 0" ]]
echo "PASS  Three replicas retained during observation loss beyond idle timeout; cooled after recovery."
