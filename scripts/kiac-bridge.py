#!/usr/bin/env python3
"""Host-side bridge between containerized kubestronaut-sim services and macOS kiac/container CLIs."""

import base64
import hmac
import http.server
import ipaddress
import json
import os
import secrets
import signal
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import urllib.parse

from kiac_resources import (
    AUX, CONTROL, ROOT, SERVICES, STATE_DIR, inventory, owned_clusters, owned_service,
)

SHARED_DIR = STATE_DIR / "shared"
SCRIPTS_DIR = ROOT / "scripts"
BRIDGE_DIR = STATE_DIR / "bridge"
TOKEN_FILE = BRIDGE_DIR / "bridge-token"
URL_FILE = BRIDGE_DIR / "bridge-url"
PORT_FILE = STATE_DIR / "bridge-port"
PID_FILE = STATE_DIR / "bridge.pid"

HOST_EXEC_LOCK = threading.Lock()


def rotate_token():
    BRIDGE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    BRIDGE_DIR.chmod(0o700)
    token = secrets.token_hex(32)
    with tempfile.NamedTemporaryFile(mode="w", dir=BRIDGE_DIR, delete=False) as tmp:
        tmp.write(token + "\n")
    os.replace(tmp.name, TOKEN_FILE)
    return token


def control_gateway():
    raw = subprocess.check_output(["container", "network", "inspect", CONTROL])
    network = json.loads(raw)[0]
    status = network["status"]
    gateway = ipaddress.IPv4Address(status["ipv4Gateway"])
    subnet = ipaddress.IPv4Network(status["ipv4Subnet"])
    if (network["configuration"]["mode"] != "hostOnly" or gateway not in subnet
            or gateway.is_unspecified or gateway.is_loopback or not gateway.is_private):
        raise ValueError("invalid control network gateway")
    return str(gateway), subnet


def open_archive(path):
    # Walk from an open directory and never follow symlinks, including
    # intermediate ones. A rename between checking and opening cannot
    # redirect the read to a host path.
    if not isinstance(path, str) or not path.startswith("/shared/"):
        raise ValueError("expected /shared/ archive")
    parts = path.split("/")[2:]
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("invalid path component")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    directory = os.open(SHARED_DIR, flags)
    try:
        for part in parts[:-1]:
            child = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError("expected regular file")
    return os.fdopen(fd, "rb")


def valid_command(cmd):
    return (isinstance(cmd, list) and bool(cmd)
            and all(isinstance(arg, str) and "\x00" not in arg for arg in cmd)
            and bool(cmd[0]) and not cmd[0].startswith("-"))


def service_item(name):
    if name not in {"sim-" + svc for svc in SERVICES}:
        return None
    item = inventory().get(name)
    return item if item and owned_service(item) else None


def address(item, network="default"):
    for interface in item.get("status", {}).get("networks", []):
        if interface["network"] == network:
            return interface["ipv4Address"].split("/")[0]
    return ""


def update_shared_hosts():
    items = inventory()
    mapping = {}
    ips = {}
    for item in items.values():
        if not owned_service(item):
            continue
        name = item["id"]
        ip = address(item, CONTROL if name == "sim-conductor" else "default")
        if ip:
            mapping[name.removeprefix("sim-")] = ips[name] = ip
        if name == "sim-facilitator" and address(item, CONTROL):
            mapping["facilitator-control"] = address(item, CONTROL)
    for nodes in owned_clusters(items).values():
        for node in nodes:
            ip = address(items[node])
            if ip:
                mapping[node] = ips[node] = ip

    lines = ["127.0.0.1 localhost"] + [f"{ip} {name}" for name, ip in mapping.items()]
    with tempfile.NamedTemporaryFile(mode="w", dir=SHARED_DIR, delete=False) as tmp:
        tmp.write("\n".join(lines) + "\n")
    os.replace(tmp.name, SHARED_DIR / "hosts")
    with SERVICE_IPS_LOCK:
        SERVICE_IPS.clear()
        SERVICE_IPS.update(ips)
    return mapping


SERVICE_IPS: dict[str, str] = {}
SERVICE_IPS_LOCK = threading.Lock()


def current_target_ip(cname: str, refresh: bool = False) -> str:
    if not refresh:
        with SERVICE_IPS_LOCK:
            ip = SERVICE_IPS.get(cname, "")
            if ip:
                return ip
    items = inventory()
    item = items.get(cname)
    if item and (owned_service(item) or cname in owned_clusters(items).get("sim", [])):
        return address(item)
    return ""


def start_tcp_proxy(bind_ip: str, listen_port: int, target_container: str, target_port: int):
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((bind_ip, listen_port))
    srv.listen(64)

    def pipe(src: socket.socket, dst: socket.socket):
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        finally:
            try:
                dst.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    def handle(client: socket.socket):
        ip = current_target_ip(target_container)
        if not ip:
            client.close()
            return
        upstream = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            upstream.settimeout(3.0)
            upstream.connect((ip, target_port))
            upstream.settimeout(None)
        except OSError:
            upstream.close()
            ip = current_target_ip(target_container, refresh=True)
            if not ip:
                client.close()
                return
            upstream = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                upstream.settimeout(3.0)
                upstream.connect((ip, target_port))
                upstream.settimeout(None)
            except OSError:
                upstream.close()
                client.close()
                return
        t1 = threading.Thread(target=pipe, args=(client, upstream), daemon=True)
        t2 = threading.Thread(target=pipe, args=(upstream, client), daemon=True)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        client.close()
        upstream.close()

    def accept_loop():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                break
            threading.Thread(target=handle, args=(conn,), daemon=True).start()

    threading.Thread(target=accept_loop, daemon=True).start()
    return srv


def update_ssh_forwards():
    items = inventory()
    clusters = owned_clusters(items)
    lines = []
    sim_nodes = clusters.get("sim", [])
    for node in sim_nodes:
        ip = address(items[node])
        if not ip:
            continue
        if node.endswith("-control-plane"):
            lines.append(f"2200 {ip} 22 {node} sim-control-plane")
        elif "-worker-" in node:
            idx_str = node.rsplit("-worker-", 1)[-1]
            if idx_str.isdigit():
                port = 2200 + int(idx_str)
                alias = "sim-worker" if idx_str == "1" else f"sim-worker{idx_str}"
                lines.append(f"{port} {ip} 22 {node} {alias}")

    aux_ports = {"sched": 2211, "cni": 2212, "upgrade": 2213, "etcd": 2214}
    for aux, port in aux_ports.items():
        for node in clusters.get(f"aux-{aux}", []):
            ip = address(items[node])
            if ip and node.endswith("-control-plane"):
                lines.append(f"{port} {ip} 22 {node} aux-{aux}-control-plane")
                break

    SHARED_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=SHARED_DIR, delete=False) as tmp:
        tmp.write("\n".join(lines) + ("\n" if lines else ""))
    os.replace(tmp.name, SHARED_DIR / "ssh-forwards")


def stream_subprocess(cmd, handler, env=None, stdin_bytes=None):
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE if stdin_bytes is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=merged_env,
    )
    if stdin_bytes is not None and proc.stdin is not None:
        try:
            proc.stdin.write(stdin_bytes)
            proc.stdin.close()
        except BrokenPipeError:
            pass

    handler.close_connection = True
    handler.send_response(200)
    handler.send_header("Content-Type", "application/x-ndjson")
    handler.send_header("Connection", "close")
    handler.end_headers()

    chunks = []
    assert proc.stdout is not None
    while True:
        raw = proc.stdout.readline()
        if not raw:
            break
        text = raw.decode("utf-8", errors="replace")
        chunks.append(text)
        line = text.rstrip("\r\n")
        payload = json.dumps({"line": line}) + "\n"
        try:
            handler.wfile.write(payload.encode("utf-8"))
            handler.wfile.flush()
        except BrokenPipeError:
            proc.kill()
            proc.wait()
            return
    code = proc.wait()
    payload = json.dumps({"exitCode": code, "output": "".join(chunks)}) + "\n"
    try:
        handler.wfile.write(payload.encode("utf-8"))
        handler.wfile.flush()
    except BrokenPipeError:
        pass


class BridgeHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    token = ""

    def log_message(self, format, *args):
        sys.stderr.write("[kiac-bridge] " + (format % args) + "\n")

    def send_json(self, code: int, obj):
        body = (json.dumps(obj) + "\n").encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def authorize(self) -> bool:
        peer = self.client_address[0]
        if peer != "127.0.0.1" and ipaddress.ip_address(peer) not in self.server.subnet:
            self.close_connection = True
            self.send_json(403, {"error": "forbidden peer"})
            return False
        auth = self.headers.get("Authorization", "")
        expected = f"Bearer {self.token}"
        if not self.token or not auth.isascii() or not hmac.compare_digest(auth, expected):
            self.close_connection = True
            self.send_json(401, {"error": "unauthorized"})
            return False
        return True

    def read_json(self):
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        return json.loads(raw.decode("utf-8"))

    def do_GET(self):
        if not self.authorize():
            return
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/healthz":
            self.send_json(200, {"ok": True})
            return
        if parsed.path == "/v1/containers/find":
            qs = urllib.parse.parse_qs(parsed.query)
            svc = (qs.get("service") or [""])[0]
            if svc not in SERVICES:
                self.send_json(400, {"error": "invalid service"})
                return
            cid = f"sim-{svc}"
            item = service_item(cid)
            if not item or item["status"]["state"] != "running":
                self.send_json(404, {"error": f"no running container {cid}"})
                return
            self.send_json(200, {"id": cid})
            return
        self.close_connection = True
        self.send_json(404, {"error": "not found"})

    def do_POST(self):
        if not self.authorize():
            return
        parsed = urllib.parse.urlparse(self.path)
        parts = [p for p in parsed.path.split("/") if p]

        try:
            body = self.read_json()
            if not isinstance(body, dict):
                raise ValueError()
        except ValueError:
            self.close_connection = True
            self.send_json(400, {"error": "invalid request"})
            return

        if len(parts) == 4 and parts[:2] == ["v1", "containers"]:
            cid = urllib.parse.unquote(parts[2])
            if not service_item(cid):
                self.send_json(400, {"error": "invalid simulator container"})
                return

        if len(parts) == 4 and parts[:2] == ["v1", "containers"] and parts[3] == "exec":
            cmd = body.get("cmd")
            if not valid_command(cmd) or cid not in (
                "sim-instance-1", "sim-instance-2", "sim-k8s-env", "sim-registry"
            ):
                self.send_json(400, {"error": "invalid exec target or command"})
                return
            if cid == "sim-k8s-env" and cmd == ["__kiac_bootstrap__"]:
                stream_subprocess(
                    ["bash", str(SCRIPTS_DIR / "kiac-bootstrap.sh"), "--recreate"],
                    self,
                    env={"SIM_KIAC_DIR": str(STATE_DIR)},
                )
                return
            stream_subprocess(["container", "exec", cid] + list(cmd), self)
            return

        if len(parts) == 4 and parts[0] == "v1" and parts[1] == "containers" and parts[3] == "restart":
            svc = cid.removeprefix("sim-")
            if svc not in ("instance-1", "instance-2", "docs-proxy", "facilitator"):
                self.send_json(400, {"error": "invalid restart target"})
                return
            with HOST_EXEC_LOCK:
                proc = subprocess.run(
                    ["bash", str(SCRIPTS_DIR / "kiac-stack.sh"), "restart", svc],
                    capture_output=True,
                    text=True,
                    env={**os.environ, "SIM_KIAC_DIR": str(STATE_DIR)},
                    check=False,
                )
                update_shared_hosts()
            if proc.returncode != 0:
                self.send_json(500, {"error": proc.stderr.strip() or proc.stdout.strip() or "restart failed"})
                return
            self.send_json(200, {"ok": True})
            return

        if parsed.path == "/v1/kiac":
            self.handle_kiac_op(body)
            return

        self.close_connection = True
        self.send_json(404, {"error": "not found"})

    def handle_kiac_op(self, body: dict):
        op = body.get("op", "")
        items = inventory()
        clusters = owned_clusters(items)
        cluster = body.get("cluster", "sim")
        if op == "cluster_list":
            names = "".join(name + "\n" for name in clusters)
            self.send_json(200, {"exitCode": 0, "stdout": names, "stderr": ""})
            return

        if op in ("cluster_nodes", "cluster_kubeconfig", "cluster_delete", "load_image"):
            if not isinstance(cluster, str) or cluster not in clusters:
                self.send_json(400, {"error": "invalid simulator cluster"})
                return

        if op in ("node_exec", "node_inspect_running", "node_start"):
            node = body.get("node", "")
            if not any(node in nodes for nodes in clusters.values()):
                self.send_json(400, {"error": "invalid simulator node"})
                return

        if op == "cluster_nodes":
            nodes = clusters[cluster]
            self.send_json(200, {"exitCode": 0, "stdout": "\n".join(nodes) + "\n", "stderr": ""})
            return

        if op == "cluster_kubeconfig":
            proc = subprocess.run(["kiac", "get", "kubeconfig", "--name", cluster], capture_output=True, text=True, check=False)
            self.send_json(200, {"exitCode": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr})
            return

        if op == "cluster_create":
            cluster = body.get("cluster", "")
            k8s_version = body.get("k8s_version", "")
            cni = body.get("cni", "")
            workers = body.get("workers", 0)
            if (cluster not in AUX or cluster in clusters or workers != 0
                    or k8s_version not in ("", "1.36") or cni not in ("", "none")):
                self.send_json(400, {"error": "invalid auxiliary cluster parameters"})
                return
            env = {
                **os.environ,
                "SIM_KIAC_DIR": str(STATE_DIR),
                "AUX_CREATE_CLUSTER": cluster,
                "AUX_CREATE_WORKERS": str(workers),
                "AUX_CREATE_K8S_VERSION": k8s_version,
                "AUX_CREATE_CNI": cni,
            }
            with HOST_EXEC_LOCK:
                proc = subprocess.run(
                    ["bash", str(SCRIPTS_DIR / "kiac-aux-create.sh")],
                    capture_output=True,
                    text=True,
                    env=env,
                    check=False,
                )
                update_ssh_forwards()
                update_shared_hosts()
            self.send_json(200, {"exitCode": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr})
            return

        if op == "cluster_delete":
            if cluster not in AUX:
                self.send_json(400, {"error": "invalid auxiliary cluster"})
                return
            with HOST_EXEC_LOCK:
                proc = subprocess.run(
                    [sys.executable, str(SCRIPTS_DIR / "kiac_resources.py"), "delete", cluster],
                    capture_output=True, text=True, check=False,
                )
                update_ssh_forwards()
                update_shared_hosts()
            self.send_json(200, {"exitCode": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr})
            return

        if op == "load_image":
            image = body.get("image", "")
            archive = body.get("archive", "")
            if (not isinstance(image, str) or not isinstance(archive, str)
                    or bool(image) == bool(archive) or image.startswith("-") or "\x00" in image):
                self.send_json(400, {"error": "expected one image or archive"})
                return
            nodes = clusters[cluster]
            if image:
                for node in nodes:
                    ls_proc = subprocess.run(
                        ["container", "exec", node, "ctr", "-n", "k8s.io", "images", "ls", "-q"],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    existing = set(ls_proc.stdout.splitlines())
                    candidates = {image, f"docker.io/{image}"}
                    if "/" not in image:
                        candidates.add(f"docker.io/library/{image}")
                    if existing & candidates:
                        continue
                    p_pull = subprocess.run(
                        ["container", "exec", node, "crictl", "pull", image],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if p_pull.returncode != 0:
                        self.send_json(200, {"exitCode": p_pull.returncode, "stdout": p_pull.stdout, "stderr": p_pull.stderr})
                        return
                self.send_json(200, {"exitCode": 0, "stdout": "", "stderr": ""})
                return
            if archive:
                try:
                    fh = open_archive(archive)
                except (OSError, ValueError):
                    self.send_json(400, {"error": "expected a regular file under /shared/"})
                    return
                with fh:
                    for node in nodes:
                        fh.seek(0)
                        p_imp = subprocess.run(
                            ["container", "exec", "-i", node, "ctr", "-n", "k8s.io", "images", "import", "-"],
                            stdin=fh,
                            capture_output=True,
                            check=False,
                        )
                        if p_imp.returncode != 0:
                            self.send_json(
                                200,
                                {
                                    "exitCode": p_imp.returncode,
                                    "stdout": p_imp.stdout.decode("utf-8", errors="replace"),
                                    "stderr": p_imp.stderr.decode("utf-8", errors="replace"),
                                },
                            )
                            return
            self.send_json(200, {"exitCode": 0, "stdout": "", "stderr": ""})
            return

        if op == "node_exec":
            cmd = body.get("cmd") or []
            stdin_b64 = body.get("stdin_b64", "")
            if not valid_command(cmd):
                self.send_json(400, {"error": "node and cmd required"})
                return
            try:
                stdin_bytes = base64.b64decode(stdin_b64, validate=True) if stdin_b64 else None
            except (ValueError, TypeError):
                self.send_json(400, {"error": "invalid stdin"})
                return
            flags = ["-i"] if stdin_bytes is not None else []
            proc = subprocess.run(
                ["container", "exec"] + flags + [node] + list(cmd),
                input=stdin_bytes,
                capture_output=True,
                check=False,
            )
            self.send_json(
                200,
                {
                    "exitCode": proc.returncode,
                    "stdout": proc.stdout.decode("utf-8", errors="replace"),
                    "stderr": proc.stderr.decode("utf-8", errors="replace"),
                },
            )
            return

        if op == "node_inspect_running":
            running = "true" if items[node]["status"]["state"] == "running" else "false"
            self.send_json(200, {"exitCode": 0, "stdout": running + "\n", "stderr": ""})
            return

        if op == "node_start":
            proc = subprocess.run(["container", "start", node], capture_output=True, text=True, check=False)
            update_ssh_forwards()
            update_shared_hosts()
            self.send_json(200, {"exitCode": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr})
            return

        if op == "refresh_hosts":
            update_ssh_forwards()
            mapping = update_shared_hosts()
            self.send_json(200, {"exitCode": 0, "hosts": mapping})
            return

        self.send_json(400, {"error": f"unknown op {op}"})


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    SHARED_DIR.mkdir(parents=True, exist_ok=True)
    gw, subnet = control_gateway()

    port = int(os.environ.get("SIM_BRIDGE_PORT", "19000"))
    server = ThreadingHTTPServer(("127.0.0.1", port), BridgeHandler)
    gateway = ThreadingHTTPServer((gw, port), BridgeHandler)
    server.subnet = gateway.subnet = subnet
    BridgeHandler.token = rotate_token()
    ui_bind = os.environ.get("SIM_BIND", "127.0.0.1")
    ui_port = int(os.environ.get("SIM_UI_PORT", "8080"))
    proxies = [
        start_tcp_proxy(ui_bind, ui_port, "sim-facilitator", 8080),
        start_tcp_proxy(ui_bind, 8081, "kiac-sim-control-plane", 80),
        start_tcp_proxy(ui_bind, 8443, "kiac-sim-control-plane", 443),
        start_tcp_proxy(ui_bind, 30080, "kiac-sim-control-plane", 30080),
        start_tcp_proxy(ui_bind, 30081, "kiac-sim-control-plane", 30081),
        start_tcp_proxy(ui_bind, 30082, "kiac-sim-control-plane", 30082),
    ]
    threading.Thread(target=gateway.serve_forever, daemon=True).start()
    PORT_FILE.write_text(f"{port}\n", encoding="utf-8")
    PID_FILE.write_text(f"{os.getpid()}\n", encoding="utf-8")

    def close_proxies():
        for p in proxies:
            try:
                p.close()
            except OSError:
                pass

    def shutdown_handler(_signum, _frame):
        close_proxies()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown_handler)
    signal.signal(signal.SIGINT, shutdown_handler)
    URL_FILE.write_text(f"http://{gw}:{port}\n", encoding="utf-8")
    try:
        server.serve_forever()
    finally:
        close_proxies()
        gateway.shutdown()
        gateway.server_close()
        server.server_close()
        TOKEN_FILE.unlink(missing_ok=True)
        URL_FILE.unlink(missing_ok=True)
        PID_FILE.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
