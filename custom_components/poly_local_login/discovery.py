"""在局域网里找保利网关。

网关是 MQTT 服务（默认 24313），扫描本机所在的 /24 网段即可；
扫不到就退回让用户手填地址。
"""

from __future__ import annotations

import logging
import socket
import threading
from concurrent.futures import ThreadPoolExecutor

_LOGGER = logging.getLogger(__name__)

GATEWAY_PORT = 24313


def _local_ipv4_list() -> list[str]:
    """本机所有 IPv4 地址（含容器网段，扫不到也无所谓）。"""
    found: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.add(info[4][0])
    except OSError:
        pass
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("223.5.5.5", 80))
        found.add(sock.getsockname()[0])
        sock.close()
    except OSError:
        pass
    return sorted(
        ip
        for ip in found
        if not ip.startswith(("127.", "0.", "169.254."))
    )


def _candidates(extra_ips: list[str] | None = None) -> list[str]:
    hosts: set[str] = set()
    sources = _local_ipv4_list() + list(extra_ips or [])
    for ip in sources:
        parts = ip.split(".")
        if len(parts) != 4 or ip.startswith(("127.", "0.", "169.254.")):
            continue
        prefix = ".".join(parts[:3])
        hosts.update(f"{prefix}.{i}" for i in range(1, 255))
    return sorted(hosts)


def _probe(ip: str, port: int, timeout: float, out: list[str], lock: threading.Lock) -> None:
    sock = socket.socket()
    sock.settimeout(timeout)
    try:
        if sock.connect_ex((ip, port)) == 0:
            with lock:
                out.append(ip)
    except OSError:
        pass
    finally:
        sock.close()


def scan_gateways(
    extra_ips: list[str] | None = None,
    port: int = GATEWAY_PORT,
    timeout: float = 0.35,
) -> list[str]:
    """返回开着网关端口的 IP 列表。阻塞调用，放到 executor 里跑。"""
    hosts = _candidates(extra_ips)
    if not hosts:
        return []
    _LOGGER.debug("开始扫描 %d 个地址的 %d 端口", len(hosts), port)
    found: list[str] = []
    lock = threading.Lock()
    with ThreadPoolExecutor(max_workers=200) as pool:
        for ip in hosts:
            pool.submit(_probe, ip, port, timeout, found, lock)
    return sorted(found)
