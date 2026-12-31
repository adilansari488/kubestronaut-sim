#!/usr/bin/env bash
# Opt-in check with Apple container. Never mount the token in the test container.
set -euo pipefail
set +x
cd "$(dirname "$0")/.."
if [ "$(uname -s)" != Darwin ]; then
  echo "Requires macOS and a running Apple container service." >&2
  exit 1
fi

state=$(mktemp -d)
pid=""
created=0
cleanup() {
  if [ -n "$pid" ]; then
    kill "$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
  fi
  if [ "$created" = 1 ]; then
    container network rm sim-control >/dev/null || echo "Could not remove sim-control" >&2
  fi
  rm -rf "$state"
}
trap cleanup EXIT
if ! container network inspect sim-control >/dev/null 2>&1; then
  container network create --internal sim-control >/dev/null
  created=1
fi
SIM_KIAC_DIR="$state" SIM_BRIDGE_PORT=0 python3 scripts/kiac-bridge.py 2>"$state/log" &
pid=$!
deadline=$((SECONDS + 20))
until [ -s "$state/bridge/bridge-url" ]; do
  if ! kill -0 "$pid" 2>/dev/null || [ "$SECONDS" -ge "$deadline" ]; then
    cat "$state/log" >&2
    exit 1
  fi
  sleep 0.2
done

lsof -nP -a -p "$pid" -iTCP -sTCP:LISTEN
url="http://127.0.0.1:$(cat "$state/bridge-port")/healthz"
gateway=$(cat "$state/bridge/bridge-url")
probe() {
  curl -q --noproxy '*' -sS --max-time 5 -o /dev/null -w '%{http_code}' "$@" "$url"
}
# Pass the header through stdin so it never appears in the process list.
auth=$(printf 'Authorization: Bearer %s\n' "$(cat "$state/bridge/bridge-token")" | probe -H @-)
anon=$(probe)
printf 'Loopback with token: HTTP %s\nLoopback without token: HTTP %s\n' "$auth" "$anon"
if [ "$auth" != 200 ] || [ "$anon" != 401 ]; then exit 1; fi

echo "From a container on the default network to $gateway/healthz"
# Require a curl status marker so image or container startup errors cannot pass.
result=$(container run --rm --network default curlimages/curl:latest \
  --noproxy '*' -sS --max-time 5 -o /dev/null -w 'HTTP %{http_code} curl=%{exitcode}' "$gateway/healthz") || true
printf '%s\n' "$result"
case "$result" in
  'HTTP 000 curl=7'|'HTTP 000 curl=28'|'HTTP 000 curl=52'|'HTTP 000 curl=56') ;;
  *) echo "Expected a refused, timed out or closed connection." >&2; exit 1 ;;
esac
kill -HUP "$pid"
wait "$pid"
pid=""
if [ -e "$state/bridge/bridge-token" ] || [ -e "$state/bridge/bridge-url" ]; then exit 1; fi
echo "SIGHUP removed the bridge credentials."
