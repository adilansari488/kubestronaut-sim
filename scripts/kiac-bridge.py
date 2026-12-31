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
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import urllib.parse

from kiac_forward import start_proxies, update_shared_hosts, update_ssh_forwards
from kiac_command import CommandLimit, run
from kiac_resources import (
    AUX, CONTROL, ROOT, SERVICES, STATE_DIR, delete, inventory, owned_clusters,
    owned_service, prepare_state,
)

SCRIPTS_DIR = ROOT / "scripts"
HELPER_DIR = STATE_DIR / "helper-bridge"
SHARED_DIR = STATE_DIR / "shared"
BRIDGE_DIR = STATE_DIR / "bridge"
TOKEN_FILE = BRIDGE_DIR / "bridge-token"
URL_FILE = BRIDGE_DIR / "bridge-url"
PORT_FILE = STATE_DIR / "bridge-port"
PID_FILE = STATE_DIR / "bridge.pid"

HOST_EXEC_LOCK = threading.Lock()
MAX_BODY = 1024 * 1024
MAX_CLIENTS = 16
SOCKET_TIMEOUT = 5


def rotate_token(directory=BRIDGE_DIR):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    token = secrets.token_hex(32)
    with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as tmp:
        tmp.write(token + "\n")
    os.replace(tmp.name, directory / "bridge-token")
    return token


def control_gateway():
    proc = run(["container", "network", "inspect", CONTROL], timeout=10)
    proc.check_returncode()
    network = json.loads(proc.stdout)[0]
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


def service_item(name, runner):
    if name not in {"sim-" + svc for svc in SERVICES}:
        return None
    item = inventory(runner).get(name)
    return item if item and owned_service(item) else None


class BridgeHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = SOCKET_TIMEOUT
    token = ""
    helper_token = ""

    def log_message(self, format, *args):
        sys.stderr.write("[kiac-bridge] " + (format % args) + "\n")

    def handle(self):
        # No keep-alive or pipelining. Limit each slot to one request.
        try:
            self.handle_one_request()
        except CommandLimit as exc:
            self.send_json(502, {"error": str(exc)})
        except (subprocess.CalledProcessError, ValueError):
            self.send_json(502, {"error": "invalid host CLI response"})
        except ConnectionError:
            return

    def run_command(self, cmd, **kwargs):
        env = dict(kwargs.pop("env", os.environ), SIM_KIAC_MANAGED="1")
        return run(cmd, client=self.connection, stopping=self.server.stopping, env=env, **kwargs)

    def send_result(self, proc):
        self.send_json(200, {"exitCode": proc.returncode, "stdout": proc.stdout,
                             "stderr": proc.stderr})

    def refresh_maps(self):
        items = inventory(self.run_command)
        update_ssh_forwards(items)
        return update_shared_hosts(items)

    def stream_command(self, cmd, timeout=None):
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Connection", "close")
        self.end_headers()

        def emit(event):
            self.wfile.write((json.dumps(event) + "\n").encode())

        try:
            proc = self.run_command(cmd, timeout=timeout, on_line=lambda line: emit({"line": line}))
        except CommandLimit as exc:
            emit({"error": str(exc)})
            return
        emit({"exitCode": proc.returncode, "output": proc.stdout})

    def send_json(self, code: int, obj):
        body = (json.dumps(obj) + "\n").encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Connection", "close")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def authorize(self) -> bool:
        host, port = self.server.server_address
        if self.headers.get_all("Host") != [f"{host}:{port}"] or "Origin" in self.headers:
            self.send_json(403, {"error": "forbidden host or origin"})
            return False
        auth = self.headers.get("Authorization", "")
        # The dual-homed helper never gets the conductor credential.
        self.from_helper = bool(self.helper_token and auth.isascii() and
                                hmac.compare_digest(auth, f"Bearer {self.helper_token}"))
        if self.from_helper and (self.command != "POST" or self.path != "/v1/kiac"):
            self.send_json(403, {"error": "helper route denied"})
            return False
        expected = f"Bearer {self.helper_token if self.from_helper else self.token}"
        if (not self.token or len(self.headers.get_all("Authorization", [])) != 1
                or not auth.isascii() or not hmac.compare_digest(auth, expected)):
            self.close_connection = True
            self.send_json(401, {"error": "unauthorized"})
            return False
        lengths = self.headers.get_all("Content-Length", ["0"])
        if ("Transfer-Encoding" in self.headers or len(lengths) != 1
                or not lengths[0].isascii() or not lengths[0].isdigit()):
            self.send_json(400, {"error": "invalid content length"})
            return False
        if len(lengths[0]) > 10 or int(lengths[0]) > MAX_BODY:
            self.send_json(413, {"error": "request too large"})
            return False
        self.length = int(lengths[0])
        if self.command == "GET" and self.length:
            self.send_json(400, {"error": "unexpected body"})
            return False
        return True

    def handle_expect_100(self):
        return self.authorize() and super().handle_expect_100()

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
            item = service_item(cid, self.run_command)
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
            raw = self.rfile.read(self.length)
            body = json.loads(raw.decode("utf-8")) if raw else {}
            if len(raw) != self.length or not isinstance(body, dict):
                raise ValueError()
        except (ValueError, RecursionError):
            self.close_connection = True
            self.send_json(400, {"error": "invalid request"})
            return

        if len(parts) == 4 and parts[:2] == ["v1", "containers"]:
            cid = urllib.parse.unquote(parts[2])
            if not service_item(cid, self.run_command):
                self.send_json(400, {"error": "invalid simulator container"})
                return

        if len(parts) == 4 and parts[:2] == ["v1", "containers"] and parts[3] == "exec":
            cmd = body.get("cmd")
            if cid == "sim-k8s-env" and cmd == ["__kiac_bootstrap__"]:
                self.stream_command(["bash", str(SCRIPTS_DIR / "kiac-bootstrap.sh"), "--recreate"],
                                    timeout=3600)
                return
            if cid == "sim-k8s-env" and cmd == ["__kiac_remove__"]:
                self.stream_command([sys.executable, str(SCRIPTS_DIR / "kiac_resources.py"), "purge"])
                return
            if cid == "sim-desktop" and cmd == ["sh", "-c", "mkdir -p /etc/sim && touch /etc/sim/new-attempt"]:
                self.stream_command(["container", "exec", cid] + cmd)
                return
            if not valid_command(cmd) or cid not in (
                "sim-instance-1", "sim-instance-2", "sim-k8s-env", "sim-registry"
            ):
                self.send_json(400, {"error": "invalid exec target or command"})
                return
            self.stream_command(["container", "exec", cid] + cmd,
                                timeout=1800 if cid == "sim-k8s-env" else None)
            return

        if len(parts) == 4 and parts[:2] == ["v1", "containers"] and parts[3] == "restart":
            svc = cid.removeprefix("sim-")
            if svc not in ("instance-1", "instance-2", "desktop", "docs-proxy", "facilitator"):
                self.send_json(400, {"error": "invalid restart target"})
                return
            if not HOST_EXEC_LOCK.acquire(blocking=False):
                self.send_json(409, {"error": "host operation in progress"})
                return
            try:
                proc = self.run_command(["bash", str(SCRIPTS_DIR / "kiac-stack.sh"), "restart", svc])
                self.refresh_maps()
            finally:
                HOST_EXEC_LOCK.release()
            if proc.returncode:
                self.send_json(502, {"error": proc.stderr.strip() or "restart failed"})
            else:
                self.send_json(200, {"ok": True})
            return

        if parsed.path == "/v1/kiac":
            self.handle_kiac_op(body)
            return

        self.close_connection = True
        self.send_json(404, {"error": "not found"})

    def handle_kiac_op(self, body: dict):
        op = body.get("op", "")
        if self.from_helper and op not in (
                "cluster_list", "cluster_nodes", "cluster_kubeconfig", "cluster_create",
                "cluster_delete", "load_image", "node_exec", "node_inspect_running", "node_start"):
            self.send_json(403, {"error": "helper operation denied"})
            return
        if op == "refresh_hosts":
            self.send_json(200, {"exitCode": 0, "hosts": self.refresh_maps()})
            return
        items = inventory(self.run_command)
        clusters = owned_clusters(items)
        cluster = body.get("cluster", "sim")
        if op == "cluster_list":
            names = "".join(name + "\n" for name in clusters)
            self.send_json(200, {"exitCode": 0, "stdout": names, "stderr": ""})
            return

        # kind delete succeeds for an absent cluster. Never invoke kiac
        # for an unowned node or a stale ownership record.
        if (op == "cluster_delete" and cluster in AUX and cluster not in clusters
                and not any(name.startswith(f"kiac-{cluster}-") for name in items)):
            self.send_json(200, {"exitCode": 0, "stdout": "", "stderr": ""})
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
            self.send_result(self.run_command(["kiac", "get", "kubeconfig", "--name", cluster]))
            return

        if op == "cluster_create":
            workers = body.get("workers", 0)
            version = body.get("k8s_version", "")
            cni = body.get("cni", "")
            if (cluster not in AUX or cluster in clusters or type(workers) is not int
                    or workers != (1 if cluster == "aux-join" else 0)
                    or version not in ("", "1.36") or cni not in ("", "none")):
                self.send_json(400, {"error": "invalid auxiliary cluster parameters"})
                return
            if not HOST_EXEC_LOCK.acquire(blocking=False):
                self.send_json(409, {"error": "host operation in progress"})
                return
            try:
                env = dict(os.environ, AUX_CREATE_CLUSTER=cluster, AUX_CREATE_WORKERS=str(workers),
                           AUX_CREATE_K8S_VERSION=version, AUX_CREATE_CNI=cni)
                proc = self.run_command(["bash", str(SCRIPTS_DIR / "kiac-aux-create.sh")],
                                        env=env, timeout=600)
                self.refresh_maps()
            finally:
                HOST_EXEC_LOCK.release()
            self.send_result(proc)
            return

        if op == "cluster_delete":
            if cluster not in AUX:
                self.send_json(400, {"error": "invalid auxiliary cluster"})
                return
            if not HOST_EXEC_LOCK.acquire(blocking=False):
                self.send_json(409, {"error": "host operation in progress"})
                return
            try:
                proc = delete(cluster, self.run_command)
                self.refresh_maps()
            finally:
                HOST_EXEC_LOCK.release()
            self.send_result(proc)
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
                    ls_proc = self.run_command(
                        ["container", "exec", node, "ctr", "-n", "k8s.io", "images", "ls", "-q"])
                    if ls_proc.returncode:
                        self.send_result(ls_proc)
                        return
                    existing = set(ls_proc.stdout.splitlines())
                    candidates = {image, f"docker.io/{image}"}
                    if "/" not in image:
                        candidates.add(f"docker.io/library/{image}")
                    if existing & candidates:
                        continue
                    p_pull = self.run_command(["container", "exec", node, "crictl", "pull", image])
                    if p_pull.returncode:
                        self.send_result(p_pull)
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
                        p_imp = self.run_command(
                            ["container", "exec", "-i", node, "ctr", "-n", "k8s.io", "images", "import", "-"],
                            stdin=fh)
                        if p_imp.returncode:
                            self.send_result(p_imp)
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
            if stdin_bytes is None:
                proc = self.run_command(["container", "exec", node] + cmd)
            else:
                # A child may fill stdout before consuming input. Avoid a
                # blocking pipe write by passing the bounded input as a file.
                with tempfile.TemporaryFile() as source:
                    source.write(stdin_bytes)
                    source.seek(0)
                    proc = self.run_command(["container", "exec", "-i", node] + cmd, stdin=source)
            self.send_result(proc)
            return

        if op == "node_inspect_running":
            running = "true" if items[node]["status"]["state"] == "running" else "false"
            self.send_json(200, {"exitCode": 0, "stdout": running + "\n", "stderr": ""})
            return

        if op == "node_start":
            proc = self.run_command(["container", "start", node])
            self.refresh_maps()
            self.send_result(proc)
            return

        self.send_json(400, {"error": f"unknown op {op}"})


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    allow_reuse_address = True

    def __init__(self, address, subnet, slots, stopping):
        self.subnet = subnet
        self.slots = slots
        self.stopping = stopping
        super().__init__(address, BridgeHandler)

    def verify_request(self, request, client_address):
        # Called in the accept loop, before a thread or HTTP parser exists.
        peer = client_address[0]
        return peer == "127.0.0.1" or ipaddress.ip_address(peer) in self.subnet

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


def listeners(gw, subnet, port):
    slots = threading.BoundedSemaphore(MAX_CLIENTS)
    stopping = threading.Event()
    server = ThreadingHTTPServer(("127.0.0.1", port), subnet, slots, stopping)
    try:
        gateway = ThreadingHTTPServer((gw, server.server_port), subnet, slots, stopping)
    except BaseException:
        server.server_close()
        raise
    return server, gateway


def main():
    prepare_state()
    SHARED_DIR.mkdir(parents=True, exist_ok=True)
    gw, subnet = control_gateway()
    server, gateway = listeners(gw, subnet, int(os.environ.get("SIM_BRIDGE_PORT", "19000")))
    port = server.server_port
    runtime = os.environ.get("SIM_KIAC_RUNTIME") == "1"
    proxies = start_proxies() if runtime else []
    BridgeHandler.token = rotate_token()
    if runtime:
        BridgeHandler.helper_token = rotate_token(HELPER_DIR)
    threading.Thread(target=gateway.serve_forever, daemon=True).start()
    PORT_FILE.write_text(f"{port}\n", encoding="utf-8")
    PID_FILE.write_text(f"{os.getpid()}\n", encoding="utf-8")

    def shutdown_handler(_signum, _frame):
        if not server.stopping.is_set():
            server.stopping.set()
            threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown_handler)
    signal.signal(signal.SIGINT, shutdown_handler)
    signal.signal(signal.SIGHUP, shutdown_handler)
    if runtime:
        (HELPER_DIR / "bridge-url").write_text(f"http://{gw}:{port}\n", encoding="utf-8")
    URL_FILE.write_text(f"http://{gw}:{port}\n", encoding="utf-8")
    try:
        server.serve_forever()
    finally:
        server.stopping.set()
        for proxy in proxies:
            proxy.close()
        gateway.shutdown()
        gateway.server_close()
        server.server_close()
        if runtime:
            (HELPER_DIR / "bridge-token").unlink(missing_ok=True)
            (HELPER_DIR / "bridge-url").unlink(missing_ok=True)
        TOKEN_FILE.unlink(missing_ok=True)
        URL_FILE.unlink(missing_ok=True)
        PID_FILE.unlink(missing_ok=True)
        PORT_FILE.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
