#!/usr/bin/env bash
# Offline verification of kiac integration helpers (node-names, dns, bridge, shim).
set -euo pipefail
cd "$(dirname "$0")/.."

PASS=0
FAIL=0

ok() {
  if [ "$2" = "$3" ]; then
    PASS=$((PASS + 1))
  else
    echo "FAIL: $1 — got '$2', want '$3'" >&2
    FAIL=$((FAIL + 1))
  fi
}

# The fallback lookup must never contact the host's current cluster.
kubectl() { return 1; }

# 1. Node-name resolution (default kind vs /shared/node-map).
. banks/_lib/node-names.sh
ok "node-names default" "$(SIM_RUNTIME=docker resolve_sim_node sim-worker3)" "sim-worker3"

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

cat > "${tmp}/node-map" <<'EOF'
sim-control-plane kiac-sim-control-plane
sim-worker kiac-sim-worker-1
sim-worker3 kiac-sim-worker-3
aux-etcd-control-plane kiac-aux-etcd-control-plane
EOF

mapped=$(awk -v k="sim-worker3" '$1 == k { print $2; exit }' "${tmp}/node-map")
ok "node-names map lookup" "$mapped" "kiac-sim-worker-3"

# 2. DNS forwarder unit checks (images/kiac-helper/dns.py).
python3 - "${tmp}/hosts" <<'PY'
import importlib.util, pathlib, socket, struct, sys

hosts_path = pathlib.Path(sys.argv[1])
hosts_path.write_text("192.168.64.10 registry\n192.168.64.11 docs-proxy\n", encoding="utf-8")

spec = importlib.util.spec_from_file_location("kiac_dns", "images/kiac-helper/dns.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
mod.HOSTS_FILE = hosts_path

def make_query(name: str, qtype: int = 1) -> bytes:
    header = struct.pack("!HHHHHH", 0x1234, 0x0100, 1, 0, 0, 0)
    labels = b"".join(bytes([len(p)]) + p.encode() for p in name.split(".")) + b"\x00"
    return header + labels + struct.pack("!HH", qtype, 1)

resp = mod.resolve_query(make_query("registry", 1), ["127.0.0.1"])
assert resp[:2] == b"\x12\x34"
assert socket.inet_ntoa(resp[-4:]) == "192.168.64.10"

aaaa = mod.resolve_query(make_query("docs-proxy", 28), ["127.0.0.1"])
ancount = struct.unpack("!H", aaaa[6:8])[0]
assert ancount == 0
PY
ok "dns.py resolve_query" "$?" "0"

# 3. Real HTTP handlers and helper shim with a simulated Apple inventory.
mkdir -p "${tmp}/bin" "${tmp}/state/shared"
cat > "${tmp}/bin/kiac" <<'STUB'
#!/usr/bin/env bash
[ "$KUBECONFIG" = "$SIM_KIAC_DIR/kiac-kubeconfig" ] || exit 97
echo "kiac $*" >> "$SIM_KIAC_DIR/calls"
case "$1 $2" in
  "get kubeconfig") echo 'kind: Config' ;;
  "create cluster") cp "$SIM_KIAC_DIR/created" "$SIM_KIAC_DIR/inventory" ;;
  "delete cluster") echo '[]' > "$SIM_KIAC_DIR/inventory" ;;
  *) exit 98 ;;
esac
STUB
cat > "${tmp}/bin/container" <<'STUB'
#!/usr/bin/env bash
case "$1" in
  ls) cat "$SIM_KIAC_DIR/inventory" ;;
  exec)
    echo "container $*" >> "$SIM_KIAC_DIR/calls"
    if [ "$2" = -i ]; then
      cat >> "$SIM_KIAC_DIR/imported"
    fi ;;
  *) exit 99 ;;
esac
STUB
chmod +x "${tmp}/bin/kiac" "${tmp}/bin/container"

PATH="${tmp}/bin:${PATH}" SIM_KIAC_DIR="${tmp}/state" PYTHONPATH=scripts python3 - <<'PY'
import contextlib, importlib.util, io, ipaddress, json, os, stat
from types import SimpleNamespace
import kiac_resources as resources

def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

bridge = load("kiac_bridge", "scripts/kiac-bridge.py")
shim = load("kiac_shim", "images/kiac-helper/shim.py")
state = bridge.STATE_DIR
shared = bridge.SHARED_DIR
inventory = state / "inventory"
calls = state / "calls"
calls.touch()
inventory.write_text("[]")

def item(name, owned=False):
    labels = {resources.LABEL: str(state)} if owned else {}
    return {"id": name, "status": {"state": "running"},
            "configuration": {"labels": labels, "creationDate": "today"}}

items = [item("kiac-sim-control-plane"), item("kiac-sim-worker-1")]
(state / "created").write_text(json.dumps(items))
resources.create("sim", 1, [])
items += [item("kiac-aux-etcd-control-plane"), item("sim-instance-1", True),
          item("sim-instance-2"), item("kiac-aux-personal-control-plane")]
(state / "created").write_text(json.dumps(items))
resources.create("aux-etcd", 0, [])

old = bridge.rotate_token()
token = bridge.rotate_token()
assert len(token) == 64 and token != old
assert bridge.TOKEN_FILE.read_text().strip() == token
assert stat.S_IMODE(bridge.TOKEN_FILE.stat().st_mode) == 0o600
assert not (shared / "bridge-token").exists()
bridge.BridgeHandler.token = token
server = SimpleNamespace(subnet=ipaddress.ip_network("192.168.128.0/24"))

# Drive BaseHTTPRequestHandler, including routing and authentication, without
# requiring a listening socket or a running container service in CI.
class Request:
    def __init__(self, data):
        self.data = data
        self.response = b""
    def makefile(self, *args):
        return io.BytesIO(self.data)
    def sendall(self, data):
        self.response += data

def call(body=None, path="/v1/kiac", auth=token, peer="127.0.0.1", expect=200):
    method = "GET" if body is None else "POST"
    raw = b"" if body is None else json.dumps(body).encode()
    header = f"{method} {path} HTTP/1.1\r\nConnection: close\r\nContent-Length: {len(raw)}\r\n"
    if auth:
        header += f"Authorization: Bearer {auth}\r\n"
    req = Request((header + "\r\n").encode() + raw)
    with contextlib.redirect_stderr(io.StringIO()):
        bridge.BridgeHandler(req, (peer, 12345), server)
    headers, data = req.response.split(b"\r\n\r\n", 1)
    assert int(headers.split()[1]) == expect, (body, path, req.response)
    return json.loads(data)

shim.bridge_call = call
for args, handler, expected in [
    (["get", "clusters"], shim.handle_kind, ["sim", "aux-etcd"]),
    (["get", "nodes", "--name", "sim"], shim.handle_kind, ["kiac-sim-control-plane", "kiac-sim-worker-1"]),
    (["inspect", "-f", "{{.State.Running}}", "kiac-sim-control-plane"], shim.handle_docker, ["true"]),
]:
    with contextlib.redirect_stdout(io.StringIO()) as out:
        assert handler(args) == 0
        assert out.getvalue().splitlines() == expected

call(path="/healthz", peer="192.168.128.2")
call(path="/healthz", peer="192.168.64.2", expect=403)
call(path="/v1/containers/find?service=instance-1")
assert call({"op": "cluster_kubeconfig", "cluster": "sim"})["stdout"] == "kind: Config\n"
(shared / "file.tar").write_bytes(b"contents")
call({"op": "load_image", "archive": "/shared/file.tar"})
assert (state / "imported").read_bytes() == b"contentscontents"

before = calls.read_text()
for auth in (None, old, "wrong"):
    call(path="/healthz", auth=auth, expect=401)
    call({"op": "cluster_delete", "cluster": "aux-etcd"}, auth=auth, expect=401)
for name in ("--help", "personal", "aux-personal", "sim-other"):
    call(path="/v1/containers/find?service=" + name, expect=400)
    for op in ("cluster_nodes", "cluster_create", "cluster_delete", "cluster_kubeconfig", "load_image"):
        call({"op": op, "cluster": name, "image": "alpine"}, expect=400)
    for op in ("node_exec", "node_start", "node_inspect_running"):
        call({"op": op, "node": name, "cmd": ["true"]}, expect=400)
for cid in ("%2D%2Dhelp", "sim-other", "sim-instance-2", "sim-instance-1%2Fx"):
    for op in ("exec", "restart"):
        call({"cmd": ["true"]}, f"/v1/containers/{cid}/{op}", expect=400)
call({"op": "node_start", "node": "kiac-sim-worker-2"}, expect=400)
(shared / "link").symlink_to(bridge.TOKEN_FILE)
(shared / "dir").symlink_to(bridge.BRIDGE_DIR)
for path in (str(bridge.TOKEN_FILE), "/shared/../bridge/bridge-token", "/shared/link",
             "/shared/dir/bridge-token", "/shared//file.tar", "file.tar", "/shared/"):
    call({"op": "load_image", "archive": path}, expect=400)
items[0]["configuration"]["creationDate"] = "replacement"
inventory.write_text(json.dumps(items))
call({"op": "cluster_kubeconfig", "cluster": "sim"}, expect=400)
assert calls.read_text() == before
assert call({"op": "cluster_delete", "cluster": "aux-etcd"})["exitCode"] == 0
assert not resources.record("aux-etcd").exists()
PY
ok "bridge HTTP, resources and shim" "$?" "0"

# 4. A failed firewall command must stop the real entrypoint before X starts.
for tool in ip iptables ip6tables; do
  cat > "${tmp}/bin/$tool" <<'STUB'
#!/usr/bin/env bash
if [ "${0##*/}" = "$FAIL_TOOL" ]; then exit 42; fi
STUB
  chmod +x "${tmp}/bin/$tool"
done
printf '#!/bin/sh\nexit 98\n' > "${tmp}/bin/sleep"
chmod +x "${tmp}/bin/sleep"
for tool in ip iptables ip6tables; do
  result=0
  PATH="${tmp}/bin:$PATH" FAIL_TOOL="$tool" SIM_BLOCK_DIRECT_EGRESS=1 \
    bash images/desktop/entrypoint.sh || result=$?
  ok "desktop stopped on $tool error" "$result" "42"
done

echo "check-kiac: ${PASS} passed, ${FAIL} failed"
[ "$FAIL" -eq 0 ]
