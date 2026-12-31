#!/usr/bin/env bash
# Read-only checks for a running hands-on exam. Never print either credential.
set -euo pipefail
set +x
cd "$(dirname "$0")/.."
state=${SIM_KIAC_DIR:-"$PWD/.sim-kiac"}
export SIM_KIAC_DIR="$state"
if [ "$(uname -s)" != Darwin ] || [ ! -s "$state/bridge-port" ]; then
  echo "Start a hands-on exam with SIM_RUNTIME=kiac ./sim up cka first." >&2
  exit 1
fi
python3 scripts/kiac_resources.py check-services
port=${SIM_PORT:-8080}
if [ -z "${SIM_PORT:-}" ] && [ -s .sim/port ]; then port=$(cat .sim/port); fi
curl -q --noproxy '*' -fsS --max-time 10 "http://localhost:$port/api/boot" |
  jq -e '{state, bank, phase} | select(.state == "ready")'
echo "Bridge listeners"
lsof -nP -a -p "$(cat "$state/bridge.pid")" -iTCP:"$(cat "$state/bridge-port")" -sTCP:LISTEN

# Compare files on the host without putting their contents into argv.
test -s "$state/bridge/bridge-token"
test -s "$state/helper-bridge/bridge-token"
if cmp -s "$state/bridge/bridge-token" "$state/helper-bridge/bridge-token"; then
  echo "The two credentials must be different." >&2
  exit 1
fi
for svc in instance-1 instance-2 desktop facilitator; do
  container exec "sim-$svc" sh -ec 'test ! -e /run/sim-bridge/bridge-token && test ! -e /shared/bridge-token'
done
echo "Credential files are separate and absent from the exam clients."

clusters=$(container exec sim-k8s-env kind get clusters)
printf 'Owned clusters\n%s\n' "$clusters"
grep -qx sim <<< "$clusters"
container exec sim-k8s-env kubectl get nodes
container exec sim-k8s-env kubectl get --raw /readyz
echo
if grep -qx aux-join <<< "$clusters"; then
  echo "Checking both aux-join machines, including the detached worker"
  machines=$(container exec sim-k8s-env kind get nodes --name aux-join)
  for name in kiac-aux-join-control-plane kiac-aux-join-worker-1; do
    grep -qx "$name" <<< "$machines"
    container exec sim-k8s-env docker exec "$name" hostname
  done
  for port in 2215 2216; do
    container exec sim-k8s-env ssh -n -p "$port" -i /shared/ssh/id_ed25519 \
      -o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=no \
      -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR root@127.0.0.1 hostname
  done
  container exec sim-k8s-env kubectl --kubeconfig /shared/kubeconfig-aux-join get nodes
  echo "Both aux-join SSH ports work."
elif [ "${1:-}" = --require-join ]; then
  echo "Question 29 has not been set up on this exam." >&2
  exit 1
else
  echo "Skipped aux-join. Run again with --require-join when CKA question 29 is active."
fi
echo "Runtime checks passed."
