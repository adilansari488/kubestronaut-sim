#!/usr/bin/env bash
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/.." && pwd)
export SIM_KIAC_DIR=${SIM_KIAC_DIR:-"$ROOT/.sim-kiac"}
export KUBECONFIG="$SIM_KIAC_DIR/kiac-kubeconfig"
CLUSTER=${AUX_CREATE_CLUSTER:?AUX_CREATE_CLUSTER required}
WORKERS=${AUX_CREATE_WORKERS:-0}
K8S_VERSION=${AUX_CREATE_K8S_VERSION:-}
CNI=${AUX_CREATE_CNI:-}

args=(create "$CLUSTER" "$WORKERS" --kernel full --no-lb --no-metrics --no-storage)
if [ -n "$K8S_VERSION" ]; then
  args+=(--k8s-version "$K8S_VERSION")
fi
if [ -n "$CNI" ]; then
  args+=(--cni "$CNI")
fi

python3 "$ROOT/scripts/kiac_resources.py" "${args[@]}"

prov_args=()
if [ "$CLUSTER" = "aux-upgrade" ]; then
  prov_args+=(--upgrade-node)
fi

nodes=$(python3 "$ROOT/scripts/kiac_resources.py" nodes "$CLUSTER")
for node in $nodes; do
  bash "${ROOT}/scripts/kiac-node-provision.sh" "$node" ${prov_args[@]+"${prov_args[@]}"}
done
