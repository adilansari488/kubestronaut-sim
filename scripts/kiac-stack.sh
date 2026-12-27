#!/usr/bin/env bash
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/.." && pwd)
STATE_DIR=$(python3 -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).resolve())' "${SIM_KIAC_DIR:-${ROOT}/.sim-kiac}")
export SIM_KIAC_DIR="$STATE_DIR"
export KUBECONFIG="${STATE_DIR}/kiac-kubeconfig"
BRIDGE_DIR="${STATE_DIR}/bridge"
OWNER="org.kubestronaut-sim.state=${STATE_DIR}"
SHARED_DIR="${STATE_DIR}/shared"
VOL_DIR="${STATE_DIR}/volumes"
LOG_DIR="${STATE_DIR}/logs"
BRIDGE_PID_FILE="${STATE_DIR}/bridge.pid"

SERVICES=(k8s-env registry docs-proxy desktop instance-1 instance-2 conductor facilitator)

ensure_dirs() {
  mkdir -p "$BRIDGE_DIR"
  chmod 700 "$BRIDGE_DIR"
  mkdir -p \
    "${SHARED_DIR}/ssh" \
    "${SHARED_DIR}/exam" \
    "${SHARED_DIR}/helm-repo" \
    "${VOL_DIR}/session" \
    "${VOL_DIR}/state" \
    "${LOG_DIR}"
}

check_owner() {
  container "$1" inspect "$2" | python3 -c '
import json, os, sys
cfg = json.load(sys.stdin)[0]["configuration"]
if cfg.get("labels", {}).get("org.kubestronaut-sim.state") != os.environ["SIM_KIAC_DIR"]:
    sys.exit("Refusing to manage foreign " + sys.argv[2])
if sys.argv[1] == "network" and cfg["mode"] != "hostOnly":
    sys.exit("sim-control must be internal")
' "$1" "$2"
}

ensure_network() {
  if ! container network inspect sim-control >/dev/null 2>&1; then
    container network create --internal --label "$OWNER" sim-control >/dev/null
  fi
  check_owner network sim-control
}

check_services() {
  python3 "$ROOT/scripts/kiac_resources.py" check-services
}

ensure_volumes() {
  local v
  for v in sim-course-1 sim-course-2 sim-containers-1 sim-containers-2 sim-registry; do
    if ! container volume inspect "$v" >/dev/null 2>&1; then
      container volume create --label "$OWNER" "$v" >/dev/null
    fi
    check_owner volume "$v"
  done
}

ensure_system_running() {
  if ! container system status >/dev/null 2>&1; then
    echo "Starting apple/container system service..."
    container system start
  fi
}

container_exists() {
  container inspect "$1" >/dev/null 2>&1
}

container_running() {
  local status
  status=$(container inspect "$1" 2>/dev/null | python3 -c '
import json, sys
def find_state(obj):
    if isinstance(obj, dict):
        for k in ("state", "status"):
            if k in obj and isinstance(obj[k], str):
                return obj[k]
        for v in obj.values():
            r = find_state(v)
            if r:
                return r
    elif isinstance(obj, list):
        for item in obj:
            r = find_state(item)
            if r:
                return r
    return ""
try:
    data = json.load(sys.stdin)
except Exception:
    data = {}
print(find_state(data).lower())
' 2>/dev/null || true)
  [ "$status" = "running" ]
}

container_ip() {
  container inspect "$1" | python3 -c '
import json, sys
for net in json.load(sys.stdin)[0]["status"]["networks"]:
    if net["network"] == sys.argv[1]:
        print(net["ipv4Address"].split("/")[0])
' "${2:-default}"
}

build_images() {
  local force=${1:-0}
  local helper_ctx="${STATE_DIR}/build-helper"
  rm -rf "$helper_ctx"
  mkdir -p "$helper_ctx"
  cp "${ROOT}/images/kiac-helper/Dockerfile" \
     "${ROOT}/images/kiac-helper/dns.py" \
     "${ROOT}/images/kiac-helper/shim.py" \
     "${ROOT}/images/kiac-helper/start.sh" \
     "${ROOT}/images/k8s-env/preload.txt" \
     "${ROOT}/images/k8s-env/phase.sh" \
     "$helper_ctx/"

  local specs=(
    "sim-kiac-helper-v2:${helper_ctx}/Dockerfile:${helper_ctx}"
    "sim-instance:${ROOT}/images/instance/Dockerfile:${ROOT}/images/instance"
    "sim-docs-proxy:${ROOT}/proxy/Dockerfile:${ROOT}/proxy"
    "sim-desktop-v2:${ROOT}/images/desktop/Dockerfile:${ROOT}/images/desktop"
    "sim-conductor:${ROOT}/conductor/Dockerfile:${ROOT}/conductor"
    "sim-facilitator:${ROOT}/facilitator/Dockerfile:${ROOT}"
  )
  for spec in "${specs[@]}"; do
    IFS=: read -r tag df ctx <<<"$spec"
    if [ "$force" = "1" ] || ! container image inspect "$tag" >/dev/null 2>&1; then
      echo "Building ${tag}..."
      container build -t "$tag" -f "${df}" "${ctx}"
    fi
  done
  if ! container image inspect registry:2 >/dev/null 2>&1; then
    echo "Pulling registry:2..."
    container image pull registry:2
  fi
}

start_bridge() {
  stop_bridge
  rm -f "${BRIDGE_DIR}/bridge-url" "${STATE_DIR}/bridge-port"
  SIM_KIAC_DIR="$STATE_DIR" SIM_BIND="${SIM_BIND:-127.0.0.1}" nohup python3 "${ROOT}/scripts/kiac-bridge.py" \
    >"${LOG_DIR}/bridge.log" 2>&1 </dev/null &
  local bridge_pid=$! deadline=$((SECONDS + 20))
  until [ -s "${BRIDGE_DIR}/bridge-url" ] && [ -s "${BRIDGE_DIR}/bridge-token" ]; do
    if ! kill -0 "$bridge_pid" 2>/dev/null || [ "$SECONDS" -ge "$deadline" ]; then
      echo "kiac-bridge failed to start; see ${LOG_DIR}/bridge.log" >&2
      exit 1
    fi
    sleep 0.5
  done
}

stop_bridge() {
  local pid command
  if [ -f "$BRIDGE_PID_FILE" ]; then
    pid=$(cat "$BRIDGE_PID_FILE" 2>/dev/null || true)
    if [[ $pid =~ ^[0-9]+$ ]]; then
      command=$(ps -p "$pid" -o command= 2>/dev/null || true)
      if [[ "$command" == *" ${ROOT}/scripts/kiac-bridge.py" ]]; then
        kill "$pid" 2>/dev/null || true
        for _ in $(seq 1 20); do
          kill -0 "$pid" 2>/dev/null || break
          sleep 0.2
        done
      fi
    fi
  fi
  rm -f "$BRIDGE_PID_FILE" "$BRIDGE_DIR/bridge-token" "$BRIDGE_DIR/bridge-url"
}

refresh_hosts() {
  # Keep the bearer secret out of argv and bypass any host HTTP proxy.
  printf 'Authorization: Bearer %s\n' "$(cat "$BRIDGE_DIR/bridge-token")" |
    curl --noproxy '*' -fsS -H @- -H "Content-Type: application/json" \
      -d '{"op":"refresh_hosts"}' "http://127.0.0.1:$(cat "$STATE_DIR/bridge-port")/v1/kiac" >/dev/null
}

run_service() {
  local svc=$1
  local cname="sim-${svc}"
  local dns_ip=${2:-}
  local bank_val=${BANK:-}
  local dur_val=${SESSION_DURATION_OVERRIDE:-}

  if container_running "$cname"; then
    return 0
  fi
  if container_exists "$cname"; then
    container rm "$cname" >/dev/null 2>&1 || true
  fi

  local dns_args=()
  if [ -n "$dns_ip" ]; then
    dns_args=(--dns "$dns_ip")
  fi

  case "$svc" in
    k8s-env)
      container run -d --label "$OWNER" --name "$cname" --cpus 1 --memory 512M \
        -e "BANK=${bank_val}" -e SIM_RUNTIME=kiac \
        --network default --network sim-control \
        -v "${BRIDGE_DIR}:/run/sim-bridge:ro" \
        -v "${SHARED_DIR}:/shared" \
        -v "${ROOT}/banks:/banks:ro" \
        sim-kiac-helper-v2 >/dev/null
      ;;
    registry)
      container run -d --label "$OWNER" --name "$cname" --cpus 1 --memory 512M \
        ${dns_args[@]+"${dns_args[@]}"} \
        -e REGISTRY_STORAGE_DELETE_ENABLED=true \
        -v "sim-registry:/var/lib/registry" \
        registry:2 >/dev/null
      ;;
    docs-proxy)
      container run -d --label "$OWNER" --name "$cname" --cpus 1 --memory 256M \
        ${dns_args[@]+"${dns_args[@]}"} \
        -e "BANK=${bank_val}" \
        -v "${ROOT}/banks:/banks:ro" \
        -v "${SHARED_DIR}:/shared:ro" \
        sim-docs-proxy >/dev/null
      ;;
    desktop)
      container run -d --label "$OWNER" --name "$cname" --cpus 2 --memory 2G \
        ${dns_args[@]+"${dns_args[@]}"} \
        --cap-add CAP_NET_ADMIN \
        -e SIM_BLOCK_DIRECT_EGRESS=1 \
        -v "${SHARED_DIR}:/shared:ro" \
        sim-desktop-v2 >/dev/null
      ;;
    instance-1|instance-2)
      local number=${svc#instance-}
      container run -d --label "$OWNER" --name "$cname" --cpus 2 --memory 2G \
        ${dns_args[@]+"${dns_args[@]}"} \
        --cap-add CAP_SYS_ADMIN --cap-add CAP_SYS_CHROOT --cap-add CAP_MKNOD \
        --cap-add CAP_SETFCAP --cap-add CAP_SYS_RESOURCE \
        -e "BANK=${bank_val}" \
        -e "SIM_RUNTIME=kiac" \
        -e "SIM_HOSTNAME=${svc}" \
        -v "${SHARED_DIR}:/shared:ro" \
        -v "${ROOT}/banks:/banks:ro" \
        -v "${ROOT}/tests:/tests:ro" \
        -v "sim-course-${number}:/opt/course" \
        -v "sim-containers-${number}:/var/lib/containers" \
        sim-instance >/dev/null
      ;;
    conductor)
      container run -d --label "$OWNER" --name "$cname" --cpus 1 --memory 256M \
        --network sim-control --dns "$(container_ip sim-k8s-env sim-control)" \
        -e ENGINE=kiac \
        -e BRIDGE_URL_FILE=/run/sim-bridge/bridge-url \
        -e BRIDGE_TOKEN_FILE=/run/sim-bridge/bridge-token \
        -e FACILITATOR_URL=http://facilitator-control:8080 \
        -v "${ROOT}/banks:/banks:ro" \
        -v "${BRIDGE_DIR}:/run/sim-bridge:ro" \
        -v "${SHARED_DIR}:/shared" \
        sim-conductor >/dev/null
      ;;
    facilitator)
      container run -d --label "$OWNER" --name "$cname" --cpus 1 --memory 512M \
        ${dns_args[@]+"${dns_args[@]}"} \
        -e "BANK=${bank_val}" -e SIM_RUNTIME=kiac \
        --network default --network sim-control \
        -e "SESSION_DURATION_OVERRIDE=${dur_val}" \
        -v "${ROOT}/banks:/banks:ro" \
        -v "${SHARED_DIR}:/shared:ro" \
        -v "${VOL_DIR}/session:/session" \
        -v "${VOL_DIR}/state:/state" \
        sim-facilitator >/dev/null
      ;;
    *)
      echo "unknown service: ${svc}" >&2
      exit 1
      ;;
  esac
}

cmd_up() {
  ensure_dirs
  ensure_system_running
  check_services
  ensure_network
  ensure_volumes
  build_images 0
  rm -f "${SHARED_DIR}/bridge-url" "${SHARED_DIR}/bridge-token"
  run_service k8s-env ""
  start_bridge
  local dns_ip=""
  for _ in $(seq 1 30); do
    dns_ip=$(container_ip sim-k8s-env)
    [ -n "$dns_ip" ] && break
    sleep 0.5
  done
  [ -n "$dns_ip" ] || { echo "sim-k8s-env did not receive an IPv4 address" >&2; exit 1; }
  refresh_hosts
  for _ in $(seq 1 30); do
    [ -f "${SHARED_DIR}/helm-repo/index.yaml" ] && break
    sleep 1
  done

  # Remove stale kubeconfig before background bootstrap so instance-1/2 wait for the current cluster IP.
  if [ -s "${SHARED_DIR}/bank" ] || [ -n "${BANK:-}" ]; then
    rm -f "${SHARED_DIR}/kubeconfig"
    SIM_KIAC_DIR="$STATE_DIR" nohup bash "${ROOT}/scripts/kiac-bootstrap.sh" \
      >"${LOG_DIR}/bootstrap.log" 2>&1 </dev/null &
  else
    SIM_KIAC_DIR="$STATE_DIR" bash "${ROOT}/scripts/kiac-bootstrap.sh" --idle
  fi

  for svc in registry docs-proxy desktop instance-1 instance-2 conductor facilitator; do
    run_service "$svc" "$dns_ip"
  done
  refresh_hosts
}

cmd_restart() {
  local svc=${1:?usage: kiac-stack.sh restart <service>}
  case "$svc" in
    instance-1|instance-2|docs-proxy|facilitator) ;;
    *) echo "invalid restart service" >&2; exit 1 ;;
  esac
  ensure_dirs
  ensure_system_running
  check_services
  check_owner network sim-control
  local dns_ip
  dns_ip=$(container_ip sim-k8s-env)
  container stop "sim-${svc}" >/dev/null 2>&1 || true
  container rm "sim-${svc}" >/dev/null 2>&1 || true
  run_service "$svc" "$dns_ip"
  refresh_hosts
}

cmd_down() {
  check_services
  for svc in facilitator conductor instance-2 instance-1 desktop docs-proxy registry k8s-env; do
    container stop "sim-${svc}" >/dev/null 2>&1 || true
  done
  stop_bridge
}

cmd_purge() {
  local all=0
  if [ "${1:-}" = "--all" ]; then
    all=1
  fi
  cmd_down
  for svc in "${SERVICES[@]}"; do
    container rm "sim-${svc}" >/dev/null 2>&1 || true
  done
  python3 "$ROOT/scripts/kiac_resources.py" purge
  if container network inspect sim-control >/dev/null 2>&1; then
    ensure_network
    container network rm sim-control >/dev/null
  fi

  for v in sim-course-1 sim-course-2 sim-containers-1 sim-containers-2 sim-registry; do
    if container volume inspect "$v" >/dev/null 2>&1; then
      check_owner volume "$v"
      container volume rm "$v" >/dev/null
    fi
  done

  if [ "$all" = "1" ]; then
    rm -rf "${STATE_DIR}"
    echo "Purged, attempt history included."
  else
    local had_state=0
    [ -d "${VOL_DIR}/state" ] && [ -n "$(ls -A "${VOL_DIR}/state" 2>/dev/null || true)" ] && had_state=1
    rm -rf "$BRIDGE_DIR" "$KUBECONFIG" "${SHARED_DIR}" "${VOL_DIR}/session" \
      "${STATE_DIR}/bridge-port" "${STATE_DIR}/bridge.pid" "${LOG_DIR}"
    if [ "$had_state" = "1" ]; then
      echo "Purged. Attempt history was kept — remove it too with: ./sim purge --all"
    else
      echo "Purged. There was no attempt history to keep."
    fi
  fi
}

cmd_status() {
  printf '%-18s %-12s %s\n' "SERVICE" "STATUS" "IP"
  for svc in "${SERVICES[@]}"; do
    local cname="sim-${svc}" st="stopped" ip="-"
    if container_running "$cname"; then
      st="running"
      if [ "$svc" = conductor ]; then
        ip=$(container_ip "$cname" sim-control)
      else
        ip=$(container_ip "$cname")
      fi
      [ -n "$ip" ] || ip="-"
    elif container_exists "$cname"; then
      st="exited"
    fi
    printf '%-18s %-12s %s\n' "$cname" "$st" "$ip"
  done
  echo
  kiac get clusters 2>/dev/null || true
}

case "${1:-}" in
  up) cmd_up ;;
  down) cmd_down ;;
  restart) shift; cmd_restart "${1:-}" ;;
  purge) shift; cmd_purge "${1:-}" ;;
  status) cmd_status ;;
  build) ensure_system_running; build_images 1 ;;
  *) echo "usage: kiac-stack.sh {up|down|restart <svc>|purge [--all]|status|build}" >&2; exit 1 ;;
esac
