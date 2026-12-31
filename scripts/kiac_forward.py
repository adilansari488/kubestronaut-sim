"""Publish owned service addresses and forward local exam ports."""
import os
import socket
import tempfile
import threading

from kiac_resources import CONTROL, STATE_DIR, inventory, owned_clusters, owned_service

SHARED_DIR = STATE_DIR / "shared"
PROXY_SLOTS = threading.BoundedSemaphore(64)


def address(item, network="default"):
    for interface in item.get("status", {}).get("networks", []):
        if interface["network"] == network:
            return interface["ipv4Address"].split("/")[0]
    return ""


def update_shared_hosts(items):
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

    def forward(client):
        try:
            handle(client)
        finally:
            client.close()
            PROXY_SLOTS.release()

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
        client.settimeout(300)
        upstream.settimeout(300)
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
            if not PROXY_SLOTS.acquire(blocking=False):
                conn.close()
                continue
            threading.Thread(target=forward, args=(conn,), daemon=True).start()

    threading.Thread(target=accept_loop, daemon=True).start()
    return srv


def update_ssh_forwards(items):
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

    aux_ports = {"sched": 2211, "cni": 2212, "upgrade": 2213, "etcd": 2214, "join": 2215}
    for aux, port in aux_ports.items():
        for node in clusters.get(f"aux-{aux}", []):
            ip = address(items[node])
            if ip and node.endswith("-control-plane"):
                lines.append(f"{port} {ip} 22 {node} aux-{aux}-control-plane")
            elif ip and node == "kiac-aux-join-worker-1":
                lines.append(f"2216 {ip} 22 {node} aux-join-worker")

    SHARED_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=SHARED_DIR, delete=False) as tmp:
        tmp.write("\n".join(lines) + ("\n" if lines else ""))
    os.replace(tmp.name, SHARED_DIR / "ssh-forwards")


def start_proxies():
    bind = os.environ.get("SIM_BIND", "127.0.0.1")
    ports = [(int(os.environ.get("SIM_PORT", "8080")), "sim-facilitator", 8080)]
    for listen, target in [(8081, 80), (8443, 443), (30080, 30080),
                           (30081, 30081), (30082, 30082)]:
        ports.append((listen, "kiac-sim-control-plane", target))
    return [start_tcp_proxy(bind, *entry) for entry in ports]
