#!/usr/bin/env bash
# Exercise the host bridge with stub CLIs and real loopback HTTP requests.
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

mapped=$(SIM_NODE_MAP="$tmp/node-map" resolve_sim_node sim-worker3)
ok "join worker fallback" "$(SIM_RUNTIME=kiac resolve_sim_node aux-join-worker)" "kiac-aux-join-worker-1"
ok "kind join worker" "$(SIM_RUNTIME=docker resolve_sim_node aux-join-worker)" "aux-join-worker"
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
  network)
    echo '[{"configuration":{"mode":"hostOnly"},"status":{"ipv4Gateway":"192.168.128.1","ipv4Subnet":"192.168.128.0/24"}}]' ;;
  ls) cat "$SIM_KIAC_DIR/inventory" ;;
  exec)
    echo "container $*" >> "$SIM_KIAC_DIR/calls"
    case "$3" in
      say) printf 'hello\nlast'; exit 0 ;;
      noisy) exec python3 -c 'import sys; sys.stdout.write("x"*300000); sys.stderr.write("y"*300000)' ;;
      silent) echo "$$" > "$SIM_KIAC_DIR/child"; exec sleep 30 ;;
    esac
    if [ "$2" = -i ]; then
      cat >> "$SIM_KIAC_DIR/imported"
    fi ;;
  *) exit 99 ;;
esac
STUB
chmod +x "${tmp}/bin/kiac" "${tmp}/bin/container"

PATH="${tmp}/bin:${PATH}" SIM_KIAC_DIR="${tmp}/state" PYTHONPATH=scripts python3 - <<'PY'
import contextlib, io, http.client, importlib.util, ipaddress, json, os, socket, stat, threading, time
from unittest.mock import patch
import kiac_command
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

items += [item("kiac-aux-join-control-plane"), item("kiac-aux-join-worker-1")]
(state / "created").write_text(json.dumps(items))
# Exercise the real shim, HTTP handler, host create script and resource CLI.
# Only the platform CLIs are stubbed. No live kubeconfig or Apple VM is used.
for i, it in enumerate(items[-2:]):
    it["status"]["networks"] = [{"network": "default", "ipv4Address": f"192.168.64.{40+i}/24"}]
(state / "created").write_text(json.dumps(items))
(shared / "ssh").mkdir()
(shared / "ssh/id_ed25519.pub").write_text("stub key")

for cluster, workers in [("aux-join", 0), ("aux-join", 2), ("aux-cni", 1)]:
    try:
        resources.node_names(cluster, workers)
    except ValueError:
        continue
    raise AssertionError((cluster, workers))

assert stat.S_IMODE(state.stat().st_mode) == 0o700
old = bridge.rotate_token()
token = bridge.rotate_token()
assert len(token) == 64 and token != old
assert bridge.TOKEN_FILE.read_text().strip() == token
assert stat.S_IMODE(bridge.TOKEN_FILE.stat().st_mode) == 0o600
assert not (shared / "bridge-token").exists()
bridge.BridgeHandler.token = token
gw, subnet = bridge.control_gateway()
assert (gw, subnet) == ("192.168.128.1", ipaddress.ip_network("192.168.128.0/24"))
# Check both bind calls without requiring a host-only NIC in CI.
with patch.object(bridge, "ThreadingHTTPServer") as factory:
    factory.return_value.server_port = 19000
    bridge.listeners(gw, subnet, 19000)
    first, second = factory.call_args_list
    assert first.args[0] == ("127.0.0.1", 19000)
    assert second.args[0] == (gw, 19000)
    assert first.args[2] is second.args[2]  # shared thread budget

bridge.BridgeHandler.log_message = lambda *_: None
slots = threading.BoundedSemaphore(2)
server = bridge.ThreadingHTTPServer(("127.0.0.1", 0), subnet, slots, threading.Event())
assert server.verify_request(None, ("192.168.128.2", 12345))
assert not server.verify_request(None, ("192.168.64.2", 12345))
assert 0 < bridge.BridgeHandler.timeout <= 10
thread = threading.Thread(target=server.serve_forever, daemon=True)
thread.start()

def connect():
    return http.client.HTTPConnection(*server.server_address, timeout=5)

def call(body=None, path="/v1/kiac", auth=token, expect=200, headers=None):
    method = "GET" if body is None else "POST"
    raw = None if body is None else json.dumps(body).encode()
    headers = dict(headers or {})
    if auth:
        headers["Authorization"] = f"Bearer {auth}"
    conn = connect()
    try:
        conn.request(method, path, raw, headers)
        resp = conn.getresponse()
        data = resp.read()
        assert resp.status == expect, (body, path, resp.status, data[:200])
        if resp.getheader("Content-Type") == "application/x-ndjson":
            return [json.loads(line) for line in data.splitlines()]
        return json.loads(data)
    finally:
        conn.close()

# Exhaust the slots without a request. Further clients are closed before parsing.
with slots, slots, socket.create_connection(server.server_address, timeout=2) as sock:
    assert sock.recv(1) == b""

helper = bridge.rotate_token(bridge.HELPER_DIR)
bridge.BridgeHandler.helper_token = helper
assert helper != token
shim.TOKEN_FILE = bridge.HELPER_DIR / "bridge-token"
shim.URL_FILE = bridge.HELPER_DIR / "bridge-url"
shim.URL_FILE.write_text(f"http://127.0.0.1:{server.server_port}\n")
call({"cmd": ["say"]}, "/v1/containers/sim-instance-1/exec", auth=helper, expect=403)
call({}, "/v1/containers/sim-instance-1/restart", auth=helper, expect=403)
call({"op": "refresh_hosts"}, auth=helper, expect=403)
call({"op": "cluster_delete", "cluster": "aux-join"}, auth=helper)
for name, count in [("aux-join", 0), ("aux-join", 2), ("aux-join", True), ("aux-cni", 1),
                    ("sim", 0), ("aux-etcd", 0)]:
    call({"op": "cluster_create", "cluster": name, "workers": count}, auth=helper, expect=400)
for option in [{"k8s_version": "--help"}, {"cni": "bad"}]:
    call({"op": "cluster_create", "cluster": "aux-join", "workers": 1, **option},
         auth=helper, expect=400)
assert "create cluster --name aux-join" not in calls.read_text()
cfg = state / "test-config"
assert shim.handle_kind(["create", "cluster", "--name", "aux-join", "--kubeconfig", str(cfg)]) == 0
assert cfg.read_text().strip() == "kind: Config"
assert "kiac create cluster --name aux-join --workers 1 " in calls.read_text()
assert (shared / "ssh-forwards").read_text().splitlines() == [
    "2215 192.168.64.40 22 kiac-aux-join-control-plane aux-join-control-plane",
    "2216 192.168.64.41 22 kiac-aux-join-worker-1 aux-join-worker"]
assert "192.168.64.41 kiac-aux-join-worker-1" in (shared / "hosts").read_text()
with contextlib.redirect_stdout(io.StringIO()) as buf:
    assert shim.handle_docker(["exec", "kiac-aux-join-worker-1", "say"]) == 0
    assert buf.getvalue().splitlines() == ["hello", "last"]
(state / "imported").unlink(missing_ok=True)
assert call({"op": "cluster_list"})["stdout"].splitlines() == ["sim", "aux-etcd", "aux-join"]
assert call({"op": "cluster_nodes", "cluster": "aux-join"})["stdout"].splitlines() == [
    "kiac-aux-join-control-plane", "kiac-aux-join-worker-1"]
assert call({"op": "cluster_nodes", "cluster": "sim"})["stdout"].splitlines() == [
    "kiac-sim-control-plane", "kiac-sim-worker-1"]
assert call({"op": "node_inspect_running", "node": "kiac-sim-control-plane"})["stdout"].strip() == "true"

assert call(path="/healthz") == {"ok": True}
call(path="/healthz", headers={"Host": "example.org"}, expect=403)
call(path="/healthz", headers={"Origin": "null"}, expect=403)
call({}, headers={"Content-Length": str(bridge.MAX_BODY + 1)}, expect=413)
call({}, headers={"Content-Length": "-1"}, expect=400)
call({}, headers={"Transfer-Encoding": "chunked"}, expect=400)
call(path="/v1/containers/find?service=instance-1")
assert call({"op": "cluster_kubeconfig", "cluster": "sim"})["stdout"] == "kind: Config\n"
(shared / "file.tar").write_bytes(b"contents")
call({"op": "load_image", "archive": "/shared/file.tar"})
assert (state / "imported").read_bytes() == b"contentscontents"

exec_path = "/v1/containers/sim-instance-1/exec"
node = {"op": "node_exec", "node": "kiac-sim-worker-1"}
assert call({"cmd": ["say"]}, exec_path) == [
    {"line": "hello"}, {"line": "last"}, {"exitCode": 0, "output": "hello\nlast"}]
assert call({**node, "cmd": ["say"]}) == {"exitCode": 0, "stdout": "hello\nlast", "stderr": ""}
assert call({**node, "cmd": ["cat"], "stdin_b64": "YWJj"})["exitCode"] == 0
assert (state / "imported").read_bytes().endswith(b"abc")

# Each pipe is under the limit on its own. Combined they exceed it.
assert "output limit" in call({**node, "cmd": ["noisy"]}, expect=502)["error"]
assert "output limit" in call({"cmd": ["noisy"]}, exec_path)[-1]["error"]
with patch.object(kiac_command, "COMMAND_TIMEOUT", 0.25):
    assert "timed out" in call({**node, "cmd": ["silent"]}, expect=502)["error"]
    assert "timed out" in call({"cmd": ["silent"]}, exec_path)[-1]["error"]

# A silent child must be reaped on disconnect, well before its deadline.
child = state / "child"
for path, body in [(exec_path, {}), ("/v1/kiac", node)]:
    child.unlink(missing_ok=True)
    client = connect()
    client.request("POST", path, json.dumps({**body, "cmd": ["silent"]}),
                   {"Authorization": f"Bearer {token}"})
    deadline = time.monotonic() + 3
    while not child.exists() or not child.read_text().strip():
        assert time.monotonic() < deadline, "child never started"
        time.sleep(0.01)
    pid = int(child.read_text())
    client.close()
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        assert time.monotonic() < deadline, "orphaned child"
        time.sleep(0.01)

before = calls.read_text()
call({"cmd": ["--help"]}, exec_path, expect=400)
call({**node, "cmd": ["--help"]}, expect=400)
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
assert not (shared / "ssh-forwards").read_text().strip()
server.shutdown()
server.server_close()
thread.join()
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
