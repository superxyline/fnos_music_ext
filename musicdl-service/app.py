"""musicdl HTTP 服务：把 musicdl 库包装成共享音源 API.

统一曲目 ID 契约: "<source>:<identifier>"，例如 "kuwo:228908"。
两个消费方（fnmusic-ext 代理、music-box）都以该 ID 串通信。
"""
import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FuturesTimeoutError
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import httpx
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse

logger = logging.getLogger("musicdl_service")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logging.getLogger("musicdl").setLevel(logging.ERROR)

try:
    from curl_cffi import requests as curl_requests
    HAS_CURL_CFFI = True
except ImportError:
    curl_requests = None
    HAS_CURL_CFFI = False
    logger.warning("curl_cffi not installed, falling back to standard httpx client")

from musicdl import musicdl  # noqa: E402
from hardening import AdaptiveTimeout, SearchCache, SourceBreaker, SingleFlight, SourceBulkhead, SourceBusy, SearchProgress  # noqa: E402

# 复用仓库根（容器内 /srv）的 proxy.env_merge 解析 .env；独立运行无仓库结构时退回纯环境变量
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    from proxy.env_merge import parse_env_file  # noqa: E402
except ImportError:
    parse_env_file = None


def _startup_sources() -> "tuple[list[str], str]":
    """解析 MUSICDL_SOURCES 白名单：.env > 进程环境变量 > 内置默认。

    WebUI 保存只写 bind mount 的 /repo/.env 再 supervisorctl restart；restart 继承的
    是容器启动时刻的 supervisord 环境，新白名单只可能出现在 .env 里，所以 .env
    必须优先于（可能陈旧的）环境变量。
    """
    raw = ""
    origin = ""
    if parse_env_file is not None:
        env_path = Path(os.environ.get("FNMUSIC_ENV_FILE", "/repo/.env"))
        try:
            kv, _ = parse_env_file(env_path)
            raw = (dict(kv).get("MUSICDL_SOURCES") or "").strip()
        except Exception:
            raw = ""
        if raw:
            origin = f"env file {env_path}"
    if not raw:
        raw = os.environ.get("MUSICDL_SOURCES", "").strip()
        if raw:
            origin = "process env"
    if not raw:
        raw = "KuwoMusicClient,MiguMusicClient"
        origin = "builtin default"
    sources = [s.strip() for s in raw.split(",") if s.strip()]
    return sources, origin


_CONF_SOURCES, _SOURCES_ORIGIN = _startup_sources()

CONF = {
    "sources": _CONF_SOURCES,
    "search_timeout": float(os.environ.get("MUSICDL_SEARCH_TIMEOUT", "12")),
    "limit_per_source": int(os.environ.get("MUSICDL_LIMIT_PER_SOURCE", "10")),
    "url_ttl": int(os.environ.get("MUSICDL_URL_TTL", "1800")),
    "cache_max": int(os.environ.get("MUSICDL_CACHE_MAX", "3000")),
    "work_dir": os.environ.get("MUSICDL_WORK_DIR", "/tmp/musicdl_outputs"),
    "search_cache_ttl": int(os.environ.get("MUSICDL_SEARCH_CACHE_TTL", "300")),
    "search_cache_max": int(os.environ.get("MUSICDL_SEARCH_CACHE_MAX", "200")),
    "breaker_threshold": int(os.environ.get("MUSICDL_BREAKER_THRESHOLD", "4")),
    "breaker_cooldown": int(os.environ.get("MUSICDL_BREAKER_COOLDOWN", "120")),
    # Network inactivity timeout is separate from the async response deadline.
    "request_timeout": max(0.1, float(os.environ.get("MUSICDL_REQUEST_TIMEOUT", "5"))),
    "neg_cache_ttl": int(os.environ.get("MUSICDL_NEG_TTL", "30")),
    # 自适应熔断/降级
    "slow_degrade_s": float(os.environ.get("MUSICDL_SLOW_DEGRADE_S", "8")),
    # 一页 10 首的上游搜索大约要 4 秒，再留出探活。压到 3 秒时搜索函数还没返回，
    # 进度里一首都没有，界面就是 0 条，并且会把下一次超时继续压在地板上。
    "adaptive_min_timeout": float(os.environ.get("MUSICDL_ADAPTIVE_MIN_TIMEOUT", "8")),
    "search_page_cap": max(1, int(os.environ.get("MUSICDL_SEARCH_PAGE_CAP", "10"))),
    "probe_timeout": max(0.2, float(os.environ.get("MUSICDL_PROBE_TIMEOUT", "2"))),
    "fast_return_items": int(os.environ.get("MUSICDL_FAST_RETURN_ITEMS", "12")),
    "slow_grace_s": float(os.environ.get("MUSICDL_SLOW_GRACE_S", "2")),
}

SEARCH_CACHE = SearchCache(
    ttl=CONF["search_cache_ttl"],
    max_entries=CONF["search_cache_max"],
)
SOURCE_BREAKER = SourceBreaker(
    failure_threshold=CONF["breaker_threshold"],
    cooldown=CONF["breaker_cooldown"],
    slow_threshold_s=CONF["slow_degrade_s"],
)
ADAPTIVE = AdaptiveTimeout(
    base_timeout=CONF["search_timeout"],
    min_timeout=CONF["adaptive_min_timeout"],
    slow_latency=CONF["slow_degrade_s"],
)
SINGLE_FLIGHT = SingleFlight()

# id -> {"item": {...}, "keyword": str, "download_headers": dict, "lyric": str, "ts": float}
_SONG_CACHE: dict = {}
_CACHE_LOCK = threading.Lock()
_STATS = {"searches": 0, "errors": 0}


def _source_short(client_name: str) -> str:
    return (client_name or "").replace("MusicClient", "").lower()


_LOSSLESS_EXTS = {"flac", "ape", "wav", "aiff"}


def _quality_tier(item: dict) -> int:
    """音质分档（小值优先）：0=无损，1=有损高码率，2=低码率。

    ext 直判无损；有大小和时长按估码率 256kbps 分界；缺失（如 B 站 DASH
    m4a 不给大小）按有损高码率档处理。只用于搜索结果排序，不代表播放时
    实际档位（无损坏流降级发生在 /stream）。"""
    ext = str(item.get("ext") or "").strip().lower()
    if ext in _LOSSLESS_EXTS:
        return 0
    size = int(item.get("file_size") or 0)
    dur = int(item.get("duration_s") or 0)
    if size > 0 and dur > 0:
        return 1 if size * 8 / dur >= 256_000 else 2
    return 1


# 各音源"能给出的最好音质"（与 _quality_tier 同标度）：能出无损=0，只有
# 有损=1；未收录的源默认按能出无损对待。fast-return 门槛用：快源抢跑
# （如 bilibili 只有 m4a 有损）不得截断可能给出更高音质的源（kuwo/migu）。
_SOURCE_CAP_TIER = {
    "kuwo": 0,
    "migu": 0,
    "bilibili": 1,
}


def _source_cap_tier(source_full: str) -> int:
    return _SOURCE_CAP_TIER.get(_source_short(source_full), 0)


def _source_mapping() -> dict:
    """Resolve names without guessing capitalization (HTQYY/FiveSing/MyFreeMP3)."""
    names = set(CONF["sources"])
    try:
        from musicdl.modules.sources import MusicClientBuilder
        names.update(MusicClientBuilder.REGISTERED_MODULES)
    except ImportError:
        names.update(getattr(musicdl, "SUPPORTED_MUSIC_SOURCES", []) or [])
    return {alias: name for name in sorted(names)
            for alias in (name.casefold(), _source_short(name).casefold())}


def _normalize_startup_sources(raw: list, registered: set | None = None) -> list:
    """MUSICDL_SOURCES 白名单启动归一：短名/别名 → 注册全名，未知项告警丢弃。

    库层 musicdl.MusicClient 只认全名；短名必须在服务入口解析。
    只对照注册表解析（不把白名单自身当别名），打错的平台名才会被丢弃。"""
    if registered is None:
        try:
            from musicdl.modules.sources import MusicClientBuilder
            registered = set(MusicClientBuilder.REGISTERED_MODULES)
        except ImportError:
            registered = set(getattr(musicdl, "SUPPORTED_MUSIC_SOURCES", []) or [])
    alias = {a: n for n in sorted(registered)
             for a in (n.casefold(), _source_short(n).casefold())}
    out: list = []
    for name in raw:
        resolved = alias.get(name.strip().casefold())
        if resolved is None:
            logger.warning("MUSICDL_SOURCES 忽略未知平台 %r（可用平台见 /sources）", name)
            continue
        if resolved not in out:
            out.append(resolved)
    return out or ["KuwoMusicClient", "MiguMusicClient"]


CONF["sources"] = _normalize_startup_sources(CONF["sources"])

SOURCE_NAMES = _source_mapping()
SOURCE_WORKERS = SourceBulkhead(SOURCE_NAMES.values())
# 直链探活共享池：探测跑在 worker 线程之外，单个源不会因为串行 HEAD
# 占住自己的单线程舱壁 N×probe_timeout 秒。生命周期跟随进程（不随
# lifespan 关闭），解释器退出时由 concurrent.futures 的 atexit 钩子回收。
_PROBE_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="probe")


def _source_client(name: str) -> str:
    client = SOURCE_NAMES.get(name.strip().casefold())
    if client is None:
        raise HTTPException(400, f"unknown music source {name!r}; see /sources")
    return client


def _cache_put(item: dict, keyword: str, download_headers: dict, lyric: str):
    with _CACHE_LOCK:
        if len(_SONG_CACHE) >= CONF["cache_max"]:
            # 淘汰最旧的一半
            for k in sorted(_SONG_CACHE, key=lambda k: _SONG_CACHE[k]["ts"])[: len(_SONG_CACHE) // 2]:
                _SONG_CACHE.pop(k, None)
        _SONG_CACHE[item["id"]] = {
            "item": item,
            "keyword": keyword,
            "download_headers": download_headers or {},
            "lyric": lyric or "",
            "ts": time.time(),
        }


def _cache_get(song_id: str):
    with _CACHE_LOCK:
        return _SONG_CACHE.get(song_id)


# === B 站音源（自研，2026-10-11）=============================================
# B 站有大量免费歌曲 MV/投稿，DASH 流音轨（m4a AAC 64k/132k/192k，未登录即
# 可取 192k）抓出来即可当音源。musicdl 库自带的 BilibiliMusicClient 已失效
# （实测静默 0 条），改用 bili_source.py 自研接入（官方 web API，实测无需
# cookie/签名），对上层保持同一契约：搜索产出 duck-typing SongInfo（直链
# 搜索期即解析好，几小时有效，过期走既有 refresh 重搜重解析），播放/收藏/
# 边听边存全链路自动继承。标题清洗（bili_source.parse_title）产出正经歌名
# +歌手——飞牛官方刮削按"歌名+歌手"匹配，视频标题原样落库即废。

_BILI_SOURCE = "BilibiliMusicClient"


def _bili_search_songs(keyword: str, limit: int) -> list:
    import bili_source
    return bili_source.search_songs(keyword, limit)


def _search_one_source(source: str, keyword: str, limit: int) -> list:
    """单个源搜索（工作线程内执行，阻塞）。"""
    if source == _BILI_SOURCE:
        # B 站自研分支：绕过 musicdl 库（其自带 B 站源已失效），见上方区段注释
        return _bili_search_songs(keyword, min(max(int(limit or 1), 1), int(CONF["search_page_cap"])))
    client = musicdl.MusicClient(
        music_sources=[source],
        init_music_clients_cfg={
            source: {
                # 库按这个数量翻页，并且每首都会先解析直链。30 条限额会变成 6 页，
                # 整次 search() 返回前一首都交不出来。封顶一页，够首屏，也放得进超时。
                "search_size_per_source": min(max(int(limit or 1), 1), int(CONF["search_page_cap"])),
                "work_dir": CONF["work_dir"],
                "max_retries": 1,
            },
        },
        clients_threadings={source: 1},
        requests_overrides={source: {"timeout": CONF["request_timeout"]}},
    )
    result = client.search(keyword=keyword)
    return list(result.values())[0] if result else []


def _normalize(song, keyword: str) -> dict:
    src = _source_short(getattr(song, "source", "") or "")
    sid = str(getattr(song, "identifier", "") or "")
    return {
        "id": f"{src}:{sid}",
        "source": src,
        "title": getattr(song, "song_name", "") or "",
        "artist": getattr(song, "singers", "") or "",
        "album": getattr(song, "album", "") or "",
        "duration_s": getattr(song, "duration_s", 0) or 0,
        "ext": getattr(song, "ext", "") or "mp3",
        "file_size": getattr(song, "file_size_bytes", 0) or 0,
        "cover_url": getattr(song, "cover_url", "") or "",
        # qq 曲目的专辑封面主键：封面兜底链用 albummid 直构 gtimg 图床 URL
        "albummid": str(getattr(song, "albummid", "") or getattr(song, "album_mid", "") or ""),
        "download_url": getattr(song, "download_url", "") or "",
    }


TRIAL_MARKERS = (
    "(试听)",
    "（试听）",
    "试听片段",
    "片段试听",
    "试听版",
    "[试听]",
    "【试听】",
    "- 试听",
    " - 试听",
)


def _is_candidate_playable(song, item: dict) -> bool:
    """初筛：检查 identifier、标题试听标记、download_url 存在且非错误页。"""
    sid = item.get("id") or ""
    if not sid or sid.endswith(":"):
        return False
    title = str(item.get("title") or "")
    if not title:
        return False
    if any(marker in title for marker in TRIAL_MARKERS):
        return False
    url = str(item.get("download_url") or "").strip()
    if not url or not url.startswith(("http://", "https://")):
        return False
    if "404/error.html" in url or "error.html" in url:
        return False
    return True


def _probe_playable_sync(url: str, headers: dict) -> bool:
    """探测直链是否有效且真实可播放（过滤无效/试听/404直链/HTML错误页）。"""
    if not url or not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return False
    if "404/error.html" in url or "error.html" in url:
        return False
    hdrs = dict(headers or {})
    if HAS_CURL_CFFI:
        try:
            r = curl_requests.head(
                url,
                headers=hdrs,
                impersonate="chrome",
                allow_redirects=True,
                timeout=CONF["probe_timeout"],
            )
            if r.status_code == 405:
                hdrs["Range"] = "bytes=0-1"
                r = curl_requests.get(
                    url,
                    headers=hdrs,
                    impersonate="chrome",
                    allow_redirects=True,
                    stream=True,
                    timeout=CONF["probe_timeout"],
                )
            if r.status_code in (200, 206):
                ct = (r.headers.get("content-type") or "").lower()
                if "text/html" in ct:
                    return False
                return True
            return False
        except Exception:
            return False
    else:
        try:
            with httpx.Client(follow_redirects=True, timeout=CONF["probe_timeout"]) as cx:
                r = cx.head(url, headers=hdrs)
                if r.status_code == 405:
                    hdrs["Range"] = "bytes=0-1"
                    r = cx.get(url, headers=hdrs)
                if r.status_code in (200, 206):
                    ct = (r.headers.get("content-type") or "").lower()
                    if "text/html" in ct:
                        return False
                    return True
                return False
        except Exception:
            return False


_head_probe_sync = _probe_playable_sync


def _search_playable(source: str, keyword: str, fetch_size: int, limit: int,
                     song_id: str | None = None, deadline: float | None = None,
                     progress: SearchProgress | None = None) -> list:
    """Keep search and bounded probes inside the same source admission slot.

    Return metadata only; a timed-out worker must not update shared caches.
    Probes fan out on the shared pool; each confirmed entry is handed to
    `progress` immediately (same handoff timing as the old serial loop), and
    the return value keeps library order.
    """
    songs = _search_one_source(source, keyword, fetch_size)
    candidates = []
    for song in songs[:fetch_size]:
        if not song:
            continue
        item = _normalize(song, keyword)
        if song_id is not None and item["id"] != song_id:
            continue
        if not _is_candidate_playable(song, item):
            continue
        headers = getattr(song, "default_download_headers", {}) or {}
        lyric = str(getattr(song, "lyric", "") or "")
        candidates.append((item, headers, lyric))
    if not candidates:
        return []
    if (progress is not None and progress.stopped()) or (
            deadline is not None and time.monotonic() >= deadline):
        if progress is not None:
            progress.partial = True
        return []

    valid = set()
    completed = set()
    futures = {}
    for idx, (item, headers, _) in enumerate(candidates):
        futures[_PROBE_POOL.submit(_probe_playable_sync, item["download_url"], headers)] = idx
    try:
        wait_budget = None if deadline is None else max(0.1, deadline - time.monotonic())
        for fut in as_completed(futures, timeout=wait_budget):
            idx = futures[fut]
            completed.add(idx)
            if fut.result():
                valid.add(idx)
                if progress is not None:
                    progress.append(candidates[idx])
            if len(valid) >= limit:
                # 第 limit 个有效项（库序）之前的候选全部出结果才停：
                # 并发完成顺序随机（8 线程同时醒），直接 break 会让库序靠后的
                # 有效项挤掉前面的，返回顺序不再稳定。
                cutoff = sorted(valid)[limit - 1]
                if all(i in completed for i in range(cutoff + 1)):
                    break
    except FuturesTimeoutError:
        if progress is not None:
            progress.partial = True
    finally:
        for fut in futures:
            fut.cancel()

    # valid 可能超出 limit（cutoff 判定前又完成了更靠后的有效项）：按库序取前 limit 个
    return [entry for idx, entry in enumerate(candidates) if idx in valid][:max(1, limit)]


async def _refresh_by_keyword(song_id: str) -> dict | None:
    """URL 过期或下载失败后按缓存的关键词重搜一次，找回同 ID 的曲目。"""
    entry = _cache_get(song_id)
    if not entry or not entry.get("keyword"):
        return None
    try:
        src_client = _source_client(entry["item"].get("source", ""))
        limit = max(CONF["limit_per_source"], 10)
        timeout = ADAPTIVE.timeout_for(src_client)
        entries = await SOURCE_WORKERS.run(
            src_client, _search_playable, src_client, entry["keyword"], limit, 1, song_id,
            time.monotonic() + timeout, timeout=timeout,
        )
    except Exception as exc:
        logger.warning("Refresh failed for %s: %s", song_id, exc)
        return None
    for item, headers, lyric in entries:
        _cache_put(item, entry["keyword"], headers, lyric)
        return _cache_get(song_id)
    return None


# --- 损坏流防护（2026-09-29 实测）-----------------------------------------
# kuwo 官方 CDN 的无损档开始交付不可解码字节（文件头仍是合法 fLaC、大小与
# Content-Length 一致，musicdl 库只验 URL/扩展名发现不了），代理侧会把这种
# 流原样落进曲库，官方转码器编到坏点即报"transcoding error"。取流前对无损
# 档做头部解码探针：坏流自动降级到 kuwo 官方 convert_url2 的 mp3 档（实测
# 干净、无需登录）；上层也可以用 quality=mp3 主动要求有损档。
_PROBE_EXTS = {"flac", "wav", "ape", "m4a", "alac", "ogg", "opus"}
_PROBE_BYTES = 3 * 1024 * 1024
_PROBE_MIN_DECODED_S = 1.0
_PROBE_CACHE: dict[str, tuple[float, bool]] = {}
_PROBE_CACHE_LOCK = threading.Lock()
_PROBE_TTL = int(os.environ.get("MUSICDL_PROBE_TTL", "600"))


def _decode_probe_ok(path: str) -> bool:
    """ffmpeg 解码探针样本文件，以实际解出的时长判断好坏。

    截断的完好样本也能解出数十秒（探针只取头部字节）；从头就坏的样本
    time≈0。报错文本不可用作判据——截断与损坏的报错完全相同。
    """
    try:
        r = subprocess.run(
            ["ffmpeg", "-nostdin", "-hide_banner", "-i", path, "-f", "null", "-"],
            capture_output=True, text=True, timeout=120,
        )
        times = re.findall(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr or "")
        if not times:
            return False
        h, mnt, s = times[-1]
        return int(h) * 3600 + int(mnt) * 60 + float(s) >= _PROBE_MIN_DECODED_S
    except Exception:
        return False


def _head_probe_sync(url: str, headers: dict) -> bool:
    probe_headers = {k: v for k, v in headers.items() if k.lower() != "range"}
    probe_headers["Range"] = f"bytes=0-{_PROBE_BYTES - 1}"
    tmp_path = ""
    try:
        if HAS_CURL_CFFI:
            resp = curl_requests.get(url, headers=probe_headers, impersonate="chrome",
                                     stream=True, timeout=(10, 60))
        else:
            client = httpx.Client(follow_redirects=True, timeout=30)
            resp = client.build_request("GET", url, headers=probe_headers)
            resp = client.send(resp, stream=True)
        buf = b""
        for chunk in resp.iter_content(256 * 1024):
            buf += chunk
            if len(buf) >= _PROBE_BYTES:
                break
        if hasattr(resp, "close"):
            resp.close()
        if not buf:
            return False
        import tempfile
        with tempfile.NamedTemporaryFile(suffix=".probe", delete=False) as f:
            f.write(buf)
            tmp_path = f.name
        return _decode_probe_ok(tmp_path)
    except Exception:
        return False
    finally:
        if tmp_path:
            with suppress(Exception):
                os.unlink(tmp_path)


async def _head_probe(url: str, headers: dict, song_id: str) -> bool:
    with _PROBE_CACHE_LOCK:
        cached = _PROBE_CACHE.get(song_id)
    if cached and (time.time() - cached[0]) < _PROBE_TTL:
        return cached[1]
    ok = await asyncio.to_thread(_head_probe_sync, url, headers)
    with _PROBE_CACHE_LOCK:
        _PROBE_CACHE[song_id] = (time.time(), ok)
    if not ok:
        logger.warning("stream head probe FAILED for %s (%s) — likely corrupt upstream bytes", song_id, url[:120])
    return ok


# --- 搜索后预热坏流探针（2026-12-13）-----------------------------------------
# 首次点击在线无损歌要等 3MB 解码探针（酷我 CDN 实测 6.1 秒），正好卡在代理
# 单次取流预算上，表现是「点了没反应、被跳下一首、再点一次才能播」。搜索引擎
# 返回后对最可能被点的前几条后台预热探针，结果进 _PROBE_CACHE（TTL 600s），
# 点击时命中缓存即可毫秒级起流。只预热无损档，条数与并发可调，失败静默。
_WARM_PROBE_ITEMS = max(0, int(os.environ.get("MUSICDL_WARM_PROBE_ITEMS", "3")))
_WARM_PROBE_CONCURRENCY = max(1, int(os.environ.get("MUSICDL_WARM_PROBE_CONCURRENCY", "2")))
_WARM_PROBE_THROTTLE_S = max(0, int(os.environ.get("MUSICDL_WARM_PROBE_THROTTLE", "60")))
_WARM_TASKS: "set[asyncio.Task]" = set()
_WARM_SEEN: "dict[str, float]" = {}
_WARM_SEM: "asyncio.Semaphore | None" = None


def _warm_sem() -> asyncio.Semaphore:
    global _WARM_SEM
    if _WARM_SEM is None:
        _WARM_SEM = asyncio.Semaphore(_WARM_PROBE_CONCURRENCY)
    return _WARM_SEM


def _probe_needed(item: dict) -> bool:
    """与 /stream 的 _maybe_downgrade 同口径：只有会触发探针的条目才值得预热。"""
    ext = str(item.get("ext") or "").lower()
    src = str(item.get("source") or "").lower()
    return bool(item.get("id") and item.get("download_url")) and ext in _PROBE_EXTS and src != "bilibili"


def _schedule_probe_warmup(keyword: str, items: list) -> None:
    """注册后台预热；绝不阻塞搜索结果返回，也绝不因预热失败影响搜索。"""
    if not items or _WARM_PROBE_ITEMS <= 0:
        return
    now = time.time()
    if len(_WARM_SEEN) > 500:
        for key, ts in list(_WARM_SEEN.items()):
            if now - ts >= _WARM_PROBE_THROTTLE_S:
                _WARM_SEEN.pop(key, None)
    last = _WARM_SEEN.get(keyword)
    if last is not None and now - last < _WARM_PROBE_THROTTLE_S:
        return
    targets: list[str] = []
    for item in items:
        if len(targets) >= _WARM_PROBE_ITEMS:
            break
        if not _probe_needed(item):
            continue
        song_id = str(item.get("id"))
        with _PROBE_CACHE_LOCK:
            hit = _PROBE_CACHE.get(song_id)
        if hit is not None and (now - hit[0]) < _PROBE_TTL:
            continue
        targets.append(song_id)
    if not targets:
        return
    _WARM_SEEN[keyword] = now
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:  # 无运行中的事件循环（退出/测试环境）
        return
    task = loop.create_task(_warm_probe_targets(targets))
    _WARM_TASKS.add(task)
    task.add_done_callback(_WARM_TASKS.discard)


async def _warm_probe_targets(song_ids: "list[str]") -> None:
    sem = _warm_sem()

    async def one(song_id: str) -> None:
        entry = _cache_get(song_id)
        if entry is None:
            return
        item = entry.get("item") or {}
        url = item.get("download_url")
        if not url:
            return
        headers = dict(entry.get("download_headers") or {})
        async with sem:
            ok = await _head_probe(str(url), headers, song_id)
        logger.info("warm probe %s for %s", "ok" if ok else "FAILED", song_id)

    await asyncio.gather(*(one(sid) for sid in song_ids), return_exceptions=True)


def _kuwo_force_mp3_url_sync(song_id: str) -> "tuple[str, dict] | None":
    """kuwo 官方 convert_url2 直取 320k mp3 档（无需登录，实测干净）。"""
    try:
        from musicdl.modules.sources.kuwo import KuwoMusicClientUtils
    except Exception:
        return None
    rid = song_id.split(":", 1)[1] if ":" in song_id else song_id
    query = (f"user=0&corp=kuwo&source=kwplayer_ar_5.1.0.0_B_jiakong_vh.apk"
             f"&p2p=1&type=convert_url2&sig=0&format=mp3&rid={rid}")
    try:
        enc = KuwoMusicClientUtils.encryptquery(query)
        if HAS_CURL_CFFI:
            resp = curl_requests.get(f"http://mobi.kuwo.cn/mobi.s?f=kuwo&q={enc}",
                                     headers={"User-Agent": "okhttp/3.10.0"}, timeout=10)
        else:
            with httpx.Client(timeout=10) as client:
                resp = client.get(f"http://mobi.kuwo.cn/mobi.s?f=kuwo&q={enc}",
                                  headers={"User-Agent": "okhttp/3.10.0"})
        m = re.search(r'http[^\s$\"]+', resp.text or "")
        if not m:
            return None
        return m.group(0), {"User-Agent": "okhttp/3.10.0"}
    except Exception as e:
        logger.warning("kuwo force-mp3 resolve failed for %s: %s", song_id, type(e).__name__)
        return None


async def _maybe_downgrade(id: str, entry: dict, url: str, quality: str,
                           range_header: "str | None") -> "tuple[str, dict]":
    """无损档坏流探测与 mp3 降级；返回最终 (url, 源站请求头)。"""
    ext = str(entry["item"].get("ext") or "").lower()
    src = str(entry["item"].get("source") or "").lower()
    want_mp3 = str(quality or "").strip().lower() == "mp3"
    # B 站音轨是官方转码的标准 AAC，无"损坏无损流"问题，跳过 3MB 解码探针
    if not want_mp3 and ext in _PROBE_EXTS and src != "bilibili":
        probe_headers = dict(entry.get("download_headers") or {})
        if not await _head_probe(url, probe_headers, id):
            logger.warning("lossless stream corrupt for %s (ext=%s), downgrading to mp3", id, ext)
            want_mp3 = True
    if not want_mp3:
        src_headers = dict(entry.get("download_headers") or {})
    else:
        forced = None
        if str(id).startswith("kuwo:"):
            forced = await asyncio.to_thread(_kuwo_force_mp3_url_sync, id)
            if forced:
                logger.warning("stream for %s downgraded to official mp3 tier", id)
        if forced:
            url, base_headers = forced
        else:
            base_headers = dict(entry.get("download_headers") or {})
        src_headers = base_headers
    if range_header:
        src_headers["Range"] = range_header
    return url, src_headers


async def _resolve_entry(song_id: str, auto_refresh: bool = True):
    entry = _cache_get(song_id)
    if entry is None:
        raise HTTPException(404, f"unknown song id {song_id!r}: cache expired or service restarted; re-search keyword and source once, then retry")
    fresh = entry["item"].get("download_url") and (time.time() - entry["ts"]) < CONF["url_ttl"]
    if fresh:
        return entry
    # URL 可能仍有效，探测一下
    if entry["item"].get("download_url"):
        head_headers = dict(entry.get("download_headers") or {})
        valid = await asyncio.to_thread(_head_probe_sync, entry["item"]["download_url"], head_headers)
        if valid:
            entry["ts"] = time.time()
            return entry
    if auto_refresh:
        refreshed = await _refresh_by_keyword(song_id)
        if refreshed:
            return refreshed
    raise HTTPException(502, f"playable URL expired for {song_id!r}; bounded refresh failed, re-search keyword and source")


def _fetch_upstream_stream_sync(url: str, headers: dict):
    """通过 curl_cffi 同步流式请求上游音频源（模拟 Chrome TLS 指纹）。"""
    return curl_requests.get(
        url,
        headers=headers,
        impersonate="chrome",
        stream=True,
        timeout=(10, 60),
    )


class _HttpxStreamWrapper:
    """包装 httpx 响应以对齐 curl_cffi 响应接口。"""
    def __init__(self, resp, client):
        self._resp = resp
        self._client = client
        self.status_code = resp.status_code
        self.headers = resp.headers

    def iter_content(self, chunk_size=64 * 1024):
        return self._resp.iter_bytes(chunk_size)

    def close(self):
        try:
            self._resp.close()
        finally:
            self._client.close()


async def _fetch_upstream_stream(url: str, src_headers: dict):
    """请求源站流。优先走 curl_cffi 工作线程，fallback 走 httpx。"""
    src_headers = {k: v for k, v in src_headers.items() if k.lower() != "accept-encoding"}
    src_headers["Accept-Encoding"] = "identity"
    if HAS_CURL_CFFI:
        resp = await asyncio.to_thread(_fetch_upstream_stream_sync, url, src_headers)
    else:
        def _fetch_httpx_sync():
            client = httpx.Client(follow_redirects=True, timeout=30)
            try:
                req = client.build_request("GET", url, headers=src_headers)
                response = client.send(req, stream=True)
                return _HttpxStreamWrapper(response, client)
            except BaseException:
                client.close()
                raise
        resp = await asyncio.to_thread(_fetch_httpx_sync)
    encoding = resp.headers.get("Content-Encoding") or resp.headers.get("content-encoding") or "identity"
    if encoding.strip().lower() != "identity":
        resp.close()
        raise HTTPException(502, "source ignored identity encoding; refusing decoded bytes with encoded length/range")
    return resp


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 启动时打印一次配置摘要
    logger.info("=== musicdl-service configuration ===")
    for k, v in CONF.items():
        logger.info("  %s = %s", k, v)
    logger.info("  MUSICDL_SOURCES origin = %s", _SOURCES_ORIGIN)
    logger.info("  HAS_CURL_CFFI = %s", HAS_CURL_CFFI)
    logger.info("=====================================")

    app.state.http = httpx.AsyncClient(follow_redirects=True, timeout=30)
    try:
        yield
    finally:
        await app.state.http.aclose()
        SOURCE_WORKERS.shutdown(wait=False)


app = FastAPI(title="musicdl-service", lifespan=lifespan)


@app.get("/healthz")
async def healthz():
    return {
        "ok": True,
        "sources": CONF["sources"],
        "cache_size": len(_SONG_CACHE),
        "cache_entries": len(SEARCH_CACHE),
        "breaker_open": SOURCE_BREAKER.get_open_sources(),
        "adaptive_timeouts": ADAPTIVE.stats(),
        "stats": _STATS,
    }


@app.get("/sources")
async def sources():
    registered: list[str] = []
    try:
        from musicdl.modules.sources import MusicClientBuilder

        registered = sorted(MusicClientBuilder.REGISTERED_MODULES.keys())
    except Exception as exc:
        logger.warning("Failed to list registered musicdl sources: %s", exc)
        try:
            from musicdl import musicdl as _mdl

            registered = sorted(getattr(_mdl, "SUPPORTED_MUSIC_SOURCES", []) or [])
        except Exception:
            registered = list(CONF["sources"])

    return {
        "enabled": CONF["sources"],
        "registered": registered,
    }


@app.get("/search")
async def search(
    keyword: str = Query(..., min_length=1),
    limit: int = Query(None, ge=1, le=30),
    sources: str = Query("", description="逗号分隔的源名(短名或全名)，空=用默认白名单"),
):
    if limit is None:
        limit = CONF["limit_per_source"]

    raw_src_list = CONF["sources"]
    if sources:
        raw_src_list = [_source_client(s) for s in sources.split(",") if s.strip()]
    raw_src_list = list(dict.fromkeys(raw_src_list))
    sources_key = ",".join(sorted(raw_src_list))
    cache_key = f"{sources_key}|limit={limit}"
    _STATS["searches"] += 1

    async def _do_search() -> dict:
        # 1. 过滤熔断中的源
        active_src_list = [s for s in raw_src_list if not SOURCE_BREAKER.is_open(s)]

        # 2. 查缓存（命中直接返回）
        cached = SEARCH_CACHE.get(keyword, cache_key)
        # Search results alone cannot serve playback after song-cache eviction.
        if cached is not None and all(_cache_get(item["id"]) for item in cached):
            return {
                "ok": True,
                "cached": True,
                "keyword": keyword,
                "items": cached,
                "errors": {},
            }

        # 全被熔断且无缓存，直接返回空结果（不报错）
        if not active_src_list:
            return {
                "ok": True,
                "cached": False,
                "keyword": keyword,
                "items": [],
                "errors": {s: "circuit breaker open" for s in raw_src_list},
            }

        progress_by_source = {}

        def collect(source):
            progress = progress_by_source.get(source)
            items = []
            for item, headers, lyric in progress.finish() if progress else []:
                _cache_put(item, keyword, headers, lyric)
                items.append(item)
            return items

        async def one(source: str):
            timeout = ADAPTIVE.timeout_for(source)
            started = time.monotonic()
            progress = SearchProgress(limit, started + timeout)
            progress_by_source[source] = progress
            fetch_size = max(limit * 2, 10)
            try:
                await SOURCE_WORKERS.run(
                    source, _search_playable, source, keyword, fetch_size, limit,
                    None, started + timeout - min(0.1, timeout * 0.1), progress,
                    timeout=timeout,
                )
                latency = time.monotonic() - started
                items = collect(source)
                if progress.partial:
                    # 已经交出歌就不要再把超时往下压。压到搜不完一页后，下次还是 0 条。
                    if not items:
                        ADAPTIVE.record_failure(source)
                    return source, items, "partial results (probe deadline reached)"
                ADAPTIVE.record_success(source, latency)
                if items:
                    SOURCE_BREAKER.record_success(source, latency)
                return source, items, None
            except SourceBusy as exc:
                # Admission rejection is not another upstream failure.
                return source, collect(source), str(exc)
            except asyncio.TimeoutError:
                items = collect(source)
                if not items:
                    SOURCE_BREAKER.record_failure(source)
                    ADAPTIVE.record_failure(source)
                suffix = " (partial results)" if items else ""
                return source, items, f"timeout after {timeout:.1f}s{suffix}"
            except asyncio.CancelledError:
                # The aggregate owner collects this closed snapshot on its
                # global/grace deadline, never the still-running worker.
                progress.finish()
                raise
            except Exception as e:  # 单源失败不影响其他源
                _STATS["errors"] += 1
                SOURCE_BREAKER.record_failure(source)
                return source, collect(source), f"{type(e).__name__}: {e}"

        results: list = []
        pending = {asyncio.create_task(one(s), name=s): s for s in active_src_list}
        source_rank = {s: i for i, s in enumerate(raw_src_list)}
        overall = max(float(CONF["search_timeout"]), 4.0)
        deadline = time.monotonic() + overall
        skipped_fast_return = False
        while pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            done, still = await asyncio.wait(
                pending.keys(), timeout=remaining, return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                pending.pop(task, None)
                try:
                    results.append(task.result())
                except Exception as e:  # noqa: BLE001
                    _STATS["errors"] += 1
                    results.append((task.get_name(), [], f"{type(e).__name__}: {e}"))
            if not pending:
                break
            total_items = sum(len(items) for _, items, _ in results)
            # 结果已足够优质：裁掉还没回来的源。但只有当这些源不可能给出
            # 比已拿到的更好的音质时才裁——快源抢跑（bilibili 只有 m4a 有损）
            # 不能截断能出无损的源（kuwo/migu），否则整页只剩快源的结果。
            # 门槛不满足时不 break，交给 slow_grace / 全局超时兜底。
            if total_items >= CONF["fast_return_items"]:
                delivered_best = min(_quality_tier(item)
                                     for _, items, _ in results for item in items)
                if all(_source_cap_tier(s) >= delivered_best for s in pending.values()):
                    skipped_fast_return = True
                    break
            # 已有任意源出结果：再给其余源最多 slow_grace_s 秒，避免慢源拖死整页
            if total_items > 0:
                deadline = min(deadline, time.monotonic() + CONF["slow_grace_s"])
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
            skip_reason = "skipped (fast return)" if skipped_fast_return else f"timeout after {overall}s"
            for task, src in pending.items():
                items = collect(src)
                results.append((src, items, skip_reason + (" (partial results)" if items else "")))
                # 没等到歌才收紧。已经有结果、或因为别的源够了而提前返回，都不是这个源坏了。
                if not items and not skipped_fast_return:
                    ADAPTIVE.record_failure(src)
                    SOURCE_BREAKER.record_failure(src)

        # 归并顺序与完成顺序解耦：先按配置的源优先级（MUSICDL_SOURCES 顺序）
        # 排稳，再做音质分档稳定排序——无损永远在有损前，同档内保持源优先级
        # 与各源内部顺序。音质好的源没结果时其条目自然缺席，低档自动顶上。
        results.sort(key=lambda r: source_rank.get(r[0], len(source_rank)))
        all_items = []
        seen_ids = set()
        for _, items, _ in results:
            for item in items:
                if item["id"] not in seen_ids:
                    seen_ids.add(item["id"])
                    all_items.append(item)
        all_items.sort(key=_quality_tier)

        errors = {src: err for src, _, err in results if err}
        for s in raw_src_list:
            if s not in active_src_list:
                errors.setdefault(s, "circuit breaker open")
        # Partial/error results must remain retryable, not become a long-lived
        # apparently complete cache hit with errors silently removed.
        if not errors:
            if all_items:
                SEARCH_CACHE.put(keyword, cache_key, all_items)
            else:
                SEARCH_CACHE.put(keyword, cache_key, [], ttl=CONF["neg_cache_ttl"])

        return {
            "ok": True,
            "cached": False,
            "keyword": keyword,
            "items": all_items,
            "errors": errors,
        }

    result = await SINGLE_FLIGHT.run((keyword, cache_key), _do_search)
    if isinstance(result, dict):
        _schedule_probe_warmup(keyword, result.get("items") or [])
    return result


@app.get("/info")
async def info(id: str = Query(..., min_length=1)):
    entry = _cache_get(id)
    if entry is None:
        raise HTTPException(404, f"song id {id!r} not found in cache: cache expired or service restarted; re-search keyword and source once, then retry")
    item = entry["item"]
    return {
        "ok": True,
        "id": item.get("id"),
        "source": item.get("source"),
        "title": item.get("title"),
        "artist": item.get("artist"),
        "album": item.get("album"),
        "duration_s": item.get("duration_s"),
        "ext": item.get("ext"),
        "file_size": item.get("file_size"),
        "cover_url": item.get("cover_url"),
        "lyric": entry.get("lyric", ""),
    }


@app.get("/stream")
async def stream(
    id: str = Query(...),
    proxy: bool = Query(False, description="true=字节流透传而非302"),
    quality: str = Query("", description="mp3=跳过无损档直接取有损直链（上游无损流损坏时上层降级用）"),
    range_header: str | None = Header(None, alias="Range", description="客户端请求头中的 Range"),
):
    entry = await _resolve_entry(id)
    url = entry["item"].get("download_url")
    if not url:
        raise HTTPException(502, f"no playable url for {id}")
    url, src_headers = await _maybe_downgrade(id, entry, url, quality, range_header)
    if not proxy:
        return RedirectResponse(url, status_code=302)

    try:
        resp = await _fetch_upstream_stream(url, src_headers)
    except HTTPException:
        raise
    except Exception as e:
        logger.warning("Stream request failed for %s (%s), attempting refresh: %s", id, url, e)
        refreshed_entry = await _refresh_by_keyword(id)
        if refreshed_entry and refreshed_entry["item"].get("download_url"):
            entry = refreshed_entry
            url = entry["item"]["download_url"]
            url, src_headers = await _maybe_downgrade(id, entry, url, quality, range_header)
            resp = await _fetch_upstream_stream(url, src_headers)
        else:
            raise HTTPException(502, f"failed to fetch stream from source for {id}: {e}")

    # 若源站返回 4xx/5xx，尝试刷新一次
    if resp.status_code >= 400:
        if hasattr(resp, "close"):
            resp.close()
        logger.warning("Source returned %s for %s, attempting refresh...", resp.status_code, id)
        refreshed_entry = await _refresh_by_keyword(id)
        if refreshed_entry and refreshed_entry["item"].get("download_url") and refreshed_entry["item"]["download_url"] != url:
            entry = refreshed_entry
            url = entry["item"]["download_url"]
            url, src_headers = await _maybe_downgrade(id, entry, url, quality, range_header)
            resp = await _fetch_upstream_stream(url, src_headers)
            if resp.status_code >= 400:
                status = resp.status_code
                if hasattr(resp, "close"):
                    resp.close()
                raise HTTPException(502, f"source returned {status} for {id} even after refresh")
        else:
            raise HTTPException(502, f"source returned {resp.status_code} for {id}")

    out_headers = {"Accept-Ranges": "bytes", "Cache-Control": "no-store"}
    for k in ("Content-Type", "Content-Length", "Content-Range"):
        val = resp.headers.get(k) or resp.headers.get(k.lower())
        if val:
            out_headers[k] = val

    def gen():
        try:
            for chunk in resp.iter_content(64 * 1024):
                if chunk:
                    yield chunk
        finally:
            if hasattr(resp, "close"):
                resp.close()

    return StreamingResponse(
        gen(),
        status_code=206 if "Content-Range" in out_headers or resp.status_code == 206 else 200,
        headers=out_headers,
    )
