"""302 直链失败自动回退 NAS 中转（3.8.7，fork gzywd 方案）。

`/direct` 默认 302 到 CDN；播放器跟了 302 却拿不到音频会在几秒内重复请求同一
id —— 第二次起自动改走 NAS 中转（musicdl `proxy=true` / 源站直链反代，保留
Range/206）。显式 `proxy=1` 也直接中转。
"""
import asyncio
import importlib.util
import types
from pathlib import Path

import pytest
from fastapi import HTTPException

HERE = Path(__file__).resolve().parent
_MOD = None


def _mod():
    global _MOD
    if _MOD is None:
        spec = importlib.util.spec_from_file_location("webui_app_direct_test", HERE / "app.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _MOD = mod
    return _MOD


@pytest.fixture(autouse=True)
def _clean_hits():
    m = _mod()
    m._DIRECT_HITS.clear()
    yield
    m._DIRECT_HITS.clear()


def test_first_request_is_302_then_fallback_within_window(monkeypatch):
    m = _mod()
    clock = {"t": 1000.0}
    monkeypatch.setattr(m, "time", types.SimpleNamespace(time=lambda: clock["t"]))
    # 首次：不中转（走 302）
    assert m._direct_should_fallback("kuwo:123", False) is False
    # 1 秒后同 id 又来（客户端跟 302 没拿到音频）→ 自动回退中转
    clock["t"] = 1001.0
    assert m._direct_should_fallback("kuwo:123", False) is True
    # 其它 id 不受影响
    assert m._direct_should_fallback("kuwo:456", False) is False
    # 窗口（8s）过后重新给 302 机会
    clock["t"] = 1030.0
    assert m._direct_should_fallback("kuwo:123", False) is False


def test_explicit_proxy_always_relays(monkeypatch):
    m = _mod()
    assert m._direct_should_fallback("netease:1", True) is True
    assert m._direct_should_fallback("netease:1", True) is True


def test_direct_resolve_url_musicdl_302():
    m = _mod()

    class _Resp:
        status_code = 302
        headers = {"location": "http://cdn.example/a.flac?sign=1"}

        def json(self):
            return {}

    class _Cli:
        def __init__(self):
            self.calls = []

        async def get(self, url, **kw):
            self.calls.append((url, kw))
            return _Resp()

    cli = _Cli()
    url = asyncio.run(m._direct_resolve_url(cli, "kuwo", "kuwo:123", "123", "mp3"))
    assert url == "http://cdn.example/a.flac?sign=1"
    assert cli.calls[0][1]["follow_redirects"] is False


def test_direct_resolve_url_musicdl_error_raises_502():
    m = _mod()

    class _Resp:
        status_code = 502
        headers = {}

        def json(self):
            return {"detail": "no playable url"}

    class _Cli:
        async def get(self, url, **kw):
            return _Resp()

    with pytest.raises(HTTPException) as ei:
        asyncio.run(m._direct_resolve_url(_Cli(), "kuwo", "kuwo:1", "1", ""))
    assert ei.value.status_code == 502


def test_direct_resolve_url_netease_and_lx():
    m = _mod()

    class _Resp:
        status_code = 200
        headers = {}
        content = b"{}"

        def json(self):
            return {"data": {"url": "http://cdn.example/x.mp3"}}

    class _Cli:
        def __init__(self):
            self.urls = []

        async def get(self, url, **kw):
            self.urls.append(url)
            return _Resp()

    cli = _Cli()
    assert asyncio.run(m._direct_resolve_url(cli, "netease", "netease:9", "9", "")) == "http://cdn.example/x.mp3"
    assert asyncio.run(m._direct_resolve_url(cli, "lx", "lx:kg:abc", "kg:abc", "")) == "http://cdn.example/x.mp3"
    assert cli.urls[0].endswith("/api/v1/song/9/url")
    assert cli.urls[1].endswith("/api/v1/track/url")


def test_direct_route_accepts_proxy_and_relay_uses_proxy_stream():
    src = (HERE / "app.py").read_text(encoding="utf-8")
    assert 'async def direct(request: Request, id: str = Query(..., min_length=1),\n                 token: str = "", quality: str = "", proxy: int = 0):' in src
    assert 'if _direct_should_fallback(sid, bool(proxy)):' in src
    relay = src[src.index("async def _direct_relay("):src.index('@app.get("/direct")')]
    # musicdl 走 proxy=true 字节流；直链类型反代
    assert 'params = {"id": sid, "proxy": "true"}' in relay
    assert 'headers = {"Range": rng}' in relay
    # StreamingResponse 保留 Range/206 语义
    rs = src[src.index("def _relay_stream("):src.index("async def _direct_relay(")]
    assert "StreamingResponse(" in rs and "Content-Range" in rs and "upstream.status_code" in rs
    # 源站错误不吞
    assert "源站返回" in relay and "中转取流失败" in relay
