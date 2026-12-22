"""飞牛音乐网关自动发现（3.8.7，移植 fnmusic-miot 2.3.21 的思路）。

旧实现把扫描写死在 `:5666`（跟随 301 到 5667）：用户改过飞牛网关端口的 NAS
永远扫不到（issue #9）。候选来源改为：
  1. 已配置的 fnmusic_base_url（host + port）
  2. 环境变量 FNMUSIC_GATEWAY_PORT / 配置里的端口
  3. `/proc/net/tcp` 与 `/proc/net/tcp6` 里所有 LISTEN 端口
探测判据：GET `/music/api/v1/initialization/state` 返回 200 且 JSON 里有
`code`（或 `initialized` 键），跟随 301/302 到 https（自签证书只放宽内网探测，
`verify=False` 仅用于本探测，不携带任何凭据）。
"""
from __future__ import annotations

import asyncio
import json
import os
import urllib.parse

DEFAULT_PORTS: tuple[int, ...] = (5666, 5667)
STATE_PATH = "/music/api/v1/initialization/state"
MAX_PORTS = 128
PROBE_TIMEOUT_S = 1.2
PROBE_CONCURRENCY = 24


def parse_listen_ports(text: str) -> list[int]:
    """解析 /proc/net/tcp{,6} 文本 → LISTEN 端口列表（去重保序）。

    行格式：`sl local_address rem_address st ...`；`st == 0A` 为 LISTEN；
    `local_address` 形如 `0100007F:1F40`（hex IP:hex port）。
    """
    out: list[int] = []
    for line in (text or "").splitlines()[1:]:
        parts = line.split()
        if len(parts) < 4:
            continue
        local, state = parts[1], parts[3]
        if state.upper() != "0A":
            continue
        _, _, port_hex = local.rpartition(":")
        try:
            port = int(port_hex, 16)
        except ValueError:
            continue
        if 0 < port < 65536 and port not in out:
            out.append(port)
    return out


def read_listen_ports(proc_root: str = "/proc") -> list[int]:
    """读取本机所有 LISTEN 端口（tcp + tcp6）；无权限/不存在返回空。"""
    out: list[int] = []
    for name in ("tcp", "tcp6"):
        path = os.path.join(proc_root, "net", name)
        try:
            with open(path, encoding="ascii", errors="ignore") as fh:
                for port in parse_listen_ports(fh.read()):
                    if port not in out:
                        out.append(port)
        except OSError:
            continue
    return out


def read_proc_net_dir(net_dir: str) -> list[int]:
    """读一个挂载进来的 /proc/net 目录（容器里看宿主端口用，见 FNMUSIC_HOST_PROC_NET）。"""
    out: list[int] = []
    for name in ("tcp", "tcp6"):
        path = os.path.join(net_dir, name)
        try:
            with open(path, encoding="ascii", errors="ignore") as fh:
                for port in parse_listen_ports(fh.read()):
                    if port not in out:
                        out.append(port)
        except OSError:
            continue
    return out


def candidate_urls(
    hosts,
    listen_ports,
    *,
    configured: str = "",
    extra_ports=(),
    default_ports=DEFAULT_PORTS,
) -> list[tuple[str, int]]:
    """生成候选 (host, port) 探测列表（保序去重）。

    顺序：已配置地址 → 环境/显式端口 → 默认 5666/5667 → 其余 LISTEN 端口。
    """
    out: list[tuple[str, int]] = []
    seen: set = set()

    def add(host: str, port: int) -> None:
        host = (host or "").strip()
        try:
            port = int(port)
        except (TypeError, ValueError):
            return
        if not host or any(ch.isspace() for ch in host) or "/" in host:
            return
        if not (0 < port < 65536):
            return
        key = (host, port)
        if key not in seen:
            seen.add(key)
            out.append(key)

    if configured:
        try:
            p = urllib.parse.urlparse(configured if "://" in configured else f"//{configured}")
            if p.hostname:
                add(p.hostname, p.port or (443 if p.scheme == "https" else 5666))
        except ValueError:
            pass
    norm_hosts = []
    for h in hosts or ():
        h = (h or "").strip()
        if h and h not in norm_hosts:
            norm_hosts.append(h)
    for port in list(extra_ports or ()):
        for host in norm_hosts:
            add(host, port)
    for port in default_ports:
        for host in norm_hosts:
            add(host, port)
    tail = [p for p in (listen_ports or ()) if p not in set(default_ports)]
    for port in tail[:MAX_PORTS]:
        for host in norm_hosts:
            add(host, port)
    return out


def _state_payload_ok(body) -> bool:
    if not isinstance(body, dict):
        return False
    return body.get("code") == 0 or "initialized" in body


async def probe_gateway(client, base_url: str, timeout: float = PROBE_TIMEOUT_S):
    """探测单一 gateway 地址；命中返回跟随重定向后的 origin（不带尾斜杠）。"""
    url = base_url.rstrip("/") + STATE_PATH
    try:
        r = await asyncio.wait_for(client.get(url), timeout=timeout)
        if r.status_code != 200:
            return None
        try:
            body = r.json()
        except (ValueError, json.JSONDecodeError):
            return None
        if not _state_payload_ok(body):
            return None
        final = urllib.parse.urlparse(str(getattr(r, "url", url)))
        if not final.scheme or not final.netloc:
            return None
        return f"{final.scheme}://{final.netloc}"
    except Exception:  # noqa: BLE001
        return None


async def discover_gateways(
    client,
    endpoints,
    *,
    timeout: float = PROBE_TIMEOUT_S,
    concurrency: int = PROBE_CONCURRENCY,
) -> list[str]:
    """并发探测所有候选 (host, port)，返回命中的最终 origin 列表（保序去重）。"""
    sem = asyncio.Semaphore(max(1, int(concurrency)))
    endpoints = list(endpoints)
    results = [None] * len(endpoints)

    async def one(i: int, host: str, port: int):
        async with sem:
            results[i] = await probe_gateway(client, f"http://{host}:{port}", timeout=timeout)

    await asyncio.gather(*(one(i, h, p) for i, (h, p) in enumerate(endpoints)),
                         return_exceptions=True)
    found: list[str] = []
    for origin in results:
        if origin and origin not in found:
            found.append(origin)
    return found
