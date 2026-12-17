# Source from repository scripts. Never switch the user's active kubectl context.
cd "$(dirname "${BASH_SOURCE[0]}")/.."
export KUBECONFIG="$PWD/.local/kubeconfig"
export PATH="$PWD/.local/tools:$PATH"
mkdir -p .local/{logs,tools,fixtures}
function check_demo_cluster {
    [[ $(kubectl config current-context) == k3d-vlass ]] &&
    [[ $(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}') == https://127.0.0.1:16443 ]] ||
      { echo "Refusing an unexpected cluster"; exit 1; }
}
