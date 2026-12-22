"""飞牛网关端口自动发现（3.8.7，issue #9：改过端口的 NAS 扫不到）。

旧扫描写死 `:5666`（跟随 301 到 5667）；新实现按配置/环境/`/proc/net/tcp`
LISTEN 端口 × 主机并发探测 `initialization/state`，200+JSON+code 特征命中。
"""
import asyncio
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import gateway_discovery as gd  # noqa: E402

# 0x1622=5666（LISTEN） 0x1F40=8000（LISTEN） 0x1623=5667（非 LISTEN，不能收）
# 0x1F41=8001（st=06 TIME_WAIT，不能收）
SAMPLE = """  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode
   0: 00000000:1622 00000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 1
   1: 0100007F:1F40 00000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 2
   2: 0100007F:1623 0100007F:1F40 01 00000000:00000000 00:00000000 00000000     0        0 3
   3: 00000000:1F41 00000000:0000 06 00000000:00000000 00:00000000 00000000     0        0 4
"""


def test_parse_listen_ports():
    ports = gd.parse_listen_ports(SAMPLE)
    assert ports == [5666, 8000]
    assert 5667 not in ports and 8001 not in ports
    # 空内容 / 只有表头不炸
    assert gd.parse_listen_ports("") == []
    assert gd.parse_listen_ports("  sl local\n") == []


def test_read_listen_ports_merges_tcp_and_tcp6(tmp_path):
    net = tmp_path / "net"
    net.mkdir()
    (net / "tcp").write_text(SAMPLE, encoding="ascii")
    (net / "tcp6").write_text(
        "  sl  local_address rem_address   st\n"
        "   0: 00000000000000000000000000000000:1622 00000000000000000000000000000000:0000 0A ...\n"
        "   1: 00000000000000000000000000000000:2328 00000000000000000000000000000000:0000 0A ...\n",
        encoding="ascii",
    )
    ports = gd.read_listen_ports(str(tmp_path))
    assert ports[0] == 5666 and 8000 in ports and 9000 in ports  # 0x2328=9000
    # 不存在的 proc 目录不抛异常
    assert gd.read_listen_ports(str(tmp_path / "nope")) == []


def test_read_proc_net_dir_for_host_mount(tmp_path):
    (tmp_path / "tcp").write_text(SAMPLE, encoding="ascii")
    assert gd.read_proc_net_dir(str(tmp_path)) == [5666, 8000]
    assert gd.read_proc_net_dir(str(tmp_path / "missing")) == []


def test_candidate_urls_priorities_and_dedup():
    urls = gd.candidate_urls(
        ["10.0.0.2", "10.0.0.2", "127.0.0.1", ""],
        [8000, 5666],
        configured="https://10.0.0.2:5668",  # 已配置地址最优先
        extra_ports=[9999],                    # 环境/配置端口次之
    )
    assert urls[0] == ("10.0.0.2", 5668)
    assert urls.index(("10.0.0.2", 9999)) < urls.index(("10.0.0.2", 5666))
    # 默认 5666/5667 在其余 LISTEN 端口（8000）之前
    assert urls.index(("10.0.0.2", 5667)) <= urls.index(("10.0.0.2", 8000))
    assert len(urls) == len(set(urls))         # 去重
    assert ("", 5666) not in urls and all(h for h, _ in urls)


def test_candidate_urls_ignores_garbage():
    urls = gd.candidate_urls(["10.0.0.2"], ["bad", 0, 70000], configured="not a url", extra_ports=["x"])
    # 只剩默认端口
    assert ("10.0.0.2", 5666) in urls and ("10.0.0.2", 5667) in urls
    assert all(isinstance(p, int) and 0 < p < 65536 for _, p in urls)
    assert all(h == "10.0.0.2" for h, _ in urls)


class _Resp:
    def __init__(self, status, payload, url):
        self.status_code = status
        self._payload = payload
        self.url = url

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class _FakeClient:
    def __init__(self, mapping):
        self.mapping = mapping

    async def get(self, url):
        for prefix, (st, payload, final) in self.mapping.items():
            if url.startswith(prefix):
                return _Resp(st, payload, final)
        return _Resp(404, None, url)


def test_probe_gateway_accepts_code_or_initialized_only():
    mapping = {
        "http://10.0.0.2:5668/": (200, {"code": 0}, "https://10.0.0.2:5668/music/api/v1/initialization/state"),
        "http://10.0.0.2:5666/": (200, {"initialized": False}, "http://10.0.0.2:5666/music/api/v1/initialization/state"),
        "http://10.0.0.2:8000/": (200, {"foo": 1}, "http://10.0.0.2:8000/x"),  # 无特征，不能算
        "http://10.0.0.2:8001/": (500, {"code": 0}, "http://10.0.0.2:8001/x"),
    }
    cli = _FakeClient(mapping)

    async def run():
        return [
            await gd.probe_gateway(cli, "http://10.0.0.2:5668", timeout=0.5),
            await gd.probe_gateway(cli, "http://10.0.0.2:5666", timeout=0.5),
            await gd.probe_gateway(cli, "http://10.0.0.2:8000", timeout=0.5),
            await gd.probe_gateway(cli, "http://10.0.0.2:8001", timeout=0.5),
            await gd.probe_gateway(cli, "http://10.0.0.2:9999", timeout=0.5),
        ]

    got = asyncio.run(run())
    assert got == ["https://10.0.0.2:5668", "http://10.0.0.2:5666", None, None, None]


def test_discover_gateways_preserves_order_and_dedups():
    cli = _FakeClient({
        "http://a:1/": (200, {"code": 0}, "https://a:1/music/api/v1/initialization/state"),
        "http://b:2/": (200, {"code": 0}, "https://b:2/music/api/v1/initialization/state"),
        "http://c:3/": (200, {"code": 0}, "https://a:1/music/api/v1/initialization/state"),  # 同 origin 去重
    })

    async def run():
        return await gd.discover_gateways(cli, [("a", 1), ("b", 2), ("c", 3), ("d", 4)], timeout=0.5)

    assert asyncio.run(run()) == ["https://a:1", "https://b:2"]


def test_scan_fnmusic_uses_discovery_not_hardcoded_5666():
    app_py = (HERE / "app.py").read_text(encoding="utf-8")
    seg = app_py[app_py.index("async def scan_fnmusic("):app_py.index("async def wizard_fnmusic(")]
    assert "from gateway_discovery import" in seg
    assert "read_listen_ports()" in seg and "candidate_urls(" in seg
    assert "discover_gateways(" in seg
    # 不再写死唯一候选
    assert 'candidates = [f"http://{h}:5666"' not in seg
    assert "listen_ports" in seg
