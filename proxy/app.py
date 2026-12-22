"""fnmusic-ext 拦截代理 (FastAPI + httpx).

功能：
1. 通用透传：所有非拦截路径原样转发到 trim-music unix socket
2. 搜索合并：GET /music/api/v1/search/track* （兼容 q/keyword，并行 musicdl）
3. 在线播放：stream + HLS 兜底 + transcode 空操作 + tee 缓存回放（音频与歌词 sidecar）
4. 在线元数据/歌词/封面
5. GET /_ext/healthz
"""
from __future__ import annotations

import asyncio
import glob
import hashlib
import math
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import time
import contextlib
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from copy import deepcopy
from typing import Any, AsyncGenerator, Callable, Coroutine
from urllib.parse import parse_qsl, quote, urlencode
from uuid import uuid4

import httpx
import anyio
from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse

try:
    from . import recommend as dailyrec
    from . import nmplaylists as nmpl
    from . import publicplaylists as pubpl
    from . import history_playlist as histpl
    from . import music_compat
    from . import quality_policy as qp
    from .organize import target_dir as layout_target_dir, safe_part as safe_layout_part
    from .organize import _ensure_target_dir as ensure_layout_dir
    from .cache_gc import purge_rolling, sweep_orphan_lyrics
    from .env_merge import parse_env_file
    from .version import get_version
    from .fnlog import diag as fn_diag  # noqa: F401  统一诊断日志（[diag] 固定格式过 takeover 白名单）
except ImportError:  # uvicorn --app-dir proxy
    import recommend as dailyrec  # type: ignore
    import nmplaylists as nmpl  # type: ignore
    import publicplaylists as pubpl  # type: ignore
    import history_playlist as histpl  # type: ignore
    import music_compat  # type: ignore
    import quality_policy as qp  # type: ignore
    from organize import target_dir as layout_target_dir, safe_part as safe_layout_part  # type: ignore
    from organize import _ensure_target_dir as ensure_layout_dir  # type: ignore
    from cache_gc import purge_rolling, sweep_orphan_lyrics  # type: ignore
    from env_merge import parse_env_file  # type: ignore
    from version import get_version  # type: ignore
    from fnlog import diag as fn_diag  # type: ignore  # noqa: F401

logger = logging.getLogger("fnmusic_proxy")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

# 运行日志落盘（logs/proxy.log，按天/50MB 滚动、保留 3 天、敏感值打码）。
# 管理台「设置 → 运行日志」关闭时 setup_logging 不挂文件 handler，只留 stdout。
# 环境快照写一次，供「关于 → 运行日志 → 打包下载」附带，排查时不用再逐项问配置。
try:
    try:
        from .fnlog import setup_logging as _fn_setup_logging, write_env_snapshot as _fn_env_snapshot
    except ImportError:
        from fnlog import setup_logging as _fn_setup_logging, write_env_snapshot as _fn_env_snapshot  # type: ignore
    _fn_setup_logging("", "proxy")
    _fn_env_snapshot("host")
except Exception as _e:  # noqa: BLE001
    logger.warning("文件日志初始化失败（仅 stdout）: %s", _e)

_HOME = dailyrec.home_dir()


def _initial_play_quality() -> str:
    """七档播放音质（移植上游 v2.12.0 quality_policy）：显式 FNMUSIC_PLAY_QUALITY
    优先；未设置时按旧三档偏好/各源主档迁移——high+主档(默认 lossless)→无损、
    balanced→极高、smooth→标准。"""
    explicit = (os.environ.get("FNMUSIC_PLAY_QUALITY") or "").strip().lower()
    if explicit:
        try:
            return qp.normalize_quality(explicit, default=None)
        except ValueError:
            logger.warning("FNMUSIC_PLAY_QUALITY=%r 非法，回退旧配置迁移", explicit)
    return qp.effective_play_quality({
        "FNMUSIC_QUALITY_MODE": os.environ.get("FNMUSIC_QUALITY_MODE") or "",
        "FNMUSIC_LX_ENABLED": os.environ.get("FNMUSIC_LX_ENABLED") or "",
        "FNMUSIC_LX_QUALITY": os.environ.get("FNMUSIC_LX_QUALITY") or "",
        "FNMUSIC_NETEASE_QUALITY": os.environ.get("FNMUSIC_NETEASE_QUALITY") or "",
    })

# lx 平台别名 → 规范代码（与 lxmusic-service/app.py 的 _SOURCE_ALIASES 保持一致）
_LX_ALIASES = {
    "kg": "kg",
    "kugou": "kg",
    "wy": "wy",
    "netease": "wy",
    "163": "wy",
    "mg": "mg",
    "migu": "mg",
    "tx": "tx",
    "qq": "tx",
    "tencent": "tx",
    "kw": "kw",
    "kuwo": "kw",
}


def _normalize_lx_sources(raw: str) -> list[str]:
    """LX_SOURCES 环境变量 → 规范平台代码列表；空 = 不限制（跟随 lx 服务配置）。"""
    out: list[str] = []
    for part in (raw or "").split(","):
        code = _LX_ALIASES.get(part.strip().lower(), "")
        if code and code not in out:
            out.append(code)
    return out


def _env_tri(raw: "str | None") -> "bool | None":
    """三态环境开关：未配置/空串 → None；true/1/yes → True；其余 → False。"""
    if raw is None or str(raw).strip() == "":
        return None
    return str(raw).strip().lower() in ("true", "1", "yes")


CONF = {
    "musicdl_url": os.environ.get("FNMUSIC_MUSICDL_URL", "http://127.0.0.1:8768"),
    "musicbox_url": os.environ.get("FNMUSIC_MUSICBOX_URL", "http://127.0.0.1:8770"),
    "lx_url": os.environ.get("FNMUSIC_LX_URL", "http://127.0.0.1:8772"),
    "musicdl_enabled": os.environ.get("FNMUSIC_MUSICDL_ENABLED", "false").lower() in ("true", "1", "yes"),
    "netease_enabled": os.environ.get("FNMUSIC_NETEASE_ENABLED", "false").lower() in ("true", "1", "yes"),
    "lx_enabled": os.environ.get("FNMUSIC_LX_ENABLED", "false").lower() in ("true", "1", "yes"),
    "lx_search_limit": int(os.environ.get("FNMUSIC_LX_SEARCH_LIMIT", "20")),
    "lx_quality": os.environ.get("FNMUSIC_LX_QUALITY", "lossless"),
    "netease_wait_s": float(os.environ.get("FNMUSIC_NETEASE_WAIT_S", "3.0")),
    # 输入停满这么久才向音源发起搜索。窗口内的新词会替换旧词并重新计时。
    "search_debounce_s": float(os.environ.get("FNMUSIC_SEARCH_DEBOUNCE_S", "1.0")),
    "netease_quality": os.environ.get("FNMUSIC_NETEASE_QUALITY", "lossless"),
    "netease_search_limit": int(os.environ.get("FNMUSIC_NETEASE_SEARCH_LIMIT", "50")),
    "upstream_sock": os.environ.get("FNMUSIC_UPSTREAM_SOCK", "/var/run/trim_music_upstream.socket"),
    "online_limit": int(os.environ.get("FNMUSIC_ONLINE_LIMIT", "30")),
    "search_list_path": os.environ.get("FNMUSIC_SEARCH_LIST_PATH", "data.list"),
    "cache_dir": os.environ.get("FNMUSIC_CACHE_DIR", os.path.join(_HOME, "cache")),
    # 空=从飞牛 shared_library.path 自动探测；测试可覆盖到临时目录
    "library_dir": os.environ.get("FNMUSIC_LIBRARY_DIR", ""),
    "cover_dir": os.environ.get("FNMUSIC_COVER_DIR", ""),
    "music_db": os.environ.get(
        "FNMUSIC_MUSIC_DB", "/usr/local/apps/@appdata/trim.music/db/music.db"
    ),
    # 边听边存：默认开；保存路径空=自动探测飞牛共享曲库，不可用自动回退；
    # tee_cache_max 仅在关闭边听边存时生效（滚动保留最新 N 首试听缓存）
    "tee_save_enabled": os.environ.get("FNMUSIC_TEE_SAVE_ENABLED", "true").lower() in ("true", "1", "yes"),
    "tee_save_dir": os.environ.get("FNMUSIC_TEE_SAVE_DIR", ""),
    "tee_cache_max": int(os.environ.get("FNMUSIC_TEE_CACHE_MAX", "2")),
    # 自动下载封面：自动下载的音乐完整落库后，把源站封面内嵌进音频文件。
    # 飞牛扫描器只认内嵌图（dhowden/tag，无外置 cover.jpg 能力），这是官方
    # App 显示下载歌曲封面的唯一途径；封面在音乐落库成功后才处理，不存在
    # 音乐失败、封面先落污染目录的情况
    "auto_cover": os.environ.get("FNMUSIC_AUTO_COVER", "true").lower() in ("true", "1", "yes"),
    # 自动下载歌词（2.6.0）：默认关；仅边听边存开启时生效——音乐完整落库
    # 成功后才下载同名 .lrc 到歌曲所在目录（飞牛扫描入库即带歌词），音乐
    # 下载失败不产生任何歌词文件，不存在歌词先落污染目录的情况
    "lyric_auto_dl": os.environ.get("FNMUSIC_LYRIC_AUTO_DL", "false").lower() in ("true", "1", "yes"),
    # 切歌续传并发上限（0=关闭）：防快速跳歌形成下载洪泛
    "tee_handoff_max": int(os.environ.get("FNMUSIC_TEE_HANDOFF_MAX", "3")),
    # 曲库文件命名模板（issue #47）：占位符 {artist}/{title}/{source}，
    # 默认"歌手 - 歌名"（与历史行为一致）；路径分隔符逐段清洗
    "library_name_pattern": os.environ.get("FNMUSIC_LIBRARY_NAME_PATTERN", "{artist} - {title}"),
    # 收藏自动下载：对在线歌曲点红心即后台整轨下载原文件落盘（独立于边听边存开关）
    "favorite_download_enabled": os.environ.get("FNMUSIC_FAVORITE_DOWNLOAD_ENABLED", "true").lower() in ("true", "1", "yes"),
    # 收藏下载音质门槛：any=不限制；320=至少 256kbps 或无损；lossless=只收无损。
    # 不达门槛先换源一次，仍不达则拒绝入库（宁可不下也不低质污染曲库）
    "download_min_quality": (os.environ.get("FNMUSIC_DOWNLOAD_MIN_QUALITY") or "any").strip().lower(),
    # 在线取流 Range 探针：记录每条在线 /track/stream 的 Range 形态与落盘资格，
    # 用于真机确认手机播放器是否按定长窗口取流（那样边听边存永不触发）
    "stream_probe": os.environ.get("FNMUSIC_STREAM_PROBE", "true").lower() in ("true", "1", "yes"),
    # 落盘进曲库后通知官方重扫的接口路径（POST）；空=禁用。官方无公开文档，
    # 真机在官方 App 手动点一次扫描、从代理请求日志捕获真实路径后填入启用
    "library_scan_path": (os.environ.get("FNMUSIC_LIBRARY_SCAN_PATH", "") or "").strip(),
    "merge_suggest": os.environ.get("FNMUSIC_MERGE_SUGGEST", "false").lower() in ("true", "1", "yes"),
    # 歌词搜索（3.8.0）：搜索框输入歌词片段也能找到歌。本地=扫官方歌词分片库
    # 注入本地段尾部；在线=网易公开歌词搜索（type=1006）拿歌名，二跳搜已启用的
    # musicdl/lx 音源（产物走现有播放/下载/收藏链路）。失败一律静默跳过。
    # 3.8.1 起：默认只按歌名/歌手搜，**不再**自动按歌词匹配；要按歌词搜需要在
    # 搜索框写「搜歌词 xxx」（前缀词见 LYRIC_QUERY_PREFIXES）。关闭本开关则
    # 恢复旧行为（任何关键词都会触发歌词搜索）。
    "lyric_prefix_required": os.environ.get("FNMUSIC_LYRIC_PREFIX_REQUIRED", "true").lower() in ("true", "1", "yes"),
    "lyric_search_enabled": os.environ.get("FNMUSIC_LYRIC_SEARCH_ENABLED", "true").lower() in ("true", "1", "yes"),
    "lyric_online_enabled": os.environ.get("FNMUSIC_LYRIC_ONLINE_ENABLED", "true").lower() in ("true", "1", "yes"),
    "lyric_sqlite_dir": os.environ.get("FNMUSIC_LYRIC_SQLITE_DIR", "/var/apps/trim.music/meta/lyric-sqlite"),
    # 最短关键词长度：1 个字会全库命中无意义结果
    "lyric_search_min_len": int(os.environ.get("FNMUSIC_LYRIC_SEARCH_MIN_LEN", "2")),
    # 本地歌词命中上限：防超短词/高频词刷爆本地段
    "lyric_search_max_local": int(os.environ.get("FNMUSIC_LYRIC_SEARCH_MAX_LOCAL", "20")),
    # 在线歌词源的候选=不同歌名数（同歌名多翻唱合并成一次搜索；音源 gate 同用户
    # 串行，候选歌名越多二跳越慢，默认 2 次串行 ~8s 可赶上聚合 deadline）
    "lyric_online_candidates": int(os.environ.get("FNMUSIC_LYRIC_ONLINE_CANDIDATES", "2")),
    "online_sources": os.environ.get("FNMUSIC_ONLINE_SOURCES", "KuwoMusicClient,MiguMusicClient"),
    # lx 平台白名单（同 .env 的 LX_SOURCES；install.sh --sources lx-<平台> 写入）；
    # 空 = 不限制。GUID 第 3 段携带平台（online:lx:kg:xxx），据此过滤与透传 ?sources=
    "lx_sources": _normalize_lx_sources(os.environ.get("LX_SOURCES", "")),
    # 洛雪多源管理（WebUI 维护）：当前激活源地址与源列表 JSON，搜索结果来源标记用
    "lx_source_url": (os.environ.get("LX_SOURCE_URL") or "").strip(),
    "lx_source_list": os.environ.get("LX_SOURCE_LIST", "[]"),
    "lyric_field": os.environ.get("FNMUSIC_LYRIC_FIELD", "data.lyric"),
    "search_timeout": float(os.environ.get("FNMUSIC_SEARCH_TIMEOUT", "15")),
    "search_probe": os.environ.get("FNMUSIC_SEARCH_PROBE", "false").lower() in ("true", "1", "yes"),
    # App 1.0.2（build 102013）搜索会调 /music/api/v1/search/tracks（复数）端点，
    # 官方后端无此路由、返回 SPA HTML，App 解析失败=搜索永远无结果。拦截后按
    # 单数 /search/track 同款逻辑增强；关闭则透传官方（仅旧版 App 可用）。
    "app_v2_search": os.environ.get("FNMUSIC_APP_V2_SEARCH", "true").lower() in ("true", "1", "yes"),
    # search 请求日志附带 query（截断），App 端搜索兼容问题远程定位用
    "search_log_query": os.environ.get("FNMUSIC_SEARCH_LOG_QUERY", "true").lower() in ("true", "1", "yes"),
    "search_cache_ttl": float(os.environ.get("FNMUSIC_SEARCH_CACHE_TTL", "604800")),
    "late_page_wait_s": float(os.environ.get("FNMUSIC_LATE_PAGE_WAIT_S", "5.0")),
    "fav_dir": os.environ.get(
        "FNMUSIC_FAV_DIR", os.path.join(_HOME, "online_favorites")
    ),
    # 官方歌单内在线附加条目的存储目录（同 fav_dir 按用户分文件）
    "plt_dir": os.environ.get(
        "FNMUSIC_PLT_DIR", os.path.join(_HOME, "playlist_tracks")
    ),
    "llm_base_url": (os.environ.get("FNMUSIC_LLM_BASE_URL") or "").strip().rstrip("/"),
    "llm_model": (os.environ.get("FNMUSIC_LLM_MODEL") or "gpt-4o-mini").strip() or "gpt-4o-mini",
    # v2.0.0：音质模式 high|balanced|smooth（档序见 quality_order）；
    # 推荐双开关 / 封面补全 / .env 热重载默认开，均可被 .env 覆盖
    "quality_mode": (os.environ.get("FNMUSIC_QUALITY_MODE") or "high").strip().lower(),
    "download_layout": (os.environ.get("FNMUSIC_DOWNLOAD_LAYOUT") or "flat").strip().lower(),
    "play_quality": _initial_play_quality(),
    "recommend_hot": os.environ.get("FNMUSIC_RECOMMEND_HOT", "true").lower() in ("true", "1", "yes"),
    "recommend_daily": os.environ.get("FNMUSIC_RECOMMEND_DAILY", "true").lower() in ("true", "1", "yes"),
    # 网易账号歌单注入（2.6.0）：默认关；需网易盒子启用并扫码登录，
    # 音乐页在热门推荐与官方歌单之间展示账号自建歌单（只读，不回写网易）
    "netease_my_playlists": os.environ.get("FNMUSIC_NETEASE_MY_PLAYLISTS", "false").lower() in ("true", "1", "yes"),
    # 网易云歌单常驻（issue #38，移植上游 v2.9.0）：显式常驻开关。三态——
    # 未配置（None）= 沿用本仓库旧行为（只勾账号歌单即常驻，向后兼容）；
    # true = 常驻；false = 不常驻（即使账号歌单开启）。搜索聚合仍只认
    # netease_enabled，每日/热门推荐仍随当前音源构建。
    "netease_playlist_resident": _env_tri(os.environ.get("FNMUSIC_NETEASE_PLAYLIST_RESIDENT")),
    # 公共歌单注入（issue #55，移植上游 cc4d92f）：管理页预选网易榜单/推荐/分类歌单，
    # 音乐页作为独立只读虚拟歌单展示。选择串是 JSON 数组，元素形如
    # {"provider":"musicbox","source":"netease","kind":"chart","id":"3778678"}
    "public_playlists_enabled": os.environ.get("FNMUSIC_PUBLIC_PLAYLISTS_ENABLED", "false").lower() in ("true", "1", "yes"),
    "public_playlists_selection": os.environ.get("FNMUSIC_PUBLIC_PLAYLISTS_SELECTION", ""),
    # 最近常听：播放历史驱动的只读虚拟歌单（数据全在本地，默认开）
    "history_playlist_enabled": os.environ.get("FNMUSIC_HISTORY_PLAYLIST_ENABLED", "true").lower() in ("true", "1", "yes"),
    # 收藏/关注的他人歌单也注入（v2.4.2）：默认开；仅在 netease_my_playlists 开启时生效。
    # musicbox 拉取的账号歌单本就含自建+收藏，此前一律过滤 owner!=uid 的收藏歌单
    "netease_subscribed": os.environ.get("FNMUSIC_NETEASE_SUBSCRIBED", "true").lower() in ("true", "1", "yes"),
    "cover_enrich": os.environ.get("FNMUSIC_COVER_ENRICH", "true").lower() in ("true", "1", "yes"),
    # 在线封面出口（issue #48）：proxy=同源直出字节（官方手机 App 不跟随跨域
    # 302，直出是它在 App 内显示的唯一可靠形态）；redirect=保留旧 302 外链行为
    "cover_mode": (os.environ.get("FNMUSIC_COVER_MODE") or "proxy").strip().lower(),
    "env_watch": os.environ.get("FNMUSIC_ENV_WATCH", "true").lower() in ("true", "1", "yes"),
    # 官方端点取证：未拦截的 /music/api 请求首见 INFO、之后每 50 次采样一条；
    # =detail 时逐条记录。官方 App 更新引入新端点时（如 2.5.0 前的 download/*），
    # 日志可直接看到客户端在调什么，避免"Unknown 元数据"类问题无迹可循
    "trace_forward": os.environ.get("FNMUSIC_TRACE_FORWARD", "").strip().lower() in ("detail", "1", "true", "yes"),
}

_REDACT_KEY_PARTS = ("api_key", "apikey", "token", "secret", "password")

HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
}

CACHE_EXTS = ("mp3", "flac", "wav", "ogg", "opus", "m4a", "aac", "ape", "wv", "dsf", "dff", "tta")

# 飞牛 Kl() 归一化：mpeg/mp3→mp3，wav/pcm→wav，m4a/aac/mp4→m4a，其余小写原样（flac/ogg/ape/wv…）
_FORMAT_ALIASES = {
    "mp3": "mp3",
    "mpeg": "mp3",
    "mpga": "mp3",
    "flac": "flac",
    "wav": "wav",
    "wave": "wav",
    "pcm": "wav",
    "lpcm": "wav",
    "ogg": "ogg",
    "vorbis": "ogg",
    "opus": "opus",
    "m4a": "m4a",
    "mp4": "m4a",
    "mp4a": "m4a",
    "aac": "m4a",
    "alac": "m4a",
    "ape": "ape",
    "wv": "wv",
    "wavpack": "wv",
    "dsf": "dsf",
    "dff": "dff",
    "dsd": "dsd",
    "tta": "tta",
    "tak": "tak",
    "wma": "wma",
    "aiff": "aiff",
    "aif": "aiff",
}


# 模块级搜索缓存
_SEARCH_CACHE: dict[str, dict] = {}
# 每个登录用户当前要搜的词。换词时作废这个用户其余关键词的缓存，不刷新 ts。
_USER_SEARCH_GEN: dict[str, int] = {}
_USER_SEARCH_WORD: dict[str, str] = {}
# 每个用户正在等待的输入窗口。新词到达时 set，让上一词立刻结束等待。
_SEARCH_DEBOUNCE: dict[str, asyncio.Event] = {}
# fetch_* 读这个范围：搜索框用凭证哈希，补链加 ":play"，联想加 ":suggest"。
_FETCH_SCOPE: ContextVar[str] = ContextVar("fnmusic_fetch_scope", default="")
_SCOPE_HEADER = "X-Fnmusic-Scope"


class _SupersededSearch:
    """同一用户的更新关键词替换了这次搜索。"""


_SUPERSEDED = _SupersededSearch()


class SourceSearchGate:
    """一个音源同时只跑一个关键词。每个用户在队列里只留最新词。

    cancellable 时，同一用户的新词取消正在跑的搜索并立刻开始。
    否则等当前请求自然结束，丢掉响应，再搜新词。其他用户按到达顺序排在后面。
    """

    def __init__(self, cancellable: bool):
        self.cancellable = cancellable
        self._epoch = 0
        self._running: dict | None = None
        self._queue: list[dict] = []

    def reset(self) -> None:
        self._epoch += 1
        job = self._running
        self._running = None
        queued = self._queue
        self._queue = []
        if job and job.get("task") and not job["task"].done():
            job["task"].cancel()
        for slot in queued:
            _resolve_waiters(slot, _SUPERSEDED)
        if job:
            _resolve_waiters(job, _SUPERSEDED)

    async def run(self, scope: str, keyword: str, factory):
        fut = asyncio.get_running_loop().create_future()
        self._admit(scope, keyword, factory, fut)
        self._pump()
        try:
            return await asyncio.shield(fut)
        except asyncio.CancelledError:
            self._detach(fut)
            raise

    def _admit(self, scope: str, keyword: str, factory, fut) -> None:
        running = self._running
        if running and running["scope"] == scope and running["keyword"] == keyword and not running.get("superseded"):
            running["waiters"].append(fut)
            return
        if running and running["scope"] == scope and running["keyword"] != keyword:
            running["superseded"] = True
            _resolve_waiters(running, _SUPERSEDED)
            if self.cancellable:
                task = running.get("task")
                if task and not task.done():
                    task.cancel()
            self._upsert(scope, keyword, factory, fut, front=True)
            return
        self._upsert(scope, keyword, factory, fut, front=False)

    def _upsert(self, scope: str, keyword: str, factory, fut, front: bool) -> None:
        for slot in self._queue:
            if slot["scope"] != scope:
                continue
            if slot["keyword"] != keyword:
                _resolve_waiters(slot, _SUPERSEDED)
                slot["keyword"] = keyword
                slot["factory"] = factory
                slot["waiters"] = [fut]
            else:
                slot["waiters"].append(fut)
            if front:
                self._queue.remove(slot)
                self._queue.insert(0, slot)
            return
        slot = {"scope": scope, "keyword": keyword, "factory": factory, "waiters": [fut]}
        if front:
            self._queue.insert(0, slot)
        else:
            self._queue.append(slot)

    def _detach(self, fut) -> None:
        running = self._running
        if running and fut in running["waiters"]:
            running["waiters"].remove(fut)
            if self.cancellable and not running["waiters"]:
                running["superseded"] = True
                task = running.get("task")
                if task and not task.done():
                    task.cancel()
            return
        for slot in list(self._queue):
            if fut in slot["waiters"]:
                slot["waiters"].remove(fut)
                if not slot["waiters"]:
                    self._queue.remove(slot)
                return

    def _pump(self) -> None:
        if self._running is not None or not self._queue:
            return
        slot = self._queue.pop(0)
        job = {
            "scope": slot["scope"],
            "keyword": slot["keyword"],
            "factory": slot["factory"],
            "waiters": slot["waiters"],
            "superseded": False,
            "task": None,
        }
        job["epoch"] = self._epoch
        self._running = job
        job["task"] = asyncio.get_running_loop().create_task(self._execute(job))

    async def _execute(self, job: dict) -> None:
        result = _SUPERSEDED
        try:
            result = await job["factory"]()
        except asyncio.CancelledError:
            result = _SUPERSEDED
        except Exception as exc:
            result = exc
        # 取消之后不能再 await，否则事件循环会把清理和下一词一起丢掉。
        self._finish(job, result)

    def _finish(self, job: dict, result) -> None:
        if job.get("epoch") != self._epoch:
            _resolve_waiters(job, _SUPERSEDED)
            return
        if self._running is job:
            self._running = None
        if job.get("superseded") or result is _SUPERSEDED:
            _resolve_waiters(job, _SUPERSEDED)
        elif isinstance(result, Exception):
            _resolve_waiters(job, result, error=True)
        else:
            _resolve_waiters(job, result)
        self._pump()


def _resolve_waiters(job: dict, result, error: bool = False) -> None:
    for fut in job.get("waiters", []):
        if fut.done():
            continue
        if error:
            fut.set_exception(result)
        else:
            fut.set_result(result)


def _note_user_keyword(scope: str, keyword: str) -> int:
    """记下这个用户正在搜的词。换词时清掉该用户其他词的缓存，ts 归零而不是续期。"""
    if _USER_SEARCH_WORD.get(scope) != keyword:
        _USER_SEARCH_GEN[scope] = _USER_SEARCH_GEN.get(scope, 0) + 1
        _USER_SEARCH_WORD[scope] = keyword
        for entry in _SEARCH_CACHE.values():
            if entry.get("credentials") == scope and entry.get("keyword") != keyword:
                entry["superseded"] = True
                entry["items"] = []
                entry["ts"] = 0
        pending = _SEARCH_DEBOUNCE.get(scope)
        if pending is not None:
            pending.set()
    return _USER_SEARCH_GEN.get(scope, 1)


async def _wait_search_debounce(scope: str) -> asyncio.Event | None:
    """停手满 search_debounce_s 才返回当前窗口。0 表示不延迟。"""
    delay = float(CONF.get("search_debounce_s") or 0)
    if delay <= 0:
        return None
    event = asyncio.Event()
    _SEARCH_DEBOUNCE[scope] = event
    try:
        await asyncio.wait_for(event.wait(), timeout=delay)
    except asyncio.TimeoutError:
        pass
    return event


def _user_search_stale(entry: dict, scope: str) -> bool:
    return bool(entry.get("superseded")) or entry.get("gen") != _USER_SEARCH_GEN.get(scope)


def reset_source_search_gates() -> None:
    for gate in (_LX_SEARCH_GATE, _MUSICDL_SEARCH_GATE, _MUSICBOX_SEARCH_GATE):
        gate.reset()
    _USER_SEARCH_GEN.clear()
    _USER_SEARCH_WORD.clear()
    _SEARCH_DEBOUNCE.clear()


_LX_SEARCH_GATE = SourceSearchGate(cancellable=True)
_MUSICDL_SEARCH_GATE = SourceSearchGate(cancellable=False)
_MUSICBOX_SEARCH_GATE = SourceSearchGate(cancellable=False)


def _search_ttl(entry: dict) -> float:
    # Backend IDs/URLs are memory scoped; positive results revalidate in 5m.
    # 超时交回的空列表也是 partial。先看有没有歌，避免把 0 条缓存半分钟，
    # 用户紧接着再搜同词还是空的。
    if not entry.get("items"):
        return 10.0
    if entry.get("partial"):
        return 30.0
    return min(float(CONF.get("search_cache_ttl", 604800)), 300.0)


def _clean_search_cache() -> None:
    now = time.time()
    expired = [k for k, v in _SEARCH_CACHE.items() if now - v.get("accessed", v.get("ts", 0)) >= 900]
    if len(_SEARCH_CACHE) > 2000:
        expired += sorted(_SEARCH_CACHE, key=lambda k: _SEARCH_CACHE[k].get("accessed", 0))[:1000]
    for key in expired:
        entry = _SEARCH_CACHE.pop(key, {})
        task = entry.get("task")
        if task and not task.done():
            task.cancel()


def _set_search_cache(keyword: str, entry: dict) -> None:
    _clean_search_cache()
    _SEARCH_CACHE[keyword] = entry


# === .env 热重载（FNMUSIC_ENV_WATCH=1 默认开） ===
# WebUI 切源 / 手工编辑 .env 后无需重启 proxy：白名单键同步进 CONF 与
# os.environ（recommend 的 LLM 配置直接读环境变量），并清空搜索缓存让
# 新选音源立即生效。路径/端口类配置不在白名单，仍需重启。
_ENV_WATCH_KEYS: dict[str, tuple[str, str]] = {
    "FNMUSIC_MUSICDL_ENABLED": ("musicdl_enabled", "bool"),
    "FNMUSIC_NETEASE_ENABLED": ("netease_enabled", "bool"),
    "FNMUSIC_LX_ENABLED": ("lx_enabled", "bool"),
    "FNMUSIC_ONLINE_SOURCES": ("online_sources", "str"),
    "LX_SOURCES": ("lx_sources", "lx_sources"),
    "LX_SOURCE_URL": ("lx_source_url", "str"),
    "LX_SOURCE_LIST": ("lx_source_list", "str"),
    "FNMUSIC_SEARCH_PROBE": ("search_probe", "bool"),
    "FNMUSIC_APP_V2_SEARCH": ("app_v2_search", "bool"),
    "FNMUSIC_SEARCH_LOG_QUERY": ("search_log_query", "bool"),
    # 歌词搜索（3.8.0）：管理台「搜索」页开关，.env 热重载即时生效
    "FNMUSIC_LYRIC_SEARCH_ENABLED": ("lyric_search_enabled", "bool"),
    "FNMUSIC_LYRIC_ONLINE_ENABLED": ("lyric_online_enabled", "bool"),
    "FNMUSIC_QUALITY_MODE": ("quality_mode", "quality_mode"),
    "FNMUSIC_PLAY_QUALITY": ("play_quality", "play_quality"),
    "FNMUSIC_DOWNLOAD_LAYOUT": ("download_layout", "download_layout"),
    "FNMUSIC_TEE_SAVE_ENABLED": ("tee_save_enabled", "bool"),
    "FNMUSIC_TEE_SAVE_DIR": ("tee_save_dir", "str"),
    "FNMUSIC_TEE_CACHE_MAX": ("tee_cache_max", "tee_cache_max"),
    "FNMUSIC_AUTO_COVER": ("auto_cover", "bool"),
    "FNMUSIC_LYRIC_AUTO_DL": ("lyric_auto_dl", "bool"),
    "FNMUSIC_TEE_HANDOFF_MAX": ("tee_handoff_max", "tee_handoff_max"),
    # 曲库文件命名模板（issue #47）：占位符 {artist}/{title}/{source}，热重载
    "FNMUSIC_LIBRARY_NAME_PATTERN": ("library_name_pattern", "str"),
    "FNMUSIC_FAVORITE_DOWNLOAD_ENABLED": ("favorite_download_enabled", "bool"),
    "FNMUSIC_DOWNLOAD_MIN_QUALITY": ("download_min_quality", "download_quality"),
    "FNMUSIC_LIBRARY_SCAN_PATH": ("library_scan_path", "str"),
    "FNMUSIC_RECOMMEND_HOT": ("recommend_hot", "bool"),
    "FNMUSIC_RECOMMEND_DAILY": ("recommend_daily", "bool"),
    "FNMUSIC_NETEASE_MY_PLAYLISTS": ("netease_my_playlists", "bool"),
    # 三态：未配置沿用旧行为（账号歌单即常驻），配置后按显式开关
    "FNMUSIC_NETEASE_PLAYLIST_RESIDENT": ("netease_playlist_resident", "tri_bool"),
    "FNMUSIC_NETEASE_SUBSCRIBED": ("netease_subscribed", "bool"),
    "FNMUSIC_PUBLIC_PLAYLISTS_ENABLED": ("public_playlists_enabled", "bool"),
    # 选择串是 JSON 数组原文：整体替换即可，不进 _env_tri 那套布尔解析
    "FNMUSIC_PUBLIC_PLAYLISTS_SELECTION": ("public_playlists_selection", "str"),
    "FNMUSIC_HISTORY_PLAYLIST_ENABLED": ("history_playlist_enabled", "bool"),
    "FNMUSIC_HISTORY_PLAYLIST_SIZE": ("", "str"),  # histpl.playlist_size() 动态读 env
    "FNMUSIC_COVER_DIR": ("cover_dir", "str"),
    "FNMUSIC_COVER_ENRICH": ("cover_enrich", "bool"),
    "FNMUSIC_COVER_MODE": ("cover_mode", "str"),
    "FNMUSIC_TRACE_FORWARD": ("trace_forward", "bool"),
    "FNMUSIC_LLM_BASE_URL": ("llm_base_url", "llm_url"),
    "FNMUSIC_LLM_API_KEY": ("", "str"),
    "FNMUSIC_LLM_MODEL": ("llm_model", "str"),
    "FNMUSIC_LLM_PROTOCOL": ("llm_protocol", "str"),
    "FNMUSIC_LLM_DAILY_TOKEN_LIMIT": ("", "str"),
    "FNMUSIC_LLM_MAX_OUTPUT_TOKENS": ("", "str"),
    "FNMUSIC_SEARCH_TIMEOUT": ("search_timeout", "seconds"),
    # issue #29：推荐构建预算/候选数/逐首校验运行期可调（recommend.py 动态读 os.environ）
    "FNMUSIC_RECOMMEND_BUDGET_S": ("", "str"),
    "FNMUSIC_RECOMMEND_CANDIDATES": ("", "str"),
    "FNMUSIC_LLM_TIMEOUT_S": ("", "str"),
    "FNMUSIC_RECOMMEND_FALLBACK_BUDGET_S": ("", "str"),
    "FNMUSIC_RECOMMEND_VERIFY_PLAYABLE": ("", "str"),
    "FNMUSIC_RECOMMEND_VERIFY_TIMEOUT_S": ("", "str"),
    "FNMUSIC_REC_SEARCH_CONCURRENCY": ("", "str"),
    "FNMUSIC_REC_SEARCH_INTERVAL": ("", "str"),
}
_ENV_WATCH_INTERVAL_S = 2.0
_ENV_WATCH_DEBOUNCE_S = 0.5


def _env_watch_path() -> str:
    return os.environ.get("FNMUSIC_ENV_FILE") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", ".env"
    )


def _env_watch_parse(raw: str, kind: str):
    raw = str(raw or "").strip()
    if kind == "bool":
        return raw.lower() in ("true", "1", "yes")
    if kind == "tri_bool":
        # 空串 = 未配置（保留 None：区别于显式 false，用于向后兼容判定）
        if raw == "":
            return None
        return raw.lower() in ("true", "1", "yes")
    if kind == "tee_cache_max":
        try:
            return max(1, min(100, int(raw)))
        except (TypeError, ValueError):
            return None
    if kind == "tee_handoff_max":
        try:
            return max(0, min(20, int(raw)))
        except (TypeError, ValueError):
            return None
    if kind == "quality_mode":
        return raw.lower() if raw.lower() in ("high", "balanced", "smooth") else None
    if kind == "download_layout":
        return raw.lower() if raw.lower() in ("flat", "artist", "album", "artist_album") else None
    if kind == "play_quality":
        try:
            return qp.normalize_quality(raw, default=None)
        except ValueError:
            return None
    if kind == "download_quality":
        return raw.lower() if raw.lower() in ("any", "320", "lossless") else None
    if kind == "lx_sources":
        return _normalize_lx_sources(raw)
    if kind == "llm_url":
        return raw.rstrip("/")
    if kind == "seconds":
        try:
            return max(1.0, min(60.0, float(raw)))
        except (TypeError, ValueError):
            return None
    return raw


def _recover_env_file(path: str) -> None:
    """.env 缺失/零字节/无有效键时从备份恢复（3.8.7，对齐上游 3.4.0 #173）。"""
    try:
        try:
            from .env_merge import recover_env_file
        except ImportError:
            from env_merge import recover_env_file
        rec = recover_env_file(path)
    except Exception as e:  # noqa: BLE001
        logger.debug("env recover error: %s", e)
        return
    if rec:
        logger.warning(".env 缺失/损坏，已从备份恢复: %s（损坏原件: %s）",
                       rec.get("restored"), rec.get("corrupt") or "无")


def apply_env_hot_reload(env_path: "str | None" = None) -> list[str]:
    """解析 .env 应用白名单键；返回发生变化的 CONF 键名（空 = 无变化）。

    环境变量同步写原始字符串（recommend 等模块直接读 os.environ）。
    """
    path = env_path or _env_watch_path()
    _recover_env_file(path)
    kv = dict(parse_env_file(path)[0])
    changed: list[str] = []
    for env_key, (conf_key, kind) in _ENV_WATCH_KEYS.items():
        if env_key not in kv:
            continue
        os.environ[env_key] = str(kv[env_key])
        value = _env_watch_parse(kv[env_key], kind)
        if value is None:
            continue
        if conf_key and CONF.get(conf_key) != value:
            CONF[conf_key] = value
            changed.append(conf_key)
    return changed


def _reset_search_cache() -> None:
    tasks = [
        entry.get("task") for entry in _SEARCH_CACHE.values()
        if entry.get("task") and not entry["task"].done()
    ]
    for task in tasks:
        task.cancel()
    _SEARCH_CACHE.clear()


def _env_watch_stat(path: "str | None" = None):
    try:
        st = os.stat(path or _env_watch_path())
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


# 音源集合相关的 CONF 键：任一变化意味着推荐缓存里的旧源曲目可能不可播（issue #22）
_SOURCE_CONF_KEYS = {"musicdl_enabled", "netease_enabled", "lx_enabled", "online_sources", "lx_sources"}


def _cancel_daily_tasks() -> None:
    for key in list(_DAILY_TASKS):
        old = _DAILY_TASKS.pop(key, None)
        if old is not None and not old.done():
            old.cancel()


async def _env_watch_loop() -> None:
    last = _env_watch_stat()
    while True:
        try:
            await asyncio.sleep(_ENV_WATCH_INTERVAL_S)
            cur = _env_watch_stat()
            if cur is None:
                # .env 消失/被删：尝试从备份恢复（恢复后 stat 变化，下一轮走热重载）
                _recover_env_file(_env_watch_path())
                last = _env_watch_stat()
                continue
            if cur == last:
                continue
            await asyncio.sleep(_ENV_WATCH_DEBOUNCE_S)
            settled = _env_watch_stat()
            if settled != cur:
                continue  # 仍在写入，下一轮再看
            last = settled
            changed = apply_env_hot_reload()
            if changed:
                _reset_search_cache()
                if _SOURCE_CONF_KEYS & set(changed):
                    # issue #22：切换音源后当日推荐立即失效，切回歌单按新音源重建，
                    # 旧源曲目不再残留到当日结束
                    removed = dailyrec.invalidate_today_cache_all_users()
                    _cancel_daily_tasks()
                    logger.info(
                        "音源配置变化(%s)：已失效当日推荐缓存 %d 个，推荐歌单将按新音源重建",
                        ",".join(sorted(_SOURCE_CONF_KEYS & set(changed))), removed,
                    )
                logger.info(".env 热重载生效: %s", ",".join(sorted(changed)))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug("env watch loop error: %s", e)


def _source_config() -> dict:
    return {k: v for k, v in CONF.items() if k.endswith(("_enabled", "_url", "_limit", "_quality", "_sources")) or k == "online_sources"}


def _search_scope(request: Request) -> str:
    auth = [request.headers.get(k, "") for k in ("cookie", "authorization", "x-trim-music-temp-token")]
    config = _source_config()
    filters = sorted((k, v) for k, v in request.query_params.multi_items() if k not in ("page", "q", "query", "keyword"))
    return hashlib.sha256(json.dumps([auth, config, filters, request.url.path], sort_keys=True).encode()).hexdigest()


def _netease_resident_enabled() -> bool:
    """musicbox 是否应常驻为网易账号歌单供数（issue #38）。

    生效前提是账号歌单开关已开。显式常驻开关未配置时沿用本仓库旧行为
    （勾了账号歌单就常驻）；显式 false 时切源会停掉 musicbox 释放内存
    （cookie 与数据卷保留，切回不丢登录态）。"""
    if not CONF.get("netease_my_playlists"):
        return False
    resident = CONF.get("netease_playlist_resident")
    return True if resident is None else bool(resident)


def _netease_runtime_usable() -> bool:
    """网易运行期链路（取流/歌词/详情/专辑页/收藏）是否可用。

    与搜索聚合口径分开：聚合与深分页仍只认 netease_enabled。"""
    return bool(CONF.get("netease_enabled")) or _netease_resident_enabled()


def _source_enabled(guid: str) -> bool:
    source = source_from_online_guid(guid)
    if source == "netease":
        # 网易账号歌单（FNMUSIC_NETEASE_MY_PLAYLISTS）拉起 musicbox 后，网易
        # 曲目的播放/歌词/详情链路不再要求音源三选一选中网易；搜索聚合仍由
        # netease_enabled 单独控制（_aggregate_search / fetch_musicbox_search）。
        if not _netease_runtime_usable():
            return False
    elif source == "lx":
        # lx 平台白名单（online:lx:<platform>:<id>）；未配置 = 跟随 lx 服务全部已启用平台
        if not CONF.get("lx_enabled"):
            return False
        selected = CONF.get("lx_sources") or []
        if selected:
            parts = guid.split(":")
            return len(parts) >= 4 and parts[2] in selected
        return True
    elif not CONF.get("musicdl_enabled"):
        return False
    if source != "netease" and CONF.get("online_sources"):
        selected = {name.strip().lower().removesuffix("musicclient") for name in str(CONF["online_sources"]).split(",")}
        return source.lower() in selected
    return True


ONLINE_TRIAL_MARKERS = (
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


def is_playable_online_track(item: dict, require_id: bool = False, allow_paywall: bool = False) -> bool:
    """最终防线校验：过滤无音频流或试听标记的不可播曲目。"""
    if not isinstance(item, dict):
        return False

    title = str(item.get("title") or item.get("name") or item.get("song_name") or "").strip()
    if not title:
        return False

    if require_id:
        sid = str(item.get("id") or item.get("song_id") or item.get("guid") or "").strip()
        if not sid:
            return False

    # 1. 标题含试听标记
    if any(marker in title for marker in ONLINE_TRIAL_MARKERS):
        return False

    # 2. 字段试听标记
    if item.get("is_trial") is True or item.get("freeTrialInfo") or item.get("freeTrialPrivilege"):
        return False
    if int(item.get("is_free_part") or 0) != 0 or int(item.get("fail_process") or 0) == 4:
        return False

    # 3. 收费/VIP 拦截（verified 条目已由服务端完成"直链解析+Range探活"验证，可播性有实证，跳过收费元数据拦截；
    #    当 allow_paywall=True 时同样跳过收费拦截，用于逐曲探活关闭时放行第三方源候选歌曲）
    if not allow_paywall and item.get("verified") is not True:
        if int(item.get("pay_type") or 0) != 0:
            return False
        if int(item.get("pkg_price") or 0) != 0 or int(item.get("price") or 0) != 0:
            return False
        fee = item.get("fee")
        if fee is not None:
            try:
                if int(fee) not in (0, 8):
                    return False
            except (ValueError, TypeError):
                pass

    # 4. 显式不可播/无流标记
    if item.get("unplayable") is True or item.get("playable") is False:
        return False
    if item.get("has_stream") is False:
        return False

    # 5. 音频流直链校验：若带有 download_url 或 url 键，则必须合法可用，绝不能是空串或 404
    if "download_url" in item:
        d_url = str(item.get("download_url") or "").strip()
        if not d_url or not d_url.startswith(("http://", "https://")) or "404/error.html" in d_url or "error.html" in d_url:
            return False
    if "url" in item:
        u = str(item.get("url") or "").strip()
        if not u or "404/error.html" in u or "error.html" in u:
            return False

    # 6. 片段时长校验（<=35s 且带有试听迹象）
    duration = item.get("duration_s") or (item.get("duration") or 0)
    try:
        duration_s = float(duration)
        if 0 < duration_s <= 35 and ("试听" in title or item.get("is_trial")):
            return False
    except (ValueError, TypeError):
        pass

    return True


def _same_recording(left: dict, right: dict) -> bool:
    """Conservative identity: never strip live/remix/version markers."""
    for key in ("title", "artist", "version"):
        a, b = (str(x.get(key) or "").strip().casefold() for x in (left, right))
        if a != b or (key != "version" and not a):
            return False
    try:
        a, b = float(left.get("duration_s") or 0), float(right.get("duration_s") or 0)
        return math.isfinite(a) and math.isfinite(b) and a > 0 and b > 0 and abs(a - b) <= 2.0
    except (TypeError, ValueError):
        return False


def deduplicate_online_items(items: list[dict]) -> list[dict]:
    """Keep the published representative and strict recording alternatives."""
    result: list[dict] = []
    seen = set()
    for item in items:
        if not is_playable_online_track(item):
            continue
        guid = online_guid_from_item(item)
        if guid in seen:
            continue
        seen.add(guid)
        representative = next((x for x in result if _same_recording(x, item)), None)
        if representative is None:
            representative = dict(item)
            representative["_alternatives"] = list(item.get("_alternatives", []))
            result.append(representative)
        else:
            alternatives = representative.setdefault("_alternatives", [])
            if guid not in {online_guid_from_item(x) for x in alternatives}:
                alternatives.append({k: v for k, v in item.items() if k != "_alternatives"})
    return result


def play_format_from_ext(ext: str | None) -> str:
    raw = (ext or "mp3").strip().lower().lstrip(".")
    if raw.startswith("audio/"):
        raw = raw.split("/", 1)[-1]
    return _FORMAT_ALIASES.get(raw, raw or "mp3")


def _sanitize_content_disposition(value: str) -> str:
    """把 Content-Disposition 里的非 latin-1 文件名规范化为 RFC 6266/5987 格式。

    上游（官方 trim-music）在交付转码/下载文件时会在 filename="..." 填入原始中文歌名，
    同时在 filename*=UTF-8''... 填入 URL 编码的歌名。Starlette 要求所有响应头
    必须能被 latin-1 编码，否则抛出 UnicodeEncodeError 导致 500 报错。
    本函数将 filename="..." 中的非 ASCII 字符替换为安全字符，并确保 filename*= 存在。
    """
    m_star = re.search(r"filename\*=([^;]+)", value, re.IGNORECASE)
    m_plain = re.search(r'filename="([^"]+)"', value, re.IGNORECASE)
    if not m_plain:
        m_plain = re.search(r'filename=([^; ]+)', value, re.IGNORECASE)

    raw_fn = m_plain.group(1) if m_plain else "track"
    ext = "." + raw_fn.rsplit(".", 1)[-1] if "." in raw_fn else ""
    ascii_fn = re.sub(r'[^\x20-\x7e]', '_', raw_fn)
    if not ascii_fn.strip() or ascii_fn == ext:
        ascii_fn = f"track{ext}"

    if m_star:
        star_part = f"filename*={m_star.group(1).strip()}"
    else:
        quoted = quote(raw_fn, encoding="utf-8")
        star_part = f"filename*=UTF-8''{quoted}"

    disposition = value.split(";")[0].strip() or "attachment"
    return f'{disposition}; filename="{ascii_fn}"; {star_part}'


def filter_headers(headers: Any, exclude_keys: set | None = None) -> dict:
    exclude = HOP_BY_HOP | {k.lower() for k in (exclude_keys or set())}
    out = {}
    for k, v in headers.items():
        if k.lower() in exclude:
            continue
        try:
            str(v).encode("latin-1")
            out[k] = v
        except UnicodeEncodeError:
            if k.lower() == "content-disposition":
                out[k] = _sanitize_content_disposition(str(v))
            else:
                out[k] = str(v).encode("latin-1", errors="replace").decode("latin-1")
    return out


def copy_incoming_headers(request: Request) -> dict:
    """透传鉴权 Cookie / Token。Starlette 头名为小写，需显式回填以免丢失 music-token。

    authx 为新版官方前端登录后的逐请求签名头（含时间戳与随机数），
    原样转发给上游即可通过校验；切勿缓存或复用其值。"""
    headers = filter_headers(request.headers, exclude_keys={"host", "content-length"})
    headers["accept-encoding"] = "identity"
    for key in ("cookie", "authorization", "x-trim-music-temp-token", "authx"):
        val = request.headers.get(key)
        if val:
            headers[key] = val
    return headers


def get_by_path(d: Any, path: str) -> Any:
    curr = d
    for p in path.split("."):
        if isinstance(curr, dict) and p in curr:
            curr = curr[p]
        else:
            return None
    return curr


def set_by_path(d: dict, path: str, val: Any):
    parts = path.split(".")
    curr = d
    for p in parts[:-1]:
        if p not in curr or not isinstance(curr[p], dict):
            curr[p] = {}
        curr = curr[p]
    curr[parts[-1]] = val


def extract_keyword(request: Request) -> str:
    """前端打包用 q，部分调用/验收用 keyword。"""
    params = request.query_params
    return (params.get("keyword") or params.get("q") or params.get("query") or "").strip()


# 「按歌词搜」前缀词（2026-11-23 用户需求）：
#   - 直接输入「某人」            → 只按歌名/歌手搜（不再歌词撞词）
#   - 输入「搜歌词 某人」        → 关键词=某人，启用歌词搜索
# 前缀后没有内容时按普通关键词处理，避免只打「搜歌词」搜出空结果。
LYRIC_QUERY_PREFIXES = ("搜歌词", "按歌词搜", "歌词搜索", "歌词搜")


def split_lyric_keyword(keyword: str) -> tuple[str, bool]:
    """拆「搜歌词」前缀 → (干净关键词, 是否歌词模式)。

    lyric_prefix_required=False 时恢复 3.8.0 旧行为：关键词原样、歌词搜索常开。
    """
    kw = (keyword or "").strip()
    if not kw:
        return kw, False
    if not CONF.get("lyric_prefix_required"):
        return kw, bool(CONF.get("lyric_search_enabled"))
    for prefix in LYRIC_QUERY_PREFIXES:
        if kw.startswith(prefix):
            rest = kw[len(prefix):].lstrip(" :：,，、-—")
            if rest.strip():
                return rest.strip(), True
    return kw, False


def rewrite_query_keyword(query: str, keyword: str) -> str:
    """上游查询串里的 q/keyword/query 换成干净关键词，其余参数原样保留。

    前缀词不能直接透传给官方（官方会按「搜歌词 某人」去搜，什么都搜不到）。
    """
    if not query:
        return query
    pairs = parse_qsl(query, keep_blank_values=True)
    out: list[tuple[str, str]] = []
    replaced = False
    for key, value in pairs:
        if key in ("q", "keyword", "query"):
            out.append((key, keyword))
            replaced = True
        else:
            out.append((key, value))
    if not replaced:
        out.append(("q", keyword))
    return urlencode(out)


def online_guid_from_item(item: dict) -> str:
    raw_id = str(item.get("id") or "")
    src = str(item.get("source") or "")
    if raw_id.startswith("online:"):
        return raw_id
    if ":" in raw_id:
        return f"online:{raw_id}"
    return f"online:{src}:{raw_id}"


def song_id_from_online_guid(guid: str) -> str:
    if guid.startswith("online:"):
        return guid[len("online:") :]
    return guid


def is_online_guid(guid: str) -> bool:
    return bool(guid) and guid.startswith("online:")


def source_from_online_guid(guid: str) -> str:
    parts = (guid or "").split(":")
    return parts[1] if len(parts) >= 3 else ""


# 搜索结果在线条目的来源标记（仅显示，不入库不影响业务逻辑）：
# 网易盒子→[music box]，musicdl 各平台→[kuwo]/[migu]/[bilibili] 等具体短名，
# 洛雪→激活源备注名（无备注则 [lx]）。统一格式：方括号直接拼在歌名前、不带空格
# （如 [kuwo]晴天），保证同一条列表里所有在线条目的前缀形态一致。
_SOURCE_TAG_NETEASE = "[music box]"
_SOURCE_TAG_MUSICDL_LEGACY = "[dl]"   # 3.3.0 之前的统称标记，仅用于剥离历史数据
_SOURCE_TAG_LX_FALLBACK = "[lx]"
_SOURCE_TAG_VIP = "[VIP] "   # issue #57：无 VIP 权益账号的 VIP 曲目展示标记（非来源标记）

# musicdl 平台短名（与 install.sh 的 SOURCE_PLATFORM_TABLE 第 3 列同源）：
# 用于把「来源标记前缀」渲染成具体平台名，并在写回播放历史时精确剥离。
# 新增平台只需在这里补一项；未收录的平台会退回更保守的源名/legacy 标记。
_MUSICDL_SOURCE_NAMES = frozenset({
    "apple", "audius", "bilibili", "bodian", "buguyy", "ccmixter", "deezer",
    "fangpi", "fivesing", "fivesong", "fma", "gdstudio", "gequbao", "gequhai",
    "gequke", "heishan", "htqyy", "itunes", "jamendo", "jbsou", "jiosaavn",
    "joox", "kkws", "kugou", "kuwo", "leedodo", "lizhi", "lrts", "mgmp3",
    "migu", "mitu", "moov", "mp3juice", "myfreemp3", "netease", "opengameart",
    "qianqian", "qingting", "qobuz", "qq", "sgogo", "soda", "soundcloud",
    "spotify", "streetvoice", "suno", "tidal", "tunehub", "twot58",
    "wikimediacommons", "xiageba", "xiaobai", "ximalaya", "xmfwav",
    "yinyuedao", "yinyueku", "youtube",
})

# 可作为来源标记的短名形态：纯 ASCII、小写、长度受限。用于拒绝把任意方括号
# 开头的内容（如 [AI生成]、[Live]）误判成来源标记。
_SOURCE_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{1,23}")


def _lx_source_entries() -> list[dict]:
    try:
        entries = json.loads(CONF.get("lx_source_list") or "[]")
    except (TypeError, ValueError):
        return []
    return [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []


def _lx_source_remark() -> str:
    """当前激活洛雪源在 LX_SOURCE_LIST 里的备注名；未匹配或未备注返回空。"""
    url = str(CONF.get("lx_source_url") or "").strip()
    if not url:
        return ""
    for entry in _lx_source_entries():
        if str(entry.get("url") or "").strip() == url:
            return str(entry.get("name") or "").strip()
    return ""


def _tag_for_source_name(name: str) -> str:
    """把来源短名/备注名渲染成方括号标记；不适合当标记的返回空串。"""
    s = str(name or "").strip()
    if not s:
        return ""
    # 中文备注名（洛雪源）照用；ASCII 名必须像平台短名，避免把整句歌名当前缀
    if _SOURCE_NAME_RE.fullmatch(s.lower()):
        return f"[{s.lower()}]"
    if any(ch in s for ch in "[]\n\r\t") or len(s) > 32:
        return ""
    return f"[{s}]"


def source_display_prefix(src: str) -> str:
    """在线条目前缀：netease→[music box]，lx→[备注名]或[lx]，musicdl→[具体平台短名]。"""
    s = str(src or "").strip()
    if not s:
        return ""
    if s == "netease":
        return _SOURCE_TAG_NETEASE
    if s == "lx":
        remark = _lx_source_remark()
        return _tag_for_source_name(remark) or _SOURCE_TAG_LX_FALLBACK
    # musicdl 平台名只接受 ASCII 短名：中文/含方括号的脏值不进标题，
    # 否则会把整句文案当成前缀（洛雪备注名走上面的 lx 分支，允许中文）
    low = s.lower()
    if _SOURCE_NAME_RE.fullmatch(low):
        return f"[{low}]"
    return _SOURCE_TAG_MUSICDL_LEGACY


def strip_source_tag(title: str, guid: str | None = None) -> str:
    """剥离来源标记前缀（如 [kuwo]晴天 → 晴天）。

    匹配顺序：guid 精确推导 → 已知标记白名单（netease/legacy/全部 musicdl 平台
    短名/洛雪备注名）。不做泛化方括号匹配，[AI生成] 这类原生歌名不会被误伤。
    兼容 3.3.0 之前「带空格」的旧标记（[dl] 晴天）。
    """
    t = str(title or "")
    if not t.startswith("["):
        return t

    candidates: list[str] = []
    g = str(guid or "").strip()
    if g.startswith("online:"):
        head = g[len("online:"):].split(":", 1)[0].strip()
        if head == "netease":
            candidates.append(_SOURCE_TAG_NETEASE)
        elif head == "lx":
            candidates.extend(f"[{str(e.get('name') or '').strip()}]"
                              for e in _lx_source_entries() if str(e.get("name") or "").strip())
            candidates.append(_SOURCE_TAG_LX_FALLBACK)
        elif head:
            candidates.append(f"[{head}]")

    candidates.extend((_SOURCE_TAG_NETEASE, _SOURCE_TAG_MUSICDL_LEGACY,
                       _SOURCE_TAG_LX_FALLBACK, _SOURCE_TAG_VIP))
    candidates.extend(f"[{n}]" for n in sorted(_MUSICDL_SOURCE_NAMES))
    candidates.extend(f"[{str(e.get('name') or '').strip()}]"
                      for e in _lx_source_entries() if str(e.get("name") or "").strip())

    for tag in candidates:
        if tag and tag != "[]" and t.startswith(tag):
            return t[len(tag):].lstrip()
    return t


def build_online_track(item: dict, mark_source: bool = False) -> dict:
    """对齐飞牛前端 ZQ 解构 / _h() 期望：artists、album 对象、genres 数组、audioSpec、duration 毫秒。

    mark_source=True 时在 title/name 前加来源标记（仅搜索结果列表用）；
    收藏/历史/元数据等其余出口保持干净标题，业务逻辑一律不受标记影响。
    """
    guid = online_guid_from_item(item)
    src = str(item.get("source") or source_from_online_guid(guid) or "")
    title = str(item.get("title") or item.get("name") or "")
    if item.get("needs_vip") is True and title and not title.startswith(_SOURCE_TAG_VIP):
        # issue #57：无 VIP 权益账号的 VIP 曲目展示标记（与来源标记独立，所有出口
        # 可见；入库/收藏命名前经 strip_source_tag 剥离，业务不受影响）
        title = _SOURCE_TAG_VIP + title
    if mark_source:
        # 只裁两端空白：空标题/纯空白标题不加前缀，避免出现「[kuwo]」这种空壳条目
        title = title.strip()
        if title:
            prefix = source_display_prefix(src)
            # 源站歌名本身已带同名标记时不重复叠加（幂等，避免 [kuwo][kuwo]晴天）
            if prefix and not title.startswith(prefix):
                title = prefix + title
    artist = str(item.get("artist") or "")
    album = str(item.get("album") or "")
    duration_s = item.get("duration_s") or 0
    try:
        duration_s = float(duration_s)
    except (TypeError, ValueError):
        duration_s = 0
    duration_ms = int(duration_s * 1000)
    ext = str(item.get("ext") or "mp3") or "mp3"
    play_format = play_format_from_ext(ext)
    file_size = item.get("file_size") or 0
    try:
        file_size = int(file_size or 0)
    except (TypeError, ValueError):
        file_size = 0
    cover = str(item.get("cover_url") or "")
    # 路径带真实后缀，飞牛 ll() 用 path 解析 extension；封面走 guid 以便 /static/cover 拦截
    spec_path = f"online/{src}/{guid}.{play_format}"

    # 字段形状对齐官方本地条目（新版客户端解析严格：缺失 createdAt/score 等
    # 顶层字段或 artist.coverId/时间戳会导致整条目被丢弃——搜索显示空的根源之一）
    now_ts = int(time.time())
    artists_list = ([{
        "name": artist, "guid": f"{guid}:artist",
        "coverId": None, "createdAt": now_ts, "updatedAt": now_ts,
    }] if artist else [])
    album_obj = {
        "name": album,
        "guid": f"{guid}:album",
        "artists": artists_list,
        "coverId": guid,
        "releaseDate": None,
        "barcode": None,
        "createdAt": now_ts,
        "updatedAt": now_ts,
    }
    # 专辑伪装 guid 同步登记（issue #22）：客户端点击专辑时按 fake 反解分源适配详情
    register_fake_album(guid, album, item)
    audio_spec = {
        "path": spec_path,
        "format": play_format,
        "codec": play_format,
        "container": play_format,
        "duration": duration_ms,
        "size": file_size,
        "channel": 2,
        "sampleRate": 44100,
        "bitDepth": 16 if play_format in ("wav", "flac", "aiff") else None,
        "bitrate": 1411000 if play_format in ("flac", "wav", "ape", "wv") else 320000,
    }
    audio_spec = {k: v for k, v in audio_spec.items() if v is not None}

    return {
        "guid": guid,
        "id": guid,
        "title": title,
        "name": title,
        "artist": artist,
        "artists": artists_list,
        "album": album_obj,
        "albumName": album,
        "audioSpec": audio_spec,
        "duration": duration_ms,
        "duration_ms": duration_ms,
        "durationMs": duration_ms,
        "duration_s": duration_s,
        "codec": play_format,
        "codecName": play_format,
        "format": play_format,
        "ext": ext,
        "size": file_size,
        "file_size": file_size,
        "coverId": guid,
        "cover_url": cover,
        "coverUrl": cover,
        "coverURL": cover,
        "source": src,
        "is_online": True,
        "isFavorite": False,
        "isCue": False,
        # issue #57：在线曲目歌词按需可拉（resolve_online_lyric 会兜底请求源站并
        # 落盘缓存），快照/推荐/收藏/历史行没有 lyric 字段也默认展示歌词入口——
        # 否则这些入口的在线新歌一律显示「无歌词」。真无词时端点返回空串。
        "hasLyric": True,
        "genres": [],
        "accessStatus": 0,
        # 官方本地条目顶层字段对齐（新版客户端缺这些字段会丢条目）
        "score": 0.0,
        "createdAt": now_ts,
        "updatedAt": now_ts,
        "discNo": None,
        "trackNo": None,
        "isrc": None,
        "year": None,
    }


def artist_from_track(item: dict) -> str:
    if not isinstance(item, dict):
        return ""
    a = item.get("artist") or item.get("singer") or item.get("singers") or ""
    if isinstance(a, list):
        names = []
        for x in a:
            if isinstance(x, dict):
                names.append(str(x.get("name") or ""))
            else:
                names.append(str(x))
        return " ".join(n for n in names if n).strip().lower()
    if isinstance(a, dict):
        return str(a.get("name") or "").strip().lower()
    return str(a).strip().lower()


def title_from_track(item: dict) -> str:
    if not isinstance(item, dict):
        return ""
    return str(item.get("title") or item.get("name") or "").strip().lower()


def should_cache(range_header: str | None) -> bool:
    """完整拉取才落盘：无 Range，或 bytes=0-（开区间）。Safari bytes=0-1 探测不落盘。"""
    if not range_header:
        return True
    r = range_header.strip().lower()
    return bool(re.match(r"^bytes=0-$", r))


def is_range_from_zero_or_none(range_header: str | None) -> bool:
    return should_cache(range_header)


def log_stream_probe(method: str, guid: str, range_header: str | None, cached: bool) -> None:
    """在线取流探针：一行记录 Range 形态与落盘资格，供真机确认播放器取流行为。"""
    if CONF.get("stream_probe"):
        logger.info(
            "stream probe: %s %s range=%r cached=%s tee_eligible=%s",
            method, guid, range_header, cached, should_cache(range_header),
        )


def _media_stream_headers(headers: dict[str, str] | None = None) -> dict[str, str]:
    """代理自己生成的流式媒体响应共用头（issue #49）。

    X-Accel-Buffering: no 让用户自建 nginx 系反代透传流式响应，而不是把整段
    音频缓冲完才开始出字节（表现为外网点播长时间转圈甚至失败）。
    """
    base = {"Accept-Ranges": "bytes", "X-Accel-Buffering": "no"}
    base.update(headers or {})
    return base


def _range_kind(range_header: str | None) -> str:
    if not range_header:
        return "none"
    value = range_header.strip().lower()
    if value == "bytes=0-":
        return "open"
    if value.startswith("bytes=-"):
        return "suffix"
    if re.fullmatch(r"bytes=\d+-\d*", value):
        return "partial"
    return "invalid"


def _log_stream_delivery(kind: str, guid: str, range_header: str | None, outcome: str,
                         sent: int, expected: int | None, first_ms: int | None,
                         total_ms: int) -> None:
    """流式交付诊断：首块耗时/总耗时/字节数/结局（不记录任何鉴权信息）。"""
    fn_diag(
        logger,
        "stream_delivery",
        kind=kind,
        guid=guid[:80],
        range=_range_kind(range_header),
        outcome=outcome,
        bytes=sent,
        expected=expected if expected is not None else -1,
        first_ms=first_ms if first_ms is not None else -1,
        total_ms=total_ms,
    )


def cache_safe_guid(guid: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_.-]", "_", guid)


def online_file_id(guid: str) -> str:
    """online:migu:600929… → 600929…，仅用于查找旧文件，不再写进文件名。"""
    return song_id_from_online_guid(guid).rsplit(":", 1)[-1]


def safe_basename_title(title: str) -> str:
    t = re.sub(r'[/\\:\0]', "_", (title or "").strip()) or "unknown"
    t = re.sub(r"\s+", " ", t).strip(" .")
    return t[:120]


def library_basename(title: str, artist: str = "", source: str = "") -> str:
    """曲库文件名：默认"歌手 - 歌名"（无源站 id）。飞牛无标签时会用文件名当标题。

    issue #47：命名规则可经 FNMUSIC_LIBRARY_NAME_PATTERN 自定义，占位符
    {artist}/{title}/{source}；无可用歌手（缺失/unknown/与歌名相同）时占位符
    与相邻分隔符一并去除，退化为仅歌名——与默认行为一致，不出悬空" - 歌名"。"""
    title_s = safe_basename_title(title)
    artist_s = safe_basename_title(artist) if (artist or "").strip() else ""
    usable_artist = bool(artist_s and artist_s.lower() != title_s.lower() and artist_s != "unknown")
    pattern = str(CONF.get("library_name_pattern") or "").strip() or "{artist} - {title}"
    wants_artist = "{artist}" in pattern
    if wants_artist and not usable_artist:
        pattern = pattern.replace("{artist}", "")
        pattern = re.sub(r"^[\s\-—|,.·]+", "", pattern)
        pattern = re.sub(r"[\s\-—|,.·]+$", "", pattern)
    name = (pattern
            .replace("{artist}", artist_s if usable_artist else "")
            .replace("{title}", title_s)
            .replace("{source}", safe_basename_title(source) if (source or "").strip() else "online"))
    # 模板字面量里的路径分隔符/控制字符统一清洗，绝不产生子目录或异常文件名
    name = re.sub(r"[/\\:\0]", "_", name)
    if wants_artist and not usable_artist:
        # "{artist} / {title}" 这类模板：歌手缺失时连清洗后的分隔符一起去掉
        name = name.strip(" _-—|,.·")
    name = re.sub(r"\s+", " ", name).strip().strip(" .")
    return name[:200] or title_s or "unknown"


def media_ref_path(guid: str) -> str:
    return os.path.join(CONF["cache_dir"], f"{cache_safe_guid(guid)}.ref")


def _path_stem(path: str) -> str:
    root, ext = os.path.splitext(path)
    known = set(CACHE_EXTS) | {"lrc", "part"}
    if ext.lstrip(".").lower() in known:
        return root
    return path


def remember_media_path(guid: str, media_path: str) -> None:
    """记住曲库里的文件词干（不含扩展名），音频和 .lrc 共用。"""
    try:
        os.makedirs(CONF["cache_dir"], exist_ok=True)
        with open(media_ref_path(guid), "w", encoding="utf-8") as f:
            f.write(_path_stem(media_path))
    except Exception as e:
        logger.warning("Failed to remember media path for %s: %s", guid, e)


def recalled_media_stem(guid: str) -> str | None:
    ref = media_ref_path(guid)
    if not os.path.exists(ref):
        return None
    try:
        with open(ref, encoding="utf-8") as f:
            stem = _path_stem(f.read().strip())
        if stem:
            return stem
    except Exception:
        return None
    return None


def recalled_media_path(guid: str) -> str | None:
    stem = recalled_media_stem(guid)
    if not stem:
        return None
    for ext in CACHE_EXTS:
        path = f"{stem}.{ext}"
        if os.path.exists(path) and os.path.getsize(path) > 0:
            return path
    return None


def unique_library_path(directory: str, basename: str, ext: str) -> str:
    dest = os.path.join(directory, f"{basename}.{ext}")
    if not os.path.exists(dest):
        return dest
    n = 2
    while os.path.exists(os.path.join(directory, f"{basename} ({n}).{ext}")):
        n += 1
    return os.path.join(directory, f"{basename} ({n}).{ext}")


def read_media_tags(path: str) -> tuple[str, str, str]:
    """读取音频文件自带的 title/artist/album（聚合源 mp3 大多带 ID3）。

    供落盘定名时抢救元数据：所有在线兜底都失效后，源文件自己的标签是
    最后一道防线。任何异常都返回空三元组，绝不阻断落盘。
    """
    try:
        from mutagen import File as MutagenFile

        audio = MutagenFile(path, easy=True)
        if audio is None or getattr(audio, "tags", None) is None:
            return "", "", ""

        def _first(key: str) -> str:
            v = audio.tags.get(key)
            if isinstance(v, (list, tuple)):
                v = v[0] if v else ""
            return str(v or "").strip()

        return _first("title"), _first("artist"), _first("album")
    except Exception:
        return "", "", ""


def write_audio_tags(path: str, title: str, artist: str = "", album: Any = "") -> None:
    """写入 title/artist/album，飞牛扫描后用标签而不是文件名显示。

    album 可能是前端曲目对象 {name, guid, ...}；先归一成纯字符串再写入，
    避免把整个对象的文本写进专辑标签。
    """
    title, artist, album = _tag_fields({"title": title, "artist": artist, "album": album})
    if not title and not artist:
        return
    try:
        from mutagen import File as MutagenFile

        audio = MutagenFile(path, easy=True)
        if audio is None:
            return
        if getattr(audio, "tags", None) is None:
            try:
                audio.add_tags()
            except Exception:
                pass
        if title:
            audio["title"] = title
        if artist:
            audio["artist"] = artist
        if album:
            audio["album"] = album
        audio.save()
    except Exception as e:
        logger.warning("Failed to write audio tags for %s: %s", path, e)


_COVER_FETCH_TRANSPORT: "httpx.SyncBaseTransport | None" = None
_COVER_FETCH_MAX_BYTES = 10 * 1024 * 1024


def _sniff_image_mime(data: bytes) -> str:
    """魔数嗅探图片类型；非图片返回空串（Content-Type 会说谎，字节不会）。"""
    if data.startswith(b"\xFF\xD8\xFF"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return ""


def download_cover_bytes(url: str) -> "tuple[bytes, str] | None":
    """下载封面图字节（内嵌用）。非图片/超限/酷我文本假图/网络失败一律返回 None。"""
    url = str(url or "").strip()
    if not url.startswith(("http://", "https://")):
        return None
    if _KW_TEXT_COVER_HOST in url:
        return None
    try:
        kwargs: dict = {"timeout": 8.0, "follow_redirects": True}
        if _COVER_FETCH_TRANSPORT is not None:
            kwargs["transport"] = _COVER_FETCH_TRANSPORT
        with httpx.Client(**kwargs) as client:
            r = client.get(url, headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code != 200:
            return None
        data = r.content or b""
        if not data or len(data) > _COVER_FETCH_MAX_BYTES:
            return None
        mime = _sniff_image_mime(data)
        if not mime:
            return None
        return data, mime
    except Exception as e:
        logger.debug("cover fetch failed for %s: %s", url, type(e).__name__)
        return None


_COVER_FETCH_ASYNC_TRANSPORT: "httpx.AsyncBaseTransport | None" = None


async def _fetch_cover_bytes_async(url: str) -> "tuple[bytes, str] | None":
    """异步下载封面图字节（代理直出用，issue #48）。失败/非图片一律 None。"""
    url = str(url or "").strip()
    if not url.startswith(("http://", "https://")):
        return None
    if _KW_TEXT_COVER_HOST in url:
        return None
    try:
        kwargs: dict = {"timeout": 8.0, "follow_redirects": True}
        if _COVER_FETCH_ASYNC_TRANSPORT is not None:
            kwargs["transport"] = _COVER_FETCH_ASYNC_TRANSPORT
        async with httpx.AsyncClient(**kwargs) as client:
            r = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code != 200:
            return None
        data = r.content or b""
        if not data or len(data) > _COVER_FETCH_MAX_BYTES:
            return None
        mime = _sniff_image_mime(data)
        if not mime:
            return None
        return data, mime
    except Exception as e:
        logger.debug("cover proxy fetch failed for %s: %s", url, type(e).__name__)
        return None


_COVER_DISK_DIR = "covers"
_COVER_DISK_TTL_S = 7 * 86400
_COVER_DISK_MAX_FILES = 2000
_COVER_DISK_MAX_BYTES = 256 * 1024 * 1024
_COVER_DISK_CLEAN_MIN_INTERVAL_S = 300.0
_cover_disk_last_clean = 0.0
_COVER_DISK_EXT_BY_MIME = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


def _cover_disk_path(url: str, mime: str = "") -> str:
    digest = hashlib.sha1(url.encode("utf-8", "replace")).hexdigest()
    ext = _COVER_DISK_EXT_BY_MIME.get(mime, ".jpg")
    return os.path.join(CONF["cache_dir"], _COVER_DISK_DIR, f"{digest}{ext}")


def _cover_disk_gc() -> None:
    """封面磁盘缓存惰性清理：TTL 过期剔除；总量超限按最旧删除（进程级节流）。"""
    global _cover_disk_last_clean
    now = time.time()
    if now - _cover_disk_last_clean < _COVER_DISK_CLEAN_MIN_INTERVAL_S:
        return
    _cover_disk_last_clean = now
    d = os.path.join(CONF["cache_dir"], _COVER_DISK_DIR)
    try:
        entries: list[tuple[float, float, str]] = []
        total = 0
        for fname in os.listdir(d):
            fpath = os.path.join(d, fname)
            try:
                st = os.stat(fpath)
            except OSError:
                continue
            if not os.path.isfile(fpath):
                continue
            total += st.st_size
            if now - st.st_mtime > _COVER_DISK_TTL_S:
                with contextlib.suppress(OSError):
                    os.unlink(fpath)
                total -= st.st_size
                continue
            entries.append((st.st_mtime, st.st_size, fpath))
        if total <= _COVER_DISK_MAX_BYTES and len(entries) <= _COVER_DISK_MAX_FILES:
            return
        entries.sort()
        removed_bytes = 0
        target = max(total - _COVER_DISK_MAX_BYTES, 0)
        removed = 0
        for mtime, size, fpath in entries:
            if removed_bytes >= target and len(entries) - removed <= _COVER_DISK_MAX_FILES:
                break
            with contextlib.suppress(OSError):
                os.unlink(fpath)
            removed_bytes += size
            removed += 1
    except OSError as e:
        logger.debug("cover disk gc failed: %s", type(e).__name__)


def _cover_disk_read(url: str) -> "tuple[bytes, str] | None":
    fpath = ""
    for mime, ext in _COVER_DISK_EXT_BY_MIME.items():
        cand = os.path.join(CONF["cache_dir"], _COVER_DISK_DIR, f"{hashlib.sha1(url.encode('utf-8', 'replace')).hexdigest()}{ext}")
        try:
            if os.path.isfile(cand) and time.time() - os.stat(cand).st_mtime <= _COVER_DISK_TTL_S:
                fpath = cand
                break
        except OSError:
            continue
    if not fpath:
        return None
    try:
        with open(fpath, "rb") as f:
            data = f.read()
    except OSError:
        return None
    mime = _sniff_image_mime(data[:16])
    return (data, mime or "image/jpeg")


def _cover_disk_write(url: str, data: bytes, mime: str) -> None:
    d = os.path.join(CONF["cache_dir"], _COVER_DISK_DIR)
    fpath = _cover_disk_path(url, mime)
    try:
        os.makedirs(d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, fpath)
    except OSError as e:
        logger.debug("cover disk write failed: %s", type(e).__name__)
        with contextlib.suppress(OSError):
            if os.path.exists(fpath + ".tmp"):
                os.unlink(fpath + ".tmp")
        return
    _cover_disk_gc()


async def _proxied_cover_response(url: str) -> Response | None:
    """封面同源直出（issue #48）：官方手机 App 不跟随跨域 302，直接返回图片字节。

    磁盘缓存命中优先，未命中代拉源站 CDN 后落盘；失败返回 None 由调用方走
    既有回退链（网易补全/内嵌图/占位图），行为不劣于原 302 外链。
    """
    url = str(url or "").strip()
    if not url or _KW_TEXT_COVER_HOST in url:
        return None
    cached = await asyncio.to_thread(_cover_disk_read, url)
    if cached:
        data, mime = cached
    else:
        fetched = await _fetch_cover_bytes_async(url)
        if not fetched:
            return None
        data, mime = fetched
        await asyncio.to_thread(_cover_disk_write, url, data, mime)
    digest = hashlib.sha1(url.encode("utf-8", "replace")).hexdigest()
    return Response(
        content=data,
        media_type=mime,
        headers={
            "Cache-Control": "public, max-age=86400",
            "ETag": f'"{digest}"',
        },
    )


# guid → 封面直链映射（issue #48）：info 接口受网易登录态/风控抖动影响，
# App 每次刷列表都重查 info 会在抖动窗口整屏落占位图。成功直出过的封面
# 记住直链，后续请求直接走字节缓存出图，info 抖动不再影响已成功过的封面。
_COVER_GUID_URL_TTL_S = 14 * 86400
_COVER_GUID_URL_MEM: dict[str, tuple[float, str]] = {}
_COVER_GUID_URL_MEM_MAX = 8192


def _cover_guid_url_file(guid: str) -> str:
    digest = hashlib.sha1(str(guid or "").encode("utf-8", "replace")).hexdigest()
    return os.path.join(CONF["cache_dir"], _COVER_DISK_DIR, f"g_{digest}.url")


def _cover_guid_url_remember(guid: str, url: str) -> None:
    guid = str(guid or "").strip()
    url = str(url or "").strip()
    if not guid or not url.startswith(("http://", "https://")):
        return
    _COVER_GUID_URL_MEM[guid] = (time.time(), url)
    if len(_COVER_GUID_URL_MEM) > _COVER_GUID_URL_MEM_MAX:
        for k in sorted(_COVER_GUID_URL_MEM, key=lambda k: _COVER_GUID_URL_MEM[k][0])[:1024]:
            _COVER_GUID_URL_MEM.pop(k, None)


def _cover_guid_url_lookup(guid: str) -> str:
    guid = str(guid or "").strip()
    if not guid:
        return ""
    hit = _COVER_GUID_URL_MEM.get(guid)
    if hit and time.time() - hit[0] <= _COVER_GUID_URL_TTL_S:
        return hit[1]
    try:
        fpath = _cover_guid_url_file(guid)
        if time.time() - os.stat(fpath).st_mtime > _COVER_GUID_URL_TTL_S:
            return ""
        with open(fpath, "r", encoding="utf-8") as f:
            url = f.read().strip()
    except OSError:
        return ""
    if not url.startswith(("http://", "https://")):
        return ""
    _COVER_GUID_URL_MEM[guid] = (time.time(), url)
    return url


def _cover_guid_url_persist(guid: str, url: str) -> None:
    _cover_guid_url_remember(guid, url)
    fpath = _cover_guid_url_file(guid)
    try:
        os.makedirs(os.path.dirname(fpath), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(fpath), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(url)
        os.replace(tmp, fpath)
    except OSError as e:
        logger.debug("cover guid-url persist failed: %s", type(e).__name__)


def _has_embedded_cover(path: str) -> bool:
    try:
        from mutagen import File as MutagenFile

        mf = MutagenFile(path)
        tags = getattr(mf, "tags", None)
        if tags is None:
            return False
        if hasattr(tags, "pictures"):  # FLAC/APE
            return bool(tags.pictures)
        if hasattr(tags, "getall"):  # ID3
            return bool(tags.getall("APIC"))
        return bool(tags.get("covr") or tags.get("METADATA_BLOCK_PICTURE"))  # MP4/OGG
    except Exception:
        return False


def embed_audio_cover(path: str, data: bytes, mime: str) -> bool:
    """把封面字节内嵌进音频文件（MP3 APIC / FLAC Picture / MP4 covr / OGG）。

    飞牛扫描器（dhowden/tag）只认内嵌图，不读外置 cover 图片文件，内嵌是
    官方 App 显示封面的唯一途径。文件已有内嵌图（源站自带）则跳过；不支持的
    格式（wav 等）返回 False。
    """
    try:
        import base64

        from mutagen import File as MutagenFile
        from mutagen.flac import Picture
        from mutagen.id3 import APIC, ID3
        from mutagen.mp4 import MP4Cover

        audio = MutagenFile(path)
        if audio is None or _has_embedded_cover(path):
            return False
        cls = audio.__class__.__name__
        if cls == "MP3":
            try:
                id3 = ID3(path)
            except Exception:
                id3 = ID3()
            id3.delall("APIC")
            id3.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=data))
            id3.save(path, v2_version=3)
            return True
        if getattr(audio, "tags", None) is None:
            try:
                audio.add_tags()
            except Exception:
                return False
        if cls == "MP4":
            if mime not in ("image/jpeg", "image/png"):
                return False
            fmt = MP4Cover.FORMAT_PNG if mime == "image/png" else MP4Cover.FORMAT_JPEG
            audio["covr"] = [MP4Cover(data, imageformat=fmt)]
            audio.save()
            return True
        if cls == "FLAC":
            pic = Picture()
            pic.type = 3
            pic.mime = mime
            pic.desc = "Cover"
            pic.data = data
            audio.add_picture(pic)
            audio.save()
            return True
        if cls in ("OggVorbis", "OggOpus", "OggSpeex"):
            pic = Picture()
            pic.type = 3
            pic.mime = mime
            pic.desc = "Cover"
            pic.data = data
            audio["METADATA_BLOCK_PICTURE"] = [base64.b64encode(pic.write()).decode("ascii")]
            audio.save()
            return True
        return False
    except Exception as e:
        logger.debug("cover embed failed for %s: %s", path, e)
        return False


def detect_library_dir() -> str:
    """优先环境变量，否则读飞牛 music.db 的共享库路径，最后回退到仓库 cache/。"""
    explicit = str(CONF.get("library_dir") or "").strip()
    if explicit:
        return explicit
    db = str(CONF.get("music_db") or "")
    if db and os.path.exists(db):
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                rows = con.execute("SELECT path FROM shared_library ORDER BY id").fetchall()
            finally:
                con.close()
            for (path,) in rows:
                if path and os.path.isdir(path):
                    return path
        except Exception as e:
            logger.warning("Failed to read shared_library path: %s", e)
    return CONF["cache_dir"]


_TEE_SAVE_DIR_WARNED = False


def tee_save_dir() -> str:
    """边听边存落盘目录：配置路径可用则用，否则回退自动探测的曲库目录。"""
    explicit = str(CONF.get("tee_save_dir") or "").strip()
    if not explicit:
        return detect_library_dir()
    usable = False
    try:
        os.makedirs(explicit, exist_ok=True)
        usable = os.path.isdir(explicit) and os.access(explicit, os.W_OK)
    except Exception:
        usable = False
    if usable:
        return explicit
    global _TEE_SAVE_DIR_WARNED
    if not _TEE_SAVE_DIR_WARNED:
        _TEE_SAVE_DIR_WARNED = True
        logger.warning(
            "FNMUSIC_TEE_SAVE_DIR=%s 不可用（无法创建或不可写），边听边存回退到 %s",
            explicit, detect_library_dir(),
        )
    return detect_library_dir()


def iter_media_dirs() -> list[str]:
    dirs: list[str] = []
    explicit = str(CONF.get("tee_save_dir") or "").strip()
    for d in (([explicit] if explicit else []) + [detect_library_dir(), CONF["cache_dir"]]):
        if d and d not in dirs:
            dirs.append(d)
    return dirs


def adopt_library_perms(path: str) -> None:
    try:
        parent = os.path.dirname(path) or "."
        st = os.stat(parent)
        os.chown(path, st.st_uid, st.st_gid)
        os.chmod(path, 0o644)
    except Exception:
        pass


def find_cache_file(guid: str) -> str | None:
    recalled = recalled_media_path(guid)
    if recalled:
        return recalled
    safe = cache_safe_guid(guid)
    for d in iter_media_dirs():
        if not os.path.isdir(d):
            continue
        for ext in CACHE_EXTS:
            exact = os.path.join(d, f"{safe}.{ext}")
            if os.path.exists(exact) and os.path.getsize(exact) > 0:
                return exact
    return None


def promote_cache_hit(guid: str, audio_path: str) -> str:
    """旧 cache/ 音频：若曲库已有对应文件或歌词，则对齐过去。"""
    recalled = recalled_media_path(guid)
    if recalled:
        return recalled
    lib = detect_library_dir()
    try:
        if os.path.abspath(os.path.dirname(audio_path)) == os.path.abspath(lib):
            remember_media_path(guid, audio_path)
            return audio_path
    except Exception:
        return audio_path
    # Bare legacy IDs cannot prove source/track identity.
    return audio_path


def _is_rolling_cache_stem(path: str, guid: str) -> bool:
    """是否为 cache 目录下该 guid 的滚动缓存产物（cache_safe_guid 命名）。"""
    rolling = os.path.join(CONF["cache_dir"], cache_safe_guid(guid))
    try:
        return os.path.abspath(os.path.splitext(path)[0]) == os.path.abspath(rolling)
    except Exception:
        return False


def download_layout() -> str:
    layout = str(CONF.get("download_layout") or "flat").strip()
    return layout if layout in ("flat", "artist", "album", "artist_album") else "flat"


def download_subdir(root: str, artist: str = "", album: str = "") -> str:
    """按布局计算落盘子目录（下载与手动整理共用同一套目录计算与符号链接防护）。"""
    root_abs = os.path.realpath(os.path.abspath(root))
    target = layout_target_dir(root_abs, download_layout(), artist, album)
    ensure_layout_dir(root_abs, target, create_root=True)
    return target


def _existing_library_file(directory: str, basename: str) -> str | None:
    """同名（跨扩展名）曲库文件：同曲二次落盘时复用已有文件，不产生重复。"""
    for ext in CACHE_EXTS:
        candidate = os.path.join(directory, f"{basename}.{ext}")
        if os.path.exists(candidate) and os.path.getsize(candidate) > 0:
            return candidate
    return None


def _find_reusable_library_file(root: str, basename: str) -> str | None:
    """同曲已有文件保持原位复用，切换存放方式不制造重复副本。"""
    if not os.path.isdir(root):
        return None
    for base, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(name for name in dirs if not os.path.islink(os.path.join(base, name)))
        for ext in CACHE_EXTS:
            candidate = os.path.join(base, f"{basename}.{ext}")
            if (os.path.basename(candidate) in files and not os.path.islink(candidate)
                    and os.path.getsize(candidate) > 0):
                return candidate
    return None


def library_media_path(guid: str, title: str, ext: str, artist: str = "", album: str = "",
                       directory: str | None = None) -> str:
    lib = directory or detect_library_dir()
    recalled = recalled_media_path(guid)
    if recalled and not _is_rolling_cache_stem(recalled, guid):
        return recalled
    stem = recalled_media_stem(guid)
    if stem and not _is_rolling_cache_stem(stem, guid):
        return f"{stem}.{ext}"
    download_root = os.path.abspath(directory or detect_library_dir())
    lib = download_subdir(download_root, artist, album)
    os.makedirs(lib, exist_ok=True)
    basename = library_basename(title, artist, source_from_online_guid(guid) or "")
    if basename.lower() != "unknown":
        # issue #52 重复曲目：同曲（同"歌手 - 歌名"）跨 guid 二次落盘直接复用
        # 已有文件（含旧布局目录），聚合搜索多源条目/切布局不再各存一份
        existing = _existing_library_file(lib, basename) or _find_reusable_library_file(download_root, basename)
        if existing:
            return existing
    return unique_library_path(lib, basename, ext)


def find_lyric_file(guid: str) -> str | None:
    stem = recalled_media_stem(guid)
    if stem:
        sibling = f"{stem}.lrc"
        if os.path.exists(sibling) and os.path.getsize(sibling) > 0:
            return sibling
    audio = find_cache_file(guid)
    if audio:
        sibling = os.path.splitext(audio)[0] + ".lrc"
        if os.path.exists(sibling) and os.path.getsize(sibling) > 0:
            return sibling
    safe = cache_safe_guid(guid)
    for d in iter_media_dirs():
        if not os.path.isdir(d):
            continue
        exact = os.path.join(d, f"{safe}.lrc")
        if os.path.exists(exact) and os.path.getsize(exact) > 0:
            return exact
    return None


def lyric_cache_path(guid: str, title: str = "", artist: str = "") -> str:
    """歌词三档归属（音频到哪，歌词到哪）：已有歌词复用原位；有音频落在音频旁；
    无音频只落 cache（guid 命名）。绝不把曲库目录当无音频时的兜底——那会制造
    只有歌词没有音频的孤儿 .lrc（曲库在云盘上时还会产生上传流量）。
    """
    found = find_lyric_file(guid)
    if found:
        return found
    audio = find_cache_file(guid)
    if audio:
        return os.path.splitext(audio)[0] + ".lrc"
    return os.path.join(CONF["cache_dir"], f"{cache_safe_guid(guid)}.lrc")


def read_lyric_cache(guid: str) -> str:
    path = find_lyric_file(guid)
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except Exception as e:
        logger.warning("Failed to read lyric cache %s: %s", path, e)
        return ""


def write_lyric_cache(guid: str, text: str, title: str = "", artist: str = "") -> None:
    text = (text or "").strip()
    if not text:
        return
    if text == read_lyric_cache(guid):
        return
    path = lyric_cache_path(guid, title=title, artist=artist)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    part_path = f"{path}.{uuid4().hex[:8]}.part"
    try:
        with open(part_path, "w", encoding="utf-8") as f:
            f.write(text)
            f.write("\n")
        os.replace(part_path, path)
        adopt_library_perms(path)
        remember_media_path(guid, path)
    except Exception as e:
        logger.warning("Failed to write lyric cache %s: %s", path, e)
        if os.path.exists(part_path):
            try:
                os.remove(part_path)
            except Exception:
                pass


def promote_shadow_lyric(guid: str, audio_path: str) -> None:
    """音频落曲库后，把 cache 里的影子歌词（无音频时代的 guid 命名副本）提升为
    音频旁 sidecar，词曲贴身；曲库已有 sidecar 时不覆盖。跨文件系统时退化为复制。
    """
    dest = os.path.splitext(audio_path)[0] + ".lrc"
    if os.path.exists(dest):
        return
    shadow = os.path.join(CONF["cache_dir"], f"{cache_safe_guid(guid)}.lrc")
    if not os.path.exists(shadow):
        return
    try:
        os.replace(shadow, dest)
    except OSError:
        try:
            shutil.copyfile(shadow, dest)
            os.remove(shadow)
        except Exception as e:
            logger.warning("shadow lyric promote failed for %s: %s", guid, e)
            return
    adopt_library_perms(dest)


async def cache_lyrics_from_musicdl(musicdl_client: httpx.AsyncClient, guid: str) -> dict | None:
    """与音频 tee 并行：把 musicdl /info 里的 LRC 落到曲库同目录 sidecar。"""
    song_id = song_id_from_online_guid(guid)
    try:
        r = await musicdl_client.get("/info", params={"id": song_id}, timeout=10.0)
        if r.status_code != 200:
            return None
        data = r.json()
        if not (isinstance(data, dict) and data.get("ok") is not False):
            return None
        write_lyric_cache(
            guid,
            str(data.get("lyric") or ""),
            title=str(data.get("title") or ""),
            artist=str(data.get("artist") or ""),
        )
        return data
    except Exception as e:
        logger.warning("lyric sidecar fetch failed for %s: %s", guid, e)
        return None


async def resolve_online_lyric(request: Request, guid: str) -> str:
    """本地 .lrc 优先；没有再向源站要，拿到就落盘。"""
    cached = read_lyric_cache(guid)
    if cached:
        return cached

    if not _source_enabled(guid):
        return ""
    src = source_from_online_guid(guid)
    if src == "netease":
        musicbox_client = get_musicbox_client(request.app)
        raw_song_id = song_id_from_online_guid(guid)
        song_id = raw_song_id.split(":")[-1]
        try:
            r = await musicbox_client.get(f"/api/v1/song/{song_id}/lyric", timeout=10.0)
            if r.status_code == 200:
                res_data = r.json()
                if isinstance(res_data, dict) and res_data.get("ok") is not False:
                    l_data = res_data.get("data")
                    if isinstance(l_data, dict):
                        lyric_text = str(l_data.get("lyric") or "").strip()
                        if lyric_text:
                            info = await _online_info(request, guid)
                            write_lyric_cache(
                                guid,
                                lyric_text,
                                title=str((info or {}).get("title") or ""),
                                artist=str((info or {}).get("artist") or ""),
                            )
                            return lyric_text
        except Exception as e:
            logger.warning("musicbox lyric fetch failed for %s: %s", guid, e)
        return ""

    data = await _online_info(request, guid)
    text = str((data or {}).get("lyric") or "").strip()
    if text:
        write_lyric_cache(
            guid,
            text,
            title=str((data or {}).get("title") or ""),
            artist=str((data or {}).get("artist") or ""),
        )
    return text


def media_type_for_ext(ext: str) -> str:
    return {
        "mp3": "audio/mpeg",
        "flac": "audio/flac",
        "wav": "audio/wav",
        "ogg": "audio/ogg",
        "opus": "audio/ogg",
        "m4a": "audio/mp4",
        "aac": "audio/aac",
        "ape": "audio/x-ape",
        "wv": "audio/x-wavpack",
        "dsf": "audio/x-dsd",
        "dff": "audio/x-dff",
        "tta": "audio/x-tta",
        "wma": "audio/x-ms-wma",
        "aiff": "audio/aiff",
    }.get(ext.lower(), "application/octet-stream")


def ext_from_content_type(content_type: str) -> str:
    ct = (content_type or "").lower()
    if "flac" in ct:
        return "flac"
    if "wavpack" in ct or "x-wv" in ct:
        return "wv"
    if "wav" in ct or "wave" in ct:
        return "wav"
    if "opus" in ct:
        return "opus"
    if "ogg" in ct:
        return "ogg"
    if "ape" in ct:
        return "ape"
    if "aiff" in ct:
        return "aiff"
    if "mp4" in ct or "m4a" in ct:
        return "m4a"
    if "aac" in ct:
        return "aac"
    if "mpeg" in ct or "mp3" in ct:
        return "mp3"
    return play_format_from_ext(ct.split("/")[-1] if "/" in ct else "mp3")


def parse_http_range(range_header: str | None, file_size: int) -> tuple[int, int] | None:
    if not range_header:
        return None
    m = re.match(r"bytes=(\d*)-(\d*)", range_header.strip(), re.I)
    if not m:
        return None
    start_s, end_s = m.group(1), m.group(2)
    if start_s == "" and end_s == "":
        return None
    if start_s == "":
        suffix = int(end_s)
        start = max(file_size - suffix, 0)
        end = file_size - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s else file_size - 1
    end = min(end, file_size - 1)
    if start < 0 or start >= file_size or start > end:
        return None
    return start, end


def serve_file_with_range(path: str, range_header: str | None, media_type: str,
                          extra_headers: dict | None = None, delivery_kind: str | None = None,
                          delivery_guid: str | None = None) -> Response:
    file_size = os.path.getsize(path)
    rng = parse_http_range(range_header, file_size)

    def iter_file(offset: int, length: int) -> AsyncGenerator[bytes, None]:
        async def gen() -> AsyncGenerator[bytes, None]:
            started = time.monotonic()
            first_ms = None
            sent = 0
            outcome = "complete"
            try:
                remaining = length
                with open(path, "rb") as fp:
                    fp.seek(offset)
                    while remaining > 0:
                        chunk = fp.read(min(64 * 1024, remaining))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                        if first_ms is None:
                            first_ms = int((time.monotonic() - started) * 1000)
                        sent += len(chunk)
                        yield chunk
            except (GeneratorExit, asyncio.CancelledError):
                outcome = "client_closed"
                raise
            except Exception:
                outcome = "error"
                raise
            finally:
                total_ms = int((time.monotonic() - started) * 1000)
                if delivery_kind:
                    _log_stream_delivery(delivery_kind, delivery_guid or "unknown", range_header,
                                         outcome, sent, length, first_ms, total_ms)

        return gen()

    extra = extra_headers or {}
    if rng is None:
        headers = _media_stream_headers(
            {
                "Content-Type": media_type,
                "Content-Length": str(file_size),
            }
        )
        headers.update(extra)
        return StreamingResponse(
            iter_file(0, file_size),
            status_code=200,
            headers=headers,
        )

    start, end = rng
    length = end - start + 1
    headers = _media_stream_headers(
        {
            "Content-Type": media_type,
            "Content-Length": str(length),
            "Content-Range": f"bytes {start}-{end}/{file_size}",
        }
    )
    headers.update(extra)
    return StreamingResponse(
        iter_file(start, length),
        status_code=206,
        headers=headers,
    )


def get_upstream_client(fastapi_app: FastAPI) -> httpx.AsyncClient:
    client = getattr(fastapi_app.state, "upstream_client", None)
    if client is None:
        transport = httpx.AsyncHTTPTransport(uds=CONF["upstream_sock"])
        client = httpx.AsyncClient(transport=transport, base_url="http://unix", timeout=30.0)
        fastapi_app.state.upstream_client = client
    return client


def get_musicdl_client(fastapi_app: FastAPI) -> httpx.AsyncClient:
    client = getattr(fastapi_app.state, "musicdl_client", None)
    if client is None:
        client = httpx.AsyncClient(base_url=CONF["musicdl_url"], timeout=45.0)
        fastapi_app.state.musicdl_client = client
    return client


def get_musicbox_client(fastapi_app: FastAPI) -> httpx.AsyncClient:
    client = getattr(fastapi_app.state, "musicbox_client", None)
    if client is None:
        client = httpx.AsyncClient(base_url=CONF["musicbox_url"], timeout=20.0)
        fastapi_app.state.musicbox_client = client
    return client


def get_lx_client(fastapi_app: FastAPI) -> httpx.AsyncClient:
    client = getattr(fastapi_app.state, "lx_client", None)
    if client is None:
        client = httpx.AsyncClient(base_url=CONF["lx_url"], timeout=25.0)
        fastapi_app.state.lx_client = client
    return client


def get_llm_client(fastapi_app: FastAPI) -> httpx.AsyncClient:
    client = getattr(fastapi_app.state, "llm_client", None)
    if client is None:
        client = httpx.AsyncClient(timeout=dailyrec.LLM_TIMEOUT_S)
        fastapi_app.state.llm_client = client
    return client


async def forward_to_upstream(request: Request, client: httpx.AsyncClient) -> Response:
    url_path = request.url.path
    if request.url.query:
        url_path = f"{url_path}?{request.url.query}"

    headers = copy_incoming_headers(request)
    body = await request.body()

    req = client.build_request(
        method=request.method,
        url=url_path,
        headers=headers,
        content=body if body else None,
    )
    resp = await client.send(req, stream=True)
    resp_headers = filter_headers(resp.headers, exclude_keys={"content-length", "content-encoding"})
    # 上游请求强制 accept-encoding: identity，其 Content-Length 即精确字节数；原样
    # 透传可让依赖总长度的播放内核走定长帧（对齐官方直连行为）。无 body 的状态
    # 码不能带；上游无视 identity 仍压缩时长度描述的是编码体，透传必错位，弃用。
    content_length = resp.headers.get("content-length")
    content_encoding = (resp.headers.get("content-encoding") or "").strip().lower()
    if (content_length and content_encoding in ("", "identity")
            and resp.status_code >= 200 and resp.status_code not in (204, 304)):
        resp_headers["content-length"] = content_length

    async def body_stream() -> AsyncGenerator[bytes, None]:
        try:
            async for chunk in resp.aiter_bytes():
                yield chunk
        finally:
            await resp.aclose()

    return StreamingResponse(
        body_stream(),
        status_code=resp.status_code,
        headers=resp_headers,
    )


async def fetch_upstream_envelope(request: Request, client: httpx.AsyncClient) -> Response | dict:
    """透传上游并解析 JSON 信封。失败时返回 Response，成功返回 dict。"""
    url_path = request.url.path
    if request.url.query:
        url_path = f"{url_path}?{request.url.query}"
    headers = copy_incoming_headers(request)
    body = await request.body()
    req = client.build_request(
        method=request.method,
        url=url_path,
        headers=headers,
        content=body if body else None,
    )
    resp = await client.send(req)
    resp_headers = filter_headers(resp.headers, exclude_keys={"content-length", "content-encoding"})
    if resp.status_code != 200:
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            headers=resp_headers,
            media_type=resp.headers.get("content-type"),
        )
    try:
        payload = resp.json()
    except Exception:
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            headers=resp_headers,
            media_type=resp.headers.get("content-type"),
        )
    if not isinstance(payload, dict):
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            headers=resp_headers,
            media_type=resp.headers.get("content-type"),
        )
    payload["_ext_headers"] = resp_headers
    return payload


async def _musicdl_search_request(client: httpx.AsyncClient, keyword: str, limit: int, sources: str | None = None) -> dict | None:
    """musicdl 搜索的原始请求（不过 gate）。gate 路径走 fetch_musicdl_search；
    歌词源二跳直调本函数——二跳词是合成词非用户词，无新旧词竞态，且须避开
    gate 的同用户串行排队才能在聚合 deadline 内完成。"""
    params: dict[str, Any] = {"keyword": keyword, "limit": limit}
    selected_sources = CONF["online_sources"] if sources is None else sources
    if selected_sources:
        params["sources"] = selected_sources
    timeout = max(1.0, float(CONF.get("search_timeout") or 15))
    try:
        r = await client.get("/search", params=params, timeout=timeout)
        if r.status_code == 200:
            data = r.json()
            if isinstance(data, dict):
                if data.get("errors"):
                    logger.warning("musicdl search partial errors: %s", data.get("errors"))
                raw_items = data.get("items")
                if isinstance(raw_items, list):
                    data["items"] = [it for it in raw_items if is_playable_online_track(it)]
                return data
    except Exception as e:
        logger.warning("Failed to fetch online search from musicdl: %s", e)
    return None


async def fetch_musicdl_search(client: httpx.AsyncClient, keyword: str, limit: int, sources: str | None = None) -> dict | None:
    if not keyword:
        return None
    scope = _FETCH_SCOPE.get()

    async def _query():
        return await _musicdl_search_request(client, keyword, limit, sources)

    return await _MUSICDL_SEARCH_GATE.run(scope, keyword, _query)


async def fetch_musicbox_search(client: httpx.AsyncClient, keyword: str, limit: int) -> list[dict] | None:
    if not keyword:
        return None
    scope = _FETCH_SCOPE.get()

    async def _query():
        return await _musicbox_search_request(client, keyword, limit)

    return await _MUSICBOX_SEARCH_GATE.run(scope, keyword, _query)


async def _musicbox_search_request(client: httpx.AsyncClient, keyword: str, limit: int) -> list[dict] | None:
    try:
        r = await client.get(
            "/api/v1/search",
            params={"keyword": keyword, "limit": limit, "type": "song"},
            timeout=20.0,
        )
        if r.status_code != 200:
            return None
        data = r.json()
        if not isinstance(data, dict) or data.get("ok") is False:
            return None
        raw_list = data.get("data")
        if not isinstance(raw_list, list):
            return None
        items = []
        song_ids = []
        for it in raw_list:
            if not isinstance(it, dict):
                continue
            if not is_playable_online_track(it):
                continue
            sid = str(it.get("song_id") or it.get("id") or "")
            if not sid:
                continue
            title = str(it.get("song_name") or it.get("title") or it.get("name") or "")
            artist = str(it.get("artist") or "")
            album = str(it.get("album_name") or it.get("album") or "")
            duration = it.get("duration") or 0
            try:
                duration_s = float(duration)
            except (TypeError, ValueError):
                duration_s = 0.0
            quality = str(it.get("quality") or "").upper()
            ext = "flac" if any(q in quality for q in ("SQ", "HR", "无损")) else "mp3"
            items.append({
                "id": f"netease:{sid}",
                "source": "netease",
                "title": title,
                "version": str(it.get("version") or ""),
                "artist": artist,
                "album": album,
                "duration_s": duration_s,
                "ext": ext,
                "cover_url": "",
                "lyric": "",
            })
            song_ids.append(sid)

        if song_ids:
            try:
                detail_resp = await client.get(
                    "/api/v1/songs/detail",
                    params={"ids": ",".join(song_ids)},
                    timeout=15.0,
                )
                if detail_resp.status_code == 200:
                    detail_json = detail_resp.json()
                    if isinstance(detail_json, dict) and detail_json.get("ok") is not False:
                        detail_list = detail_json.get("data")
                        if isinstance(detail_list, list):
                            detail_map = {}
                            for d_item in detail_list:
                                if isinstance(d_item, dict):
                                    d_sid = str(d_item.get("song_id") or d_item.get("id") or "")
                                    if d_sid:
                                        detail_map[d_sid] = d_item
                            for item in items:
                                raw_sid = item["id"].split(":", 1)[-1]
                                d_info = detail_map.get(raw_sid)
                                if d_info:
                                    pic_url = str(d_info.get("album_pic_url") or "")
                                    if pic_url:
                                        item["cover_url"] = pic_url
                                    if d_info.get("has_sq") or d_info.get("has_hr"):
                                        item["ext"] = "flac"
            except Exception as detail_err:
                logger.warning("Failed to fetch songs detail for %s: %s", keyword, detail_err)

        return [it for it in items if is_playable_online_track(it)]
    except Exception as e:
        logger.warning("Failed to fetch musicbox search: %s", e)
        return None


class _SearchItems(list):
    """List-compatible normalized results with source degradation metadata."""
    def __init__(self, items, partial=False):
        super().__init__(items)
        self.partial = partial


async def fetch_lx_search(client: httpx.AsyncClient, keyword: str, limit: int, sources: "list[str] | str | None" = None) -> list[dict]:
    """洛雪音乐源搜索：返回统一 item（id = "lx:<source>:<identifier>"）。

    sources：平台白名单（列表或逗号串），None = 用 CONF["lx_sources"]；空 = 跟随 lx 服务配置。
    """
    if not keyword:
        return None  # type: ignore[return-value]
    scope = _FETCH_SCOPE.get()

    async def _query():
        return await _lx_search_request(client, keyword, limit, sources, scope)

    return await _LX_SEARCH_GATE.run(scope, keyword, _query)


async def _lx_search_request(client: httpx.AsyncClient, keyword: str, limit: int, sources, scope: str) -> list[dict]:
    params: dict[str, Any] = {
        "keyword": keyword,
        "limit": limit,
        "probe": 1 if CONF.get("search_probe") else 0,
    }
    selected = CONF.get("lx_sources") if sources is None else sources
    if isinstance(selected, str):
        selected = [s.strip() for s in selected.split(",") if s.strip()]
    if selected:
        params["sources"] = ",".join(selected)
    timeout = max(1.0, float(CONF.get("search_timeout") or 15))
    headers = {_SCOPE_HEADER: scope} if scope else None
    try:
        r = await client.get(
            "/api/v1/search",
            params=params,
            headers=headers,
            timeout=timeout,
        )
        if r.status_code != 200:
            return None
        data = r.json()
        if not isinstance(data, dict) or data.get("ok") is False:
            return None
        raw_list = data.get("items")
        if not isinstance(raw_list, list):
            return None
        items = []
        allow_paywall = not bool(CONF.get("search_probe"))
        for it in raw_list:
            if not isinstance(it, dict):
                continue
            if not is_playable_online_track(it, allow_paywall=allow_paywall):
                continue
            tid = str(it.get("id") or "")
            if not tid:
                continue
            duration = it.get("duration_s") or 0
            try:
                duration_s = float(duration)
            except (TypeError, ValueError):
                duration_s = 0.0
            try:
                file_size = int(it.get("file_size") or 0)
            except (TypeError, ValueError):
                file_size = 0
            items.append({
                "id": tid,
                "source": "lx",
                "lx_source": str(it.get("lx_source") or ""),
                "version": str(it.get("version") or ""),
                "title": str(it.get("title") or it.get("name") or ""),
                "artist": str(it.get("artist") or ""),
                "album": str(it.get("album") or ""),
                "duration_s": duration_s,
                "ext": str(it.get("ext") or "mp3") or "mp3",
                "cover_url": str(it.get("cover_url") or ""),
                "file_size": file_size,
                "lyric": "",
                "verified": it.get("verified") is True,
            })
        return _SearchItems([it for it in items if is_playable_online_track(it, allow_paywall=allow_paywall)], partial=bool(data.get("errors")))
    except Exception as e:
        logger.warning("Failed to fetch online search from lxmusic: %s", e)
        return None


# 音质档（从低到高）：网易 = musicbox QUALITY_WHITELIST 全集；
# lx = 洛雪源脚本三档（128k/320k/flac 对应 standard/high/lossless）
_NETEASE_QUALITY_LADDER = ["standard", "higher", "exhigh", "lossless", "hires", "jymaster"]
_LX_QUALITY_LADDER = ["standard", "high", "lossless"]

# 七档播放音质 → 洛雪三档参数（standard=128k / high=320k / lossless=flac）序列。
# 洛雪侧无 192k/Hi-Res 独立档，higher 落到 128k、无损家族统一封顶 flac；
# quality_ladder 自目标档逐级下降，这里再去重成 lxmusic 可接受的参数序列。
_LX_TIER_OF = {
    "standard": ("standard",),
    "higher": ("standard",),
    "exhigh": ("high", "standard"),
    "lossless": ("lossless", "high", "standard"),
    "hires": ("lossless", "high", "standard"),
    "jymaster": ("lossless", "high", "standard"),
    "sky": ("lossless", "high", "standard"),
}


def _lx_quality_seq() -> "list[str]":
    seq: list[str] = []
    for q in qp.quality_ladder(str(CONF.get("play_quality") or "lossless")):
        for tier in _LX_TIER_OF[q]:
            if tier not in seq:
                seq.append(tier)
    return seq or ["standard"]


def quality_order(ladder: "list[str] | tuple[str, ...]", mode: "str | None", primary: "str | None" = None) -> list[str]:
    """按音质模式排档序（ladder 从低到高）。

    high（默认）：锚定 primary（缺省取最高档）向下逐级，失败逐级降档；
    balanced：取中间档（偶数档取中间偏高），失败先向下再向上；
    smooth：从低到高，优先最省流量的档。
    """
    seq = [q for q in ladder if q]
    if not seq:
        return []
    mode = str(mode or "high").strip().lower()
    if mode == "smooth":
        return list(seq)
    if mode == "balanced":
        mid = len(seq) // 2
        return [seq[mid]] + list(reversed(seq[:mid])) + seq[mid + 1:]
    if primary in seq:
        idx = seq.index(primary)
    else:
        idx = len(seq) - 1
    return [seq[idx]] + list(reversed(seq[:idx]))


# issue #54：UA 敏感 CDN（实测酷我）按 User-Agent 差异放行/拒绝——lxmusic 探活
# 统一用 Chrome PC UA 验链，代理实际取流必须带同一 UA，否则「探活通过、播放
# 403」。此常量与 lxmusic-service 的 UA_PC 逐字符一致（跨服务门禁测试锁定）。
_LX_MEDIA_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36")


# issue #56：网易 CDN 同样存在无 UA 间歇拒绝——转码路径此前单独补过 UA，播放
# 出流路径缺失导致首播被 CDN 拒掉、App 数秒后自动跳歌。播放/转码/下载统一带
# 同款 Chrome PC UA，与洛雪取流口径一致。
_MEDIA_UA_PC = _LX_MEDIA_UA


def _lx_media_headers(resolved: "dict | None") -> dict[str, str]:
    """洛雪直链取流请求头：白名单透传解析结果 Referer/UA 并兜底探活同款 UA。

    出流/后台整轨下载等调用点共用，保证与探活一致的请求上下文；旧版解析结果
    headers 可能为空，兜底 UA 保证不再裸奔 httpx 默认头。"""
    headers: dict[str, str] = {}
    for key, value in ((resolved or {}).get("headers") or {}).items():
        if key.lower() in ("referer", "user-agent"):
            headers[key] = str(value)
    headers.setdefault("User-Agent", _LX_MEDIA_UA)
    return headers


# 洛雪直链钉住：窗口型播放内核 seek/暂停续播会让每个 Range 分片都重新解析，
# 同曲有效期内复用同一条已验链直链，避免重复消耗音源解析额度、也防止两次
# 解析给出不同 rendition 导致带偏移续拉错位。TTL 与 lxmusic probe_fresh_s 同量级。
_LX_URL_PIN: "dict[str, tuple[dict, float]]" = {}
_LX_URL_PIN_MAX = 512
_LX_URL_PIN_TTL_S = 600.0
_LX_URL_CONFIG: "tuple | None" = None


def _lx_url_pin_drop(song_id: str) -> None:
    _LX_URL_PIN.pop(str(song_id), None)


def _lx_url_pin_store(song_id: str, resolved: dict) -> None:
    now = time.monotonic()
    if len(_LX_URL_PIN) >= _LX_URL_PIN_MAX:
        for k in [k for k, v in _LX_URL_PIN.items() if v[1] <= now]:
            _LX_URL_PIN.pop(k, None)
        if len(_LX_URL_PIN) >= _LX_URL_PIN_MAX:
            oldest = min(_LX_URL_PIN, key=lambda k: _LX_URL_PIN[k][1])
            _LX_URL_PIN.pop(oldest, None)
    _LX_URL_PIN[str(song_id)] = (resolved, now + _LX_URL_PIN_TTL_S)


# issue #54：失败冷却。刚确认打不开的曲目短时间内重试只会重复出网解析、白烧
# 音源额度——冷却窗内快速失败；非冷却路径（钉链命中/首次解析）完全不受影响，
# 网络抖动恢复后自然到期照常重试，额度消耗有界化。
_LX_FAIL_COOLDOWN: "dict[str, float]" = {}
_LX_FAIL_COOLDOWN_S = 60.0
_LX_FAIL_COOLDOWN_MAX = 1024


def _lx_failure_mark(song_id: str) -> None:
    now = time.monotonic()
    if len(_LX_FAIL_COOLDOWN) >= _LX_FAIL_COOLDOWN_MAX:
        for k in [k for k, v in _LX_FAIL_COOLDOWN.items() if v <= now]:
            _LX_FAIL_COOLDOWN.pop(k, None)
        if len(_LX_FAIL_COOLDOWN) >= _LX_FAIL_COOLDOWN_MAX:
            oldest = min(_LX_FAIL_COOLDOWN, key=lambda k: _LX_FAIL_COOLDOWN[k])
            _LX_FAIL_COOLDOWN.pop(oldest, None)
    _LX_FAIL_COOLDOWN[str(song_id)] = now + _LX_FAIL_COOLDOWN_S


def _lx_failure_active(song_id: str) -> bool:
    until = _LX_FAIL_COOLDOWN.get(str(song_id))
    if until is None:
        return False
    if time.monotonic() >= until:
        _LX_FAIL_COOLDOWN.pop(str(song_id), None)
        return False
    return True


async def resolve_lx_url(client: httpx.AsyncClient, song_id: str, fresh: bool = False) -> "dict | None":
    """洛雪音乐源直链解析：song_id 形如 "lx:kg:<hash>"。

    fresh=True 旁路钉链强制重新解析（确认钉住直链已失效时使用）；此时命中失败
    冷却窗直接快速失败，不再重复出网消耗音源额度。"""
    key = str(song_id)
    if fresh and _lx_failure_active(key):
        fn_diag(logger, "lx_fresh_cooldown", guid=key[:80])
        return None
    if not fresh:
        pin = _LX_URL_PIN.get(key)
        if pin and pin[1] > time.monotonic():
            return pin[0]
        if pin:
            _LX_URL_PIN.pop(key, None)
    qualities = _lx_quality_seq()

    for q in qualities:
        try:
            r = await client.get(
                "/api/v1/track/url",
                params={"id": song_id, "quality": q},
                # 略高于 lxmusic 端点总预算（LX_URL_TIMEOUT，默认 20s）：让端点自己
                # 返回 404/502 完成降档缓存，而不是在 proxy 侧掐断后反复重解析
                timeout=22.0,
            )
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, dict) and data.get("ok") is not False:
                    inner = data.get("data")
                    if isinstance(inner, dict) and inner.get("url"):
                        _lx_url_pin_store(key, inner)
                        return inner
        except Exception as e:
            logger.warning("resolve_lx_url error for %s (quality=%s): %s", song_id, q, e)
    return None


# 网易直链钉住（移植上游 v2.8.0 issue #50，2026-10-12 实测断流根因）：
# 每个 Range 分片都重新 resolve，quality 阶梯两次可能给出不同 rendition
# （实测同曲 Range 请求拿 flac、全量请求拿 mp3）——新旧文件字节布局不同，
# 带偏移的续拉错位即"播几十秒断"。同首歌在直链有效期内钉住同一条 URL。
# 网易返回 expi=1200s，pin TTL 取 1100s 留余量；单曲播放远小于该值。
_NETEASE_URL_PIN: "dict[str, tuple[str, float]]" = {}
_NETEASE_URL_PIN_MAX = 512
_NETEASE_URL_PIN_TTL_S = 1100.0

# 共享取链（移植上游 cc4d92f，issue #56 首播跳歌）：同曲并发只解析一次，
# 等待者 shield 同一个 Task；整条阶梯共用一个预算（5 档 x 5s 串行会吃满
# App 起播耐心），超预算按失败处理让调用方走重试/换源路径。
_NETEASE_URL_INFLIGHT: "dict[tuple, asyncio.Task]" = {}
_NETEASE_URL_BUDGET_S = 30.0
# 首播预热：metadata 请求时顺手把直链解析好，等客户端真正发起流请求时已钉住。
# 单独记账，避免预热钉链在音质配置变更后残留（rendition 已不可比）。
_NETEASE_PREFETCH: "set[asyncio.Task]" = set()
_NETEASE_PREHEATED_PINS: "dict[str, tuple[str, float]]" = {}
_NETEASE_URL_CONFIG = None


def _netease_url_pin_drop(song_id: str) -> None:
    key = str(song_id)
    _NETEASE_URL_PIN.pop(key, None)
    _NETEASE_PREHEATED_PINS.pop(key, None)


def _netease_url_pin_store(song_id: str, url: str, ttl: float) -> None:
    """写入钉链并做容量治理：先清已过期项，仍满则淘汰最早过期者。"""
    now = time.monotonic()
    if len(_NETEASE_URL_PIN) >= _NETEASE_URL_PIN_MAX:
        for k in [k for k, v in _NETEASE_URL_PIN.items() if v[1] <= now]:
            _NETEASE_URL_PIN.pop(k, None)
            _NETEASE_PREHEATED_PINS.pop(k, None)
        if len(_NETEASE_URL_PIN) >= _NETEASE_URL_PIN_MAX:
            oldest = min(_NETEASE_URL_PIN, key=lambda k: _NETEASE_URL_PIN[k][1])
            _NETEASE_URL_PIN.pop(oldest, None)
            _NETEASE_PREHEATED_PINS.pop(oldest, None)
    _NETEASE_URL_PIN[str(song_id)] = (url, now + ttl)


def _cancel_netease_resolutions() -> list:
    """取消在飞解析与预热任务（音质配置变更时调用：旧 rendition 不可复用）。"""
    tasks = list(_NETEASE_URL_INFLIGHT.values()) + list(_NETEASE_PREFETCH)
    for task in tasks:
        if not task.done():
            task.cancel()
    _NETEASE_URL_INFLIGHT.clear()
    _NETEASE_PREFETCH.clear()
    return tasks


def _sync_netease_quality() -> None:
    """音质配置热重载后旧直链不可比：清在飞任务与预热钉链，普通钉链按 expi 自然过期。"""
    global _NETEASE_URL_CONFIG, _LX_URL_CONFIG
    config = (CONF.get("play_quality"),)
    if _LX_URL_CONFIG != config:
        _LX_URL_CONFIG = config
        _LX_URL_PIN.clear()
    if _NETEASE_URL_CONFIG == config:
        return
    if _NETEASE_URL_CONFIG is not None:
        _cancel_netease_resolutions()
        for song_id, pin in list(_NETEASE_PREHEATED_PINS.items()):
            if _NETEASE_URL_PIN.get(song_id) == pin:
                _NETEASE_URL_PIN.pop(song_id, None)
        _NETEASE_PREHEATED_PINS.clear()
    _NETEASE_URL_CONFIG = config


async def resolve_netease_url(client: httpx.AsyncClient, song_id: str, refresh: bool = False,
                              prefetch: bool = False) -> str | None:
    """带钉住的取链：有效期内同曲复用同一 URL（防换 rendition 断流）。

    refresh=True 弃钉强制重解析（重试路径用）；prefetch=True 表示这是首播预热，
    结果参与"预热钉链"记账（音质变更时统一下掉）。
    """
    _sync_netease_quality()
    key = str(song_id)
    if not prefetch:
        _NETEASE_PREHEATED_PINS.pop(key, None)
    try:
        gate_key = (asyncio.get_running_loop(), key)
    except RuntimeError:  # 同步上下文（无事件循环）：退化直连解析，不共享
        url = await _resolve_netease_url_uncached(client, key)
        if url:
            _netease_url_pin_store(key, url, _NETEASE_URL_PIN_TTL_S)
        return url
    task = _NETEASE_URL_INFLIGHT.get(gate_key)
    if task is not None and not task.done():
        result = await asyncio.shield(task)
        if not prefetch:
            _NETEASE_PREHEATED_PINS.pop(key, None)
        fn_diag(logger, "netease_resolve_wait", song_id=key)
        return result
    observed_pin = _NETEASE_URL_PIN.get(key)
    if not refresh and observed_pin and time.monotonic() < observed_pin[1]:
        return observed_pin[0]
    fresh = refresh or observed_pin is not None

    async def run() -> "str | None":
        started = time.monotonic()
        try:
            result = await asyncio.wait_for(
                _resolve_netease_url_uncached(client, key, fresh=fresh), _NETEASE_URL_BUDGET_S)
        except asyncio.TimeoutError:
            fn_diag(logger, "netease_resolve_timeout", song_id=key,
                    budget_ms=int(_NETEASE_URL_BUDGET_S * 1000))
            return None
        if result:
            # 钉住由共享任务统一落账：所有等待者拿到的是同一条 rendition
            _netease_url_pin_store(key, result, _NETEASE_URL_PIN_TTL_S)
            if prefetch:
                pin = _NETEASE_URL_PIN.get(key)
                if pin:
                    _NETEASE_PREHEATED_PINS[key] = pin
        fn_diag(logger, "netease_resolve", song_id=key, fresh=fresh,
                prefetch=prefetch, ms=int((time.monotonic() - started) * 1000), ok=bool(result))
        return result

    task = asyncio.get_running_loop().create_task(run())
    _NETEASE_URL_INFLIGHT[gate_key] = task

    def finish(done) -> None:
        if _NETEASE_URL_INFLIGHT.get(gate_key) is done:
            _NETEASE_URL_INFLIGHT.pop(gate_key, None)
        if not done.cancelled():
            done.exception()

    task.add_done_callback(finish)
    return await asyncio.shield(task)


def _prefetch_netease(request: Request, guid: str) -> None:
    """首播预热（issue #56）：metadata 请求时并行取链，客户端起播时直链已在手。"""
    try:
        _sync_netease_quality()
        if source_from_online_guid(guid) != "netease" or not _source_enabled(guid):
            return
        if find_cache_file(guid):
            return
        song_id = song_id_from_online_guid(guid).split(":")[-1]
        pin = _NETEASE_URL_PIN.get(song_id)
        if pin and pin[1] > time.monotonic():
            return
        gate_key = (asyncio.get_running_loop(), song_id)
        if gate_key in _NETEASE_URL_INFLIGHT:
            return
        # 上限保护：预热是锦上添花，不能挤占真实播放请求的解析档位
        if len(_NETEASE_PREFETCH) >= 2 or len(_NETEASE_URL_INFLIGHT) >= 16:
            return

        async def warm() -> None:
            if len(_NETEASE_URL_INFLIGHT) >= 16:
                return
            await resolve_netease_url(get_musicbox_client(request.app), song_id, prefetch=True)

        task = asyncio.get_running_loop().create_task(warm())
        _NETEASE_PREFETCH.add(task)

        def finish(done) -> None:
            _NETEASE_PREFETCH.discard(done)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(finish)
        fn_diag(logger, "netease_prefetch", guid=guid)
    except Exception as exc:  # noqa: BLE001  # 预热失败绝不影响 metadata 主流程
        logger.debug("netease prefetch skipped: %s", type(exc).__name__)


async def _resolve_netease_url_uncached(client: httpx.AsyncClient, song_id: str,
                                         fresh: bool = False) -> str | None:
    qualities = qp.quality_ladder(str(CONF.get("play_quality") or "lossless"))

    for q in qualities:
        try:
            params = {"quality": q}
            if fresh:
                # 仅强制刷新/已见失效钉链时旁路 musicbox 负缓存；普通冷请求保留
                params["fresh"] = "1"
            # issue #56：阶梯逐档串行解析，单档 10s 会吃满 App 起播耐心（首播跳歌
            # 主因之一）——收紧到 5s，失败档快速降档；命中档位缓存时毫秒级返回
            r = await client.get(f"/api/v1/song/{song_id}/url", params=params, timeout=5.0)
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, dict) and data.get("ok") is not False:
                    inner = data.get("data")
                    if isinstance(inner, dict):
                        code = inner.get("code")
                        url = inner.get("url")
                        if code == 200 and url:
                            return str(url)
        except Exception as e:
            logger.warning("resolve_netease_url error for %s (quality=%s): %s", song_id, q, e)
    return None


def ensure_search_list(upstream_json: dict) -> list:
    """保证 data.list 存在，本地 0 条时仍能追加在线条目。"""
    data = upstream_json.get("data")
    if not isinstance(data, dict):
        data = {}
        upstream_json["data"] = data
    target = get_by_path(upstream_json, CONF["search_list_path"])
    if isinstance(target, list):
        return target
    for key in ("list", "items", "tracks", "records"):
        if isinstance(data.get(key), list):
            if key != "list":
                data["list"] = data[key]
            return data["list"]
    data["list"] = []
    if "total" not in data:
        data["total"] = 0
    return data["list"]


def merge_online_tracks(
    upstream_json: dict,
    online_data: list[dict] | dict | None,
    page: int = 1,
    size: int = 50,
    selected: bool = False,
) -> dict:
    target_list = ensure_search_list(upstream_json)
    if not online_data:
        return upstream_json

    if isinstance(online_data, dict):
        raw_items = online_data.get("items", [])
    elif isinstance(online_data, list):
        raw_items = online_data
    else:
        raw_items = []

    if not raw_items:
        return upstream_json

    existing_keys = set()
    for item in target_list:
        t = title_from_track(item)
        a = artist_from_track(item)
        if t and a:
            existing_keys.add((t, a))

    online_limit = CONF["online_limit"]
    if not selected:
        start = 0 if page == 1 else online_limit + (page - 2) * size
        raw_page = raw_items[start:start + (online_limit if page == 1 else size)]
    else:
        raw_page = raw_items
    filtered_online = []
    for online_item in raw_page:
        if not is_playable_online_track(online_item, require_id=True):
            continue
        ot = str(online_item.get("title") or online_item.get("name") or "").strip().lower()
        oa = str(online_item.get("artist") or "").strip().lower()
        if ot and oa and (ot, oa) in existing_keys:
            continue
        filtered_online.append(online_item)

    page_online = filtered_online

    for it in page_online:
        # 搜索结果在线条目带来源标记；merge_online_tracks 仅被 search_track 调用
        target_list.append(build_online_track(it, mark_source=True))

    parts = CONF["search_list_path"].split(".")
    parent = upstream_json
    for p in parts[:-1]:
        if isinstance(parent, dict) and p in parent:
            parent = parent[p]
    if isinstance(parent, dict):
        orig_total = parent.get("total")
        if not isinstance(orig_total, int):
            orig_total = len(target_list) - len(page_online)
        parent["total"] = orig_total + sum(1 for item in raw_items if is_playable_online_track(item, require_id=True) and (title_from_track(item), artist_from_track(item)) not in existing_keys)

    return upstream_json


_FAKE_GUID_REVERSE: dict[str, str] = {}
_REGISTRY_WARMED = False
_ONLINE_ID_RE = re.compile(r"online:[A-Za-z0-9_:\-]+")


def fake_official_guid(real_guid: str) -> str:
    """在线 guid 确定性映射为官方 32-hex 形态。

    官方 App 会按 id 格式过滤条目（非 32-hex 的 online: 前缀 id 整条被丢弃，
    症状为收藏/播放历史列表空白或条目消失），且要求收藏/播放回读的 guid 与
    客户端自身持有的一致，因此所有下发的在线 id 必须统一伪装成官方形态。
    """
    fake = hashlib.md5(f"fnmusic-ext::{real_guid}".encode()).hexdigest()
    _FAKE_GUID_REVERSE.setdefault(fake, real_guid)
    return fake


# 专辑伪装 guid 登记表（issue #22）：fake 32-hex → 专辑元信息。
# 与 _FAKE_GUID_REVERSE 同生命周期（内存 + ensure_registry_warm 磁盘重建）；
# /search/album 的在线专辑锚点额外落盘持久化（这类锚点不存在于任何快照存储，
# 重启后 warm 重建不到，见 _persist_album_registry/_load_album_registry_persisted）。
_FAKE_ALBUM_REGISTRY: dict[str, dict] = {}
_ALBUM_REGISTRY_PATH = (
    os.environ.get("FNMUSIC_ALBUM_REGISTRY", "").strip()
    or os.path.join(_HOME, "album_registry.json")
)
_ALBUM_REGISTRY_PERSIST_MAX = 256
_ALBUM_REGISTRY_TTL_S = 14 * 86400
_ALBUM_PERSIST_MIN_INTERVAL_S = 5.0
_ALBUM_PERSIST_LAST = 0.0


def _album_name_from_obj(track_obj: dict) -> str:
    """从曲目对象（VO 快照或 info 形状）提取专辑名。"""
    album = track_obj.get("album")
    if isinstance(album, dict):
        return str(album.get("name") or "").strip()
    return str(track_obj.get("albumName") or track_obj.get("album") or "").strip()


def _person_name(value: Any) -> str:
    """歌手字段：字符串原样，对象取 name，列表取第一个有名字的成员。"""
    if isinstance(value, dict):
        return str(value.get("name") or "").strip()
    if isinstance(value, list):
        for item in value:
            name = _person_name(item)
            if name:
                return name
        return ""
    return str(value or "").strip()


def _tag_fields(info: dict | None) -> tuple[str, str, str]:
    """落盘/历史用的标题、歌手、专辑。恒为纯字符串。

    推荐歌单等前端曲目里 album 是 {name, guid, artists, coverId}，
    不能 str() 整个对象。对象 name 为空时再看 albumName。
    """
    src = info if isinstance(info, dict) else {}
    title_raw = src.get("title")
    if isinstance(title_raw, dict) or not str(title_raw or "").strip():
        title = _person_name(title_raw) or _person_name(src.get("name"))
    else:
        title = str(title_raw).strip()
    artist = _person_name(src.get("artist")) or _person_name(src.get("artists"))
    album = _album_name_from_obj(src) or str(src.get("albumName") or "").strip()
    return title, artist, album


def _cover_url_of(info: dict | None) -> str:
    src = info if isinstance(info, dict) else {}
    return str(src.get("cover_url") or src.get("coverUrl") or src.get("coverURL") or "").strip()


def _item_meta_richness(it: dict) -> int:
    """条目元数据丰富度：title/album 各 1 分。用于"更全的快照覆盖残缺的"合并。"""
    it = it if isinstance(it, dict) else {}
    return int(bool(str(it.get("title") or "").strip())) + int(bool(str(it.get("album") or "").strip()))


def _persist_album_registry(force: bool = False) -> None:
    """把内存专辑登记表落盘（节流 + 上限 + TTL），供重启后 ensure_registry_warm 恢复。

    只持久化 persist=True 的登记（/search/album 的在线专辑锚点与聚合代表曲目），
    而非全部曲目衍生登记——后者可从收藏/历史/推荐缓存重建，落盘只会膨胀。
    """
    global _ALBUM_PERSIST_LAST
    now = time.monotonic()
    if not force and now - _ALBUM_PERSIST_LAST < _ALBUM_PERSIST_MIN_INTERVAL_S:
        return
    _ALBUM_PERSIST_LAST = now
    try:
        os.makedirs(os.path.dirname(_ALBUM_REGISTRY_PATH) or ".", exist_ok=True)
        now_ts = int(time.time())
        entries = []
        for entry in _FAKE_ALBUM_REGISTRY.values():
            if not entry.get("persist"):
                continue
            entries.append({
                "track_guid": str(entry.get("track_guid") or ""),
                "source": str(entry.get("source") or ""),
                "album": str(entry.get("album") or ""),
                "album_id": str(entry.get("album_id") or ""),
                "item": entry.get("item") if isinstance(entry.get("item"), dict) else {},
                "saved_at": now_ts,
            })
        payload = {"version": 1, "savedAt": now_ts, "entries": entries[-_ALBUM_REGISTRY_PERSIST_MAX:]}
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(_ALBUM_REGISTRY_PATH) or ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            os.replace(tmp, _ALBUM_REGISTRY_PATH)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
    except Exception as e:
        logger.debug("album registry persist failed: %s", type(e).__name__)


def _load_album_registry_persisted() -> int:
    """重启后从磁盘恢复 /search/album 登记的在线专辑（跨会话可反解，消除
    "重启后点旧搜索结果进专辑回落官方无此专辑"的窗口）。返回恢复条数。"""
    try:
        with open(_ALBUM_REGISTRY_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return 0
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return 0
    cutoff = time.time() - _ALBUM_REGISTRY_TTL_S
    restored = 0
    for row in entries:
        if not isinstance(row, dict):
            continue
        track_guid = str(row.get("track_guid") or "")
        saved_at = row.get("saved_at")
        if not track_guid or (isinstance(saved_at, (int, float)) and saved_at < cutoff):
            continue
        fake = fake_official_guid(f"{track_guid}:album")
        if fake in _FAKE_ALBUM_REGISTRY:
            continue
        _FAKE_ALBUM_REGISTRY[fake] = {
            "source": str(row.get("source") or source_from_online_guid(track_guid)),
            "album": str(row.get("album") or ""),
            "track_guid": track_guid,
            "item": row.get("item") if isinstance(row.get("item"), dict) else {},
            "album_id": str(row.get("album_id") or ""),
            "persist": True,
        }
        restored += 1
    return restored


def register_fake_album(
    track_guid: str, album_name: str, item: dict | None = None, album_id: str = "", persist: bool = False
) -> None:
    """登记专辑伪装 guid → (source, 专辑名, 所属曲目条目)，供专辑详情拦截反解。

    曲目 VO 构造时同步登记（build_online_track 统一挂接，搜索/推荐/收藏/历史
    全路径覆盖）；假 id 是确定性 md5，重启后由 ensure_registry_warm 从收藏/
    历史/歌单附加/推荐缓存重建时同样登记，保证跨会话可反解。
    album_id：netease 真实专辑 id（/search/album 在线专辑直达详情用，可空）。
    persist：/search/album 的在线专辑登记传 True——这类锚点不落在任何持久快照里，
    重启后无法由 warm 重建，必须落盘（其余曲目衍生登记不需要，避免写放大）。
    """
    src = source_from_online_guid(track_guid)
    if not src:
        return
    fake = fake_official_guid(f"{track_guid}:album")
    entry = _FAKE_ALBUM_REGISTRY.get(fake)
    if entry is None:
        _FAKE_ALBUM_REGISTRY[fake] = {
            "source": src,
            "album": str(album_name or "").strip(),
            "track_guid": track_guid,
            "item": dict(item) if isinstance(item, dict) and item else {},
            "album_id": str(album_id or ""),
            "persist": bool(persist),
        }
        if persist:
            _persist_album_registry()
        return
    # 已登记：残缺快照可被更全的后到登记覆盖——首次解析失败时 build_metadata_payload
    # 会用 stub（仅 id/source，issue #28 真机复现）先占位，若"首个非空即终"，
    # 之后的全量信息永远进不来，专辑合成/封面/命名全部拿到残缺条目。
    if album_name and not entry.get("album"):
        entry["album"] = str(album_name).strip()
    if album_id and not entry.get("album_id"):
        entry["album_id"] = str(album_id)
    if isinstance(item, dict) and item:
        cur = entry.get("item") if isinstance(entry.get("item"), dict) else {}
        if _item_meta_richness(item) > _item_meta_richness(cur):
            entry["item"] = dict(item)
    if persist:
        # 更新路径同样尝试落盘（节流 5s/次；更全的专辑名/album_id/item 需要跟着持久化）
        if not entry.get("persist"):
            entry["persist"] = True
        _persist_album_registry()


def resolve_fake_album(candidate: str) -> dict | None:
    """客户端回传的专辑伪装 guid → 登记条目；非伪装专辑（含官方 guid）返回 None。"""
    if not candidate:
        return None
    fake = candidate[6:] if candidate.startswith("track_") else candidate
    if not re.fullmatch(r"[0-9a-f]{32}", fake or ""):
        return None
    ensure_registry_warm()
    entry = _FAKE_ALBUM_REGISTRY.get(fake)
    if entry is None:
        # 专辑登记丢失（如旧会话仅命中曲目反查表）：按确定性映射重建最小条目
        real = _FAKE_GUID_REVERSE.get(fake) or ""
        if real.endswith(":album") and is_online_guid(real):
            track_guid = real[: -len(":album")]
            entry = {
                "source": source_from_online_guid(track_guid),
                "album": "",
                "track_guid": track_guid,
                "item": {},
            }
            _FAKE_ALBUM_REGISTRY[fake] = entry
    return entry or None


def album_entry_from_real_guid(real_guid: str) -> "dict | None":
    """真实形态专辑 guid（"online:...:album"）→ 登记条目；封面拦截按 cover_url 直出用。"""
    raw = str(real_guid or "")
    if not raw.endswith(":album"):
        return None
    fake = fake_official_guid(raw)
    return _FAKE_ALBUM_REGISTRY.get(fake)


def _register_fakes_from_items(items) -> None:
    for it in items or []:
        if not isinstance(it, dict):
            continue
        g = str(it.get("guid") or "")
        nested = it.get("track") if isinstance(it.get("track"), dict) else None
        if is_online_guid(g):
            fake_official_guid(g)
            # 专辑假 id 一并登记（issue #22）：收藏/历史/歌单附加/推荐缓存里的
            # 快照带专辑名，重建时保住专辑详情的反解依据
            src_obj = nested if nested is not None else it
            register_fake_album(g, _album_name_from_obj(src_obj), _snapshot_to_info(src_obj))
        elif nested is not None:
            _register_fakes_from_items([nested])


def _iter_registry_jsons(directory: str):
    """列出目录下的 json 文件（含一层子目录，兼容 recommend_cache/<user>/x.json）。"""
    try:
        for name in sorted(os.listdir(directory)):
            path = os.path.join(directory, name)
            if name.endswith(".json") and os.path.isfile(path):
                yield path
            elif os.path.isdir(path):
                for sub in sorted(os.listdir(path)):
                    if sub.endswith(".json"):
                        yield os.path.join(path, sub)
    except Exception:
        return


def _register_fakes_from_recommend_bundle(data) -> None:
    if not isinstance(data, dict):
        return
    _register_fakes_from_items(data.get("tracks"))
    playlist = data.get("playlist")
    if isinstance(playlist, dict):
        for key in ("guid", "coverId"):
            g = str(playlist.get(key) or "")
            if is_online_guid(g):
                fake_official_guid(g)


def _register_fakes_from_plt(data) -> bool:
    """playlist_tracks 存储：items 是 {歌单guid: [条目]} 字典形状，逐桶注册曲目假 id。"""
    if isinstance(data, dict) and isinstance(data.get("items"), dict):
        for bucket in data["items"].values():
            _register_fakes_from_items(bucket)
        return True
    return False


def ensure_registry_warm() -> None:
    """从收藏/历史/歌单附加/推荐缓存重建 fake→real 映射（假 id 是确定性 md5，可完整重建）。

    服务重启后内存注册表为空，而客户端仍持有重启前学到的假 id；此时上报的
    播放/收藏事件若反解失败会被当作官方事件透传而丢失。收藏与历史存储里
    出现过的 guid 覆盖客户端会回传的曲目假 id；歌单附加条目同理；推荐缓存
    里的歌单/曲目 guid 覆盖客户端会回传的歌单封面假 id（歌单 coverId 也走伪装下发）。
    """
    global _REGISTRY_WARMED
    if _REGISTRY_WARMED:
        return
    _REGISTRY_WARMED = True
    for directory in (CONF.get("fav_dir") or os.path.join(_HOME, "online_favorites"),
                      CONF.get("plt_dir") or os.path.join(_HOME, "playlist_tracks"),
                      dailyrec.play_history_dir(),
                      dailyrec.recommend_cache_dir(),
                      nmpl.cache_dir(),
                      pubpl.cache_dir(),
                      histpl.cache_dir()):
        for path in _iter_registry_jsons(directory):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                continue
            if isinstance(data, dict) and data.get("tracks") is not None:
                _register_fakes_from_recommend_bundle(data)
                continue
            if _register_fakes_from_plt(data):
                continue
            _register_fakes_from_items(data.get("items") if isinstance(data, dict) else data)
    # /search/album 的在线专辑锚点（不在任何快照存储里）从落盘登记恢复
    try:
        _load_album_registry_persisted()
    except Exception as e:
        logger.debug("album registry restore failed: %s", type(e).__name__)


def resolve_real_guid(candidate: str) -> str:
    if not candidate:
        return candidate
    if candidate in _FAKE_GUID_REVERSE:
        return _FAKE_GUID_REVERSE[candidate]
    if candidate.startswith("track_") and len(candidate) > 6:
        stripped = candidate[6:]
        if stripped in _FAKE_GUID_REVERSE:
            return _FAKE_GUID_REVERSE[stripped]
        if re.fullmatch(r"[0-9a-f]{32}", stripped):
            ensure_registry_warm()
            if stripped in _FAKE_GUID_REVERSE:
                return _FAKE_GUID_REVERSE[stripped]
    if re.fullmatch(r"[0-9a-f]{32}", candidate or ""):
        ensure_registry_warm()
        if candidate in _FAKE_GUID_REVERSE:
            return _FAKE_GUID_REVERSE[candidate]
    return candidate


def disguise_client_json(obj):
    """递归把客户端可见数据里的 online: 前缀 id 全部替换为官方 32-hex 形态。

    所有下发出口（搜索/元数据/歌词/收藏/历史/每日推荐曲目）统一伪装；
    入口（extract_guid/create/delete/event）经 resolve_real_guid 反解回真实 guid。
    coverId 按官方惯例带 track_ 前缀；字符串内嵌的 guid（如 audioSpec.path）
    一并替换。纯内存变换，不落盘、不触碰官方库，restore 后自然消失。
    """
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if isinstance(v, str) and v.startswith("online:"):
                if k in ("coverId", "cover_id"):
                    out[k] = "track_" + fake_official_guid(v)
                else:
                    out[k] = fake_official_guid(v)
            else:
                out[k] = disguise_client_json(v)
        return out
    if isinstance(obj, list):
        return [disguise_client_json(x) for x in obj]
    if isinstance(obj, str):
        return _ONLINE_ID_RE.sub(lambda m: fake_official_guid(m.group(0)), obj)
    return obj


def extract_guid(request: Request, path_guid: str | None = None) -> str:
    if path_guid:
        return resolve_real_guid(path_guid)
    return resolve_real_guid(
        request.query_params.get("guid")
        or request.query_params.get("trackGUID")
        or request.query_params.get("trackGuid")
        or request.query_params.get("coverId")
        or request.query_params.get("id")
        or request.query_params.get("trackId")
        or ""
    )


async def extract_guid_from_body(request: Request) -> str:
    guid = extract_guid(request)
    if guid:
        return guid
    try:
        body = await request.json()
    except Exception:
        return ""
    if isinstance(body, dict):
        return resolve_real_guid(str(
            body.get("guid")
            or body.get("trackGUID")
            or body.get("trackGuid")
            or body.get("id")
            or body.get("trackId")
            or ""
        ))
    return ""


def empty_ok() -> JSONResponse:
    return JSONResponse(content={"code": 0, "msg": "ok", "data": {}})


def build_lyric_list_payload(guid: str, lyric_text: str) -> dict:
    """对齐飞牛 $n.lyric.list → xr(list, preferred)。

    每条需有非空 content；source=2 表示 EXTERNAL_LRC（非内嵌，不强制 offset）。
    """
    text = (lyric_text or "").strip()
    if not text:
        return {"code": 0, "msg": "ok", "data": {"list": [], "preferred": ""}}
    lyric_guid = f"{guid}:lyric"
    now = int(time.time())
    item = {
        "guid": lyric_guid,
        "content": text,
        "source": 2,
        "isLRC": True,
        "offset": 0,
        "createdAt": now,
        "updatedAt": now,
    }
    return {
        "code": 0,
        "msg": "ok",
        "data": {"list": [item], "preferred": lyric_guid},
    }


def stub_online_info(guid: str) -> dict:
    song_id = song_id_from_online_guid(guid)
    return {
        "id": song_id,
        "source": source_from_online_guid(guid),
        "title": "",
        "artist": "",
        "album": "",
        "duration_s": 0,
        "ext": "mp3",
        "file_size": 0,
        "cover_url": "",
        "lyric": "",
    }


def build_metadata_payload(guid: str, data: dict | None) -> dict:
    """飞牛 resolveTrackPlayback._h() 会无防护读取 data.track.genres.join / album / artists。

    缺 genres 或 album 不是对象时直接抛错，播放器跳过且不会请求 stream。
    """
    info = dict(data or {})
    info.setdefault("id", song_id_from_online_guid(guid))
    info.setdefault("source", source_from_online_guid(guid))
    vo = build_online_track(info)
    album_obj = vo["album"] if isinstance(vo.get("album"), dict) else {
        "name": str(vo.get("album") or ""),
        "guid": f"{guid}:album",
        "artists": vo.get("artists") or [],
        "coverId": guid,
    }
    track = {
        "guid": guid,
        "id": guid,
        "title": vo.get("title") or "",
        "artists": vo.get("artists") or [],
        "album": album_obj,
        "genres": list(vo.get("genres") or []),
        "duration": vo.get("duration") or 0,
        "coverId": guid,
        "coverUrl": vo.get("coverUrl") or "",
        "format": vo.get("format") or "mp3",
        "hasLyric": bool(vo.get("hasLyric") or info.get("lyric")),
        "isFavorite": False,
        "isCue": False,
        "accessStatus": 0,
        "audioSpec": vo["audioSpec"],
    }
    return {
        "code": 0,
        "msg": "ok",
        "data": {
            **vo,
            "guid": guid,
            "id": guid,
            "album": album_obj,
            "audioSpec": vo["audioSpec"],
            "track": track,
        },
    }


def _conf_log_value(key: str, value: Any) -> Any:
    lowered = key.lower()
    if any(part in lowered for part in _REDACT_KEY_PARTS):
        return "***" if value else ""
    return value


def _background_jobs_enabled() -> bool:
    """后台任务只在真实服务环境启用（takeover 注入 FNMUSIC_BACKGROUND_JOBS=1）；
    默认关闭，单元测试与手动导入 app 永不触发，避免误扫真实曲库目录。
    """
    return os.environ.get("FNMUSIC_BACKGROUND_JOBS", "").lower() in ("1", "true", "yes")


async def _lyric_orphan_sweeper() -> None:
    """启动即清一次、之后每 30 分钟复扫：清掉本插件写进曲库、音频已消失的孤儿
    .lrc（安全边界见 cache_gc.sweep_orphan_lyrics，用户自有歌词永不触碰）。
    """
    while True:
        try:
            dirs: list[str] = []
            for d in (tee_save_dir(), detect_library_dir()):
                if d and d not in dirs and d != CONF["cache_dir"]:
                    dirs.append(d)
            removed = await asyncio.to_thread(sweep_orphan_lyrics, CONF["cache_dir"], dirs)
            if removed:
                logger.info("orphan lyric sweep removed %d file(s): %s", len(removed), removed)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("orphan lyric sweep failed: %s", e)
        await asyncio.sleep(1800)


@asynccontextmanager
async def lifespan(fastapi_app: FastAPI):
    logger.info("=== fnmusic-ext v%s configuration ===", get_version())
    for k, v in CONF.items():
        logger.info("  %s = %s", k, _conf_log_value(k, v))
    logger.info("  llm_enabled = %s", dailyrec.llm_enabled())
    logger.info("==================================")

    sweeper_task = asyncio.create_task(_lyric_orphan_sweeper()) if _background_jobs_enabled() else None
    env_task = asyncio.create_task(_env_watch_loop()) if (
        _background_jobs_enabled() and CONF.get("env_watch", True)
    ) else None
    created_upstream = False
    created_musicdl = False
    created_musicbox = False
    created_lx = False
    created_llm = False

    if getattr(fastapi_app.state, "upstream_client", None) is None:
        fastapi_app.state.upstream_client = httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=CONF["upstream_sock"]),
            base_url="http://unix",
            timeout=30.0,
        )
        created_upstream = True

    if getattr(fastapi_app.state, "musicdl_client", None) is None:
        fastapi_app.state.musicdl_client = httpx.AsyncClient(
            base_url=CONF["musicdl_url"],
            timeout=45.0,
        )
        created_musicdl = True

    if getattr(fastapi_app.state, "musicbox_client", None) is None:
        fastapi_app.state.musicbox_client = httpx.AsyncClient(
            base_url=CONF["musicbox_url"],
            timeout=20.0,
        )
        created_musicbox = True

    if getattr(fastapi_app.state, "lx_client", None) is None:
        fastapi_app.state.lx_client = httpx.AsyncClient(
            base_url=CONF["lx_url"],
            timeout=25.0,
        )
        created_lx = True

    if getattr(fastapi_app.state, "llm_client", None) is None:
        fastapi_app.state.llm_client = httpx.AsyncClient(timeout=dailyrec.LLM_TIMEOUT_S)
        created_llm = True

    try:
        yield
    finally:
        tasks = [entry["task"] for entry in _SEARCH_CACHE.values() if entry.get("task") and not entry["task"].done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if sweeper_task:
            sweeper_task.cancel()
            await asyncio.gather(sweeper_task, return_exceptions=True)
        if env_task:
            env_task.cancel()
            await asyncio.gather(env_task, return_exceptions=True)
        if created_upstream and getattr(fastapi_app.state, "upstream_client", None):
            await fastapi_app.state.upstream_client.aclose()
            fastapi_app.state.upstream_client = None
        if created_musicdl and getattr(fastapi_app.state, "musicdl_client", None):
            await fastapi_app.state.musicdl_client.aclose()
            fastapi_app.state.musicdl_client = None
        if created_musicbox and getattr(fastapi_app.state, "musicbox_client", None):
            await fastapi_app.state.musicbox_client.aclose()
            fastapi_app.state.musicbox_client = None
        if created_lx and getattr(fastapi_app.state, "lx_client", None):
            await fastapi_app.state.lx_client.aclose()
            fastapi_app.state.lx_client = None
        if created_llm and getattr(fastapi_app.state, "llm_client", None):
            await fastapi_app.state.llm_client.aclose()
            fastapi_app.state.llm_client = None


app = FastAPI(title="fnmusic-ext", lifespan=lifespan)


@app.middleware("http")
async def log_client_requests(request: Request, call_next):
    """记录 /music/ 请求的方法/路径/状态/UA，供 App 端兼容问题远程定位。

    不记 query（guid 无必要），UA 折叠空白并截断，配合 takeover 日志白名单的固定格式。
    """
    response = await call_next(request)
    if request.url.path.startswith("/music/"):
        ua = re.sub(r"\s+", " ", request.headers.get("user-agent") or "-")[:100]
        if CONF.get("search_log_query") and request.url.path.startswith("/music/api/v1/search"):
            # query 截断（App 搜索兼容定位用）；takeover 白名单按固定格式放行
            logger.info(
                "search request %s %s?%s status=%s ua=%s",
                request.method,
                request.url.path,
                request.url.query[:120],
                response.status_code,
                ua,
            )
        logger.info(
            "client request %s %s status=%s ua=%s",
            request.method,
            request.url.path,
            response.status_code,
            ua,
        )
    return response


@app.get("/_ext/livez")
async def ext_livez():
    return {"ok": True, "service": "fnmusic-ext", "pid": os.getpid()}


@app.get("/_ext/healthz")
async def ext_healthz(request: Request):
    async def probe(name: str, client: httpx.AsyncClient, path: str) -> dict:
        try:
            response = await asyncio.wait_for(client.get(path, timeout=2.0), timeout=2.4)
            healthy = response.status_code < 500 if name == "upstream" else response.status_code == 200
            detail: dict = {"status": "ok" if healthy else "fail", "http_status": response.status_code}
            if name != "upstream" and healthy:
                try:
                    payload = response.json()
                    if isinstance(payload, dict):
                        detail["dependency"] = payload
                        if payload.get("ok") is False:
                            detail["status"] = "fail"
                    else:
                        detail["status"] = "fail"
                except ValueError:
                    detail["status"] = "fail"
                    detail["error"] = "invalid health JSON"
            return detail
        except Exception as exc:
            return {"status": "fail", "error": type(exc).__name__}

    checks = [("upstream", True, get_upstream_client, "/music/api/v1/search/track?keyword=healthz_probe"),
              ("musicdl", CONF.get("musicdl_enabled"), get_musicdl_client, "/healthz"),
              ("musicbox", CONF.get("netease_enabled"), get_musicbox_client, "/healthz"),
              ("lxmusic", CONF.get("lx_enabled"), get_lx_client, "/healthz")]
    enabled = [(name, getter, path) for name, on, getter, path in checks if on]
    results = await asyncio.gather(*(probe(name, getter(request.app), path) for name, getter, path in enabled))
    details = {name: {"status": "disabled"} for name, on, _, _ in checks if not on}
    details.update({name: result for (name, _, _), result in zip(enabled, results)})
    statuses = {name: value["status"] for name, value in details.items()}
    failed = [name for name, status in statuses.items() if status == "fail"]
    source_ok = any(statuses[name] == "ok" for name in ("musicdl", "musicbox", "lxmusic"))
    return {"ok": statuses["upstream"] == "ok" and source_ok, "version": get_version(),
            **statuses, "llm": "enabled" if dailyrec.llm_enabled() else "disabled",
            "recommend": {
                "mode": "per-user: source-slot -> llm -> local-random",
                "netease": bool(CONF.get("netease_enabled")),
                "lx": bool(CONF.get("lx_enabled")),
                "llm": "enabled" if dailyrec.llm_enabled() else "disabled",
                "source_slot_claimed": dailyrec.source_slot_claimed(),
                "recent": dailyrec.last_recommend_summary(),
            },
            "degraded": bool(failed), "failures": failed, "details": details}


@app.get("/music/api/v1/search/track")
@app.get("/music/api/v1/search/track/{subpath:path}")
@app.get("/music/api/v1/search/tracks")
@app.get("/music/api/v1/search/tracks/{subpath:path}")
async def search_track(request: Request):
    upstream_client = get_upstream_client(request.app)
    # App 1.0.2 新端点（复数）：开关关闭时透传官方（返回 HTML，仅老版 App 可搜）
    if request.url.path.startswith("/music/api/v1/search/tracks") and not CONF.get("app_v2_search"):
        return await forward_to_upstream(request, upstream_client)
    musicdl_client = get_musicdl_client(request.app)
    musicbox_client = get_musicbox_client(request.app)
    raw_keyword = extract_keyword(request)
    # 默认只按歌名/歌手搜；「搜歌词 xxx」才启用歌词搜索（3.8.1）
    keyword, lyric_mode = split_lyric_keyword(raw_keyword)
    if keyword:
        _note_user_keyword(_credential_scope(request), keyword)

    page_str = request.query_params.get("page")
    try:
        page = int(page_str) if page_str else 1
    except (TypeError, ValueError):
        page = 1
    if page < 1:
        page = 1

    size_str = request.query_params.get("size")
    # 飞牛音乐 1.1.19 起：不带 page/size 的搜索按 100 条窗口渲染，且 Web 端不会
    # 自动翻第二页——默认窗口沿用 50 会让本地结果占满、在线结果被挤掉。
    # 显式分页（传了 page 或 size 任一）保持原样；版本读不到时维持旧行为。
    default_size = 50
    if "page" not in request.query_params and "size" not in request.query_params:
        if music_compat.supports_search_default_100():
            default_size = 100
    try:
        size = int(size_str) if size_str else default_size
    except (TypeError, ValueError):
        size = 50
    if size < 1:
        size = 50

    url_path = request.url.path
    # 复数端点：官方后端只有单数 /search/track 路由（复数会返回 SPA HTML），
    # 转发官方前把路径改写回单数，查询串不动。
    if url_path.startswith("/music/api/v1/search/tracks"):
        url_path = url_path.replace("/music/api/v1/search/tracks", "/music/api/v1/search/track", 1)
    if request.url.query:
        query = request.url.query
        if keyword and keyword != raw_keyword:
            # 「搜歌词 xxx」不能原样透传：官方按整串搜不到东西
            query = rewrite_query_keyword(query, keyword)
        url_path = f"{url_path}?{query}"
    headers = copy_incoming_headers(request)

    req = upstream_client.build_request("GET", url_path, headers=headers)
    upstream_resp = await upstream_client.send(req)

    resp_headers = filter_headers(upstream_resp.headers, exclude_keys={"content-length", "content-encoding"})

    if upstream_resp.status_code != 200:
        return Response(
            content=upstream_resp.content,
            status_code=upstream_resp.status_code,
            headers=resp_headers,
            media_type=upstream_resp.headers.get("content-type"),
        )

    try:
        upstream_json = upstream_resp.json()
    except Exception:
        return Response(
            content=upstream_resp.content,
            status_code=upstream_resp.status_code,
            headers=resp_headers,
            media_type=upstream_resp.headers.get("content-type"),
        )

    if not isinstance(upstream_json, dict) or upstream_json.get("code") != 0:
        return JSONResponse(content=upstream_json, status_code=upstream_resp.status_code, headers=resp_headers)

    if not keyword:
        return JSONResponse(content=upstream_json, status_code=upstream_resp.status_code, headers=resp_headers)

    scope = _credential_scope(request)
    if _USER_SEARCH_WORD.get(scope) != keyword:
        return JSONResponse(content=disguise_client_json(upstream_json), status_code=upstream_resp.status_code, headers=resp_headers)

    key = _search_scope(request) + ":" + keyword
    _clean_search_cache()
    entry = _SEARCH_CACHE.get(key)
    if entry is None:
        entry = {"items": [], "ts": 0, "keyword": keyword,
                 "scope": _search_scope(request), "credentials": scope, "config": _source_config(), "task": None}
        _set_search_cache(key, entry)
    entry["gen"] = _USER_SEARCH_GEN.get(scope, 0)
    entry["lyric_mode"] = lyric_mode
    entry["superseded"] = False
    entry["accessed"] = time.time()
    task = entry.get("task")
    if (not task or task.done()) and time.time() - entry["ts"] >= _search_ttl(entry):
        task = asyncio.create_task(_aggregate_search(request, keyword, entry))
        entry["task"] = task
    # 在线搜索只有一个超时。有在线条目就立刻回复（本地在前、在线在后）；
    # 到点仍没有，就放弃这次还没回来的结果，只交本地列表。
    if task and not task.done():
        budget = max(0.05, float(CONF["search_timeout"])) + max(0.0, float(CONF.get("search_debounce_s") or 0))
        deadline = asyncio.get_running_loop().time() + budget
        while not task.done() and asyncio.get_running_loop().time() < deadline:
            if entry.get("items"):
                break
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            await asyncio.wait({task}, timeout=min(0.05, remaining))
        if not entry.get("items") and not task.done():
            entry["abandoned"] = True
            entry["items"] = []
            entry["partial"] = True
            entry["ts"] = time.time()
            task.cancel()
    local_list = ensure_search_list(upstream_json)
    # 歌词搜索：官方只按标题/歌手索引，歌词命中的本地歌曲补进本地段尾部。
    # 追加条数并入本地段 total（在线段起点/分页切片都按该值计算，须同步）。
    # 歌词搜索：必须同时满足「搜歌词」前缀 + 设置里的歌词搜索开关。
    # 关掉开关时，即使写「搜歌词 xxx」也只按普通关键词搜（前缀已被剥离）。
    lyric_added = (
        _inject_lyric_local_hits(local_list, keyword)
        if lyric_mode and CONF.get("lyric_search_enabled")
        else 0
    )
    local_keys = {(title_from_track(x), artist_from_track(x)) for x in local_list}
    total_online = sum(1 for x in entry["items"] if (title_from_track(x), artist_from_track(x)) not in local_keys)
    original_total = upstream_json.get("data", {}).get("total", len(local_list))
    if not isinstance(original_total, int):
        original_total = len(local_list)
    if lyric_added:
        original_total += lyric_added
    # 官方搜索越界页不返回空列表而是钳制回第 1 页（total=4 时 page=2 仍返回
    # 同样 4 条，收藏/歌单条目接口无此行为）。本页全局起点已越过官方段时必须
    # 清空官方列表，否则官方条目会拼上在线切片在每个后续页重复出现。
    if (page - 1) * size >= original_total and local_list:
        local_list.clear()
    # 官方搜索忽略 size 全量返回结果集（total=11 时 size=10 的 page=1/2 均返回
    # 同样 11 条，2026-09-25 官方更新实测）：返回条数超过单页窗口说明拿到的是
    # 全量列表而非请求页，按请求窗口原地切片，保证本地段全局分页不跨页重复。
    if len(local_list) > size:
        win_start = (page - 1) * size
        local_list[:] = local_list[win_start:win_start + size]
    # 本地优先全局布局：本地条目占据全局前 local_total 位，在线条目紧随其后。
    # 本页在线切片 = 全局分页区间与在线区间的交集；纯本地页（区间未触及在线段）
    # 在线切片为空，上游结果原样透传，只有 total 计入在线条数驱动客户端继续翻页。
    selected = _online_window(entry, page, size, original_total)
    merged = merge_online_tracks(upstream_json, selected, page=1, size=size, selected=True)
    merged["data"]["total"] = original_total + total_online
    fav_set = await _online_favorite_set(request)
    if fav_set and isinstance(merged.get("data"), dict) and isinstance(merged["data"].get("list"), list):
        for it in merged["data"]["list"]:
            if isinstance(it, dict) and str(it.get("guid") or "") in fav_set:
                it["isFavorite"] = True
    return JSONResponse(content=disguise_client_json(merged), status_code=upstream_resp.status_code, headers=resp_headers)


# ---------------------------------------------------------------------------
# 歌词搜索（3.8.0）：搜索框输入歌词片段也能找到歌。
# 本地：官方搜索只按标题/歌手索引，这里扫官方歌词分片库（meta/lyric-sqlite/
# lyric-0*.db，content 为 LRC bytes——SQLite LIKE 对 BLOB 不生效，须 CAST 成
# TEXT）按歌词命中反查官方库，构造官方同构条目追加进本地段尾部；
# 在线：网易公开歌词搜索（type=1006，匿名直连）拿歌名+歌手候选，二跳搜已
# 启用的 musicdl/lx 音源，按候选匹配过滤后作为普通在线条目进入聚合。
# ---------------------------------------------------------------------------

_LRC_TIMESTAMP_RE = re.compile(r"\[\d{1,3}:\d{1,2}(?:[.:]\d{1,3})?\]")
_LRC_META_LINE_RE = re.compile(
    r"^\s*\[(ti|ar|al|by|au|offset|re|ve|hash|total|encoding|kana|contra):", re.IGNORECASE
)


def _norm_lyric_text(value) -> str:
    return re.sub(r"\s+", "", str(value or "")).lower()


def _lyric_text_hits(content, keyword: str) -> bool:
    """行级精确判定：剥掉 LRC 时间戳与元数据行后正文包含关键词（忽略大小写）。

    [00:12.34] 与 [ti:/ar:/by:] 等标签行不参与匹配，防「词在标签里」误命中。"""
    if isinstance(content, (bytes, bytearray)):
        text = bytes(content).decode("utf-8", "ignore")
    else:
        text = str(content or "")
    kw = _norm_lyric_text(keyword)
    if not kw:
        return False
    for line in text.splitlines():
        line = line.strip()
        if not line or _LRC_META_LINE_RE.match(line):
            continue
        if kw in _norm_lyric_text(_LRC_TIMESTAMP_RE.sub("", line)):
            return True
    return False


def _search_lyric_local(keyword: str) -> list[dict]:
    """扫官方歌词分片库，返回歌词含关键词的本地歌曲（官方同构条目）。

    曲库千首量级：SQL 粗筛（CAST+LIKE）+ 行级复核，毫秒级；上限
    lyric_search_max_local 条防超短词全库命中。"""
    if not CONF.get("lyric_search_enabled"):
        return []
    kw = (keyword or "").strip()
    min_len = max(1, int(CONF.get("lyric_search_min_len") or 2))
    if len(kw) < min_len:
        return []
    max_hits = max(1, int(CONF.get("lyric_search_max_local") or 20))
    lyric_dir = str(CONF.get("lyric_sqlite_dir") or "")
    if not lyric_dir or not os.path.isdir(lyric_dir):
        return []
    esc = kw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    pattern = f"%{esc}%"
    hits: list[str] = []
    for name in sorted(os.listdir(lyric_dir)):
        if not name.endswith(".db"):
            continue
        path = os.path.join(lyric_dir, name)
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
            try:
                rows = conn.execute(
                    "SELECT guid, content FROM lyric_content "
                    "WHERE CAST(content AS TEXT) LIKE ? ESCAPE '\\' LIMIT ?",
                    (pattern, max(1, (max_hits - len(hits)) * 3)),
                ).fetchall()
            finally:
                conn.close()
        except Exception as e:
            logger.debug("lyric shard scan failed %s: %s", name, e)
            continue
        for guid, content in rows:
            if _lyric_text_hits(content, kw):
                hits.append(str(guid))
                if len(hits) >= max_hits:
                    break
        if len(hits) >= max_hits:
            break
    if not hits:
        return []
    return _local_tracks_for_lyric(hits)


# JOIN/列集合照抄 match_core._LIST_SQL（生产验证过的官方库形状），只加
# lyric.stored_guid 反查入口；size/format 不依赖未知列，从文件 stat/后缀取。
_LYRIC_TRACK_SQL = """
SELECT t.guid AS guid, t.title AS title, t.cover_guid AS cover_guid,
       t.duration_ms AS duration_ms, af.path AS path,
       COALESCE(al.name, '') AS album,
       COALESCE(GROUP_CONCAT(ar.name, ' / '), '') AS artist
FROM lyric l
JOIN track t ON t.id = l.track_id
JOIN audio_file af ON af.id = t.audio_file_id
LEFT JOIN album al ON al.id = t.album_id
LEFT JOIN track_artist ta ON ta.track_id = t.id
LEFT JOIN artist ar ON ar.id = ta.artist_id
WHERE t.is_admin_deleted = 0 AND t.is_audio_file_deleted = 0
  AND l.stored_guid IN (%(ph)s)
GROUP BY t.id ORDER BY t.title
"""


def _local_tracks_for_lyric(stored_guids: list[str]) -> list[dict]:
    """按 stored_guid 反查官方库，构造与官方本地条目同构的 track JSON。

    字段清单对齐 build_online_track（新版客户端缺 createdAt/score/artist
    时间戳会丢整条目）；guid 用真实曲库 guid，audioSpec.path 用真实文件路径，
    客户端点击后走官方本地播放链路，收藏/歌词/封面与曲库行为一致。"""
    db_path = str(CONF.get("music_db") or "")
    if not db_path or not os.path.exists(db_path):
        return []
    ph = ",".join("?" for _ in stored_guids)
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(_LYRIC_TRACK_SQL % {"ph": ph}, stored_guids).fetchall()
        finally:
            conn.close()
    except Exception as e:
        logger.warning("lyric local track lookup failed: %s", e)
        return []
    now_ts = int(time.time())
    out = []
    for r in rows:
        guid = str(r["guid"] or "")
        title = str(r["title"] or "")
        artist = str(r["artist"] or "")
        album = str(r["album"] or "")
        path = str(r["path"] or "")
        duration_ms = int(r["duration_ms"] or 0)
        ext = os.path.splitext(path)[1].lstrip(".").lower()
        fmt = ext if ext in ("mp3", "flac", "wav", "aac", "ogg", "ape", "m4a", "wv", "aiff") else "mp3"
        try:
            file_size = int(os.stat(path).st_size) if path and os.path.exists(path) else 0
        except OSError:
            file_size = 0
        cover_id = "track_" + (str(r["cover_guid"] or "") or guid)
        artists_list = ([{
            "name": artist, "guid": f"{guid}:artist",
            "coverId": None, "createdAt": now_ts, "updatedAt": now_ts,
        }] if artist else [])
        album_obj = {
            "name": album, "guid": f"{guid}:album", "artists": artists_list,
            "coverId": guid, "releaseDate": None, "barcode": None,
            "createdAt": now_ts, "updatedAt": now_ts,
        }
        audio_spec = {
            "path": path, "format": fmt, "codec": fmt, "container": fmt,
            "duration": duration_ms, "size": file_size,
            "channel": 2, "sampleRate": 44100,
            "bitDepth": 16 if fmt in ("wav", "flac", "aiff") else None,
            "bitrate": 1411000 if fmt in ("flac", "wav", "ape", "wv") else 320000,
        }
        audio_spec = {k: v for k, v in audio_spec.items() if v is not None}
        out.append({
            "guid": guid, "id": guid, "title": title, "name": title,
            "artist": artist, "artists": artists_list,
            "album": album_obj, "albumName": album,
            "audioSpec": audio_spec, "duration": duration_ms,
            "duration_ms": duration_ms, "durationMs": duration_ms,
            "codec": fmt, "codecName": fmt, "format": fmt,
            "size": file_size, "file_size": file_size,
            "coverId": cover_id, "coverUrl": "", "coverURL": "",
            "source": "", "is_online": False, "isFavorite": False,
            "isCue": False, "hasLyric": True, "genres": [],
            "accessStatus": 0, "score": 0.0,
            "createdAt": now_ts, "updatedAt": now_ts,
            "discNo": None, "trackNo": None, "isrc": None, "year": None,
        })
    return out


def _inject_lyric_local_hits(local_list: list, keyword: str) -> int:
    """把歌词命中的本地歌曲追加进官方结果尾部，返回实际追加条数。

    与官方已有条目 (title, artist) 重叠的命中跳过（官方按标题已搜到的那首
    不重复出现）；调用方须把返回值加进本地段 total，在线段起点才能对齐。"""
    if not keyword or not CONF.get("lyric_search_enabled"):
        return 0
    try:
        hits = _search_lyric_local(keyword)
    except Exception as e:
        logger.warning("lyric local search failed: %s", e)
        return 0
    if not hits:
        return 0
    seen = {(title_from_track(x), artist_from_track(x)) for x in local_list}
    added = 0
    for it in hits:
        key = (title_from_track(it), artist_from_track(it))
        if key in seen:
            continue
        local_list.append(it)
        seen.add(key)
        added += 1
    return added


_LYRIC_NETEASE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://music.163.com/",
}


def get_lyric_net_client(fastapi_app: FastAPI) -> httpx.AsyncClient:
    """网易公开歌词搜索专用 client（匿名直连，与 musicbox 服务无关）。"""
    client = getattr(fastapi_app.state, "lyric_net_client", None)
    if client is None:
        client = httpx.AsyncClient(
            base_url="https://music.163.com", timeout=10.0,
            headers=_LYRIC_NETEASE_HEADERS, follow_redirects=True,
        )
        fastapi_app.state.lyric_net_client = client
    return client


async def _netease_lyric_candidates(client: httpx.AsyncClient, keyword: str, limit: int) -> list[dict]:
    """网易公开歌词搜索（/api/search/get/web type=1006）：返回 [{title, artist}]。

    匿名接口，限频/改版/网络失败一律返回空——歌词源整体静默跳过，
    不影响正常搜索。"""
    try:
        r = await client.get("/api/search/get/web", params={
            "s": keyword, "type": 1006, "limit": max(1, limit), "offset": 0,
        })
        if r.status_code != 200:
            return []
        data = r.json()
        songs = data.get("result", {}).get("songs") if isinstance(data, dict) else None
        if not isinstance(songs, list):
            return []
        out = []
        for s in songs:
            if not isinstance(s, dict):
                continue
            name = str(s.get("name") or "").strip()
            artist = ""
            artists = s.get("artists")
            if isinstance(artists, list) and artists and isinstance(artists[0], dict):
                artist = str(artists[0].get("name") or "").strip()
            if name:
                out.append({"title": name, "artist": artist})
        return out
    except Exception as e:
        logger.debug("netease lyric search failed: %s", e)
        return []


def _lyric_candidate_match(item: dict, cand_group: dict) -> int:
    """二跳结果与候选歌名组对齐，返回匹配强度：0=不匹配 1=仅标题 2=标题+歌手。

    标题归一相等或互含（容忍平台名带 Live/括号后缀）；歌手命中候选组内任一
    歌手加分——网易歌词搜索给出的多是翻唱候选，用户要找的原版歌手不同但
    标题一致，只该降序不该毙掉（同名不同歌由标题过滤兜底）。"""
    t = _norm_lyric_text(item.get("title") or item.get("name"))
    ct = _norm_lyric_text(cand_group.get("title"))
    if not t or not ct:
        return 0
    if t != ct and ct not in t and t not in ct:
        return 0
    a = _norm_lyric_text(item.get("artist"))
    if not a:
        return 1
    for artist in cand_group.get("artists") or []:
        ca = _norm_lyric_text(artist)
        if ca and (ca in a or a in ca):
            return 2
    return 1


_LYRIC_TITLE_PAREN_RE = re.compile(r"[\(（\[【][^\)）\]】]*[\)）\]】]")


def _strip_lyric_title_suffix(title: str) -> str:
    """剥歌名尾部版本括号段（翻唱变体标注）：「晴天(深情版)」→「晴天」。

    网易歌词搜索对同一首歌返回大量版本变体候选，剥掉括号后缀按纯歌名分组/
    搜索，既让同名候选合并成一组（省 gate 串行请求），也让二跳 q 更干净。"""
    out = str(title or "").strip()
    prev = None
    while prev != out:
        prev = out
        out = _LYRIC_TITLE_PAREN_RE.sub("", out, count=1).strip()
    return out.rstrip(")）]】 ").strip()


async def fetch_lyric_online_search(request: Request, keyword: str) -> list[dict]:
    """在线歌词源：网易歌词搜索 → 候选歌名二跳搜已启用的 musicdl/lx 音源。

    候选按「剥版本后缀的纯歌名」去重（同歌名的原版+各翻唱候选合并），每个
    歌名一次搜索、不带歌手（limit 拉全后本地过滤）——音源 gate 对同用户串行
    排队，请求次数直接决定歌词源能否赶上聚合 deadline。歌手命中的条目排前，
    仅标题命中的排后。"""
    if not CONF.get("lyric_search_enabled") or not CONF.get("lyric_online_enabled"):
        return []
    nclient = get_lyric_net_client(request.app)
    cands = await _netease_lyric_candidates(
        nclient, keyword, int(CONF.get("lyric_online_candidates") or 2) * 4)
    if not cands:
        return []
    # 按剥后缀纯歌名聚组：同名候选（原版+各翻唱）的歌手并进同一组
    groups: dict[str, dict] = {}
    for cand in cands:
        base = _strip_lyric_title_suffix(cand.get("title"))
        if not base:
            continue
        key = _norm_lyric_text(base)
        group = groups.setdefault(key, {"title": base, "artists": []})
        artist = str(cand.get("artist") or "").strip()
        if artist and artist not in group["artists"]:
            group["artists"].append(artist)
    # 网易候选按相关性排序，截到 lyric_online_candidates 个不同歌名
    max_groups = max(1, int(CONF.get("lyric_online_candidates") or 2))
    top_groups = list(groups.values())[:max_groups]
    if not top_groups:
        return []
    coros = []
    for group in top_groups:
        # 二跳绕过搜索 gate 直调音源：gate 对同用户串行排队（主搜索先行 5-7s，
        # 排队二跳累计 15-20s 必超聚合 deadline）；二跳词是合成词非用户词，无
        # 新旧词竞态，音源服务端自带熔断保护
        if CONF.get("musicdl_enabled"):
            coros.append(_musicdl_search_request(get_musicdl_client(request.app), group["title"], 15))
        if CONF.get("lx_enabled"):
            coros.append(_lx_search_request(
                get_lx_client(request.app), group["title"], 15, None, _FETCH_SCOPE.get()))
    if not coros:
        return []
    try:
        # 并发直调 2 组 ~6s 完成；预算 14s（聚合 deadline 16s 内收手，避免被
        # 聚合器整任务 cancel 丢结果）
        raw_results = await asyncio.wait_for(
            asyncio.gather(*coros, return_exceptions=True), timeout=14.0)
    except asyncio.TimeoutError:
        return []
    except asyncio.CancelledError:
        raise
    except Exception:
        return []
    hits: list[dict] = []
    tail: list[dict] = []
    seen: set[str] = set()
    for res in raw_results:
        if isinstance(res, BaseException):
            continue
        items = res.get("items", []) if isinstance(res, dict) else (res if isinstance(res, list) else [])
        for it in items:
            if not isinstance(it, dict) or not is_playable_online_track(it, require_id=True):
                continue
            strength = max((_lyric_candidate_match(it, g) for g in top_groups), default=0)
            if strength == 0:
                continue
            key = str(it.get("id") or it.get("guid") or "")
            if not key or key in seen:
                continue
            seen.add(key)
            (hits if strength == 2 else tail).append(it)
    return hits + tail


async def _aggregate_search(request: Request, keyword: str, entry: dict) -> None:
    scope = entry.get("credentials") or _credential_scope(request)
    if _user_search_stale(entry, scope):
        entry["items"] = []
        entry["superseded"] = True
        entry["ts"] = 0
        return
    window = await _wait_search_debounce(scope)
    if _user_search_stale(entry, scope) or (window is not None and _SEARCH_DEBOUNCE.get(scope) is not window):
        entry["items"] = []
        entry["superseded"] = True
        entry["ts"] = 0
        return
    token = _FETCH_SCOPE.set(scope)
    sources = []
    if CONF.get("netease_enabled"):
        sources.append(fetch_musicbox_search(get_musicbox_client(request.app), keyword, CONF["netease_search_limit"]))
    if CONF.get("musicdl_enabled"):
        sources.append(fetch_musicdl_search(get_musicdl_client(request.app), keyword, CONF["online_limit"]))
    if CONF.get("lx_enabled"):
        sources.append(fetch_lx_search(get_lx_client(request.app), keyword, CONF["lx_search_limit"]))
    if entry.get("lyric_mode") and CONF.get("lyric_search_enabled") and CONF.get("lyric_online_enabled"):
        sources.append(fetch_lyric_online_search(request, keyword))
    tasks = [asyncio.create_task(coro) for coro in sources]
    pending = set(tasks)
    partial = False
    results: dict[asyncio.Task, list] = {}
    try:
        deadline = asyncio.get_running_loop().time() + max(0.05, float(CONF["search_timeout"]))
        while pending and not _user_search_stale(entry, scope):
            done, pending = await asyncio.wait(pending, timeout=max(0, deadline - asyncio.get_running_loop().time()), return_when=asyncio.FIRST_COMPLETED)
            if not done:
                partial = True
                break
            for task in tasks:
                if task not in done:
                    continue
                try:
                    data = task.result()
                except Exception:
                    data = None
                if entry.get("abandoned") or data is _SUPERSEDED or _user_search_stale(entry, scope):
                    if data is _SUPERSEDED or _user_search_stale(entry, scope):
                        entry["superseded"] = True
                    entry["items"] = []
                    results[task] = []
                    continue
                partial |= data is None or bool(getattr(data, "partial", False)) or (isinstance(data, dict) and bool(data.get("errors") or data.get("ok") is False))
                items = data.get("items", []) if isinstance(data, dict) else (data or [])
                results[task] = items
                if not entry["items"]:
                    ordered = [item for source_task in tasks for item in results.get(source_task, [])]
                else:
                    ordered = entry["items"] + items
                entry["items"] = deduplicate_online_items(ordered)[:2000]
        if entry.get("abandoned") or _user_search_stale(entry, scope):
            entry["items"] = []
            if _user_search_stale(entry, scope):
                entry["superseded"] = True
                entry["ts"] = 0
            elif not entry.get("ts"):
                entry["partial"] = True
                entry["ts"] = time.time()
            return
        entry["partial"] = partial
        # 全源失败（source busy/熔断/异常）交回的 0 条不是真"无结果"：不落缓存时间戳，
        # 同词紧跟着重搜会立即重新聚合，而不是吃 10 秒空缓存一直返回空。
        entry["ts"] = 0 if partial and not entry.get("items") else time.time()
    finally:
        _FETCH_SCOPE.reset(token)
        for task in tasks:
            if not task.done():
                task.cancel()
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            if entry.get("abandoned"):
                entry["items"] = []
                entry["partial"] = True
                if not entry.get("ts"):
                    entry["ts"] = time.time()


def _online_window(entry: dict, page: int, size: int, local_total: int) -> list[dict]:
    """本地优先布局下取本页的在线切片。

    全局布局：[本地 0..local_total) [在线 local_total..local_total+len(items))。
    本页全局区间 = [(page-1)*size, page*size)；与在线段求交集后映射到 items 下标。
    items 只追加不重排，同一 (page,size,local_total) 的切片稳定；items 后续
    增长只会让更靠后的页多出条目（已返回页的前缀不动）。
    """
    start_global = (page - 1) * size
    end_global = page * size
    start = max(0, start_global - local_total)
    end = max(0, end_global - local_total)
    if start >= end:
        return []
    window = [item for item in entry["items"][start:end] if _source_enabled(online_guid_from_item(item))]
    return window


@app.get("/music/api/v1/search/suggest")
@app.get("/music/api/v1/search/suggest/{subpath:path}")
async def search_suggest(request: Request):
    if not CONF["merge_suggest"]:
        return await forward_to_upstream(request, get_upstream_client(request.app))

    upstream_client = get_upstream_client(request.app)
    musicdl_client = get_musicdl_client(request.app)
    keyword = extract_keyword(request)

    url_path = request.url.path
    if request.url.query:
        url_path = f"{url_path}?{request.url.query}"
    headers = copy_incoming_headers(request)

    musicdl_task: asyncio.Task | None = None
    suggest_scope = _FETCH_SCOPE.set(_credential_scope(request) + ":suggest")
    if keyword and CONF.get("musicdl_enabled"):
        musicdl_task = asyncio.create_task(fetch_musicdl_search(musicdl_client, keyword, 5))
    _FETCH_SCOPE.reset(suggest_scope)

    req = upstream_client.build_request("GET", url_path, headers=headers)
    upstream_resp = await upstream_client.send(req)
    resp_headers = filter_headers(upstream_resp.headers, exclude_keys={"content-length", "content-encoding"})

    if upstream_resp.status_code != 200:
        if musicdl_task:
            musicdl_task.cancel()
        return Response(
            content=upstream_resp.content,
            status_code=upstream_resp.status_code,
            headers=resp_headers,
            media_type=upstream_resp.headers.get("content-type"),
        )

    try:
        upstream_json = upstream_resp.json()
    except Exception:
        if musicdl_task:
            musicdl_task.cancel()
        return Response(
            content=upstream_resp.content,
            status_code=upstream_resp.status_code,
            headers=resp_headers,
            media_type=upstream_resp.headers.get("content-type"),
        )

    if not isinstance(upstream_json, dict) or upstream_json.get("code") != 0:
        if musicdl_task:
            musicdl_task.cancel()
        return JSONResponse(content=upstream_json, status_code=upstream_resp.status_code, headers=resp_headers)

    musicdl_data = None
    if musicdl_task:
        try:
            musicdl_data = await asyncio.wait_for(asyncio.shield(musicdl_task), timeout=10.0)
        except Exception as e:
            logger.warning("Suggest musicdl error: %s", e)
            musicdl_task.cancel()

    data_field = upstream_json.get("data")
    if isinstance(data_field, list) and isinstance(musicdl_data, dict) and musicdl_data.get("items"):
        for item in musicdl_data.get("items", [])[:5]:
            title = item.get("title")
            if title and title not in data_field:
                data_field.append(title)

    return JSONResponse(content=upstream_json, status_code=upstream_resp.status_code, headers=resp_headers)


def _lookup_online_snapshot(guid: str) -> "dict | None":
    """按 guid 在在线播放历史/在线收藏的用户快照里反查曲目元数据（issue #28）。

    两个存储都按用户分文件且量小（历史 ≤500 条/用户），tee 转正是低频路径，
    顺序扫描可接受；命中即返回含 title/artist/album 的快照 dict。
    """
    # ① 在线播放历史（play_history/<user>.json，条目最新的在末尾，倒序找）
    try:
        root = dailyrec.play_history_dir()
        for name in sorted(os.listdir(root)):
            if not name.endswith(".json"):
                continue
            try:
                with open(os.path.join(root, name), encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                continue
            items = data.get("items") if isinstance(data, dict) else data
            if not isinstance(items, list):
                continue
            for it in reversed(items):
                if isinstance(it, dict) and it.get("guid") == guid:
                    snap = it.get("track") if isinstance(it.get("track"), dict) else None
                    if snap and (snap.get("title") or snap.get("artist")):
                        return snap
    except OSError:
        pass
    # ② 在线收藏（online_favorites/<user>.json，形状同收藏下发条目）
    try:
        fav_root = CONF.get("fav_dir") or os.path.join(_HOME, "online_favorites")
        for name in sorted(os.listdir(fav_root)):
            if not name.endswith(".json"):
                continue
            try:
                with open(os.path.join(fav_root, name), encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                continue
            items = data.get("items") if isinstance(data, dict) else data
            if not isinstance(items, list):
                continue
            for it in reversed(items):
                if isinstance(it, dict) and it.get("guid") == guid:
                    snap = it.get("track") if isinstance(it.get("track"), dict) else None
                    if snap and (snap.get("title") or snap.get("artist")):
                        return snap
    except OSError:
        pass
    return None


def _track_in_list(tracks: Any, guid: str) -> dict | None:
    if not isinstance(tracks, list):
        return None
    for track in tracks:
        if not isinstance(track, dict) or str(track.get("guid") or "") != guid:
            continue
        title, artist, _album = _tag_fields(track)
        if title or artist:
            return track
    return None


def _lookup_playlist_cache_track(guid: str) -> dict | None:
    """推荐歌单、网易账号歌单的磁盘缓存按 guid 反查下发曲目。

    这两类列表不进搜索缓存。缓存里的曲目是前端形态（album 为对象），
    调用方必须用 _tag_fields 取标签，不能 str(album)。
    """
    if not guid:
        return None
    for root in (dailyrec.recommend_cache_dir(), nmpl.cache_dir(), pubpl.cache_dir(),
                 histpl.cache_dir()):
        for path in _iter_registry_jsons(root):
            try:
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            hit = _track_in_list(data.get("tracks"), guid)
            if hit:
                return hit
    return None


def _merge_missing_tags(title: str, artist: str, album: str, snap: dict) -> tuple[str, str, str]:
    """只补空字段。已经是纯字符串的专辑不被缓存里的另一份专辑覆盖。"""
    snap_title, snap_artist, snap_album = _tag_fields(snap)
    return title or snap_title, artist or snap_artist, album or snap_album


def _tee_metadata_fallback(
    guid: str, title: str, artist: str, album: str, dest_info: dict | None = None,
) -> tuple[str, str, str]:
    """tee 落盘元数据缺失时的回查兜底，避免以 unknown 进曲库。

    顺序：推荐/网易账号歌单缓存（首播时历史往往还没写）→ 播放历史/收藏/自建歌单。
    缺哪个字段补哪个；已有的纯字符串专辑保持不变。封面 URL 只在调用方还没有时写入 dest_info。
    """
    title, artist, album = (title or "").strip(), (artist or "").strip(), (album or "").strip()
    need_cover = not _cover_url_of(dest_info)
    if not (title and artist and album and not need_cover):
        filled = False
        for snap in (_lookup_playlist_cache_track(guid), _lookup_online_snapshot(guid)):
            if not snap:
                continue
            title, artist, album = _merge_missing_tags(title, artist, album, snap)
            if need_cover and isinstance(dest_info, dict):
                cover = _cover_url_of(snap)
                if cover:
                    dest_info["cover_url"] = cover
                    need_cover = False
            filled = True
            if title and artist and album and not need_cover:
                break
        if filled:
            logger.info("tee metadata fallback hit for %s: %s - %s", guid, artist, title)
    if not (title and artist):
        logger.warning(
            "tee finalize missing metadata for %s (title=%r artist=%r)：将以 unknown 命名落盘，"
            "该曲目的元数据解析链路需要排查", guid, title, artist,
        )
    return title, artist, album


def _tee_finalize(part: str, guid: str, ext: str, info: dict | None, tee_enabled: bool) -> dict | None:
    """落盘转正：边听边存开→进曲库（定名/权限/标签，歌词仅在 FNMUSIC_LYRIC_AUTO_DL
    开启时随迁），关→进滚动缓存（不写歌词）。

    part 必须已完整写好且长度校验通过；成功后由调用方触发曲库扫描通知。
    返回实际落盘元数据 {"dest","title","artist","album"}（官方绑定按此匹配官方曲库）。
    """
    src = dict(info or {})
    title, artist, album = _tag_fields(src)
    if tee_enabled:
        # 上游 #28：歌单缓存/播放历史/收藏快照回查兜底，先于 ID3 标签抢救
        title, artist, album = _tee_metadata_fallback(guid, title, artist, album, src)
        if not title.strip():
            # 在线元数据全链路失效（搜索缓存/musicdl info 都过期）时的最后防线：
            # 源文件自带标签（ID3）拿来定名，杜绝 unknown 落盘。
            tag_title, tag_artist, tag_album = read_media_tags(part)
            title = tag_title or title
            artist = artist or tag_artist
            album = album or tag_album
        dest = library_media_path(guid, title, ext, artist=artist, album=album, directory=tee_save_dir())
        if os.path.exists(dest):
            # issue #52 同曲复用：同 guid 重复落盘或同曲跨 guid（聚合搜索多源
            # 条目/跨平台候选切换）二次落库时，复用曲库已有文件——丢弃本次字节
            # 绝不覆盖（用户自有文件与已有标签都不动），只刷新 guid 引用。
            # 跨文件系统（缓存目录与曲库不同挂载点）时 os.replace 失败退化为
            # 复制+删除，这里提前命中即无需处理。
            _remove_quiet(part)
            logger.info("library file already exists for %s, reuse %s", guid, dest)
        else:
            os.replace(part, dest)
            if title.strip() or artist.strip():
                write_audio_tags(dest, title, artist, album)
                # 自动下载封面：音乐文件已完整落库才走到这里（下载失败根本进不了
                # finalize），封面字节直接内嵌进音频——不产生独立封面文件，无孤儿
                cover_url = _cover_url_of(src)
                if cover_url and CONF.get("auto_cover", True):
                    try:
                        fetched = download_cover_bytes(cover_url)
                        if fetched and embed_audio_cover(dest, fetched[0], fetched[1]):
                            logger.info("cover embedded for %s: %s", guid, dest)
                    except Exception as e:
                        logger.debug("cover embed step skipped for %s: %s", guid, e)
        remember_media_path(guid, dest)
        adopt_library_perms(dest)
        # 自动下载歌词开启时，无音频时代落在 cache 的影子歌词跟随音频进曲库，词曲贴身
        if CONF.get("lyric_auto_dl"):
            promote_shadow_lyric(guid, dest)
    else:
        # 边听边存关闭：只写滚动缓存（cache_safe_guid 命名，find_cache_file 精确名可命中）
        dest = os.path.join(CONF["cache_dir"], f"{cache_safe_guid(guid)}.{ext}")
        os.replace(part, dest)
    logger.info("tee finalize done for %s: dest=%s", guid, dest)
    # 歌词只随"音乐完整落库成功"写入（tee 转正即到此处），且仅在自动下载歌词
    # 开启时；下载失败根本进不了 finalize，绝不产生先落歌词的孤儿文件
    if tee_enabled and CONF.get("lyric_auto_dl"):
        lyric = str(src.get("lyric") or src.get("lrc") or "")
        if lyric.strip():
            write_lyric_cache(guid, lyric, title, artist)
    if not tee_enabled:
        try:
            purge_rolling(CONF["cache_dir"], keep=int(CONF.get("tee_cache_max", 2)))
        except Exception as e:
            logger.warning("Rolling cache purge failed: %s", e)
    return {"dest": dest, "title": title, "artist": artist, "album": album}


async def _auto_lyric_after_finalize(request: Request, guid: str, meta: dict | None) -> None:
    """音乐完整落库成功后补齐歌词（FNMUSIC_LYRIC_AUTO_DL，默认关）。

    仅边听边存转正路径调用，且必须排在 _schedule_library_scan 之前——保证
    官方扫描入库前 .lrc 已落在音频旁。本地已有歌词（含影子提升产物）零请求；
    缺失时向源站补拉（酷我上游接口已失效返回空即跳过）。下载失败不会走到
    这里，不会产生只有歌词没有音频的孤儿文件。
    """
    if not CONF.get("lyric_auto_dl"):
        return
    dest = str((meta or {}).get("dest") or "")
    if not dest or _is_rolling_cache_stem(dest, guid):
        return
    if find_lyric_file(guid):
        return
    try:
        text = await asyncio.wait_for(resolve_online_lyric(request, guid), timeout=10.0)
    except Exception as e:
        logger.info("auto lyric fetch failed for %s: %s", guid, type(e).__name__)
        return
    if text:
        logger.info("auto lyric saved for %s (%d chars)", guid, len(text))
    else:
        logger.info("auto lyric unavailable for %s (source returned no lyric)", guid)


_SCAN_TTL_S = 90.0
_SCAN_MERGE_S = 3.0
_scan_last_attempt = 0.0
_scan_task: "asyncio.Task | None" = None


def _schedule_library_scan(headers: dict | None) -> None:
    """落盘进曲库后通知官方重扫（FNMUSIC_LIBRARY_SCAN_PATH 为空=禁用）。

    官方扫描接口无公开资料：路径可配置、默认禁用；3 秒合并窗口（连续落盘多首
    只发一次）+ 90 秒 TTL（成功与失败都节流，路径配错不会风暴）。凭证头取自
    触发请求（copy_incoming_headers），只在任务内一次性使用，不落盘。
    """
    global _scan_task, _scan_last_attempt
    if not str(CONF.get("library_scan_path") or "").strip() or not headers:
        return
    if time.monotonic() - _scan_last_attempt < _SCAN_TTL_S:
        return
    if _scan_task is not None and not _scan_task.done():
        return

    async def _run() -> None:
        global _scan_last_attempt
        await asyncio.sleep(_SCAN_MERGE_S)
        scan_path = str(CONF.get("library_scan_path") or "").strip()
        if not scan_path:
            return
        _scan_last_attempt = time.monotonic()
        try:
            client = get_upstream_client(app)
            req = client.build_request("POST", scan_path, headers=dict(headers))
            resp = await client.send(req)
            if resp.status_code == 200:
                logger.info("Library scan triggered via %s", scan_path)
            else:
                logger.warning(
                    "Library scan %s returned %s (check FNMUSIC_LIBRARY_SCAN_PATH)",
                    scan_path, resp.status_code,
                )
        except Exception as e:
            logger.warning("Library scan trigger failed: %s", e)

    _scan_task = asyncio.create_task(_run())


def stream_tee_response(
    resp: httpx.Response,
    guid: str,
    range_header: str | None,
    coro_factory: Callable[[], Coroutine[Any, Any, Any]] | None = None,
    client_to_close: httpx.AsyncClient | None = None,
    resolved_ext: str | None = None,
    pre_info: dict | None = None,
    chunks: Any = None,
    first_chunk: bytes = b"",
    scan_headers_factory: Callable[[], dict] | None = None,
    post_finalize: Callable[[dict | None], Coroutine[Any, Any, None]] | None = None,
) -> Response:
    headers = _media_stream_headers()
    for key in ("content-type", "content-length", "content-range"):
        if resp.headers.get(key):
            headers[key] = resp.headers[key]
    if resolved_ext:
        headers["content-type"] = media_type_for_ext(resolved_ext)
    length = resp.headers.get("content-length", "")
    expected = int(length) if length.isdigit() else None
    full_resource = resp.status_code == 200
    if resp.status_code == 206:
        # Content-Length proves only this segment, not the entire recording.
        match = re.fullmatch(r"bytes\s+0-(\d+)/(\d+)", resp.headers.get("content-range", "").strip(), re.I)
        full_resource = bool(match and int(match[1]) + 1 == int(match[2]) and int(match[2]) > 0)
        if full_resource:
            total = int(match[2])
            full_resource = expected is None or expected == total
            expected = total
    ext = resolved_ext or ext_from_content_type(resp.headers.get("content-type", ""))

    async def body() -> AsyncGenerator[bytes, None]:
        started = time.monotonic()
        first_ms = None
        delivery_outcome = "complete"
        # Pull-through provides backpressure: no unbounded producer queue and no
        # downloader outliving its consumer. Only a clean EOF may finalize.
        part = None
        fp = None
        written = 0
        eof = False
        upstream_aborted = False
        info_task = None
        try:
            tee_enabled = bool(CONF.get("tee_save_enabled"))
            if should_cache(range_header) and full_resource:
                directory = tee_save_dir() if tee_enabled else CONF["cache_dir"]
                os.makedirs(directory, exist_ok=True)
                part = os.path.join(directory, f"{cache_safe_guid(guid)}.{uuid4().hex}.part")
                fp = open(part, "wb")
                if pre_info is None and coro_factory:
                    info_task = asyncio.create_task(coro_factory())
            iterator = chunks if chunks is not None else resp.aiter_bytes()
            if first_chunk:
                if first_ms is None:
                    first_ms = int((time.monotonic() - started) * 1000)
                if fp:
                    fp.write(first_chunk)
                written += len(first_chunk)
                yield first_chunk
            try:
                async for chunk in iterator:
                    if chunk:
                        if first_ms is None:
                            first_ms = int((time.monotonic() - started) * 1000)
                        if fp:
                            fp.write(chunk)
                        written += len(chunk)
                        yield chunk
            except Exception as exc:
                # An aborted stream must not enter the cache, but it must leave
                # a trace: CDN stalls mid-file were previously invisible in the
                # journal. Client disconnects raise CancelledError (not caught
                # here) and stay silent on purpose.
                upstream_aborted = True
                delivery_outcome = "upstream_error"
                logger.warning("Stream aborted mid-way for %s: %s", guid, type(exc).__name__)
                raise
            eof = True
            if fp:
                fp.close()
                fp = None
            if part and eof and written >= 1024 and (expected is None or written == expected):
                # 无论客户端连接此时是否已关闭（curl 接收完直接 EOF 退出，Starlette 会 aclose 生成器），
                # 完整的音频已全部接收完毕，落盘与标签写入必须受 shield 保护完整执行完毕，
                # 且立即解绑 part，绝不能被 GeneratorExit / CancelledError 提前打断导致 part 在 finally 中被误删。
                to_finalize = part
                part = None
                with anyio.CancelScope(shield=True):
                    info = pre_info
                    if info is None and info_task:
                        try:
                            info = await asyncio.wait_for(info_task, timeout=8.0)
                        except Exception:
                            info = None
                    try:
                        meta = await asyncio.to_thread(_tee_finalize, to_finalize, guid, ext, info, tee_enabled)
                        # 自动下载歌词：补拉必须在通知官方扫描之前完成（入库即带歌词）
                        if post_finalize is not None and meta:
                            await post_finalize(meta)
                        if scan_headers_factory is not None:
                            _schedule_library_scan(scan_headers_factory())
                    except Exception as exc:
                        logger.warning("tee finalize execution failed for %s: %s", guid, type(exc).__name__)
                        if os.path.exists(to_finalize):
                            try:
                                os.remove(to_finalize)
                            except OSError:
                                pass
        finally:
            if fp:
                fp.close()
                fp = None
            resume_part = None
            if part and os.path.exists(part):
                # 切歌/客户端退出不中断下载：未写完的 part 交接给后台续传任务完成
                # （仅边听边存开启的整轨流且非上游错误；written 不足或续传满载时
                # 按旧语义删除，上游流错误绝不进续传）
                if (tee_enabled and full_resource and not upstream_aborted
                        and written >= 1024 and _tee_handoff_slot_available()):
                    resume_part = part
                    part = None
                else:
                    try:
                        os.remove(part)
                    except OSError:
                        pass
                    part = None
            with anyio.CancelScope(shield=True):
                if info_task and not info_task.done():
                    info_task.cancel()
                    await asyncio.gather(info_task, return_exceptions=True)
                await resp.aclose()
                if client_to_close:
                    await client_to_close.aclose()
                if resume_part:
                    _register_tee_handoff(guid, resume_part, written, expected, ext, scan_headers_factory)
            if not eof and delivery_outcome == "complete":
                delivery_outcome = "client_closed"
            _log_stream_delivery(
                "online", guid, range_header, delivery_outcome, written, expected,
                first_ms, int((time.monotonic() - started) * 1000),
            )

    return StreamingResponse(body(), status_code=resp.status_code, headers=headers)


def _credential_scope(request: Request) -> str:
    return hashlib.sha256(json.dumps([request.headers.get(k, "") for k in
        ("cookie", "authorization", "x-trim-music-temp-token")]).encode()).hexdigest()


def _retained_track(request: Request, guid: str) -> tuple[dict | None, dict | None]:
    _clean_search_cache()
    for entry in reversed(list(_SEARCH_CACHE.values())):
        if entry.get("credentials") != _credential_scope(request) or entry.get("config", _source_config()) != _source_config():
            continue
        for item in entry.get("items", []):
            if online_guid_from_item(item) == guid:
                return item, entry
            for alternative in item.get("_alternatives", []):
                if online_guid_from_item(alternative) == guid:
                    return alternative, entry
    return None, None


async def _recover_source(request: Request, guid: str, entry: dict | None) -> bool:
    """One bounded source re-search after a backend loses its in-memory IDs."""
    if not entry or not _source_enabled(guid):
        return False
    source = source_from_online_guid(guid)
    recovery_key = "recovered:" + source
    if time.monotonic() - entry.get(recovery_key, -1000) < 30:
        return False
    entry[recovery_key] = time.monotonic()
    keyword = entry.get("keyword", "")
    token = _FETCH_SCOPE.set(_credential_scope(request) + ":play")
    try:
        if source == "netease":
            coro = fetch_musicbox_search(get_musicbox_client(request.app), keyword, CONF["netease_search_limit"])
        elif source == "lx":
            # 按目标 GUID 的平台精确重搜（GUID 第 3 段），对齐 musicdl 分支按引擎重搜的行为
            parts = guid.split(":")
            coro = fetch_lx_search(get_lx_client(request.app), keyword, CONF["lx_search_limit"],
                                   sources=[parts[2]] if len(parts) >= 4 else None)
        else:
            selected = [name.strip() for name in str(CONF.get("online_sources") or "").split(",")
                        if name.strip().lower().removesuffix("musicclient") == source.lower()]
            coro = fetch_musicdl_search(get_musicdl_client(request.app), keyword, CONF["online_limit"],
                                       ",".join(selected) or source)
        try:
            result = await asyncio.wait_for(coro, timeout=3.0)
        except Exception:
            return False
        if result is _SUPERSEDED or not result:
            return False
        items = result.get("items", []) if isinstance(result, dict) else result
        if not isinstance(items, list):
            return False
        return any(online_guid_from_item(item) == guid for item in items)
    finally:
        _FETCH_SCOPE.reset(token)


# 首次取流预算（2026-12-13）：musicdl 对无损档的坏流探针要 Range 下载 3MB 并
# 解码验证，酷我 CDN 冷启动实测 6.1 秒，正好压在旧的 6s 单次预算上——首播会被
# 打成 404 让 App 跳歌（再点一次缓存命中才成功）。单次 9s 覆盖「探针 + 建流」，
# 总预算 15s 容纳 2 次尝试 + 一次源恢复重搜。musicdl 侧已同步做搜索后预热，
# 这里的余量只兜「搜完立刻点」的窗口。
_ONLINE_STREAM_OPEN_TIMEOUT_S = 9.0
_ONLINE_STREAM_TOTAL_BUDGET_S = 15.0


async def _open_online_stream(request: Request, guid: str, range_header: str | None):
    """Resolve and read first bytes before committing HTTP headers to the client."""
    source = source_from_online_guid(guid)
    info, _ = _retained_track(request, guid)
    headers = {"Accept-Encoding": "identity"}
    if range_header:
        headers["Range"] = range_header
    owned = None
    resp = None
    ext = None
    try:
        if source in ("netease", "lx"):
            if source == "netease":
                url = await resolve_netease_url(get_musicbox_client(request.app), song_id_from_online_guid(guid).split(":")[-1])
                if not url:
                    return None
                headers["User-Agent"] = _MEDIA_UA_PC
            else:
                lx_song_id = song_id_from_online_guid(guid)
                resolved = await resolve_lx_url(get_lx_client(request.app), lx_song_id)
                if not resolved:
                    return None
                url = resolved["url"]
                ext = resolved.get("ext")
                headers.update(_lx_media_headers(resolved))
            if info is None:
                try:
                    info = await asyncio.wait_for(_fetch_online_info(request, guid), timeout=0.75)
                except Exception as exc:
                    logger.info("online info fast-path missed for %s: %s", guid, type(exc).__name__)
            ext = ext or (info or {}).get("ext")
            # Read timeout must tolerate CDN throttling mid-file: a flat 10s
            # timeout kills long pauses between chunks and surfaces as playback
            # stuck at ~70-80% of the track.
            owned = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=10.0),
                follow_redirects=True,
            )
            client = owned
            req = client.build_request("GET", url, headers=headers)
        else:
            # musicdl 分支此前完全不取元数据：搜索会话缓存一过期，落盘标题就是
            # unknown。与 netease/lx 对齐，起流前给一次短窗口 /info 兜底。
            if info is None:
                try:
                    info = await asyncio.wait_for(_fetch_online_info(request, guid), timeout=0.75)
                except Exception:
                    pass
            client = get_musicdl_client(request.app)
            req = client.build_request("GET", "/stream", params={"id": song_id_from_online_guid(guid), "proxy": "true"}, headers=headers)
        resp = await client.send(req, stream=True)
        content_type = resp.headers.get("content-type", "").lower()
        if (resp.status_code not in (200, 206)
                or any(x in content_type for x in ("text/", "json"))
                or resp.headers.get("content-encoding", "identity").strip().lower() not in ("", "identity")):
            # Reject servers ignoring identity: decoded bytes cannot use encoded
            # Content-Length/Range offsets, and must not enter the audio cache.
            if source == "netease":
                # 非法响应=该钉链已失效（过期/风控），摘掉避免死链循环重试
                _netease_url_pin_drop(song_id_from_online_guid(guid).split(":")[-1])
            elif source == "lx":
                # issue #54：直链打不开——摘钉链并进 60s 冷却，冷却窗内不再重复
                # 出网解析白烧音源额度（到期自动解除，抖动恢复后照常重试）
                _lx_url_pin_drop(song_id_from_online_guid(guid))
                _lx_failure_mark(song_id_from_online_guid(guid))
            return None
        chunks = resp.aiter_bytes()
        first = await anext(chunks, b"")
        if not first:
            if source == "lx":
                _lx_url_pin_drop(song_id_from_online_guid(guid))
                _lx_failure_mark(song_id_from_online_guid(guid))
            return None
        result = (resp, owned, ext, info, chunks, first)
        resp = owned = None  # transfer ownership to response iterator
        return result
    finally:
        if resp:
            await resp.aclose()
        if owned:
            await owned.aclose()


_FULL_FETCH_COOLDOWN_S = 1800.0
_full_fetch_tasks: "dict[str, asyncio.Task]" = {}
_full_fetch_failed: "dict[str, float]" = {}


def _prune_full_fetch_state(now: float) -> None:
    if len(_full_fetch_failed) > 1000:
        for g in [g for g, at in _full_fetch_failed.items() if now - at >= _FULL_FETCH_COOLDOWN_S]:
            del _full_fetch_failed[g]


def _find_library_audio(guid: str) -> str | None:
    """只在曲库目录找已落盘音频。滚动缓存（关边听边存时的播放缓存）不算
    "已有文件"——否则红心会被它挡住，歌永远进不了曲库。"""
    recalled = recalled_media_path(guid)
    if recalled:
        return recalled
    safe = cache_safe_guid(guid)
    for d in (tee_save_dir(), detect_library_dir()):
        if not d:
            continue
        for ext in CACHE_EXTS:
            p = os.path.join(d, f"{safe}.{ext}")
            if os.path.exists(p) and os.path.getsize(p) > 0:
                return p
    return None


def _schedule_full_fetch(
    request: Request,
    guid: str,
    require_tee_enabled: bool,
    info_hint: dict | None = None,
    favorite_context: dict | None = None,
) -> bool:
    """后台整轨下载的统一注册入口：同 guid 去重、失败后冷却期内不重试。

    require_tee_enabled=True 时受边听边存开关约束（试听兜底场景）；
    False 表示红心收藏等显式触发，开关关闭也照常下载。
    info_hint 是收藏快照等来源的元数据兜底；favorite_context 携带 user_guid
    时，落盘成功后会跟进"转官方红心"的关联任务。
    """
    if require_tee_enabled and not CONF.get("tee_save_enabled"):
        return False
    if _find_library_audio(guid):
        return False
    task = _full_fetch_tasks.get(guid)
    if task is not None and not task.done():
        return False
    now = time.monotonic()
    _prune_full_fetch_state(now)
    if now - _full_fetch_failed.get(guid, -_FULL_FETCH_COOLDOWN_S) < _FULL_FETCH_COOLDOWN_S:
        return False
    headers = copy_incoming_headers(request)
    _full_fetch_tasks[guid] = asyncio.create_task(
        _full_fetch_download(guid, headers, info_hint=info_hint, favorite_context=favorite_context)
    )
    return True


def _register_full_fetch(request: Request, guid: str) -> None:
    """定长窗口拉流客户端的边听边存兜底：注册后台整轨下载，客户端请求照常服务。

    should_cache 只认"无 Range / bytes=0-"，窗口内核（如 bytes=0-1048575 一段）
    永远过不了 tee 写盘门；由服务端另起整轨下载落盘补齐。同 guid 去重、
    失败后冷却期内不重试，防止坏源反复打上游。
    """
    _schedule_full_fetch(request, guid, require_tee_enabled=True)


def _register_favorite_download(request: Request, guid: str, info_hint: dict | None, user_guid: str) -> bool:
    """红心收藏触发的整轨下载：红心即把在线原文件落盘进曲库，与边听边存开关无关。

    info_hint 用收藏快照补齐元数据（后台下载拿不到搜索会话缓存）；user_guid
    供落盘后把本地曲目转成官方红心时定位收藏记录。
    """
    hint = dict(info_hint or {})
    cached = find_cache_file(guid)
    if cached:
        lib_dirs = {os.path.abspath(p) for p in (tee_save_dir(), detect_library_dir()) if p}
        if os.path.abspath(os.path.dirname(cached)) in lib_dirs:
            # 曲库已有：若是播放期元数据失效落下的 unknown 定名，按收藏快照纠正
            # 文件名/标签（不重新下载）；正确命名的文件原样保留。
            try:
                if _repair_unknown_cached(
                    guid,
                    str(hint.get("title") or "").strip(),
                    str(hint.get("artist") or "").strip(),
                    str(hint.get("album") or "").strip(),
                ):
                    _schedule_library_scan(copy_incoming_headers(request))
            except Exception as e:
                logger.warning("Repair unknown filename failed for %s: %s", guid, type(e).__name__)
            return False
        # 只在滚动缓存（关边听边存时的播放缓存）：先转存进曲库再绑定（issue #82）。
        # 官方扫描不进 cache 目录——命中缓存≠已入库，直接绑定只会空等超时。
        _schedule_rolling_promote(request, guid, hint, user_guid)
        return False
    return _schedule_full_fetch(
        request, guid, require_tee_enabled=False,
        info_hint=hint or None, favorite_context={"user_guid": user_guid} if user_guid else None,
    )


# 滚动缓存转存在途集合（issue #82）：同 guid 并发触发（重复收藏/列表自愈）只搬一次
_rolling_promote_active: "set[str]" = set()


def _schedule_rolling_promote(request: "Request | None", guid: str, hint: dict, user_guid: str) -> None:
    """滚动缓存→曲库转存调度：同 guid 在途去重；文件搬运走线程池不阻塞事件 loop。

    无运行中的事件循环时（同步上下文）退化为原地转存，行为不丢。
    """
    if guid in _rolling_promote_active:
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        # 无事件循环（同步上下文）：原地转存 + 同步后续（歌词/轮询跳过，
        # 条目已登记待关联，由收藏列表请求的对账拾起）；转存不了回退后台下载
        dest = _promote_rolling_cache_to_library(guid, hint)
        if dest:
            headers = copy_incoming_headers(request) if request is not None else {}
            _schedule_library_scan(headers)
            _after_rolling_promote(guid, dest, hint, user_guid, headers)
        elif request is not None:
            _schedule_full_fetch(
                request, guid, require_tee_enabled=False,
                info_hint=hint or None,
                favorite_context={"user_guid": user_guid} if user_guid else None,
            )
        return
    _rolling_promote_active.add(guid)
    asyncio.create_task(_rolling_promote_task(request, guid, hint, user_guid))


async def _rolling_promote_task(request: "Request | None", guid: str, hint: dict, user_guid: str) -> None:
    """转存任务体：搬文件（线程池）→ 补歌词 → 通知官方扫描 → 登记待关联起轮询。

    歌词补齐排在扫描之前：官方扫描入库时 .lrc 已落在音频旁，入库即带歌词
    （FNMUSIC_LYRIC_AUTO_DL 开启时；未开启时 _auto_lyric_after_finalize 直接返回）。
    元数据缺失转存不了（快照与 ID3 双空）时回退后台整轨下载：用下载会话的新鲜
    元数据定名落库，避免歌卡在滚动缓存里被淘汰。
    """
    try:
        dest = await asyncio.to_thread(_promote_rolling_cache_to_library, guid, hint)
        if not dest:
            _schedule_full_fetch(
                request, guid, require_tee_enabled=False,
                info_hint=hint or None,
                favorite_context={"user_guid": user_guid} if user_guid else None,
            )
            return
        headers = copy_incoming_headers(request) if request is not None else {}
        try:
            await _auto_lyric_after_finalize(
                _synth_request(headers or {}), guid, {"dest": dest, "title": hint.get("title") or ""})
        except Exception as e:
            logger.info("auto lyric after promote failed for %s: %s", guid, type(e).__name__)
        _schedule_library_scan(headers)
        _after_rolling_promote(guid, dest, hint, user_guid, headers)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning("Promote rolling cache failed for %s: %s", guid, type(e).__name__)
    finally:
        _rolling_promote_active.discard(guid)


def _after_rolling_promote(guid: str, dest: str, hint: dict, user_guid: str, headers: dict) -> None:
    """转存成功后续链（同步部分）：登记待关联 + 起轮询，官方扫描入库后自动转官方红心。

    与 _seed_pending_from_favorites 的列表自愈互补——这里是收藏/自愈动作即时
    触发，不必等下一次收藏列表请求。
    """
    if not user_guid:
        return
    _register_pending_official_link(user_guid, guid, hint)
    _spawn_link_poller(guid, hint, headers, user_guid)
    logger.info("Rolling cache promoted for %s -> %s; favorite link registered", guid, os.path.basename(dest))


def _promote_rolling_cache_to_library(guid: str, hint: dict) -> "str | None":
    """把滚动缓存音频定名挪进曲库（红心触发，复用已下载的文件不重复拉流）。

    定名优先级：收藏快照 > 文件自带 ID3。移动含 .lrc 随迁、写路径 ref、写标签。
    两边可能不在同一文件系统，用 shutil.move 兜底跨设备。快照与 ID3 都拿不到
    歌名时返回 None（保持缓存形态，交由调用方回退后台下载/列表自愈重试），
    绝不以 unknown 定名入库。返回落库路径。
    """
    cached = find_cache_file(guid)
    if not cached:
        return None
    title = str(hint.get("title") or "").strip()
    artist = str(hint.get("artist") or "").strip()
    album = str(hint.get("album") or "").strip()
    if not title or not artist:
        t2, a2, al2 = read_media_tags(cached)
        title = title or t2
        artist = artist or a2
        album = album or al2
    if not title:
        return None
    ext = os.path.splitext(cached)[1].lstrip(".") or "mp3"
    lib = download_subdir(tee_save_dir(), artist, album)
    os.makedirs(lib, exist_ok=True)
    dest = unique_library_path(lib, library_basename(title, artist, source_from_online_guid(guid)), ext)
    try:
        os.replace(cached, dest)
    except OSError:
        shutil.move(cached, dest)  # 跨文件系统（cache 与曲库不同挂载点）
    remember_media_path(guid, dest)
    old_lrc = os.path.splitext(cached)[0] + ".lrc"
    if os.path.exists(old_lrc):
        new_lrc = os.path.splitext(dest)[0] + ".lrc"
        if not os.path.exists(new_lrc):
            try:
                shutil.move(old_lrc, new_lrc)
            except OSError:
                pass
    write_audio_tags(dest, title, artist, album)
    logger.info("Promoted rolling cache for %s -> %s", guid, os.path.basename(dest))
    return dest


def _repair_unknown_cached(guid: str, title: str, artist: str, album: str) -> bool:
    """把已落盘但命名为 unknown 的曲库文件改名成「歌手 - 歌名」。

    播放期搜索缓存与 musicdl info 双双过期时会以 unknown 定名；红心命中这种
    文件时按收藏快照纠正：音频改名、随迁 .lrc、更新 guid→路径 ref 与音频标签。
    非 unknown 文件或无歌名返回 False（不动已有正确命名的文件）。
    """
    cached = find_cache_file(guid)
    if not cached or not title:
        return False
    stem = os.path.splitext(os.path.basename(cached))[0]
    if stem != "unknown" and not re.fullmatch(r"unknown \(\d+\)", stem):
        return False
    directory = os.path.dirname(cached)
    ext = os.path.splitext(cached)[1].lstrip(".") or "mp3"
    dest = unique_library_path(directory, library_basename(title, artist, source_from_online_guid(guid)), ext)
    try:
        os.replace(cached, dest)
    except OSError as e:
        logger.warning("Failed to rename unknown file for %s: %s", guid, e)
        return False
    remember_media_path(guid, dest)
    old_lrc = os.path.splitext(cached)[0] + ".lrc"
    if os.path.exists(old_lrc):
        new_lrc = os.path.splitext(dest)[0] + ".lrc"
        if not os.path.exists(new_lrc):
            try:
                os.replace(old_lrc, new_lrc)
            except OSError:
                pass
    if title or artist:
        write_audio_tags(dest, title, artist, album)
    logger.info("Repaired unknown filename for %s -> %s", guid, os.path.basename(dest))
    return True


async def _info_for_background_save(request: Request, guid: str, info: dict | None) -> dict:
    """后台整轨/续传落盘前补齐元数据。

    本地推荐歌单、网易账号歌单、历史/收藏里已有标题就用那份，不再打源站。
    都没有时再拉一次歌曲信息（数秒，不占播放起播的 0.75 秒窗口）。
    """
    base = dict(info or {})
    if _tag_fields(base)[0]:
        return base
    local = _lookup_playlist_cache_track(guid) or _lookup_online_snapshot(guid)
    if local and _tag_fields(local)[0]:
        merged = dict(local)
        if base.get("ext"):
            merged["ext"] = base["ext"]
        if base.get("lyric"):
            merged["lyric"] = base["lyric"]
        return merged
    try:
        fetched = await asyncio.wait_for(_fetch_online_info(request, guid), timeout=4.0)
    except Exception as exc:
        logger.info("background online info missed for %s: %s", guid, type(exc).__name__)
        return base
    if isinstance(fetched, dict) and _tag_fields(fetched)[0]:
        if base.get("ext") and not fetched.get("ext"):
            fetched = dict(fetched)
            fetched["ext"] = base["ext"]
        return fetched
    logger.info("background online info empty for %s", guid)
    return base


def _audio_probe_duration_s(path: str) -> "float | None":
    """按内容魔数嗅探音频真实格式并读取时长（秒）。

    老曲库常见"后缀与内容不符"（.flac 装 mp3），mutagen 按扩展名会失败，
    必须按头部字节选解析器。解析失败返回 None（调用方不阻断）。
    """
    try:
        with open(path, "rb") as f:
            head = f.read(4096)
    except OSError:
        return None
    try:
        from mutagen.flac import FLAC
        from mutagen.mp3 import MP3
        from mutagen.mp4 import MP4
        from mutagen.oggvorbis import OggVorbis
        if head[:4] == b"fLaC":
            return float(FLAC(path).info.length)
        if head[4:8] == b"ftyp":
            return float(MP4(path).info.length)
        if head[:4] == b"OggS":
            return float(OggVorbis(path).info.length)
        if head[:3] == b"ID3" or (head[0] == 0xFF and head[1] in (0xFB, 0xF3, 0xFA, 0xF2)):
            return float(MP3(path).info.length)
    except Exception:
        return None
    return None


def _sniff_audio_ext(path: str) -> "str | None":
    """按内容魔数返回真实扩展名（修正"标称 flac 实为 mp3"的落库命名）。"""
    try:
        with open(path, "rb") as f:
            head = f.read(64)
    except OSError:
        return None
    if head[:4] == b"fLaC":
        return "flac"
    if head[4:8] == b"ftyp":
        return "m4a"
    if head[:4] == b"OggS":
        return "ogg"
    if head[:3] == b"ID3" or (head[0] == 0xFF and head[1] in (0xFB, 0xF3, 0xFA, 0xF2)):
        return "mp3"
    return None


async def _find_alt_full_version(
    request: Request, title: str, artist: str, min_tier: int = 2,
) -> "dict | None":
    """网易仅给试听片段（或音质不达标）时，从 musicdl 源找同名可用完整版。

    min_tier 为音质门槛（0=无损 1>=256k 2=不限），候选按元数据分档过滤后
    取最好的一档；返回可播在线曲目条目（含 guid），找不到返回 None。
    """
    keyword = f"{title} {artist}".strip()
    if not keyword:
        return None
    try:
        data = await fetch_musicdl_search(get_musicdl_client(request.app), keyword, CONC_LIMIT := 10)
    except Exception as e:
        logger.warning("alt source search failed for %r: %s", keyword[:40], type(e).__name__)
        return None
    items = (data or {}).get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return None
    t_norm = re.sub(r"[\s\-_·・.,，。!！?？'\"“”‘’:：;；、()\[\]【】&+/]+", "", str(title or "").lower())

    def norm(v: object) -> str:
        return re.sub(r"[\s\-_·・.,，。!！?？'\"“”‘’:：;；、()\[\]【】&+/]+", "", str(v or "").lower())
    best = None
    best_tier = 3
    for it in items:
        if not isinstance(it, dict):
            continue
        if not str(it.get("download_url") or "").startswith(("http", "/")):
            continue
        if norm(it.get("title")) != t_norm or not t_norm:
            continue
        cand_artist = norm(it.get("artist"))
        a_tokens = [norm(t) for t in re.split(r"[&/,、\s]+", str(artist or "")) if norm(t)]
        if a_tokens and cand_artist and not any(t in cand_artist for t in a_tokens):
            continue
        tier = _quality_tier_of(it.get("ext"), it.get("file_size"), it.get("duration_s"))
        if tier > min_tier or tier >= best_tier:
            continue
        best, best_tier = it, tier
    return best


_LOSSLESS_DL_EXTS = ("flac", "ape", "wav", "aiff", "alac")


def _quality_tier_of(ext: object, size: object, duration_s: object) -> int:
    """音质分档（小值优）：0=无损，1=≥256kbps，2=低码率/未知。"""
    e = str(ext or "").strip().lower()
    if e in _LOSSLESS_DL_EXTS:
        return 0
    try:
        size_i = int(size or 0)
        dur_f = float(duration_s or 0)
    except (TypeError, ValueError):
        return 2
    if size_i > 0 and dur_f > 0:
        return 1 if size_i * 8 / dur_f >= 256_000 else 2
    return 2


def _download_min_tier() -> int:
    """收藏下载音质门槛 → 允许的最差档位（any=2 / 320=1 / lossless=0）。"""
    return {"lossless": 0, "320": 1}.get(str(CONF.get("download_min_quality") or "any").lower(), 2)


async def _full_fetch_download(
    guid: str, cred_headers: dict, info_hint: dict | None = None, favorite_context: dict | None = None,
    _fetch_depth: int = 0,
) -> None:
    """后台整轨下载 online guid 并落盘（独立于客户端连接，不占播放路径预算）。"""
    part = None
    resp = None
    owned = None
    try:
        # 合成最小 Request scope（触发请求的凭证头 + app 实例），完整复用在线取
        # 流的解析/元数据/首字节校验逻辑；Range 传 None 保证拿到完整资源。
        scope_headers = [
            (str(k).lower().encode("latin-1"), str(v).encode("latin-1"))
            for k, v in (cred_headers or {}).items()
        ]
        fake_request = Request({"type": "http", "headers": scope_headers, "app": app})
        opened = await _open_online_stream(fake_request, guid, None)
        if not opened:
            raise RuntimeError("open failed")
        resp, owned, ext, info, chunks, first = opened
        # 后台上下文拿不到搜索会话缓存，info 可能缺字段（musicdl 甚至整体为 None）：
        # 用收藏快照等 hint 补齐，保证落盘文件名（歌手 - 歌名）与音频标签正确。
        hint = dict(info_hint or {})
        if hint:
            info = dict(info or {})
            for key in ("title", "artist", "album", "lyric", "lrc", "ext", "duration_s", "cover_url"):
                if info.get(key) in (None, "") and hint.get(key) not in (None, ""):
                    info[key] = hint[key]
        expected = None
        length = resp.headers.get("content-length", "")
        if length.isdigit():
            expected = int(length)
        directory = tee_save_dir()
        os.makedirs(directory, exist_ok=True)
        part = os.path.join(directory, f"{cache_safe_guid(guid)}.{uuid4().hex}.part")
        written = 0
        with open(part, "wb") as fp:
            if first:
                fp.write(first)
                written += len(first)
            async for chunk in chunks:
                if chunk:
                    fp.write(chunk)
                    written += len(chunk)
        if written < 1024 or (expected is not None and written != expected):
            raise RuntimeError(f"size mismatch written={written} expected={expected}")
        # 试听片段检测：网易对无版权/VIP 曲目只给 30s 试听（实测 128kbps/481115B），
        # 内容自洽能过 size 校验但落库即污染曲库（"收藏的歌只能播几十秒"根因）。
        actual_s = await asyncio.to_thread(_audio_probe_duration_s, part)
        nominal_s = float((info or {}).get("duration_s") or hint.get("duration_s") or 0)
        if actual_s and nominal_s and actual_s < nominal_s * 0.6:
            logger.warning(
                "preview snippet detected for %s: actual=%.1fs nominal=%.0fs",
                guid, actual_s, nominal_s)
            if _fetch_depth == 0 and source_from_online_guid(guid) == "netease":
                alt = await _find_alt_full_version(
                    fake_request,
                    str((info or {}).get("title") or hint.get("title") or ""),
                    str((info or {}).get("artist") or hint.get("artist") or ""),
                    _download_min_tier())
                if alt:
                    alt_guid = online_guid_from_item(alt)
                    _remove_quiet(part)
                    part = None
                    with suppress(Exception):
                        await resp.aclose()
                    logger.info("alt source fallback %s -> %s (%s)", guid, alt_guid,
                                str(alt.get("title"))[:40])
                    return await _full_fetch_download(
                        alt_guid, cred_headers, {**(info or {}), **hint},
                        favorite_context, _fetch_depth=1)
            raise RuntimeError(f"preview snippet actual={actual_s:.1f}s nominal={nominal_s:.0f}s")
        # 扩展名按内容校正（标称 flac 实为 mp3 会让落库命名与内容不符）
        sniffed = await asyncio.to_thread(_sniff_audio_ext, part)
        if sniffed and sniffed != ext:
            logger.info("ext sniff corrected for %s: %s -> %s", guid, ext, sniffed)
            ext = sniffed
        # 收藏下载音质门槛：不达标先换源一次，仍不达标拒绝入库（宁缺毋滥）。
        # 用真实字节数+实测时长估码率，比搜索元数据可靠。
        min_tier = _download_min_tier()
        tier = _quality_tier_of(ext, written, actual_s or nominal_s)
        if tier > min_tier:
            logger.info(
                "download quality gate for %s: tier=%d (%s) > min=%d",
                guid, tier, ext, min_tier)
            if _fetch_depth == 0:
                alt = await _find_alt_full_version(
                    fake_request,
                    str((info or {}).get("title") or hint.get("title") or ""),
                    str((info or {}).get("artist") or hint.get("artist") or ""),
                    min_tier)
                if alt:
                    alt_guid = online_guid_from_item(alt)
                    _remove_quiet(part)
                    part = None
                    with suppress(Exception):
                        await resp.aclose()
                    logger.info("quality-gate alt source %s -> %s (%s)", guid, alt_guid,
                                str(alt.get("ext"))[:12])
                    return await _full_fetch_download(
                        alt_guid, cred_headers, {**(info or {}), **hint},
                        favorite_context, _fetch_depth=1)
            raise RuntimeError(
                f"quality gate: tier={tier} ext={ext} below min={min_tier}")
        info = await _info_for_background_save(fake_request, guid, info)
        ext = ext or (info or {}).get("ext") or "mp3"
        meta = await asyncio.to_thread(_tee_finalize, part, guid, ext, info or {}, True)
        part = None
        logger.info("Background full fetch saved %s (%d bytes)", guid, written)
        await _auto_lyric_after_finalize(fake_request, guid, meta)
        _schedule_library_scan(cred_headers)
        if favorite_context:
            user_guid = str(favorite_context.get("user_guid") or "")
            if user_guid:
                _spawn_link_poller(guid, info or hint, cred_headers, user_guid)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        _full_fetch_failed[guid] = time.monotonic()
        logger.warning("Background full fetch failed for %s: %s", guid, type(e).__name__)
    finally:
        if part and os.path.exists(part):
            try:
                os.remove(part)
            except OSError:
                pass
        with anyio.CancelScope(shield=True):
            if resp:
                await resp.aclose()
            if owned:
                await owned.aclose()
        if _full_fetch_tasks.get(guid) is asyncio.current_task():
            del _full_fetch_tasks[guid]


_OFFICIAL_LINK_POLL_S = 5.0
_OFFICIAL_LINK_TIMEOUT_S = 150.0
_PENDING_LINK_TRY_S = 10.0

# 待关联条目：key = f"{user_guid}:{online_guid}"。仅在内存，重启后由
# _seed_pending_from_favorites 按已下载文件自愈重建，无需持久化。
_pending_official_links: "dict[str, dict]" = {}

# 官方绑定轮询任务：key 同 _pending_official_links。同 key 在途不重复起轮询
# （重复收藏/重复落盘/转存与下载完成并发触发时，避免多轮询并发打官方搜索）。
_link_poll_tasks: "dict[str, asyncio.Task]" = {}


def _spawn_link_poller(online_guid: str, info: dict | None, cred_headers: dict, user_guid: str) -> None:
    """同 (user,guid) 在途轮询去重后起官方绑定轮询；无事件循环时跳过（列表对账兜底）。"""
    key = f"{user_guid}:{online_guid}"
    task = _link_poll_tasks.get(key)
    if task is not None and not task.done():
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return

    async def _runner() -> None:
        try:
            await _link_official_favorite(online_guid, info, cred_headers, user_guid)
        finally:
            # 只清理自己的登记：被更新任务顶替时不动新任务的条目
            if _link_poll_tasks.get(key) is asyncio.current_task():
                _link_poll_tasks.pop(key, None)

    _link_poll_tasks[key] = asyncio.create_task(_runner())


# per-user 对账锁：同用户的对账串行执行，条目处理（搜索→建红心→撤在线收藏）
# 不会有两个任务交叉跑，杜绝重复建官方红心与重复搜索（issue #82 对齐）。
_reconcile_locks: "dict[str, asyncio.Lock]" = {}


def _reconcile_lock_for(user_guid: str) -> asyncio.Lock:
    lock = _reconcile_locks.get(user_guid)
    if lock is None:
        lock = asyncio.Lock()
        _reconcile_locks[user_guid] = lock
    return lock


_tee_handoff_active: "set[str]" = set()


def _tee_handoff_slot_available() -> bool:
    """续传并发上限（FNMUSIC_TEE_HANDOFF_MAX，0=关闭）：防快速跳歌形成下载洪泛。"""
    try:
        limit = int(CONF.get("tee_handoff_max") or 0)
    except (TypeError, ValueError):
        limit = 0
    return limit > 0 and len(_tee_handoff_active) < limit


def _remove_quiet(path: str | None) -> None:
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def _synth_request(cred_headers: dict) -> Request:
    """合成最小 Request scope（凭证头 + app 实例），供后台下载复用在线取流逻辑。"""
    scope_headers = [
        (str(k).lower().encode("latin-1"), str(v).encode("latin-1"))
        for k, v in (cred_headers or {}).items()
    ]
    return Request({"type": "http", "headers": scope_headers, "app": app})


def _register_tee_handoff(guid: str, part: str, written: int, expected: int | None,
                          ext: str | None, headers_factory: "Callable[[], dict] | None") -> None:
    """tee 流式下载被客户端中断（切歌/退出）后，把未完成的 part 交给后台续传完成。"""
    if find_cache_file(guid):
        _remove_quiet(part)
        return
    task = _full_fetch_tasks.get(guid)
    if task is not None and not task.done():
        # 已有在途整轨下载：交给它完成，不重复续传
        _remove_quiet(part)
        return
    now = time.monotonic()
    _prune_full_fetch_state(now)
    if now - _full_fetch_failed.get(guid, -_FULL_FETCH_COOLDOWN_S) < _FULL_FETCH_COOLDOWN_S:
        _remove_quiet(part)
        return
    headers = headers_factory() if headers_factory is not None else {}
    task = asyncio.create_task(_tee_handoff_download(guid, part, written, expected, ext, headers))
    _full_fetch_tasks[guid] = task
    _tee_handoff_active.add(guid)

    def _done(t: "asyncio.Task") -> None:
        _tee_handoff_active.discard(guid)
        if _full_fetch_tasks.get(guid) is t:
            del _full_fetch_tasks[guid]

    task.add_done_callback(_done)


async def _tee_handoff_download(guid: str, part: str, written: int, expected: int | None,
                                ext: str | None, cred_headers: dict) -> None:
    """续传被中断的 tee 下载；源不支持断点续传或长度不符时回退整轨重下。"""
    try:
        resumed = await _resume_part_download(guid, part, written, expected, ext, cred_headers)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning("Tee handoff resume error for %s: %s", guid, type(e).__name__)
        resumed = False
    if resumed:
        return
    _remove_quiet(part)
    await _full_fetch_download(guid, cred_headers)


async def _resume_part_download(guid: str, part: str, written: int, expected: int | None,
                                ext: str | None, cred_headers: dict) -> bool:
    """Range 断点续拉剩余字节追加进 part；不可续传返回 False（调用方回退整轨重下）。"""
    fake_request = _synth_request(cred_headers)
    opened = await _open_online_stream(fake_request, guid, f"bytes={written}-")
    if not opened:
        return False
    resp, owned, stream_ext, info, chunks, first = opened
    try:
        if resp.status_code != 206:
            # 源忽略 Range 返回 200：无法续传
            return False
        match = re.fullmatch(
            r"bytes\s+(\d+)-(\d+)/(\d+)", resp.headers.get("content-range", "").strip(), re.I,
        )
        if not match or int(match.group(1)) != written:
            return False
        total = int(match.group(3))
        if total <= 0 or (expected is not None and total != expected):
            return False
        append_written = 0
        with open(part, "ab") as fp:
            if first:
                fp.write(first)
                append_written += len(first)
            async for chunk in chunks:
                if chunk:
                    fp.write(chunk)
                    append_written += len(chunk)
        final_size = written + append_written
        if final_size < 1024 or final_size != total:
            raise RuntimeError(f"resume size mismatch final={final_size} total={total}")
        info = await _info_for_background_save(fake_request, guid, info)
        resolved_ext = ext or stream_ext or (info or {}).get("ext") or "mp3"
        meta = await asyncio.to_thread(_tee_finalize, part, guid, resolved_ext, info or {}, True)
        logger.info("Tee handoff resumed %s (+%d bytes, total %d)", guid, append_written, final_size)
        await _auto_lyric_after_finalize(fake_request, guid, meta)
        _schedule_library_scan(cred_headers)
        return True
    finally:
        with anyio.CancelScope(shield=True):
            await resp.aclose()
            if owned:
                await owned.aclose()


# === 绑定登记（online guid -> 官方 guid，bind_registry.json） ===
# 官方绑定完成后本地映射已删，但客户端旧会话可能仍持伪装 id 操作取消收藏；
# 登记命中时翻译成官方 guid 转发官方删除，避免"取消没生效"。

_BIND_REGISTRY_LIMIT = 1000
_BIND_REGISTRY_TTL_S = 30 * 86400.0
_bind_registry: "dict[str, dict[str, dict]]" = {}
_bind_registry_loaded = False


def bind_registry_path() -> str:
    return os.path.join(_HOME, "bind_registry.json")


def _ensure_bind_registry() -> None:
    global _bind_registry_loaded
    if _bind_registry_loaded:
        return
    _bind_registry_loaded = True
    try:
        with open(bind_registry_path(), encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            for user, entries in data.items():
                if isinstance(entries, dict):
                    _bind_registry[str(user)] = {
                        str(g): e for g, e in entries.items() if isinstance(e, dict)
                    }
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.warning("Failed to load bind registry: %s", e)


def _persist_bind_registry() -> None:
    path = bind_registry_path()
    parent = os.path.dirname(path) or "."
    part_path = f"{path}.{uuid4().hex[:8]}.part"
    try:
        os.makedirs(parent, exist_ok=True)
        with open(part_path, "w", encoding="utf-8") as f:
            json.dump(_bind_registry, f, ensure_ascii=False, indent=2)
        os.replace(part_path, path)
    except Exception as e:
        logger.warning("Failed to persist bind registry: %s", e)
        _remove_quiet(part_path)


def _prune_bind_registry() -> None:
    now = time.time()
    for user in list(_bind_registry):
        entries = _bind_registry[user]
        for g, entry in list(entries.items()):
            try:
                stale = now - float(entry.get("at") or 0) >= _BIND_REGISTRY_TTL_S
            except (TypeError, ValueError):
                stale = True
            if stale:
                entries.pop(g, None)
        if not entries:
            _bind_registry.pop(user, None)
    while sum(len(v) for v in _bind_registry.values()) > _BIND_REGISTRY_LIMIT:
        oldest: "tuple[float, str, str] | None" = None
        for user, entries in _bind_registry.items():
            for g, entry in entries.items():
                try:
                    at = float(entry.get("at") or 0)
                except (TypeError, ValueError):
                    at = 0.0
                if oldest is None or at < oldest[0]:
                    oldest = (at, user, g)
        if oldest is None:
            break
        _bind_registry[oldest[1]].pop(oldest[2], None)
        if not _bind_registry[oldest[1]]:
            _bind_registry.pop(oldest[1], None)


def _record_bind(user_guid: str, guid: str, official_guid: str) -> None:
    """官方写入成功后登记 online guid → 官方 guid 映射（旧会话假 id 删除时翻译转发）。"""
    _ensure_bind_registry()
    entries = _bind_registry.setdefault(user_guid, {})
    entries[guid] = {"official": official_guid, "at": time.time()}
    _prune_bind_registry()
    _persist_bind_registry()


def lookup_bind_entry(user_guid: str, guid: str) -> "dict | None":
    _ensure_bind_registry()
    entry = _bind_registry.get(user_guid, {}).get(guid)
    return dict(entry) if isinstance(entry, dict) else None


def _forget_bind(user_guid: str, guid: str) -> None:
    """取消官方红心成功后清掉登记（防翻译转发变成已删对象的空操作）。"""
    _ensure_bind_registry()
    entries = _bind_registry.get(user_guid)
    if not entries or guid not in entries:
        return
    entries.pop(guid, None)
    if not entries:
        _bind_registry.pop(user_guid, None)
    _persist_bind_registry()


def _lookup_bind_any_user(raw_guid: str) -> "tuple[str, str, dict] | None":
    """跨用户按在线 guid 或其伪装 32hex 形态反查绑定登记。

    返回 (user_guid, online_guid, entry)。官方绑定完成后本地映射已删、伪装
    反查表可能不再认识该 id，这里兜底直接比对确定性 md5。
    """
    _ensure_bind_registry()
    raw = str(raw_guid or "").strip()
    if not raw or not _bind_registry:
        return None
    resolved = resolve_real_guid(raw)
    for user, entries in _bind_registry.items():
        if is_online_guid(resolved) and resolved in entries:
            return user, resolved, dict(entries[resolved])
    if re.fullmatch(r"[0-9a-fA-F]{32}", raw):
        for user, entries in _bind_registry.items():
            for g, entry in entries.items():
                if fake_official_guid(g) == raw:
                    return user, g, dict(entry)
    return None


def _register_pending_official_link(user_guid: str, guid: str, info: dict | None) -> None:
    title = str((info or {}).get("title") or "").strip()
    if not title:
        logger.warning("Favorite link skipped for %s: no title in snapshot", guid)
        return
    _pending_official_links[f"{user_guid}:{guid}"] = {
        "guid": guid,
        "userGuid": user_guid,
        "title": title,
        "artist": str((info or {}).get("artist") or "").strip(),
        "addedAt": int(time.time()),
        "lastTry": 0.0,
    }


def _seed_pending_from_favorites(user_guid: str, items: list) -> None:
    """把"已下载落盘但还没转成官方红心"的在线收藏补进待关联集合（自愈入口）。

    升级/重启丢失内存态、或下载完成后迟迟未被索引的条目，都靠这里在每次收藏
    列表请求时重新拾起。**只认曲库内的文件**：官方扫描不索引 cache 目录，滚动
    缓存（关边听边存时的播放缓存）形态的条目进了待关联集合也永远匹配不上，
    只会每轮列表请求反复打官方搜索（issue #82 对齐）。滚动缓存由列表自愈循环
    先转存进曲库，下一次列表请求再经这里拾起。
    """
    for it in items:
        guid = str(it.get("guid") or "")
        if not guid or not is_online_guid(guid):
            continue
        key = f"{user_guid}:{guid}"
        if key in _pending_official_links:
            continue
        cached = find_cache_file(guid)
        if not cached or _is_rolling_cache_stem(cached, guid):
            continue
        snapshot = it.get("track") if isinstance(it.get("track"), dict) else None
        _register_pending_official_link(user_guid, guid, _snapshot_to_info(snapshot) if snapshot else None)


# 快照/占位歌手：不作歌手约束（否则“未知艺术家”占位导致对账永远失败）
_ARTIST_PLACEHOLDERS = {"", "未知艺术家", "未知歌手", "未知", "unknown", "none", "null"}


def _match_local_track(tracks: list, title: str, artist: str) -> dict | None:
    """官方搜索结果里找下载落盘的那首本地曲目：歌名必须相等；歌手非占位时
    按 token 全包含判断（顺序/分隔符无关），占位歌手不作约束。

    历史坑：快照占位“未知艺术家”被当真歌手 → 永不命中；“六哲&陈娟儿” vs
    官方“陈娟儿 六哲”顺序分隔不同 → 字符串包含判断失败。两者都曾让对账静默卡死。
    """

    def _norm(s: object) -> str:
        return re.sub(r"[\s\-_·・.,，。!！?？'\"“”‘’:：;；、()\[\]【】&+/]+", "", str(s or "").lower())

    def _artist_tokens(s: object) -> list[str]:
        raw = re.split(r"[&/+,、，\s]+", str(s or ""))
        out = []
        for x in raw:
            t = _norm(x)
            if t and t not in _ARTIST_PLACEHOLDERS:
                out.append(t)
        return out

    def _artist_names(tr: dict) -> str:
        names = [artist_from_track(tr)]
        artists = tr.get("artists")
        if isinstance(artists, list):
            for x in artists:
                if isinstance(x, dict) and x.get("name"):
                    names.append(str(x["name"]))
        return " ".join(n for n in names if n)

    t_norm = _norm(title)
    local_tokens = _artist_tokens(artist)  # 占位符被过滤 → 空 = 不约束歌手

    def _cand_artist_text(tr: dict) -> str:
        """官方歌手文本；artists 关联为空（老曲库按文件名整段入库，title=
        "歌手1 _ 歌手2 - 歌名" 且 track_artist 无行）时退回 title 全段——
        文件名自带歌手，可做交集把关，否则交集恒空对账永不命中。"""
        return _norm(_artist_names(tr)) or _norm(title_from_track(tr))

    def _title_strict(tr: dict) -> bool:
        return _norm(title_from_track(tr)) == t_norm

    def _title_seg(tr: dict) -> bool:
        # 文件名整段形态（"黄征 _ 羽·泉 - 奔跑"）：按" - "切段，任一段与歌名相等。
        # 只作第二轮——刮削形态行（title=纯歌名+artists 关联）必须优先命中，
        # 否则同曲双行并存时收藏会挂到文件名形态老行，显示"歌手 - 歌名"。
        raw = str(title_from_track(tr) or "")
        return any(_norm(seg) == t_norm for seg in re.split(r"\s+-\s+", raw) if _norm(seg))

    def _artist_gate(tr: dict) -> bool:
        if not local_tokens:
            return True
        cand_all = _cand_artist_text(tr)
        return bool(cand_all) and any(t in cand_all for t in local_tokens)

    # 轮1：严格标题相等——刮削形态行（title=纯歌名）优先，双行并存时收藏挂好行
    for tr in tracks:
        if not isinstance(tr, dict):
            continue
        if not _title_strict(tr):
            continue
        if _artist_gate(tr):
            return tr
    # 轮2：文件名整段形态段相等（老曲库行兜底）
    for tr in tracks:
        if not isinstance(tr, dict):
            continue
        if not _title_seg(tr):
            continue
        if _artist_gate(tr):
            return tr
    # 二级放宽：官方刮削 title 可能带序号/后缀（"03.晴天" vs "晴天"、
    # "错错错 (Live)" vs "错错错"）——严格相等无果时按归一化前缀包含再试一轮。
    # 仅在本地有歌手时启用：歌手交集是防误配的闸（"晴天" vs "晴天的约定"
    # 会被不同歌手拦下），无歌手时保持严格相等。
    if local_tokens:
        for tr in tracks:
            if not isinstance(tr, dict):
                continue
            cand_t = _norm(title_from_track(tr))
            if not cand_t or not t_norm:
                continue
            # 互含（序号在前 "03晴天" 或后缀在后 "错错错live" 都能命中），限长防极端泛化
            if not ((t_norm in cand_t or cand_t in t_norm) and abs(len(cand_t) - len(t_norm)) <= 8):
                continue
            cand_all = _cand_artist_text(tr)
            if cand_all and any(t in cand_all for t in local_tokens):
                return tr
    return None


def _repair_filename_track_metadata(track_guid: str, title: str, artist: str) -> None:
    """把"文件名整段入库"的官方行补写成刮削形态（收藏/列表显示正确）。

    老曲库文件被官方按文件名入库：track.title='谢霆锋 - 因为爱所以爱'、
    track_artist 无关联——收藏列表显示"歌手 - 歌名"且歌手空。对账匹配成功后
    用快照的权威歌名/歌手补写 DB 并补齐 artist 关联（写入先例：匹配页写
    lyric/cover_guid）。只在形态明显更差（title 含分隔符且不等）或 artists
    全无时动手，幂等。
    """
    title = str(title or "").strip()
    if not title:
        return
    db_path = str(CONF.get("music_db") or "")
    if not db_path or not os.path.exists(db_path):
        return
    artists = [p.strip() for p in re.split(r"\s*[/&,、]\s*", str(artist or "")) if p.strip()]
    try:
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            row = conn.execute(
                "select id, title from track where guid = ? and is_audio_file_deleted = 0",
                (str(track_guid),),
            ).fetchone()
            if not row:
                return
            track_id, cur_title = row[0], str(row[1] or "")
            has_artist = conn.execute(
                "select 1 from track_artist where track_id = ? limit 1", (track_id,)
            ).fetchone() is not None
            need_title = bool(cur_title) and cur_title != title and (" - " in cur_title or " _ " in cur_title)
            need_artist = bool(artists) and not has_artist
            if not (need_title or need_artist):
                return
            with conn:
                if need_title:
                    conn.execute(
                        "update track set title = ?, updated_at = CURRENT_TIMESTAMP where id = ?",
                        (title, track_id),
                    )
                if need_artist:
                    for order, name in enumerate(artists):
                        found = conn.execute(
                            "select id from artist where name = ? limit 1", (name,)
                        ).fetchone()
                        if found:
                            artist_id = found[0]
                        else:
                            artist_id = conn.execute(
                                "insert into artist (guid, name, metadata_mode) values (?, ?, 2)",
                                (uuid4().hex, name),
                            ).lastrowid
                        exists = conn.execute(
                            "select 1 from track_artist where track_id = ? and artist_id = ?",
                            (track_id, artist_id),
                        ).fetchone()
                        if not exists:
                            conn.execute(
                                "insert into track_artist (track_id, artist_id, artist_order) values (?, ?, ?)",
                                (track_id, artist_id, order),
                            )
            logger.info(
                "Official row metadata repaired for %s: title %r -> %r, artists %r added=%s",
                str(track_guid)[:36], cur_title[:40], title[:40], artists, not has_artist,
            )
        finally:
            conn.close()
    except Exception as e:
        logger.warning("Official row metadata repair failed for %s: %s", str(track_guid)[:36], type(e).__name__)


async def _reconcile_official_links_for_user(cred_headers: dict, user_guid: str) -> bool:
    """对该用户的待关联条目做一轮对账：查官方库→建官方红心→撤对应在线收藏。

    只处理当前用户自己的条目（收藏操作必须以该用户身份发起）；每条目 10 秒
    节流，避免收藏列表频繁刷新时反复打官方搜索。返回本轮是否发生转换。

    同用户并发对账串行（per-user 锁）：收藏列表请求与轮询任务并发触发时，
    避免重复官方搜索与重复建官方红心（issue #82 对齐：在途去重）。
    """
    async with _reconcile_lock_for(user_guid):
        converted = False
        now = time.monotonic()
        headers = dict(cred_headers or {})
        client = get_upstream_client(app)
        for key, entry in list(_pending_official_links.items()):
            if entry.get("userGuid") != user_guid:
                continue
            if now - float(entry.get("lastTry") or 0) < _PENDING_LINK_TRY_S:
                continue
            title = str(entry.get("title") or "")
            if not title:
                _pending_official_links.pop(key, None)
                continue
            entry["lastTry"] = now
            try:
                # 官方搜索只认 q 参数（keyword 返回 100002 invalid arguments，
                # data 恒为空导致对账永远匹配不上——历史 unknown 转收藏失败的根源）
                req = client.build_request(
                    "GET", "/music/api/v1/search/track",
                    params={"q": title, "page": 1, "size": 50}, headers=headers,
                )
                resp = await client.send(req)
                if resp.status_code != 200:
                    continue
                try:
                    payload = resp.json() or {}
                except Exception:
                    continue
                if payload.get("code") != 0:
                    logger.warning(
                        "Favorite link search rejected for %s: code=%s msg=%s",
                        entry["guid"], payload.get("code"), str(payload.get("msg"))[:80],
                    )
                    continue
                data = payload.get("data")
                tracks = data.get("list") if isinstance(data, dict) else None
                if not isinstance(tracks, list):
                    continue
                target = _match_local_track(tracks, title, str(entry.get("artist") or ""))
                if not target:
                    # 匹配失败不再静默：每条目只打一次（对账每 10s 一轮，防刷屏）
                    if not entry.get("loggedNoMatch") and tracks:
                        first = tracks[0] if isinstance(tracks[0], dict) else {}
                        logger.info(
                            "Favorite link no match %s: local=%r/%r first=%r/%r candidates=%d",
                            entry["guid"], title, str(entry.get("artist") or "")[:40],
                            title_from_track(first),
                            str(artist_from_track(first))[:40], len(tracks),
                        )
                        entry["loggedNoMatch"] = True
                    continue
                official_guid = str(target.get("guid") or "")
                if not official_guid or is_online_guid(official_guid):
                    continue
                # 老曲库"文件名整段入库"行：用快照权威元数据补写，收藏/列表显示刮削形态
                await asyncio.to_thread(
                    _repair_filename_track_metadata, official_guid, title, str(entry.get("artist") or ""))
                req = client.build_request(
                    "POST", "/music/api/v1/favorite-track/create",
                    headers=headers, json={"trackGUID": official_guid},
                )
                resp = await client.send(req)
                if resp.status_code != 200:
                    logger.warning(
                        "Official favorite create failed for %s (%s): %s; will retry",
                        official_guid, entry["guid"], resp.status_code,
                    )
                    continue
                async with _FAV_LOCK:
                    try:
                        items = load_online_favorites(user_guid)
                        kept = [it for it in items if str(it.get("guid") or "") != entry["guid"]]
                        if len(kept) != len(items):
                            save_online_favorites(user_guid, kept)
                    except Exception as e:
                        logger.warning("Failed to drop online favorite %s for %s: %s", entry["guid"], user_guid, e)
                _record_bind(user_guid, entry["guid"], official_guid)
                _pending_official_links.pop(key, None)
                converted = True
                logger.info("Favorite download linked to official track %s (was %s)", official_guid, entry["guid"])
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("Favorite link reconcile failed for %s: %s", entry["guid"], type(e).__name__)
        return converted


async def _link_official_favorite(online_guid: str, info: dict | None, cred_headers: dict, user_guid: str) -> None:
    """红心下载落盘后，限时轮询官方库把新生成的本地曲目转成官方红心。

    超时（官方未把文件索引进库）不放弃——条目留在待关联集合，每次收藏列表
    请求都会先做一轮对账，文件被索引到的瞬间即完成转换。收藏始终不丢。
    """
    _register_pending_official_link(user_guid, online_guid, info)
    deadline = time.monotonic() + _OFFICIAL_LINK_TIMEOUT_S
    while time.monotonic() < deadline:
        await asyncio.sleep(_OFFICIAL_LINK_POLL_S)
        try:
            await _reconcile_official_links_for_user(cred_headers, user_guid)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("Favorite link poll failed for %s: %s", online_guid, type(e).__name__)
        if f"{user_guid}:{online_guid}" not in _pending_official_links:
            return
    logger.info(
        "Official track for favorite %s not indexed within %ss; will retry on favorites list requests",
        online_guid, _OFFICIAL_LINK_TIMEOUT_S,
    )


async def _stream_head_response(request: Request, guid: str, cached: str | None, range_header: str | None) -> Response:
    """HEAD 探测（部分手机播放器先 HEAD 后 GET）：缓存命中回真实大小头；在线源轻量试开一次即关。"""
    if cached:
        ext = os.path.splitext(cached)[1].lstrip(".") or "mp3"
        full = serve_file_with_range(cached, range_header, media_type_for_ext(ext))
        return Response(status_code=full.status_code, headers=dict(full.headers))
    opened = None
    try:
        opened = await asyncio.wait_for(_open_online_stream(request, guid, range_header), timeout=_ONLINE_STREAM_OPEN_TIMEOUT_S)
    except Exception:
        opened = None
    if not opened:
        return JSONResponse(content={"code": 404, "msg": "online source unavailable", "data": None}, status_code=404)
    resp, owned, _ext, _info, _chunks, _first = opened
    headers = _media_stream_headers({"Cache-Control": "no-store"})
    for key in ("content-type", "content-length", "content-range"):
        val = resp.headers.get(key)
        if val:
            headers[key] = val
    with anyio.CancelScope(shield=True):
        await resp.aclose()
        if owned:
            await owned.aclose()
    return Response(status_code=206 if "content-range" in headers else 200, headers=headers)


def _candidate_kbps(item: dict) -> float:
    """同录音候选的估算码率 kbps（file_size*8/duration）；未知返回 0。"""
    try:
        dur = float(item.get("duration_s") or 0)
        size = float(item.get("file_size") or 0)
        if dur > 0 and size > 0:
            return size * 8.0 / dur / 1000.0
    except (TypeError, ValueError):
        pass
    return 0.0


def ordered_stream_alternatives(item: dict) -> list[dict]:
    """musicdl 同录音跨平台候选按音质模式排序。

    high：码率高者优先；balanced：中间码率先向下再向上；smooth：码率低者优先。
    无码率信息时保持原始顺序。
    """
    alts = [
        x for x in (item.get("_alternatives") or [])
        if isinstance(x, dict) and _same_recording(item, x)
    ]
    level = qp.normalize_quality(str(CONF.get("play_quality") or "lossless"))
    known = sorted({round(_candidate_kbps(x), 1) for x in alts if _candidate_kbps(x) > 0})
    if not known:
        return list(alts)
    # 无损及以上目标：码率高者优先（无损候选 kbps 自然最高）；有损目标：最接近
    # 目标码率者优先（同距取低），不主动上探更高档。
    if qp.QUALITY_LEVELS.index(level) >= qp.QUALITY_LEVELS.index("lossless"):
        order = list(reversed(known))
    else:
        tgt = {"standard": 128.0, "higher": 192.0, "exhigh": 320.0}[level]
        order = sorted(known, key=lambda v: (abs(v - tgt), v))
    rank = {v: i for i, v in enumerate(order)}
    return sorted(alts, key=lambda x: rank.get(round(_candidate_kbps(x), 1), len(order)))


@app.api_route("/music/api/v1/track/stream", methods=["GET", "HEAD"])
@app.api_route("/music/api/v1/track/stream/{subpath:path}", methods=["GET", "HEAD"])
async def stream_track(request: Request, subpath: str = ""):
    guid = extract_guid(request, subpath if is_online_guid(subpath) else None)
    if not is_online_guid(guid):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    range_header = request.headers.get("range")
    cached = find_cache_file(guid)
    log_stream_probe(request.method, guid, range_header, bool(cached))
    if request.method == "HEAD":
        return await _stream_head_response(request, guid, cached, range_header)
    if cached:
        ext = os.path.splitext(cached)[1].lstrip(".") or "mp3"
        return serve_file_with_range(cached, range_header, media_type_for_ext(ext),
                                     delivery_kind="cached", delivery_guid=guid)
    item, entry = _retained_track(request, guid)
    candidates = [guid]
    # Byte offsets are encoding-specific: do not cross sources on seek/probe.
    if should_cache(range_header) and item and request.query_params.get("_ext_rendition") != "1":
        candidates += [online_guid_from_item(x) for x in ordered_stream_alternatives(item)]
    deadline = asyncio.get_running_loop().time() + _ONLINE_STREAM_TOTAL_BUDGET_S
    for candidate in list(dict.fromkeys(candidates))[:3]:
        if not _source_enabled(candidate):
            continue
        for attempt in range(2):
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            try:
                # 单次解析预算与 musicbox-service 进程内取链（毫秒级）+ 网络抖动余量对齐
                opened = await asyncio.wait_for(_open_online_stream(request, candidate, range_header), timeout=min(_ONLINE_STREAM_OPEN_TIMEOUT_S, remaining))
            except Exception as exc:
                logger.warning("Stream startup failed for %s: %s", candidate, type(exc).__name__)
                opened = None
            if opened:
                resp, owned, ext, info, chunks, first = opened
                if candidate != guid:
                    # Publish the selected source identity before any audio.
                    # The client owns B's URL for later Range requests even if
                    # this proxy's search session expires; never alias B as A.
                    with anyio.CancelScope(shield=True):
                        await resp.aclose()
                        if owned:
                            await owned.aclose()
                    # Behind the fnOS gateway over a unix socket the request
                    # scheme is always http and the Host header carries no
                    # port, so an absolute URL would strand https/wan clients
                    # on an unreachable address; only a relative Location is
                    # safe for every client entry point.
                    target = request.url.include_query_params(guid=candidate, _ext_rendition="1")
                    location = target.path + (f"?{target.query}" if target.query else "")
                    return RedirectResponse(location, status_code=307, headers={"Cache-Control": "no-store"})
                # Cache the selected source's bytes under its own GUID, never
                # splice a failed stream or alias different encodings for seeks.
                if not should_cache(range_header):
                    # 定长窗口客户端：本响应过不了 tee 写盘门，注册后台整轨下载兜底
                    _register_full_fetch(request, candidate)
                return stream_tee_response(resp, candidate, range_header,
                    coro_factory=lambda: _online_info(request, candidate, include_lyric=bool(CONF.get("lyric_auto_dl"))),
                    client_to_close=owned,
                    resolved_ext=ext, pre_info=info, chunks=chunks, first_chunk=first,
                    scan_headers_factory=lambda: copy_incoming_headers(request),
                    post_finalize=lambda meta: _auto_lyric_after_finalize(request, candidate, meta))
            if attempt or deadline - asyncio.get_running_loop().time() <= 3:
                break
            if not await _recover_source(request, candidate, entry):
                break
    return JSONResponse(content={"code": 404, "msg": "online source unavailable", "data": None}, status_code=404)


@app.api_route("/music/api/v1/track/hls/{guid}/preset.m3u8", methods=["GET", "HEAD"])
@app.api_route("/music/api/v1/track/hls/{guid}/{filename}", methods=["GET", "HEAD"])
async def track_hls(request: Request, guid: str, filename: str = "preset.m3u8"):
    guid = resolve_real_guid(guid)
    if not is_online_guid(guid):
        return await forward_to_upstream(request, get_upstream_client(request.app))

    info = await _online_info(request, guid)
    duration_s = 0
    if info:
        try:
            duration_s = int(float(info.get("duration_s") or 0))
        except (TypeError, ValueError):
            duration_s = 0
    if duration_s <= 0:
        duration_s = 240

    stream_url = f"/music/api/v1/track/stream?guid={quote(guid, safe='')}"
    playlist = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:3\n"
        f"#EXT-X-TARGETDURATION:{max(duration_s, 1)}\n"
        "#EXT-X-PLAYLIST-TYPE:VOD\n"
        "#EXT-X-MEDIA-SEQUENCE:0\n"
        f"#EXTINF:{duration_s:.3f},\n"
        f"{stream_url}\n"
        "#EXT-X-ENDLIST\n"
    )
    return Response(content=playlist, media_type="application/vnd.apple.mpegurl",
                    headers={"X-Accel-Buffering": "no"})


@app.api_route("/music/api/v1/track/transcode/heartbeat", methods=["GET", "POST"])
@app.api_route("/music/api/v1/track/transcode/quit", methods=["GET", "POST"])
async def track_transcode_session(request: Request):
    guid = await extract_guid_from_body(request)
    if not is_online_guid(guid):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    return JSONResponse(content={"code": 0, "msg": "ok", "data": {"guid": guid}})


@app.api_route("/music/api/v1/track/transcode", methods=["GET", "POST"])
async def track_transcode(request: Request):
    guid = await extract_guid_from_body(request)
    if not is_online_guid(guid):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    return JSONResponse(
        content={
            "code": 0,
            "msg": "ok",
            "status": "success",
            "data": {"guid": guid, "status": "ready"},
        }
    )


async def _online_info(request: Request, guid: str, include_lyric: bool = True) -> dict | None:
    retained, entry = _retained_track(request, guid)
    if not _source_enabled(guid):
        return retained
    try:
        data = await asyncio.wait_for(_fetch_online_info(request, guid, include_lyric=include_lyric), timeout=4.0)
        if data:
            return data
        if await _recover_source(request, guid, entry):
            data = await asyncio.wait_for(_fetch_online_info(request, guid, include_lyric=include_lyric), timeout=3.0)
            if data:
                return data
    except Exception:
        pass
    return retained


async def _fetch_online_info(request: Request, guid: str, include_lyric: bool = True) -> dict | None:
    src = source_from_online_guid(guid)
    if src == "netease":
        musicbox_client = get_musicbox_client(request.app)
        raw_song_id = song_id_from_online_guid(guid)
        song_id = raw_song_id.split(":")[-1]
        try:
            r = await musicbox_client.get(f"/api/v1/song/{song_id}/info", timeout=10.0)
            if r.status_code == 200:
                res_data = r.json()
                if isinstance(res_data, dict) and res_data.get("ok") is not False:
                    data = res_data.get("data")
                    if isinstance(data, dict):
                        name = str(data.get("name") or "")
                        ar = data.get("ar") or []
                        ar_names = []
                        if isinstance(ar, list):
                            for x in ar:
                                if isinstance(x, dict) and x.get("name"):
                                    ar_names.append(str(x["name"]))
                                elif isinstance(x, str):
                                    ar_names.append(x)
                        artist = " / ".join(ar_names)
                        al = data.get("al") or {}
                        album_name = str(al.get("name") or "") if isinstance(al, dict) else ""
                        cover_url = str(al.get("picUrl") or "") if isinstance(al, dict) else ""
                        dt = data.get("dt") or 0
                        duration_s = float(dt) / 1000.0 if dt else 0.0
                        sq = data.get("sq")
                        hr = data.get("hr")
                        h = data.get("h") or {}
                        ext = "flac" if (sq or hr) else "mp3"
                        size_obj = sq or h or {}
                        file_size = int(size_obj.get("size", 0) or 0) if isinstance(size_obj, dict) else 0

                        lyric_text = ""
                        if include_lyric:
                            try:
                                lr = await musicbox_client.get(f"/api/v1/song/{song_id}/lyric", timeout=10.0)
                                if lr.status_code == 200:
                                    l_res = lr.json()
                                    if isinstance(l_res, dict) and l_res.get("ok") is not False:
                                        l_data = l_res.get("data")
                                        if isinstance(l_data, dict):
                                            lyric_text = str(l_data.get("lyric") or "").strip()
                            except Exception as l_err:
                                logger.warning("musicbox lyric fetch in _online_info failed for %s: %s", guid, l_err)

                        return {
                            "id": f"netease:{song_id}",
                            "source": "netease",
                            "title": name,
                            "artist": artist,
                            "album": album_name,
                            "cover_url": cover_url,
                            "duration_s": duration_s,
                            "ext": ext,
                            "file_size": file_size,
                            "lyric": lyric_text,
                        }
        except Exception as e:
            logger.warning("musicbox /info failed for %s: %s", guid, e)
        return None

    if src == "lx":
        lx_client = get_lx_client(request.app)
        song_id = song_id_from_online_guid(guid)
        try:
            r = await lx_client.get("/api/v1/track/info", params={"id": song_id}, timeout=10.0)
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, dict) and data.get("ok") is not False:
                    inner = data.get("data")
                    if isinstance(inner, dict):
                        lyric_text = str(inner.get("lyric") or "").strip()
                        if not lyric_text and include_lyric:
                            try:
                                lr = await lx_client.get(
                                    "/api/v1/track/lyric", params={"id": song_id}, timeout=10.0
                                )
                                if lr.status_code == 200:
                                    l_res = lr.json()
                                    if isinstance(l_res, dict) and l_res.get("ok") is not False:
                                        lyric_text = str((l_res.get("data") or {}).get("lyric") or "").strip()
                            except Exception as l_err:
                                logger.warning("lxmusic lyric fetch failed for %s: %s", guid, l_err)
                        return {
                            "id": song_id,
                            "source": "lx",
                            "lx_source": str(inner.get("lx_source") or ""),
                            "title": str(inner.get("title") or ""),
                            "artist": str(inner.get("artist") or ""),
                            "album": str(inner.get("album") or ""),
                            "cover_url": str(inner.get("cover_url") or ""),
                            "duration_s": float(inner.get("duration_s") or 0),
                            "ext": str(inner.get("ext") or "mp3") or "mp3",
                            "file_size": int(inner.get("file_size") or 0),
                            "lyric": lyric_text,
                        }
        except Exception as e:
            logger.warning("lxmusic /info failed for %s: %s", guid, e)
        return None

    musicdl_client = get_musicdl_client(request.app)
    song_id = song_id_from_online_guid(guid)
    try:
        r = await musicdl_client.get("/info", params={"id": song_id}, timeout=10.0)
        if r.status_code == 200:
            data = r.json()
            if isinstance(data, dict) and data.get("ok") is not False:
                return data
    except Exception as e:
        logger.warning("musicdl /info failed for %s: %s", guid, e)
    return None


@app.get("/music/api/v1/lyric/list")
@app.get("/music/api/v1/lyric/list/{subpath:path}")
async def lyric_list(request: Request, subpath: str = ""):
    guid = extract_guid(request, subpath if is_online_guid(subpath) else None)
    if not is_online_guid(guid):
        return await forward_to_upstream(request, get_upstream_client(request.app))

    lyric_text = await resolve_online_lyric(request, guid)
    return JSONResponse(content=disguise_client_json(build_lyric_list_payload(guid, lyric_text)))


@app.get("/music/api/v1/track/lyrics")
@app.get("/music/api/v1/track/lyrics/{subpath:path}")
@app.get("/music/api/v1/detail/lyrics/{subpath:path}")
async def track_lyrics(request: Request, subpath: str = ""):
    guid = extract_guid(request, subpath if is_online_guid(subpath) else None)
    if not is_online_guid(guid):
        return await forward_to_upstream(request, get_upstream_client(request.app))

    lyric_text = await resolve_online_lyric(request, guid)
    if lyric_text:
        res = {"code": 0, "msg": "ok", "data": {"guid": guid, "lyric": lyric_text}}
        set_by_path(res, CONF["lyric_field"], lyric_text)
        return JSONResponse(content=disguise_client_json(res))
    return empty_ok()


@app.get("/music/api/v1/track/metadata")
@app.get("/music/api/v1/track/metadata/{subpath:path}")
@app.get("/music/api/v1/track/audio-info")
async def track_metadata(request: Request, subpath: str = ""):
    guid = extract_guid(request, subpath if is_online_guid(subpath) else None)
    if not is_online_guid(guid):
        return await forward_to_upstream(request, get_upstream_client(request.app))

    if source_from_online_guid(guid) == "netease":
        # 首播预热（issue #56）：metadata 组装与直链解析并行，客户端起播时少等一轮
        _prefetch_netease(request, guid)
    data = await _online_info(request, guid) or stub_online_info(guid)
    cached_lyric = read_lyric_cache(guid)
    if cached_lyric:
        data = {**data, "lyric": cached_lyric}
    elif data.get("lyric"):
        write_lyric_cache(
            guid,
            str(data.get("lyric") or ""),
            title=str(data.get("title") or ""),
            artist=str(data.get("artist") or ""),
        )
    payload = build_metadata_payload(guid, data)
    if guid in await _online_favorite_set(request):
        if isinstance(payload.get("data"), dict):
            payload["data"]["isFavorite"] = True
            if isinstance(payload["data"].get("track"), dict):
                payload["data"]["track"]["isFavorite"] = True
    return JSONResponse(content=disguise_client_json(payload))


# === 封面兜底链：cover_url 302 → 源 CDN 直构（kw rid / qq albummid）→
# 网易 cloudsearch 补全 → 本地缓存文件内嵌图 → 本地占位图池。
# 在线曲目封面永不 404（空封面是客户端裂图的主要来源）。 ===
_COVER_CDN_CACHE: dict[str, tuple[str, float]] = {}
_COVER_CDN_TTL_S = 7 * 86400.0
_KW_TEXT_COVER_HOST = dailyrec.KW_TEXT_COVER_HOST
_PLACEHOLDER_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "covers")
_PLACEHOLDER_COUNT = 6
_PLACEHOLDER_CACHE: dict[str, bytes] = {}
# 1x1 灰点：占位图文件意外缺失时的最终兜底，保证响应仍是合法图片
_TINY_GRAY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\xf0\x1f\x00\x05\x05\x02\x00_\xc8\xe7A\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _cover_cache_get(key: str) -> str:
    hit = _COVER_CDN_CACHE.get(key)
    if hit and time.time() - hit[1] < _COVER_CDN_TTL_S:
        return hit[0]
    _COVER_CDN_CACHE.pop(key, None)
    return ""


def _cover_cache_put(key: str, url: str) -> None:
    if len(_COVER_CDN_CACHE) > 2000:
        _COVER_CDN_CACHE.clear()
    _COVER_CDN_CACHE[key] = (url, time.time())


def _kw_rid_from_guid(guid: str) -> str:
    """酷我 rid：lx 平台 online:lx:kw:<rid>；musicdl online:kuwo:<rid>。"""
    parts = (guid or "").split(":")
    if len(parts) >= 4 and parts[1] == "lx" and parts[2] == "kw":
        return parts[3]
    if len(parts) == 3 and parts[1] in ("kw", "kuwo"):
        return parts[2]
    return ""


def _cover_cdn_client() -> httpx.AsyncClient:
    # 直构 CDN 探测用独立短超时客户端；transport 仅供测试注入 MockTransport
    kwargs: dict = {"timeout": 5.0, "follow_redirects": True}
    if _COVER_CDN_TRANSPORT is not None:
        kwargs["transport"] = _COVER_CDN_TRANSPORT
    return httpx.AsyncClient(**kwargs)


_COVER_CDN_TRANSPORT: "httpx.AsyncBaseTransport | None" = None


async def _kw_cover_by_rid(rid: str) -> str:
    """酷我 artistpicserver 按 rid 取真图（接口返回文本，需解析出图片地址）。"""
    rid = str(rid or "").strip()
    if not rid.isdigit():
        return ""
    cached = _cover_cache_get(f"kw:{rid}")
    if cached:
        return cached
    url = (
        "https://artistpicserver.kuwo.cn/pic?corp=kuwo&type=rid_pic"
        f"&pictype=500&size=500&rid={rid}"
    )
    try:
        async with _cover_cdn_client() as client:
            r = await client.get(
                url,
                headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.kuwo.cn/"},
            )
        if r.status_code != 200:
            return ""
        m = re.search(r"https?://[^\s'\"<>]+?\.(?:jpg|jpeg|png|webp)", r.text, re.IGNORECASE)
        if not m:
            return ""
        real = m.group(0)
    except Exception as e:
        logger.debug("kw artistpic resolve failed for rid=%s: %s", rid, e)
        return ""
    _cover_cache_put(f"kw:{rid}", real)
    return real


def _qq_cover_by_albummid(albummid: "str | None") -> str:
    mid = re.sub(r"[^0-9A-Za-z]", "", str(albummid or ""))
    if len(mid) < 8:
        return ""
    return f"https://y.gtimg.cn/music/photo_new/T002R800x800M000{mid}.jpg?max_age=2592000"


async def _enrich_cover_via_netease(request: Request, guid: str, data: dict) -> str:
    """musicdl/lx 空封面 → 网易 cloudsearch 同名曲补全（FNMUSIC_COVER_ENRICH=1）。"""
    if not CONF.get("cover_enrich", True):
        return ""
    title = str((data or {}).get("title") or "").strip()
    if not title:
        return ""
    artist = str((data or {}).get("artist") or "").strip()
    key = f"wy:{title.casefold()}|{artist.casefold()}"
    cached = _cover_cache_get(key)
    if cached:
        return cached
    musicbox_client = get_musicbox_client(request.app)
    keyword = " ".join(x for x in (artist, title) if x)
    target = ""
    try:
        r = await musicbox_client.get(
            "/api/v1/search",
            params={"keyword": keyword, "limit": 5, "type": "song"},
            timeout=8.0,
        )
        if r.status_code != 200:
            return ""
        payload = r.json()
        raw = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(raw, list):
            return ""
        title_l = title.casefold()
        artist_l = artist.casefold()
        for it in raw:
            if not isinstance(it, dict):
                continue
            it_title = str(it.get("song_name") or it.get("title") or "")
            if it_title.casefold() != title_l:
                continue
            it_artist = str(it.get("artist") or "")
            if artist_l and artist_l not in it_artist.casefold() and it_artist.casefold() not in artist_l:
                continue
            sid = str(it.get("song_id") or it.get("id") or "")
            if not sid:
                continue
            d = await musicbox_client.get("/api/v1/songs/detail", params={"ids": sid}, timeout=8.0)
            if d.status_code == 200:
                dj = d.json()
                dl = dj.get("data") if isinstance(dj, dict) else None
                first = dl[0] if isinstance(dl, list) and dl and isinstance(dl[0], dict) else {}
                target = str(first.get("album_pic_url") or "")
            break
    except Exception as e:
        logger.debug("cover enrich via netease failed for %s: %s", guid, e)
        return ""
    if target:
        _cover_cache_put(key, target)
    return target


def _embedded_cover_bytes(guid: str) -> "tuple[bytes, str] | None":
    """本地边听边存缓存文件的内嵌专辑图（mutagen 读 ID3/FLAC/MP4 封面）。"""
    path = find_cache_file(guid)
    if not path:
        return None
    try:
        from mutagen import File as MutagenFile

        mf = MutagenFile(path)
        tags = getattr(mf, "tags", None)
        if tags is None:
            return None
        pics: list = []
        if hasattr(tags, "pictures"):  # FLAC/APE
            pics = list(tags.pictures or [])
        elif hasattr(tags, "getall"):  # ID3
            pics = list(tags.getall("APIC") or [])
        elif hasattr(tags, "get"):
            covr = tags.get("covr")  # MP4
            pics = list(covr) if covr else []
        for pic in pics:
            data = getattr(pic, "data", None)
            if not data:
                continue
            mime = str(getattr(pic, "mime", "") or "")
            if "/" not in mime:
                mime = "image/jpeg"
            return bytes(data), mime
    except Exception as e:
        logger.debug("embedded cover extract failed for %s: %s", guid, e)
    return None


def _placeholder_cover_response(guid: str) -> Response:
    """占位图池确定性选取（guid 哈希），客户端缓存 1 天。"""
    digest = hashlib.sha256(str(guid or "").encode()).hexdigest()
    name = f"placeholder-{int(digest[:8], 16) % _PLACEHOLDER_COUNT}.png"
    content = _PLACEHOLDER_CACHE.get(name)
    if content is None:
        try:
            with open(os.path.join(_PLACEHOLDER_DIR, name), "rb") as f:
                content = f.read()
            _PLACEHOLDER_CACHE[name] = content
        except OSError:
            logger.warning("占位图缺失: %s", os.path.join(_PLACEHOLDER_DIR, name))
            content = _TINY_GRAY_PNG
    # no-store：占位图是"这次没取到"的兜底而非稳定内容，必须不被客户端磁盘
    # 缓存粘住——升级/自愈后 App 重新拉取才能立即换上真封面（issue #48）
    return Response(
        content=content,
        media_type="image/png",
        headers={"Cache-Control": "no-store"},
    )


_OFFICIAL_COVER_ROOT_CACHE: str | None = None
_OFFICIAL_COVER_MIME_CACHE: dict[str, str] = {}


def _official_cover_root() -> str | None:
    """获取飞牛官方封面根目录。优先读取配置/环境变量，否则自动探测 /vol*/@appmeta 目录。"""
    configured = (os.environ.get("FNMUSIC_COVER_DIR") or CONF.get("cover_dir") or "").strip()
    if configured:
        if os.path.isdir(configured):
            return configured
        return None
    global _OFFICIAL_COVER_ROOT_CACHE
    if _OFFICIAL_COVER_ROOT_CACHE and os.path.isdir(_OFFICIAL_COVER_ROOT_CACHE):
        return _OFFICIAL_COVER_ROOT_CACHE
    candidates = sorted(glob.glob("/vol*/@appmeta/trim.music/cover"))
    candidates.extend([
        "/usr/local/apps/@appmeta/trim.music/cover",
        "/usr/local/apps/@appdata/trim.music/cover",
    ])
    for cand in candidates:
        if os.path.isdir(cand):
            _OFFICIAL_COVER_ROOT_CACHE = cand
            return cand
    return None


def _album_cover_fallback_response(cover_hex: str, size: "str | None") -> Response | None:
    """官方 album 封面文件缺失时的替代封面链：专辑艺术家封面 → 专辑内 track 封面
    文件 → 曲目音频内嵌图。任一命中即返回（200），保证客户端不会因 404 把该
    位置错显成列表里其他条目的缓存图（2026-10-12 用户报"粉色雨伞 aimer"）。
    注意官方 coverId 是封面资源 guid（cover_guid），不是 album.guid。
    """
    db_path = str(CONF.get("music_db") or "")
    cand_ids: "list[str]" = []
    track_guid_for_embed: "str | None" = None
    if db_path and os.path.exists(db_path):
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                row = conn.execute(
                    "select ar.cover_guid from album a "
                    "join album_artist aa on aa.album_id = a.id "
                    "join artist ar on ar.id = aa.artist_id "
                    "where a.cover_guid = ? and ar.cover_guid is not null and ar.cover_guid != '' "
                    "order by aa.artist_order limit 1",
                    (cover_hex,),
                ).fetchone()
                if row and row[0]:
                    cand_ids.append("artist_" + str(row[0]))
                row2 = conn.execute(
                    "select t.guid, t.cover_guid from album a "
                    "join track t on t.album_id = a.id "
                    "where a.cover_guid = ? order by (t.cover_guid is null), t.id limit 1",
                    (cover_hex,),
                ).fetchone()
                if row2:
                    track_guid_for_embed = str(row2[0] or "")
                    if row2[1]:
                        cand_ids.append("track_" + str(row2[1]))
            finally:
                conn.close()
        except Exception:
            pass
    for cid in cand_ids:
        resp = _official_cover_file_response(cid, size=size)
        if resp is not None:
            return resp
    if track_guid_for_embed:
        embedded = _embedded_cover_bytes(track_guid_for_embed)
        if embedded:
            art, mime = embedded
            return Response(content=art, media_type=mime)
    return None


def _official_cover_file_response(cover_id: str, size: str | None = None) -> Response | None:
    """按官方封面资源 guid 直读官方封面文件。
    官方 coverId 格式多为 track_<32hex> 或裸 <32hex>（资源 guid 即 track.cover_guid）。
    若存在对应文件直接返回 FileResponse，支持根据 size 参数优先返回缩略图。
    """
    raw_id = str(cover_id or "").strip()
    for prefix in ("track_", "album_", "artist_", "playlist_"):
        if raw_id.startswith(prefix):
            raw_id = raw_id[len(prefix):]
            break
    if not re.fullmatch(r"[0-9a-f]{32}", raw_id, re.IGNORECASE):
        return None
    gid = raw_id.lower()
    root = _official_cover_root()
    if not root:
        return None

    size_str = str(size or "").strip()
    candidate_names: list[str] = []
    if size_str.isdigit():
        candidate_names.append(f"{gid}_w{size_str}.jpg")
    candidate_names.append(gid)

    for sub in ("track", "album", "artist", "playlist"):
        for fname in candidate_names:
            fpath = os.path.join(root, sub, gid[:2], fname)
            if os.path.isfile(fpath):
                mime = _OFFICIAL_COVER_MIME_CACHE.get(fname)
                if not mime:
                    try:
                        with open(fpath, "rb") as f:
                            head = f.read(16)
                        mime = _sniff_image_mime(head) or "image/jpeg"
                        if len(_OFFICIAL_COVER_MIME_CACHE) > 4096:
                            _OFFICIAL_COVER_MIME_CACHE.clear()
                        _OFFICIAL_COVER_MIME_CACHE[fname] = mime
                    except OSError:
                        mime = "image/jpeg"
                return FileResponse(
                    fpath,
                    media_type=mime,
                    headers={
                        "Cache-Control": "public, max-age=86400",
                        "ETag": f'"{gid}"',
                    },
                )
    return None


async def _online_cover_delivery(cover: str, guid: str = "") -> Response | None:
    """在线封面出口（issue #48）：官方手机 App 不跟随跨域 302，默认代理同源
    直出图片字节；FNMUSIC_COVER_MODE=redirect 保留旧 302 行为。直出失败
    返回 None，调用方继续既有回退链（不劣于原 302 外链在 App 上的表现）。
    成功出图时把 guid→直链 记入映射（内存+磁盘），info 抖动时已成功封面不塌。"""
    cover = str(cover or "").strip()
    if not cover or _KW_TEXT_COVER_HOST in cover:
        return None
    if str(CONF.get("cover_mode") or "proxy").lower() == "redirect":
        if guid:
            _cover_guid_url_remember(guid, cover)
        return RedirectResponse(cover, status_code=302)
    resp = await _proxied_cover_response(cover)
    if resp is not None and guid:
        await asyncio.to_thread(_cover_guid_url_persist, guid, cover)
    return resp


_COVER_UNRESOLVED_SEEN: set[str] = set()


@app.api_route("/music/api/v1/static/cover", methods=["GET", "HEAD"])
@app.api_route("/music/api/v1/static/cover/{subpath:path}", methods=["GET", "HEAD"])
async def static_cover(request: Request, subpath: str = ""):
    guid = extract_guid(request, subpath if is_online_guid(subpath) else None)
    if not guid and subpath.startswith("online:"):
        guid = subpath
    if not guid and subpath:
        cand = subpath.strip("/").split("/")[-1]
        # 客户端可能按真实文件形态请求封面（<id>.jpg / <id>_w120.jpg）：
        # 剥掉扩展名与缩略图变体尾缀再反解（仅此处局部剥离）
        cand = re.sub(r"\.(jpg|jpeg|png|webp|gif)$", "", cand, flags=re.IGNORECASE)
        cand = re.sub(r"_w\d+$", "", cand)
        if cand:
            guid = resolve_real_guid(cand)
    playlist_kind = dailyrec.online_playlist_kind(guid)
    if playlist_kind:
        upstream_client = get_upstream_client(request.app)
        is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
        if not is_authed and auth_resp is not None:
            return auth_resp
        cached = dailyrec.load_daily_cache(user_guid, dailyrec.today_key(), playlist_kind)
        tracks = (cached or {}).get("tracks") or []
        picked = dailyrec.pick_playlist_cover_track(tracks)
        picked_guid = str((picked or {}).get("guid") or "")
        if not is_online_guid(picked_guid):
            cover_id = str((picked or {}).get("coverId") or "")
            if picked and cover_id and not is_online_guid(cover_id):
                local_resp = _official_cover_file_response(cover_id, size=request.query_params.get("size"))
                if local_resp is not None:
                    return local_resp
                # 本地曲目封面：coverId 是真实官方封面 guid，透传官方静态封面端点
                upstream_client = get_upstream_client(request.app)
                headers = copy_incoming_headers(request)
                cover_req = upstream_client.build_request(
                    request.method,
                    f"/music/api/v1/static/cover?coverId={quote(cover_id, safe='')}",
                    headers=headers,
                )
                cover_resp = await upstream_client.send(cover_req, stream=True)
                cover_headers = filter_headers(
                    cover_resp.headers, exclude_keys={"content-length", "content-encoding"}
                )

                async def _cover_stream():
                    try:
                        async for chunk in cover_resp.aiter_bytes():
                            yield chunk
                    finally:
                        await cover_resp.aclose()

                return StreamingResponse(
                    _cover_stream(), status_code=cover_resp.status_code, headers=cover_headers
                )
            # 歌单里没有可用封面：不显示图标，客户端回落自带默认样式
            return Response(status_code=404)
        guid = picked_guid
    # 公共歌单封面：登记的封面直链同源直出（coverId 是 track_+md5 假 id，需先反解）
    if pubpl.is_public_playlist_guid(guid):
        upstream_client = get_upstream_client(request.app)
        is_authed, _user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
        if not is_authed and auth_resp is not None:
            return auth_resp
        cover = pubpl.cover_url_for(guid)
        if cover:
            resp = await _online_cover_delivery(cover, guid)
            if resp is not None:
                return resp
        return Response(status_code=404)
    # 网易账号歌单封面：登记的封面直链同源直出（兼容重启后反查表未重建的裸假 id）
    nm_pl_id = nmpl.playlist_id_from_cover_request(guid, request.query_params.get("coverId") or subpath)
    if nm_pl_id:
        cover = nmpl.cover_url_for(nm_pl_id)
        if cover:
            resp = await _online_cover_delivery(cover, guid)
            if resp is not None:
                return resp
            # 直出失败（拉图异常）：回落 404，客户端显示自带默认样式
            return Response(status_code=404)
        return Response(status_code=404)
    if not is_online_guid(guid):
        local_resp = _official_cover_file_response(guid, size=request.query_params.get("size"))
        if local_resp is not None:
            return local_resp
        # 专辑封面文件缺失（老曲库专辑图未刮削）：退回主歌手封面，避免 404 后
        # App 端图片位置错显其他条目缓存图（"粉色雨伞 aimer"即此类）
        if str(guid).startswith("album_"):
            fallback = _album_cover_fallback_response(
                str(guid)[len("album_"):], request.query_params.get("size"))
            if fallback is not None:
                return fallback
        # 32hex 且不在伪装反查表、官方封面文件也未命中：伪装 id 反解失败取证
        # （典型：代理重启后反查表未热身，App 持有的 coverId 查不到在线曲目）
        raw = str(guid or "")
        stripped = raw[6:] if raw.startswith("track_") else raw
        if (re.fullmatch(r"[0-9a-f]{32}", stripped, re.IGNORECASE)
                and resolve_real_guid(raw) == raw and stripped not in _COVER_UNRESOLVED_SEEN):
            _COVER_UNRESOLVED_SEEN.add(stripped)
            if len(_COVER_UNRESOLVED_SEEN) > 4096:
                _COVER_UNRESOLVED_SEEN.clear()
            ua = re.sub(r"\s+", " ", request.headers.get("user-agent") or "-")[:30]
            fn_diag(logger, "cover_id_unresolved", raw=raw[:48], ua=ua)
        return await forward_to_upstream(request, get_upstream_client(request.app))

    # 专辑锚点 guid（/search/album 在线专辑的 coverId）：登记时存了封面直链，同源直出
    album_entry = album_entry_from_real_guid(guid)
    if album_entry is not None:
        cover = str((album_entry.get("item") or {}).get("cover_url") or "")
        if cover and _KW_TEXT_COVER_HOST not in cover:
            resp = await _online_cover_delivery(cover, guid)
            if resp is not None:
                return resp
        # 登记封面缺失（如网易锚点行本就不带封面字段）不再直接占位：借登记的
        # 所属曲目走在线信息兜底（netease 由 al.picUrl 出链），再试直构，最后占位
        track_guid = str(album_entry.get("track_guid") or "")
        mapped = _cover_guid_url_lookup(track_guid) or _cover_guid_url_lookup(guid)
        if not mapped and track_guid and _source_enabled(track_guid):
            data = await _online_info(request, track_guid, include_lyric=False)
            cover = str((data or {}).get("cover_url") or "")
        else:
            cover = mapped
        if cover and _KW_TEXT_COVER_HOST not in cover:
            resp = await _online_cover_delivery(cover, track_guid or guid)
            if resp is not None:
                return resp
        direct = ""
        kw_rid = _kw_rid_from_guid(track_guid or guid)
        if kw_rid:
            direct = await _kw_cover_by_rid(kw_rid)
        if not direct:
            direct = _qq_cover_by_albummid(str(item.get("albummid") or ""))
        if direct:
            resp = await _online_cover_delivery(direct, track_guid or guid)
            if resp is not None:
                return resp
        # issue #48 封面缺失：专辑锚点全链路未取到封面，留档各环节结果
        fn_diag(logger, "cover_miss_album_anchor", guid=guid, anchor_cover=bool(cover),
                kw=bool(kw_rid), qq=bool(item.get("albummid")))
        return _placeholder_cover_response(guid)

    # ⓪ 成功出图过的封面直链映射（info 抖动/风控窗口不塌，App 高频刷列表免查 info）
    mapped = _cover_guid_url_lookup(guid)
    if mapped and _KW_TEXT_COVER_HOST not in mapped:
        resp = await _online_cover_delivery(mapped, guid)
        if resp is not None:
            return resp

    data = await _online_info(request, guid, include_lyric=False)
    cover = str((data or {}).get("cover_url") or "")
    # ① 已知直链封面同源直出；酷我文本封面（artistpicserver 返回的是文本页）除外
    if cover and _KW_TEXT_COVER_HOST not in cover:
        resp = await _online_cover_delivery(cover, guid)
        if resp is not None:
            return resp

    # ② 按源+ID 直构 CDN：kw rid → artistpicserver 真图；qq albummid → gtimg
    direct = ""
    kw_rid = _kw_rid_from_guid(guid)
    if kw_rid:
        direct = await _kw_cover_by_rid(kw_rid)
    if not direct:
        direct = _qq_cover_by_albummid((data or {}).get("albummid"))
    if direct:
        resp = await _online_cover_delivery(direct, guid)
        if resp is not None:
            return resp

    # ③ 网易 cloudsearch 同名曲补全
    enriched = await _enrich_cover_via_netease(request, guid, data or {})
    if enriched:
        resp = await _online_cover_delivery(enriched, guid)
        if resp is not None:
            return resp

    # ④ 本地边听边存文件的内嵌专辑图
    embedded = _embedded_cover_bytes(guid)
    if embedded:
        art, mime = embedded
        return Response(content=art, media_type=mime, headers={"Cache-Control": "public, max-age=86400"})

    # ⑤ 本地占位图池：在线曲目封面永不 404
    return _placeholder_cover_response(guid)


# === online favorites ===

_FAV_LOCK = asyncio.Lock()


def sanitize_user_guid(guid: str | None) -> str:
    """过滤文件名合法字符 [A-Za-z0-9-_]，非法字符替换为 _；为空则返回 'shared'。"""
    raw = str(guid or "").strip()
    safe = re.sub(r"[^A-Za-z0-9\-_]", "_", raw)
    return safe or "shared"


def user_fav_path(user_guid: str) -> str:
    fav_dir = CONF.get("fav_dir") or os.path.join(_HOME, "online_favorites")
    safe_name = sanitize_user_guid(user_guid)
    return os.path.join(fav_dir, f"{safe_name}.json")


def load_online_favorites(user_guid: str) -> list[dict]:
    path = user_fav_path(user_guid)
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("items"), list):
                return data["items"]
            if isinstance(data, list):
                return data
    except Exception as e:
        logger.warning("Failed to load online favorites for %s from %s: %s", user_guid, path, e)
    return []


def save_online_favorites(user_guid: str, items: list[dict]) -> bool:
    path = user_fav_path(user_guid)
    parent = os.path.dirname(path) or "."
    part_path = f"{path}.{uuid4().hex[:8]}.part"
    try:
        os.makedirs(parent, exist_ok=True)
        with open(part_path, "w", encoding="utf-8") as f:
            json.dump({"items": items}, f, ensure_ascii=False, indent=2)
        os.replace(part_path, path)
        return True
    except Exception as e:
        logger.warning("Failed to save online favorites for %s to %s: %s", user_guid, path, e)
        if os.path.exists(part_path):
            try:
                os.remove(part_path)
            except Exception:
                pass
        return False


def official_track_template(official_list: list) -> dict | None:
    """取一条真实官方 track 作结构模板：App 端反序列化严格，在线条目字段集需与官方对齐。"""
    for item in official_list:
        if isinstance(item, dict):
            g = str(item.get("guid") or "")
            if g and not is_online_guid(g):
                return deepcopy(item)
    return None


def _snapshot_to_info(track: dict) -> dict:
    """把落盘的 track 对象（最终形状）还原成 build_online_track 的 info 输入形状。

    收藏/历史快照是最终 track 对象（artists 数组、duration 毫秒、audioSpec），
    重建时需映射回 artist/duration_s/ext；info 形状的历史快照字段已对齐则原样保留。
    """
    info = dict(track)
    artists = track.get("artists")
    if not info.get("artist") and isinstance(artists, list) and artists and isinstance(artists[0], dict):
        info["artist"] = artists[0].get("name") or ""
    album = track.get("album")
    if isinstance(album, dict):
        info["album"] = album.get("name") or ""
    if not info.get("duration_s") and track.get("duration"):
        try:
            info["duration_s"] = float(track["duration"]) / 1000.0
        except (TypeError, ValueError):
            pass
    spec = track.get("audioSpec")
    if isinstance(spec, dict):
        info.setdefault("ext", spec.get("format") or "mp3")
        info.setdefault("file_size", spec.get("size") or 0)
        if not info.get("cover_url"):
            info["cover_url"] = track.get("coverUrl") or track.get("cover_url") or ""
    return info


def build_favorite_track_obj(
    guid: str,
    info: dict | None = None,
    created_at: int | None = None,
    template: dict | None = None,
) -> dict:
    raw_info = dict(info or {})
    raw_info.setdefault("id", song_id_from_online_guid(guid))
    raw_info.setdefault("source", source_from_online_guid(guid))
    vo = build_online_track(raw_info)

    now = int(time.time())
    ts = created_at or now

    # App 端解析严格：artists 永不为空、album.name 永不为空，避免整列表被丢弃。
    # 官方习惯：artist.coverId 为 null（无独立歌手封面），不能填歌曲 guid。
    artist_name = vo.get("artist") or "未知艺术家"
    artists_list = [
        {
            "guid": f"{guid}:artist",
            "name": artist_name,
            "coverId": None,
            "createdAt": ts,
            "updatedAt": ts,
        }
    ]

    album_name = (
        vo.get("albumName")
        or (vo.get("album", {}).get("name") if isinstance(vo.get("album"), dict) else "")
        or "未知专辑"
    )
    # 官方 album 对象没有 artists 键；releaseDate/barcode 缺省为 null 而非 0/""
    album_obj = {
        "guid": f"{guid}:album",
        "name": album_name,
        "coverId": guid,
        "releaseDate": None,
        "barcode": None,
        "createdAt": ts,
        "updatedAt": ts,
    }

    audio_spec = vo.get("audioSpec") or {}

    obj = {
        "guid": guid,
        "title": vo.get("title") or "",
        "duration": vo.get("duration") or 0,
        "isFavorite": True,
        "isCue": False,
        "genres": [],
        "artists": artists_list,
        "album": album_obj,
        "audioSpec": audio_spec,
        "accessStatus": 0,
        "coverId": guid,
        "year": None,
        "discNo": None,
        "trackNo": None,
        "isrc": None,
        "createdAt": ts,
        "updatedAt": ts,
    }

    if isinstance(template, dict) and template:
        # 以官方真实条目为结构底版，再用在线字段全覆盖：本侧未构造的官方字段
        # 保留官方结构，避免 App 因缺字段整列表解析失败。
        merged = deepcopy(template)
        merged.update(obj)
        return merged
    return obj


async def _probe_upstream_auth(request: Request, client: httpx.AsyncClient) -> tuple[bool, str, Response | None]:
    """向上游探测用户是否已登录。复用当前请求 headers。
    返回 (is_authed, user_guid, error_response)。
    """
    headers = copy_incoming_headers(request)
    try:
        probe_req = client.build_request("GET", "/music/api/v1/user/me", headers=headers)
        probe_resp = await client.send(probe_req)
        resp_headers = filter_headers(probe_resp.headers, exclude_keys={"content-length", "content-encoding"})

        if probe_resp.status_code == 401:
            return False, "", Response(
                content=probe_resp.content,
                status_code=401,
                headers=resp_headers,
                media_type=probe_resp.headers.get("content-type"),
            )

        if probe_resp.status_code == 200:
            try:
                probe_json = probe_resp.json()
                if isinstance(probe_json, dict) and probe_json.get("code") == 99999:
                    return False, "", JSONResponse(
                        content=probe_json,
                        status_code=200,
                        headers=resp_headers,
                    )
                if isinstance(probe_json, dict) and probe_json.get("code") == 0:
                    data = probe_json.get("data")
                    if isinstance(data, dict) and data.get("guid"):
                        return True, str(data["guid"]), None
                    logger.warning("user/me response missing data.guid, falling back to 'shared': %s", probe_json)
                    return True, "shared", None
            except Exception as e:
                logger.warning("Failed to parse user/me json response: %s", e)
                return True, "shared", None
            return True, "shared", None

        # 其他非 200/401 状态码，上游异常
        return True, "shared", None
    except Exception as e:
        logger.warning("Upstream auth probe failed: %s", e)
        # 探测异常时保守放行
        return True, "shared", None


async def _online_favorite_set(request: Request) -> set[str]:
    """当前用户在线收藏 guid 集合（探测失败回退 shared/空集，绝不抛错）。"""
    try:
        upstream_client = get_upstream_client(request.app)
        is_authed, user_guid, _resp = await _probe_upstream_auth(request, upstream_client)
        if not is_authed:
            return set()
        async with _FAV_LOCK:
            return {str(it.get("guid") or "") for it in load_online_favorites(user_guid)}
    except Exception:
        return set()


async def _best_effort_online_info(request: Request, guid: str) -> dict:
    """尽力获取在线曲目元数据：拉不到时从缓存反查兜底，绝不为 None（收藏/歌单快照共用）。"""
    info = await _online_info(request, guid)
    if info:
        return info
    cached_lyric = read_lyric_cache(guid)
    title = ""
    artist = ""
    cached_media = find_cache_file(guid)
    if cached_media:
        base = os.path.splitext(os.path.basename(cached_media))[0]
        if " - " in base:
            artist, title = base.split(" - ", 1)
        else:
            title = base
    return {
        "id": song_id_from_online_guid(guid),
        "source": source_from_online_guid(guid),
        "title": title,
        "artist": artist,
        "lyric": cached_lyric,
    }


@app.post("/music/api/v1/favorite-track/create")
async def favorite_track_create(request: Request):
    upstream_client = get_upstream_client(request.app)
    try:
        body = await request.json()
    except Exception:
        body = {}

    guid = ""
    if isinstance(body, dict):
        guid = resolve_real_guid(str(body.get("trackGUID") or body.get("guid") or "").strip())

    if not is_online_guid(guid):
        return await forward_to_upstream(request, upstream_client)

    is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
    if not is_authed and auth_resp is not None:
        return auth_resp

    now = int(time.time())
    info = await _best_effort_online_info(request, guid)
    track_obj = build_favorite_track_obj(guid, info, created_at=now)

    async with _FAV_LOCK:
        try:
            items = load_online_favorites(user_guid)
            # 查重
            idx = next((i for i, it in enumerate(items) if it.get("guid") == guid), None)
            if idx is not None:
                # 幂等更新
                items[idx]["track"] = track_obj
            else:
                items.append({
                    "guid": guid,
                    "createdAt": now,
                    "track": track_obj,
                })
            save_online_favorites(user_guid, items)
        except Exception as e:
            logger.warning("Error updating online favorites for user %s: %s", user_guid, e)

    if guid and user_guid and CONF.get("favorite_download_enabled", True):
        try:
            # 收藏快照还原成 info 形状，作为后台下载的元数据兜底（文件名/标签/歌词）
            favorite_hint = _snapshot_to_info(track_obj) if isinstance(track_obj, dict) else None
            if _register_favorite_download(request, guid, info_hint=favorite_hint, user_guid=user_guid):
                logger.info("Favorite triggered background full download for %s", guid)
        except Exception as e:
            logger.warning("Favorite full download registration failed for %s: %s", guid, type(e).__name__)

    return JSONResponse(content={"code": 0, "msg": "", "data": None})


@app.post("/music/api/v1/favorite-track/delete")
async def favorite_track_delete(request: Request):
    upstream_client = get_upstream_client(request.app)
    try:
        body = await request.json()
    except Exception:
        body = {}

    guid = ""
    raw_guid = ""
    if isinstance(body, dict):
        raw_guid = str(body.get("trackGUID") or body.get("guid") or "").strip()
        guid = resolve_real_guid(raw_guid)

    if not is_online_guid(guid):
        # 官方绑定完成后本地映射已删：旧会话仍持伪装/在线 id 取消收藏时，
        # 登记命中即翻译成官方 guid 转发官方删除（避免"取消没生效"）
        hit = _lookup_bind_any_user(raw_guid or guid)
        if hit:
            bind_user, bind_online, entry = hit
            official_guid = str(entry.get("official") or "")
            if official_guid and not is_online_guid(official_guid):
                try:
                    async with _FAV_LOCK:
                        items = load_online_favorites(bind_user)
                        kept = [it for it in items if str(it.get("guid") or "") != bind_online]
                        if len(kept) != len(items):
                            save_online_favorites(bind_user, kept)
                except Exception as e:
                    logger.warning("Failed to drop online favorite %s for %s: %s",
                                   bind_online, bind_user, e)
                fwd_body = dict(body) if isinstance(body, dict) else {}
                fwd_body["trackGUID"] = official_guid
                fwd_body.pop("guid", None)
                headers = copy_incoming_headers(request)
                req = upstream_client.build_request(
                    method=request.method, url=request.url.path,
                    headers=headers,
                    content=json.dumps(fwd_body, ensure_ascii=False).encode("utf-8"),
                )
                resp = await upstream_client.send(req, stream=False)
                if 200 <= resp.status_code < 300:
                    # 删除成功才清登记；失败保留，下次取消还能翻译重试
                    _forget_bind(bind_user, bind_online)
                logger.info("Favorite delete translated %s -> official %s (%d)",
                            bind_online, official_guid, resp.status_code)
                return Response(
                    content=await resp.aread(), status_code=resp.status_code,
                    media_type=resp.headers.get("content-type"),
                )
        return await forward_to_upstream(request, upstream_client)

    is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
    if not is_authed and auth_resp is not None:
        return auth_resp

    async with _FAV_LOCK:
        try:
            items = load_online_favorites(user_guid)
            items = [it for it in items if it.get("guid") != guid]
            save_online_favorites(user_guid, items)
        except Exception as e:
            logger.warning("Error deleting from online favorites for user %s: %s", user_guid, e)

    # 该曲已完成官方绑定（旧会话仍持在线/伪装 id）：本地删除后同步撤销官方收藏
    entry = lookup_bind_entry(user_guid, guid)
    if entry and entry.get("official") and not is_online_guid(entry.get("official")):
        try:
            fwd_headers = copy_incoming_headers(request)
            req = upstream_client.build_request(
                "POST", "/music/api/v1/favorite-track/delete",
                headers=fwd_headers,
                content=json.dumps({"trackGUID": entry["official"]},
                                   ensure_ascii=False).encode("utf-8"),
            )
            resp = await upstream_client.send(req, stream=False)
            if 200 <= resp.status_code < 300:
                _forget_bind(user_guid, guid)
            logger.info("Favorite delete mirrored to official %s (%d)",
                        entry["official"], resp.status_code)
        except Exception as e:
            logger.warning("Official favorite delete mirror failed for %s: %s",
                           guid, type(e).__name__)

    return JSONResponse(content={"code": 0, "msg": "", "data": None})


@app.get("/music/api/v1/favorite-track/list")
async def favorite_track_list(request: Request):
    upstream_client = get_upstream_client(request.app)
    headers = copy_incoming_headers(request)

    # 先鉴权（user/me 不消耗后续请求的票据）：拿到用户身份后才能对账。
    is_authed, user_guid, _auth_resp = await _probe_upstream_auth(request, upstream_client)
    if is_authed and user_guid:
        # 对账先行：把"已下载落盘但还没转成官方红心"的条目转掉，再拉官方列表，
        # 这样本轮响应就包含刚建好的官方收藏，用户打开收藏页立即可见。
        try:
            async with _FAV_LOCK:
                current_favs = load_online_favorites(user_guid)
            before = len(_pending_official_links)
            _seed_pending_from_favorites(user_guid, current_favs)
            # 自愈：在线收藏但本地文件缺失（下载失败/从未完成）→ 补触发后台下载；
            # 只有滚动缓存（官方扫描不索引 cache 目录）→ 先转存进曲库再绑定（#82）。
            # 列表场景把 30 分钟失败冷却缩短为 2 分钟节流——下载失败不再永久卡死。
            for it in current_favs:
                g = str(it.get("guid") or "")
                if not is_online_guid(g):
                    continue
                cached = find_cache_file(g)
                if cached and not _is_rolling_cache_stem(cached, g):
                    continue  # 已在曲库：对待关联集合无需动作（seed 负责拾起）
                if not cached:
                    task = _full_fetch_tasks.get(g)
                    if task is not None and not task.done():
                        continue
                    failed_at = _full_fetch_failed.get(g)
                    if failed_at is not None and time.monotonic() - failed_at < 120.0:
                        continue
                    _full_fetch_failed.pop(g, None)
                snap = it.get("track") if isinstance(it.get("track"), dict) else None
                logger.info("Favorite link self-heal for %s (rolling=%s)", g, bool(cached))
                _register_favorite_download(
                    request, g,
                    info_hint=_snapshot_to_info(snap) if snap else None,
                    user_guid=user_guid,
                )
            hit = sum(1 for e in _pending_official_links.values() if e.get("userGuid") == user_guid)
            if hit:
                logger.info("Favorite link reconcile prelist user=%s pending=%d/%d favs=%d",
                            user_guid[:8], hit, before, len(current_favs))
                await asyncio.wait_for(
                    _reconcile_official_links_for_user(headers, user_guid), timeout=8.0
                )
            else:
                logger.info("Favorite link reconcile skip user=%s pending=%d/%d favs=%d",
                            user_guid[:8], hit, before, len(current_favs))
        except asyncio.TimeoutError:
            logger.info("Favorite link reconcile prelist timed out; continuing with list")
        except Exception as e:
            logger.warning("Favorite link reconcile prelist failed: %s", type(e).__name__)

    url_path = request.url.path
    if request.url.query:
        url_path = f"{url_path}?{request.url.query}"

    req = upstream_client.build_request("GET", url_path, headers=headers)
    upstream_resp = await upstream_client.send(req)
    resp_headers = filter_headers(upstream_resp.headers, exclude_keys={"content-length", "content-encoding"})

    if upstream_resp.status_code != 200:
        return Response(
            content=upstream_resp.content,
            status_code=upstream_resp.status_code,
            headers=resp_headers,
            media_type=upstream_resp.headers.get("content-type"),
        )

    try:
        upstream_json = upstream_resp.json()
    except Exception:
        return Response(
            content=upstream_resp.content,
            status_code=upstream_resp.status_code,
            headers=resp_headers,
            media_type=upstream_resp.headers.get("content-type"),
        )

    if not isinstance(upstream_json, dict) or upstream_json.get("code") != 0:
        return JSONResponse(content=upstream_json, status_code=upstream_resp.status_code, headers=resp_headers)

    # 探测被拒（如 App 一次性票据已被消耗）不能回传鉴权错误导致整列表空白，
    # 降级为仅返回官方列表。
    if not is_authed:
        logger.warning("favorite list degraded to official-only: auth probe rejected")
        return JSONResponse(content=upstream_json, status_code=upstream_resp.status_code, headers=resp_headers)

    # 成功获取官方列表，合并本地在线收藏
    data = upstream_json.get("data")
    if not isinstance(data, dict):
        data = {"list": [], "total": 0}
        upstream_json["data"] = data

    official_list = data.get("list")
    if not isinstance(official_list, list):
        official_list = []
        data["list"] = official_list

    # 飞牛音乐前端收藏列表依赖 isFavorite=True 状态判断，遍历补齐官方列表中可能缺失的字段
    for item in official_list:
        if isinstance(item, dict):
            item["isFavorite"] = True

    official_total = data.get("total")
    if not isinstance(official_total, int):
        official_total = len(official_list)

    async with _FAV_LOCK:
        try:
            fav_items = load_online_favorites(user_guid)
        except Exception as e:
            logger.warning("Error reading online favorites for list for user %s: %s", user_guid, e)
            fav_items = []

    # 官方真实条目作为结构模板：App 端解析严格，在线条目字段集需与官方对齐；
    # 旧数据存的快照也统一重建，避免历史遗留形状继续下发。
    template = official_track_template(official_list)

    # 按 createdAt 倒序
    fav_items_sorted = sorted(fav_items, key=lambda x: x.get("createdAt", 0), reverse=True)
    online_tracks = []
    for it in fav_items_sorted:
        g = str(it.get("guid") or "")
        if not g:
            continue
        snapshot = it.get("track") if isinstance(it.get("track"), dict) else None
        obj = build_favorite_track_obj(g, _snapshot_to_info(snapshot) if snapshot else None, created_at=it.get("createdAt"), template=template)
        obj["isFavorite"] = True
        online_tracks.append(disguise_client_json(obj))

    data["list"] = official_list + online_tracks
    data["total"] = official_total + len(online_tracks)

    return JSONResponse(content=upstream_json, status_code=upstream_resp.status_code, headers=resp_headers)


# === daily recommend + play history ===

_HISTORY_LOCK = asyncio.Lock()
_DAILY_TASKS: dict[str, asyncio.Task] = {}  # key: f"{user}:{kind}:{day}"
# 空结果构建冷却：key 同 _DAILY_TASKS，value=该次空结果的 builtAt（见 _ensure_daily_task）
_EMPTY_BUILD_COOLDOWN: dict[str, float] = {}
_EMPTY_BUILD_COOLDOWN_S = 300.0


def _prune_stale_daily_tasks(day: str) -> None:
    stale = [k for k in list(_DAILY_TASKS) if not str(k).endswith(f":{day}")]
    for k in stale:
        old = _DAILY_TASKS.pop(k, None)
        if old is not None and not old.done():
            old.cancel()
    for k in [k for k in _EMPTY_BUILD_COOLDOWN if not str(k).endswith(f":{day}")]:
        _EMPTY_BUILD_COOLDOWN.pop(k, None)


def _recommend_kind_enabled(kind: str) -> bool:
    if kind == "hot":
        return bool(CONF.get("recommend_hot", True))
    return bool(CONF.get("recommend_daily", True))


def _recommend_kinds_enabled() -> list[str]:
    """按开关返回要注入的推荐歌单类型（顺序即歌单列表顺序）。"""
    return [k for k in ("daily", "hot") if _recommend_kind_enabled(k)]


def _is_shared_user_guid(user_guid: str) -> bool:
    """身份探测未解析到真实用户 guid（保守回落 shared）的会话。"""
    return str(user_guid or "").strip() == "shared"


def _recommend_injectable_kinds(user_guid: str) -> list[str]:
    """按用户身份返回可注入（可构建）的推荐歌单类型，注入/生成侧统一判定。

    issue #25 多用户隔离：_probe_upstream_auth 失败/解析异常/guid 缺失时所有用户
    都回落 user_guid="shared"。数据来源结论（recommend.py）：
      - daily 是个性化歌单——种子取个人 play_history（本地+在线）与个人收藏，
        网易日推也是已登录账号的个性化内容；shared 会话注入会让身份探测失败的
        所有用户共享同一份"每日推荐"，混合历史生成的歌单跨用户泄露，必须跳过。
      - hot 是公共榜单——构建链（网易热歌榜/lx 免登录榜单）不读任何个人历史与
        收藏、不做按用户排除，内容与用户身份无关（缓存仅按用户分目录存放，
        不含任何用户数据），shared 注入无隔离风险。
    生成侧同样收口：seeds 只按各自 user_guid 文件读取，shared 历史
    （play_history/shared.json）不会进入任何真实用户的 daily 种子；shared 的
    daily 经本判定在 _peek/_load 处直接短路，绝不触发构建。
    """
    kinds = _recommend_kinds_enabled()
    if _is_shared_user_guid(user_guid):
        return [k for k in kinds if k == "hot"]
    return kinds


async def _ensure_daily_task(request: Request, user_guid: str, kind: str = "daily") -> asyncio.Task:
    day = dailyrec.today_key()
    _prune_stale_daily_tasks(day)
    key = f"{user_guid}:{kind}:{day}"
    task = _DAILY_TASKS.get(key)
    if task is not None and not task.done():
        return task
    if task is not None and task.done():
        try:
            if task.exception() is None:
                result = task.result()
                if isinstance(result, dict) and len(result.get("tracks") or []) >= dailyrec.PLAYLIST_SIZE:
                    return task
                if isinstance(result, dict) and not result.get("tracks"):
                    # 空结果冷却：音源全挂/LLM 不可用时构建产出 0 首，缓存为空会让
                    # 每次打开列表都重新触发一轮构建（反复打搜索与 LLM）。5 分钟内
                    # 不重建，冷却过后自动重试（缓存非空时本分支不会到达）。
                    built_at = result.get("builtAt")
                    last = float(built_at) if isinstance(built_at, (int, float)) else time.time()
                    if time.time() - last < _EMPTY_BUILD_COOLDOWN_S:
                        _EMPTY_BUILD_COOLDOWN[key] = last
                        return task
                    _EMPTY_BUILD_COOLDOWN[key] = last
        except (asyncio.CancelledError, Exception):
            pass
    if time.time() - _EMPTY_BUILD_COOLDOWN.get(key, 0.0) < _EMPTY_BUILD_COOLDOWN_S:
        # 冷却期内：不重复构建（上方已把可返回的 done task 返回；此处是异常/无结果的兜底）
        done = _DAILY_TASKS.get(key)
        if done is not None:
            return done
    _EMPTY_BUILD_COOLDOWN.pop(key, None)
    async with _FAV_LOCK:
        favs = load_online_favorites(user_guid)
    task = asyncio.create_task(
        dailyrec.get_or_build_daily(
            user_guid=user_guid,
            musicdl_client=get_musicdl_client(request.app) if CONF.get("musicdl_enabled") else None,
            musicbox_client=get_musicbox_client(request.app) if CONF["netease_enabled"] else None,
            llm_http=get_llm_client(request.app) if dailyrec.llm_enabled() else None,
            build_track=build_online_track,
            netease_enabled=CONF["netease_enabled"],
            favorite_items=favs,
            lx_client=get_lx_client(request.app) if CONF.get("lx_enabled") else None,
            lx_enabled=bool(CONF.get("lx_enabled")),
            lx_sources=CONF.get("lx_sources") or None,
            recommend_hot=bool(CONF.get("recommend_hot", True)),
            recommend_daily=bool(CONF.get("recommend_daily", True)),
            kind=kind,
        )
    )
    _DAILY_TASKS[key] = task
    return task


async def _wait_progressive_bundle(
    request: Request, user_guid: str, kind: str, timeout_s: float,
) -> dict:
    """issue #23 渐进上架：后台构建期间轮询磁盘 checkpoint，出现任意一首即返回。

    recommend 构建已改为逐首 checkpoint（2s 节流落盘），这里 0.5s 轮询一次：
    歌单/曲目列表首屏必有歌（构建仍在继续，用户重进列表可见增长），不再
    空等整链构建完成。task 完成则返回最终结果；超时仍无任何曲目回占位歌单。
    """
    day = dailyrec.today_key()
    task = await _ensure_daily_task(request, user_guid, kind)
    deadline = asyncio.get_running_loop().time() + timeout_s
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            break
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=min(remaining, 0.5))
        except asyncio.TimeoutError:
            pass
        except Exception as e:
            logger.warning("daily recommend build failed: %s", e)
            break
        cached = dailyrec.load_daily_cache(user_guid, day, kind)
        if cached and cached.get("tracks"):
            return cached
        if task.done():
            break
    cached = dailyrec.load_daily_cache(user_guid, day, kind)
    if cached and cached.get("tracks"):
        return cached
    return dailyrec.empty_daily_bundle(user_guid, kind)


async def _peek_daily_bundle(request: Request, user_guid: str, kind: str = "daily") -> dict:
    """歌单列表用：有缓存立刻返回；否则等渐进 checkpoint，最多 2s，超时仍返回占位歌单。"""
    if kind not in _recommend_injectable_kinds(user_guid):
        # 开关关闭或身份探测失败（shared）的个性化 daily：注入与生成一并跳过
        return dailyrec.empty_daily_bundle(user_guid, kind)
    day = dailyrec.today_key()
    dailyrec.purge_stale_daily_cache(user_guid, day)
    cached = dailyrec.load_daily_cache(user_guid, day, kind)
    if cached and cached.get("tracks"):
        return cached
    return await _wait_progressive_bundle(request, user_guid, kind, timeout_s=2.0)


async def _load_daily_bundle(request: Request, user_guid: str, kind: str = "daily") -> dict:
    if kind not in _recommend_injectable_kinds(user_guid):
        # 同 _peek_daily_bundle：shared 会话不构建/不下发个性化 daily（issue #25）
        return dailyrec.empty_daily_bundle(user_guid, kind)
    day = dailyrec.today_key()
    dailyrec.purge_stale_daily_cache(user_guid, day)
    cached = dailyrec.load_daily_cache(user_guid, day, kind)
    if cached and cached.get("tracks"):
        return cached
    return await _wait_progressive_bundle(request, user_guid, kind, timeout_s=20.0)


# === playlist tracks（官方歌单内的在线附加条目）===
# 官方 add-track/remove-track 对 DB 中不存在的 track guid 返回 100002，
# 在线曲目（客户端持有伪装 32-hex 假 id）直达官方必被拒。与收藏三接口同款
# 分工：在线条目记本地 JSON（按用户分文件，桶键=官方歌单 guid），官方条目
# 照旧透传官方；读取接口透传官方信封后合并下发。

_PLT_LOCK = asyncio.Lock()


def plt_dir() -> str:
    return CONF.get("plt_dir") or os.path.join(_HOME, "playlist_tracks")


def plt_dir_has_data() -> bool:
    """目录里存在任一用户文件才启用读接口拦截路径，否则纯透传（零开销零风险）。"""
    try:
        return any(name.endswith(".json") for name in os.listdir(plt_dir()))
    except OSError:
        return False


def user_plt_path(user_guid: str) -> str:
    return os.path.join(plt_dir(), f"{sanitize_user_guid(user_guid)}.json")


def load_playlist_tracks(user_guid: str) -> dict[str, list[dict]]:
    """返回 {歌单guid: [{"guid","addedAt","track"}, ...]}。"""
    path = user_plt_path(user_guid)
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("items"), dict):
            return {str(k): v for k, v in data["items"].items() if isinstance(v, list)}
    except Exception as e:
        logger.warning("Failed to load playlist tracks for %s from %s: %s", user_guid, path, e)
    return {}


def save_playlist_tracks(user_guid: str, items: dict[str, list[dict]]) -> bool:
    path = user_plt_path(user_guid)
    parent = os.path.dirname(path) or "."
    part_path = f"{path}.{uuid4().hex[:8]}.part"
    try:
        os.makedirs(parent, exist_ok=True)
        with open(part_path, "w", encoding="utf-8") as f:
            json.dump({"items": items}, f, ensure_ascii=False, indent=2)
        os.replace(part_path, path)
        return True
    except Exception as e:
        logger.warning("Failed to save playlist tracks for %s to %s: %s", user_guid, path, e)
        if os.path.exists(part_path):
            try:
                os.remove(part_path)
            except Exception:
                pass
        return False


def playlist_track_counts(user_guid: str) -> dict[str, int]:
    return {k: len(v) for k, v in load_playlist_tracks(user_guid).items()}


async def _parse_playlist_track_body(request: Request) -> tuple[str, list[str]]:
    """解析 add/remove-track 的 {"guid": 歌单, "trackGUIDs": [...]}（官方契约，批量）。"""
    try:
        body = json.loads((await request.body()).decode("utf-8") or "{}")
    except Exception:
        body = {}
    if not isinstance(body, dict):
        return "", []
    playlist_guid = str(body.get("guid") or "").strip()
    raw = body.get("trackGUIDs")
    track_guids = [str(g or "").strip() for g in raw if str(g or "").strip()] if isinstance(raw, list) else []
    return playlist_guid, track_guids


async def _forward_official_playlist_tracks(
    request: Request, client: httpx.AsyncClient, action: str,
    playlist_guid: str, official: list[str],
) -> Response | None:
    """混合批次中官方部分先行。返回 None=官方成功，否则返回官方错误响应（本地不动）。"""
    headers = copy_incoming_headers(request)
    req = client.build_request(
        "POST",
        f"/music/api/v1/playlist/{action}",
        headers=headers,
        json={"guid": playlist_guid, "trackGUIDs": official},
    )
    resp = await client.send(req)
    resp_headers = filter_headers(resp.headers, exclude_keys={"content-length", "content-encoding"})
    if resp.status_code != 200:
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            headers=resp_headers,
            media_type=resp.headers.get("content-type"),
        )
    try:
        payload = resp.json()
    except Exception:
        payload = None
    if not (isinstance(payload, dict) and payload.get("code") == 0):
        return JSONResponse(content=payload or {"code": -1, "msg": "upstream error", "data": None})
    return None


@app.post("/music/api/v1/playlist/add-track")
async def playlist_add_track(request: Request):
    """往歌单加曲目：在线条目记本地存储（幂等，重复加刷新 addedAt 对齐官方语义）。"""
    upstream_client = get_upstream_client(request.app)
    playlist_guid, track_guids = await _parse_playlist_track_body(request)
    if not playlist_guid:
        return await forward_to_upstream(request, upstream_client)

    playlist_guid = resolve_real_guid(playlist_guid)
    if pubpl.is_public_playlist_guid(playlist_guid):
        # 公共歌单只读（第三方内容不回写）：吸收请求
        return JSONResponse(content={"code": 0, "msg": "ok", "data": None})
    if dailyrec.is_recommend_playlist_guid(playlist_guid):
        # 推荐歌单是按天重建的虚拟歌单，保持只读：吸收请求，避免伪装 id 直达官方被拒
        return JSONResponse(content={"code": 0, "msg": "", "data": None})
    if nmpl.is_nm_playlist_guid(playlist_guid):
        # 网易账号歌单只读（不回写网易）：同样吸收请求
        return JSONResponse(content={"code": 0, "msg": "", "data": None})
    if histpl.is_history_playlist_guid(playlist_guid):
        # 最近常听是播放历史衍生的只读歌单：吸收请求
        return JSONResponse(content={"code": 0, "msg": "", "data": None})

    online = [g for g in (resolve_real_guid(g) for g in track_guids) if is_online_guid(g)]
    if not online:
        # 全官方（或空列表）：原样透传，官方语义兜底（含参数校验错误回传）
        return await forward_to_upstream(request, upstream_client)

    is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
    if not is_authed and auth_resp is not None:
        return auth_resp

    official = [g for g in (resolve_real_guid(g) for g in track_guids) if not is_online_guid(g)]
    if official:
        err = await _forward_official_playlist_tracks(request, upstream_client, "add-track", playlist_guid, official)
        if err is not None:
            return err

    now = int(time.time())
    snapshots = {}
    for g in online:
        snapshots[g] = build_favorite_track_obj(g, await _best_effort_online_info(request, g), created_at=now)

    async with _PLT_LOCK:
        try:
            items = load_playlist_tracks(user_guid)
            bucket = items.setdefault(playlist_guid, [])
            for g in online:
                idx = next((i for i, it in enumerate(bucket) if it.get("guid") == g), None)
                if idx is not None:
                    bucket[idx]["addedAt"] = now
                    bucket[idx]["track"] = snapshots[g]
                else:
                    bucket.append({"guid": g, "addedAt": now, "track": snapshots[g]})
            save_playlist_tracks(user_guid, items)
        except Exception as e:
            logger.warning("Error updating playlist tracks for user %s: %s", user_guid, e)

    return JSONResponse(content={"code": 0, "msg": "", "data": None})


@app.post("/music/api/v1/playlist/remove-track")
async def playlist_remove_track(request: Request):
    """从歌单移除曲目：在线条目删本地存储（幂等），官方条目照旧透传。"""
    upstream_client = get_upstream_client(request.app)
    playlist_guid, track_guids = await _parse_playlist_track_body(request)
    if not playlist_guid:
        return await forward_to_upstream(request, upstream_client)

    playlist_guid = resolve_real_guid(playlist_guid)
    if pubpl.is_public_playlist_guid(playlist_guid):
        return JSONResponse(content={"code": 0, "msg": "ok", "data": None})
    if dailyrec.is_recommend_playlist_guid(playlist_guid):
        return JSONResponse(content={"code": 0, "msg": "", "data": None})
    if nmpl.is_nm_playlist_guid(playlist_guid):
        return JSONResponse(content={"code": 0, "msg": "", "data": None})
    if histpl.is_history_playlist_guid(playlist_guid):
        # 最近常听只读：吸收移歌请求
        return JSONResponse(content={"code": 0, "msg": "", "data": None})

    online = [g for g in (resolve_real_guid(g) for g in track_guids) if is_online_guid(g)]
    if not online:
        return await forward_to_upstream(request, upstream_client)

    is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
    if not is_authed and auth_resp is not None:
        return auth_resp

    official = [g for g in (resolve_real_guid(g) for g in track_guids) if not is_online_guid(g)]
    if official:
        err = await _forward_official_playlist_tracks(request, upstream_client, "remove-track", playlist_guid, official)
        if err is not None:
            return err

    online_set = set(online)
    async with _PLT_LOCK:
        try:
            items = load_playlist_tracks(user_guid)
            bucket = items.get(playlist_guid)
            if bucket:
                kept = [it for it in bucket if it.get("guid") not in online_set]
                if kept:
                    items[playlist_guid] = kept
                else:
                    items.pop(playlist_guid, None)
                save_playlist_tracks(user_guid, items)
        except Exception as e:
            logger.warning("Error removing playlist tracks for user %s: %s", user_guid, e)

    return JSONResponse(content={"code": 0, "msg": "", "data": None})


@app.post("/music/api/v1/playlist/delete")
async def playlist_delete(request: Request):
    """删除歌单：透传官方；成功后清掉本地为该歌单存的在线附加条目（防孤儿数据）。"""
    upstream_client = get_upstream_client(request.app)
    try:
        _body = json.loads((await request.body()).decode("utf-8") or "{}")
    except Exception:
        _body = {}
    _pl_guid = str(_body.get("guid") or "").strip() if isinstance(_body, dict) else ""
    if pubpl.is_public_playlist_guid(resolve_real_guid(_pl_guid)):
        # 公共歌单只读：吸收删除（假 id 透传官方必被拒），下次刷新卡片仍在
        return JSONResponse(content={"code": 0, "msg": "ok", "data": None})
    if nmpl.is_nm_playlist_guid(resolve_real_guid(_pl_guid)):
        # 网易账号歌单只读：吸收删除（不透传官方必被拒的假 id），下次刷新卡片仍在
        return JSONResponse(content={"code": 0, "msg": "ok", "data": None})
    if histpl.is_history_playlist_guid(_pl_guid) or histpl.is_history_playlist_guid(resolve_real_guid(_pl_guid)):
        # 最近常听只读：吸收删除，下次刷新卡片仍在
        return JSONResponse(content={"code": 0, "msg": "ok", "data": None})
    envelope = await fetch_upstream_envelope(request, upstream_client)
    if isinstance(envelope, Response):
        return envelope
    headers = envelope.pop("_ext_headers", {})

    if envelope.get("code") == 0:
        try:
            body = json.loads((await request.body()).decode("utf-8") or "{}")
        except Exception:
            body = {}
        playlist_guid = str(body.get("guid") or "").strip() if isinstance(body, dict) else ""
        resolved = resolve_real_guid(playlist_guid)
        if playlist_guid and not dailyrec.is_recommend_playlist_guid(resolved) and plt_dir_has_data():
            is_authed, user_guid, _ = await _probe_upstream_auth(request, upstream_client)
            if is_authed:
                async with _PLT_LOCK:
                    try:
                        items = load_playlist_tracks(user_guid)
                        if items.pop(resolved, None) is not None or items.pop(playlist_guid, None) is not None:
                            save_playlist_tracks(user_guid, items)
                    except Exception as e:
                        logger.warning("Error purging playlist tracks for user %s: %s", user_guid, e)

    return JSONResponse(content=envelope, headers=headers)


def _playlist_public_fields(record: dict, tracks: list | None = None) -> dict:
    # 封面取曲在下发时重算（兼容当天旧缓存），并伪装成官方 track_+32hex 形态：
    # 官方 App 按 id 格式过滤，online: 原样下发的 coverId 不会被渲染成图标。
    # 本地曲目的 coverId 是真实官方封面 guid：原样下发（封面端点透传官方）。
    cover = ""
    picked = dailyrec.pick_playlist_cover_track(tracks)
    if picked:
        cover = str(picked.get("coverId") or picked.get("guid") or "")
    if not cover:
        cover = str(record.get("coverId") or record.get("guid") or "")
    if cover.startswith("online:"):
        cover = "track_" + fake_official_guid(cover)
    return {
        "guid": record.get("guid"),
        "name": record.get("name") or "每日推荐",
        "coverId": cover,
        "createdAt": int(record.get("createdAt") or time.time()),
        "updatedAt": int(record.get("updatedAt") or time.time()),
        "trackCount": int(record.get("trackCount") or 0),
        "isDaily": True,
    }


@app.get("/music/api/v1/playlist/list")
@app.get("/music/api/v1/playlist/list/{subpath:path}")
async def playlist_list(request: Request):
    upstream_client = get_upstream_client(request.app)
    envelope = await fetch_upstream_envelope(request, upstream_client)
    if isinstance(envelope, Response):
        return envelope
    headers = envelope.pop("_ext_headers", {})
    if envelope.get("code") != 0:
        return JSONResponse(content=envelope, headers=headers)

    is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
    if not is_authed:
        return auth_resp or JSONResponse(content=envelope, headers=headers)

    kinds = _recommend_injectable_kinds(user_guid)
    # 网易账号歌单：实例级内容（同热门推荐），shared 会话同样可见。
    # v2.4.2 起不再要求音源=网易：开关打开即由 entrypoint/切源逻辑常驻拉起
    # musicbox（只提供登录态/歌单/网易取流，不参与搜索）
    nm_on = _netease_resident_enabled()
    # 公共歌单（issue #55）：管理页预选的网易榜单/推荐/分类歌单，同样实例级只读
    public_on = bool(CONF.get("public_playlists_enabled"))
    # 最近常听：播放历史驱动，数据全本地，默认开
    history_on = bool(CONF.get("history_playlist_enabled"))
    if not kinds and not nm_on and not public_on and not history_on:
        # 两个推荐开关全关（或 shared 会话无任何可注入类型）且账号歌单/公共歌单/最近常听关闭：不注入
        return JSONResponse(content=envelope, headers=headers)

    data = envelope.get("data")
    if not isinstance(data, dict):
        data = {"list": [], "total": 0}
        envelope["data"] = data
    official = data.get("list")
    if not isinstance(official, list):
        official = []
        data["list"] = official
    recs: list[dict] = []
    for kind in kinds:
        try:
            bundle = await _peek_daily_bundle(request, user_guid, kind)
        except Exception as e:
            logger.warning("%s recommend list inject failed: %s", kind, e)
            continue
        tracks = bundle.get("tracks") or []
        if kind == "hot" and not tracks:
            # 热门歌单构建失败/无可用榜单时不挂空壳（每日推荐保留占位等待后台生成）
            continue
        rec = _playlist_public_fields(bundle.get("playlist") or {}, tracks)
        rec["trackCount"] = len(tracks)
        recs.append(rec)
    nm_cards: list[dict] = []
    if nm_on:
        try:
            nm_cards = await nmpl.peek_summaries(
                get_musicbox_client(request.app),
                include_subscribed=bool(CONF.get("netease_subscribed", True)),
            )
            for card in nm_cards:
                g = str(card.get("guid") or "")
                if is_online_guid(g):
                    # 登记 guid/封面假 id 反查（coverId 与 guid 同源 md5）
                    fake_official_guid(g)
        except Exception as e:
            logger.warning("netease my-playlists inject failed: %s", e)
            nm_cards = []
        if nm_cards:
            nmpl.schedule_prefetch(get_musicbox_client(request.app), build_online_track, nm_cards)
    public_cards: list[dict] = []
    if public_on:
        try:
            public_cards = await pubpl.peek_cards(request.app.state, CONF, build_online_track)
            for card in public_cards:
                g = str(card.get("guid") or "")
                if is_online_guid(g):
                    fake_official_guid(g)
        except Exception as e:
            logger.warning("public-playlists inject failed: %s", e)
            public_cards = []
    if nm_cards and public_cards:
        # 同一网易歌单可能既被账号歌单收录又被公共歌单选中：账号歌单优先，
        # 避免音乐页出现两张同名卡片（账号卡片还带真实网易歌单 id，信息更全）
        nm_ids = {str(nmpl.nm_playlist_id_from_guid(card.get("guid"))) for card in nm_cards}
        nm_ids.discard("0")
        public_cards = [
            card for card in public_cards
            if (pubpl.entry_from_guid(card.get("guid")) or {}).get("id") not in nm_ids
        ]
    official = [
        it for it in official
        if not (isinstance(it, dict) and dailyrec.is_recommend_playlist_guid(str(it.get("guid") or "")))
    ]
    history_cards: list[dict] = []
    if history_on:
        try:
            card = histpl.card_for(user_guid, fake_fn=fake_official_guid)
            if card.get("coverId"):
                history_cards = [card]
        except Exception as e:
            logger.warning("history playlist inject failed: %s", e)
            history_cards = []
    data["list"] = recs + history_cards + public_cards + nm_cards + official
    total = data.get("total")
    data["total"] = (
        (total if isinstance(total, int) else len(official))
        + len(recs) + len(history_cards) + len(public_cards) + len(nm_cards)
    )
    return JSONResponse(content=envelope, headers=headers)


@app.get("/music/api/v1/playlist/detail")
async def playlist_detail(request: Request):
    guid = str(request.query_params.get("guid") or "").strip()
    if histpl.is_history_playlist_guid(guid):
        # 最近常听：只读虚拟歌单，卡片取自播放历史缓存
        upstream_client = get_upstream_client(request.app)
        is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
        if not is_authed:
            return auth_resp or JSONResponse(
                content={"code": -1, "msg": "unauthorized", "data": None}, status_code=401
            )
        card = histpl.card_for(user_guid, fake_fn=fake_official_guid)
        tracks = histpl.cached_tracks(user_guid)
        if tracks is not None:
            card = {**card, "trackCount": len(tracks)}
        return JSONResponse(content={"code": 0, "msg": "ok", "data": card})
    public_entry = pubpl.entry_from_guid(guid) or pubpl.entry_from_guid(resolve_real_guid(guid))
    if public_entry:
        # 公共歌单：只读虚拟歌单。与官方歌单一致，先过飞牛登录态（未登录不出内容）
        upstream_client = get_upstream_client(request.app)
        is_authed, _user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
        if not is_authed:
            return auth_resp or JSONResponse(
                content={"code": -1, "msg": "unauthorized", "data": None}, status_code=401
            )
        try:
            card = await pubpl.load_summary(request.app.state, public_entry)
        except Exception as e:
            logger.warning("public playlist summary failed (%s): %s", guid, e)
            card = pubpl.cached_card(pubpl.playlist_guid(public_entry))
        if card is None:
            return JSONResponse(content={"code": -1, "msg": "playlist not found", "data": None})
        tracks = pubpl.cached_tracks(pubpl.playlist_guid(public_entry))
        if tracks is not None:
            card = {**card, "trackCount": len(tracks)}
        fake_official_guid(str(card.get("guid") or ""))
        return JSONResponse(content={"code": 0, "msg": "ok", "data": card})
    nm_pl_id = nmpl.nm_playlist_id_from_guid(guid) or nmpl.nm_playlist_id_from_guid(resolve_real_guid(guid))
    if nm_pl_id:
        # 网易账号歌单：只读虚拟歌单，卡片从摘要（内存→磁盘）取；trackCount 用
        # 已缓存曲目数更准（可播过滤后可能少于网易侧计数）
        card = nmpl.card_for(nm_pl_id)
        if card is None:
            return JSONResponse(content={"code": -1, "msg": "playlist not found", "data": None})
        tracks = nmpl.cached_tracks(nm_pl_id)
        if tracks is not None:
            card = {**card, "trackCount": len(tracks)}
        return JSONResponse(content={"code": 0, "msg": "ok", "data": card})
    kind = dailyrec.online_playlist_kind(guid)
    if not kind:
        # 官方歌单：本地存在在线附加条目才拦截修正 trackCount，否则纯透传
        if not plt_dir_has_data():
            return await forward_to_upstream(request, get_upstream_client(request.app))
        upstream_client = get_upstream_client(request.app)
        envelope = await fetch_upstream_envelope(request, upstream_client)
        if isinstance(envelope, Response):
            return envelope
        headers = envelope.pop("_ext_headers", {})
        if envelope.get("code") != 0:
            return JSONResponse(content=envelope, headers=headers)
        # 官方明细已成功，此时探测被拒不能回传鉴权错误，降级为官方原样（同收藏列表）
        is_authed, user_guid, _ = await _probe_upstream_auth(request, upstream_client)
        if not is_authed:
            return JSONResponse(content=envelope, headers=headers)
        extras = load_playlist_tracks(user_guid).get(resolve_real_guid(guid)) or []
        if extras:
            data = envelope.get("data")
            if isinstance(data, dict):
                tc = data.get("trackCount")
                data["trackCount"] = (tc if isinstance(tc, int) else 0) + len(extras)
        return JSONResponse(content=envelope, headers=headers)

    upstream_client = get_upstream_client(request.app)
    is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
    if not is_authed and auth_resp is not None:
        return auth_resp
    bundle = await _load_daily_bundle(request, user_guid, kind)
    rec = _playlist_public_fields(bundle.get("playlist") or {}, bundle.get("tracks") or [])
    rec["trackCount"] = len(bundle.get("tracks") or [])
    return JSONResponse(content={"code": 0, "msg": "ok", "data": rec})


@app.get("/music/api/v1/playlist/batch-detail")
async def playlist_batch_detail(request: Request):
    raw = request.query_params.get("guids") or request.query_params.get("guid") or ""
    guids = [g.strip() for g in raw.split(",") if g.strip()]
    recommend_ids = [g for g in guids if dailyrec.is_recommend_playlist_guid(g)]
    history_ids = [g for g in guids if histpl.is_history_playlist_guid(g)]
    public_ids = [resolve_real_guid(g) for g in guids if pubpl.is_public_playlist_guid(resolve_real_guid(g))]
    nm_ids = [
        pid for pid in (
            nmpl.nm_playlist_id_from_guid(g) or nmpl.nm_playlist_id_from_guid(resolve_real_guid(g))
            for g in guids
        ) if pid
    ]
    if not recommend_ids and not history_ids and not public_ids and not nm_ids and not plt_dir_has_data():
        return await forward_to_upstream(request, get_upstream_client(request.app))

    upstream_client = get_upstream_client(request.app)
    rest = [
        g for g in guids
        if not dailyrec.is_recommend_playlist_guid(g)
        and not histpl.is_history_playlist_guid(g)
        and not pubpl.is_public_playlist_guid(resolve_real_guid(g))
        and not nmpl.is_nm_playlist_guid(resolve_real_guid(g))
    ]
    official_list: list = []
    if rest:
        headers = copy_incoming_headers(request)
        req = upstream_client.build_request(
            "GET",
            f"/music/api/v1/playlist/batch-detail?guids={quote(','.join(rest), safe=',')}",
            headers=headers,
        )
        resp = await upstream_client.send(req)
        if resp.status_code == 200:
            try:
                payload = resp.json()
                if isinstance(payload, dict) and payload.get("code") == 0:
                    data = payload.get("data") or {}
                    if isinstance(data, dict) and isinstance(data.get("list"), list):
                        official_list = data["list"]
                    elif isinstance(data, list):
                        official_list = data
            except Exception:
                official_list = []

    is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
    if not is_authed and auth_resp is not None:
        return auth_resp
    # 官方歌单 trackCount 并上本地在线附加条目
    if official_list:
        counts = playlist_track_counts(user_guid)
        for it in official_list:
            if isinstance(it, dict):
                extra = counts.get(str(it.get("guid") or ""))
                if extra:
                    tc = it.get("trackCount")
                    it["trackCount"] = (tc if isinstance(tc, int) else 0) + extra
    recs: list[dict] = []
    for g in recommend_ids:
        kind = dailyrec.online_playlist_kind(g) or "daily"
        bundle = await _load_daily_bundle(request, user_guid, kind)
        rec = _playlist_public_fields(bundle.get("playlist") or {}, bundle.get("tracks") or [])
        rec["trackCount"] = len(bundle.get("tracks") or [])
        recs.append(rec)
    for g in history_ids:
        # 最近常听卡片：曲目从缓存取不到时 trackCount 显示 0，详情/曲目端点会现算
        card = histpl.card_for(user_guid, fake_fn=fake_official_guid)
        tracks = histpl.cached_tracks(user_guid)
        if tracks is not None:
            card = {**card, "trackCount": len(tracks)}
        recs.append(card)
    for pid in nm_ids:
        card = nmpl.card_for(pid)
        if card is not None:
            tracks = nmpl.cached_tracks(pid)
            if tracks is not None:
                card = {**card, "trackCount": len(tracks)}
            recs.append(card)
    for g in public_ids:
        entry = pubpl.entry_from_guid(g)
        if entry is None:
            continue
        try:
            card = await pubpl.load_summary(request.app.state, entry)
        except Exception:  # noqa: BLE001  # 单个失败只跳过该卡片
            card = pubpl.cached_card(g)
        if card is not None:
            tracks = pubpl.cached_tracks(g)
            if tracks is not None:
                card = {**card, "trackCount": len(tracks)}
            recs.append(card)
    return JSONResponse(content={"code": 0, "msg": "ok", "data": {"list": recs + official_list}})


@app.get("/music/api/v1/track/playlist-detail/list")
async def playlist_track_list(request: Request):
    guid = str(
        request.query_params.get("playlistGUID")
        or request.query_params.get("playlistGuid")
        or request.query_params.get("guid")
        or ""
    ).strip()
    kind = dailyrec.online_playlist_kind(guid)
    if histpl.is_history_playlist_guid(guid) or histpl.is_history_playlist_guid(resolve_real_guid(guid)):
        # 最近常听曲目：官方本地曲目 + 在线曲目混合 VO，分页语义与公共歌单一致
        upstream_client = get_upstream_client(request.app)
        is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
        if not is_authed and auth_resp is not None:
            return auth_resp
        try:
            tracks = await histpl.load_tracks(
                user_guid, lambda g, info, created_at=None:
                    build_favorite_track_obj(g, info, created_at=created_at))
        except Exception as e:
            logger.warning("history playlist track list failed (%s): %s", guid, e)
            return JSONResponse(content={"code": -1, "msg": "history playlist load failed", "data": None})
        try:
            page = max(int(request.query_params.get("page") or 1), 1)
        except (TypeError, ValueError):
            page = 1
        try:
            size = int(request.query_params.get("size") or 50)
        except (TypeError, ValueError):
            size = 50
        if size == -1:
            size = max(len(tracks), 1)
        if size < 1:
            size = 50
        start = (page - 1) * size
        page_tracks = tracks[start:start + size]
        return JSONResponse(
            content=disguise_client_json({
                "code": 0,
                "msg": "ok",
                "data": {"list": page_tracks, "total": len(tracks), "sort": request.query_params.get("sort") or ""},
            })
        )
    public_entry = pubpl.entry_from_guid(guid) or pubpl.entry_from_guid(resolve_real_guid(guid))
    if public_entry:
        # 公共歌单曲目：与账号歌单同款 VO 分页语义（size=-1 全量）
        upstream_client = get_upstream_client(request.app)
        is_authed, _user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
        if not is_authed and auth_resp is not None:
            return auth_resp
        try:
            tracks = await pubpl.load_tracks(request.app.state, public_entry, build_online_track)
        except Exception as e:
            logger.warning("public playlist track list failed (%s): %s", guid, e)
            return JSONResponse(content={"code": -1, "msg": "public playlist load failed", "data": None})
        try:
            page = max(int(request.query_params.get("page") or 1), 1)
        except (TypeError, ValueError):
            page = 1
        try:
            size = int(request.query_params.get("size") or 50)
        except (TypeError, ValueError):
            size = 50
        if size == -1:
            size = max(len(tracks), 1)
        if size < 1:
            size = 50
        start = (page - 1) * size
        page_tracks = tracks[start:start + size]
        return JSONResponse(
            content=disguise_client_json({
                "code": 0,
                "msg": "ok",
                "data": {"list": page_tracks, "total": len(tracks), "sort": request.query_params.get("sort") or ""},
            })
        )
    nm_pl_id = nmpl.nm_playlist_id_from_guid(guid) or nmpl.nm_playlist_id_from_guid(resolve_real_guid(guid))
    if nm_pl_id:
        # 网易账号歌单曲目：可播过滤后的 VO 分页下发（与推荐歌单同款分页语义）
        upstream_client = get_upstream_client(request.app)
        is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
        if not is_authed and auth_resp is not None:
            return auth_resp
        tracks = await nmpl.load_tracks(get_musicbox_client(request.app), nm_pl_id, build_online_track)
        try:
            page = max(int(request.query_params.get("page") or 1), 1)
        except (TypeError, ValueError):
            page = 1
        try:
            size = int(request.query_params.get("size") or 50)
        except (TypeError, ValueError):
            size = 50
        if size == -1:
            size = max(len(tracks), 1)
        if size < 1:
            size = 50
        start = (page - 1) * size
        page_tracks = tracks[start:start + size]
        return JSONResponse(
            content=disguise_client_json({
                "code": 0,
                "msg": "ok",
                "data": {"list": page_tracks, "total": len(tracks), "sort": request.query_params.get("sort") or ""},
            })
        )
    if not kind:
        # 官方歌单：本地存在在线附加条目才拦截合并，否则纯透传
        if not plt_dir_has_data():
            return await forward_to_upstream(request, get_upstream_client(request.app))
        upstream_client = get_upstream_client(request.app)
        envelope = await fetch_upstream_envelope(request, upstream_client)
        if isinstance(envelope, Response):
            return envelope
        headers = envelope.pop("_ext_headers", {})
        if envelope.get("code") != 0:
            return JSONResponse(content=envelope, headers=headers)
        # 官方列表已成功，此时探测被拒不能回传鉴权错误，降级为官方原样（同收藏列表）
        is_authed, user_guid, _ = await _probe_upstream_auth(request, upstream_client)
        if not is_authed:
            return JSONResponse(content=envelope, headers=headers)
        extras = load_playlist_tracks(user_guid).get(resolve_real_guid(guid)) or []
        if not extras:
            return JSONResponse(content=envelope, headers=headers)

        data = envelope.get("data")
        if not isinstance(data, dict):
            data = {"list": [], "total": 0}
            envelope["data"] = data
        official_list = data.get("list") if isinstance(data.get("list"), list) else []
        official_total = data.get("total") if isinstance(data.get("total"), int) else len(official_list)

        # 在线附加条目接在官方条目之后（addedAt 倒序），逻辑区间
        # [official_total, official_total+len)；按请求页窗口切片，翻页不重不漏
        extras_sorted = sorted(extras, key=lambda x: x.get("addedAt", 0), reverse=True)
        fav_guids = {str(it.get("guid") or "") for it in load_online_favorites(user_guid)}
        template = official_track_template(official_list)
        online_objs = []
        for it in extras_sorted:
            g = str(it.get("guid") or "")
            if not g:
                continue
            snapshot = it.get("track") if isinstance(it.get("track"), dict) else None
            obj = build_favorite_track_obj(
                g, _snapshot_to_info(snapshot) if snapshot else None,
                created_at=it.get("addedAt"), template=template,
            )
            obj["isFavorite"] = g in fav_guids
            online_objs.append(obj)

        try:
            page = max(int(request.query_params.get("page") or 1), 1)
        except (TypeError, ValueError):
            page = 1
        try:
            size = int(request.query_params.get("size") or 50)
        except (TypeError, ValueError):
            size = 50
        if size == -1:
            online_page = online_objs
        else:
            if size < 1:
                size = 50
            start = (page - 1) * size
            lo = max(0, start - official_total)
            hi = max(0, start + size - official_total)
            online_page = online_objs[lo:hi]

        data["list"] = official_list + online_page
        data["total"] = official_total + len(online_objs)
        return JSONResponse(content=disguise_client_json(envelope), headers=headers)


    upstream_client = get_upstream_client(request.app)
    is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
    if not is_authed and auth_resp is not None:
        return auth_resp
    bundle = await _load_daily_bundle(request, user_guid, kind)
    tracks = dailyrec.stamp_playlist_tracks(list(bundle.get("tracks") or []))
    try:
        page = max(int(request.query_params.get("page") or 1), 1)
    except (TypeError, ValueError):
        page = 1
    try:
        size = int(request.query_params.get("size") or 50)
    except (TypeError, ValueError):
        size = 50
    if size == -1:
        # -1 是"返回全部"的约定值，须在 <1 兜底之前归一，否则永远到不了全量分支
        size = max(len(tracks), 1)
    if size < 1:
        size = 50
    start = (page - 1) * size
    page_tracks = tracks[start:start + size]
    return JSONResponse(
        content=disguise_client_json({
            "code": 0,
            "msg": "ok",
            "data": {"list": page_tracks, "total": len(tracks), "sort": request.query_params.get("sort") or ""},
        })
    )


# === album detail（在线曲目伪装专辑详情，issue #22）===
# 曲目 VO 的 album.guid 形如 "online:<src>:<id>:album"，disguise 后客户端拿到
# 官方 32-hex 形态；点击专辑时客户端请求官方专辑详情端点，原样转发官方必返回
# "无此专辑"。此处拦截分源适配：netease 经 musicbox 调真实专辑接口；musicdl/lx
# 从保留的搜索缓存/收藏/历史聚合同专辑名曲目合成；无法合成返回业务错误，
# 绝不透传官方"无此专辑"。官方专辑（guid 非 fake）原样转发不受影响。
#
# 取证说明：仓库内（proxy/static、webui-service/static、docs、tests）未找到客户端
# 专辑跳调端点的直接证据；官方 API 命名风格为 /music/api/v1/<资源>/detail?guid=
# （playlist/detail 同款），故按 /music/api/v1/album 前缀 + 携带 guid 参数保守
# 拦截——反解不到已登记伪装专辑的请求一律原样转发官方，行为与官方直连一致。


def _artist_names_joined(row: dict) -> str:
    """原生 netease 行的 ar/artists 列表 → "A / B" 拼接。"""
    ar = row.get("ar") or row.get("artists") or []
    if not isinstance(ar, list):
        return ""
    return " / ".join(str(a.get("name") or "") for a in ar if isinstance(a, dict) and a.get("name"))


def _album_detail_payload(album_guid: str, album_name: str, artist: str, tracks: list[dict]) -> dict:
    """官方专辑详情 VO：字段结构对齐 track VO 的 artists/album 对象风格。"""
    ts = int(time.time())
    artist_name = str(artist or "").strip() or "未知艺术家"
    artists_list = [{
        "guid": f"{album_guid}:artist",
        "name": artist_name,
        "coverId": None,
        "createdAt": ts,
        "updatedAt": ts,
    }]
    # 封面取第一首曲目 guid（/static/cover 按曲目封面解析），无曲目回落专辑自身
    cover_id = str((tracks[0] or {}).get("guid") or album_guid) if tracks else album_guid
    album_obj = {
        "guid": album_guid,
        "name": str(album_name or "").strip() or "未知专辑",
        "artists": artists_list,
        "coverId": cover_id,
        "releaseDate": None,
        "barcode": None,
        "createdAt": ts,
        "updatedAt": ts,
        "trackCount": len(tracks),
        "tracks": dailyrec.stamp_playlist_tracks(tracks),
    }
    return {"code": 0, "msg": "ok", "data": album_obj}


async def _netease_album_detail_payload(request: Request, entry: dict) -> dict | None:
    """netease 专辑：曲目详情解析真实专辑 ID，经 musicbox /api/v1/album/{id} 拉曲目列表。

    entry 带 album_id（/search/album 在线专辑登记）时跳过 song/info 二跳直达。
    """
    # issue #38：歌单常驻时切走音源后点网易曲目的专辑页照常出（对齐常驻口径）
    if not _netease_runtime_usable():
        return None
    musicbox_client = get_musicbox_client(request.app)
    track_guid = str(entry.get("track_guid") or "")
    album_id = str(entry.get("album_id") or "")
    album_name = str(entry.get("album") or "")
    cover_url = ""
    if not album_id:
        song_id = song_id_from_online_guid(track_guid).rsplit(":", 1)[-1]
        try:
            r = await musicbox_client.get(f"/api/v1/song/{song_id}/info", timeout=10.0)
            if r.status_code == 200:
                body = r.json()
                if isinstance(body, dict) and body.get("ok") is not False:
                    data = body.get("data")
                    if isinstance(data, dict):
                        al = data.get("al") if isinstance(data.get("al"), dict) else {}
                        album_id = str(al.get("id") or "")
                        album_name = album_name or str(al.get("name") or "")
                        cover_url = str(al.get("picUrl") or "")
        except Exception as e:
            logger.warning("musicbox song info for album detail failed (%s): %s", track_guid, e)
    if not album_id:
        return None

    rows: list = []
    try:
        r = await musicbox_client.get(f"/api/v1/album/{album_id}", timeout=25.0)
        if r.status_code == 200:
            body = r.json()
            if isinstance(body, dict):
                rows = body.get("data") if isinstance(body.get("data"), list) else []
            elif isinstance(body, list):
                rows = body
    except Exception as e:
        logger.warning("musicbox album detail failed for %s: %s", album_id, e)

    # 行归一化：兼容 dig_info 形状（song_name/artist/duration 秒）与原生形状（name/ar/dt 毫秒）
    items: list[dict] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        sid = str(row.get("song_id") or row.get("id") or "")
        if not sid:
            continue
        title = str(row.get("song_name") or row.get("name") or "")
        artist = str(row.get("artist") or "") or _artist_names_joined(row)
        try:
            dur_f = float(row.get("duration") or row.get("dt") or 0)
        except (TypeError, ValueError):
            dur_f = 0.0
        items.append({
            "id": f"netease:{sid}",
            "source": "netease",
            "title": title,
            "artist": artist,
            "album": album_name,
            "duration_s": dur_f / 1000.0 if dur_f > 10000 else dur_f,
            "ext": "flac" if (row.get("has_sq") or row.get("sq") or row.get("has_hr")) else "mp3",
            "cover_url": cover_url,
        })
    if not items:
        return None
    tracks = [build_online_track(it) for it in items]
    return _album_detail_payload(f"{track_guid}:album", album_name, str(tracks[0].get("artist") or ""), tracks)


def _user_album_snapshots(user_guid: str) -> list[dict]:
    """当前用户的收藏/播放历史/歌单附加曲目快照（仅本用户，绝不扫其他用户数据）。"""
    out: list[dict] = []
    for loader in (load_online_favorites, dailyrec.load_online_play_history):
        try:
            for it in loader(user_guid) or []:
                snapshot = it.get("track") if isinstance(it, dict) and isinstance(it.get("track"), dict) else None
                if snapshot:
                    out.append(snapshot)
        except Exception:
            continue
    try:
        for bucket in load_playlist_tracks(user_guid).values():
            for it in bucket:
                snapshot = it.get("track") if isinstance(it, dict) and isinstance(it.get("track"), dict) else None
                if snapshot:
                    out.append(snapshot)
    except Exception:
        pass
    return out


def _normalize_album_candidate(it: dict) -> dict:
    """聚合候选归一为 info 形状：VO 快照还原，搜索条目原样。"""
    if isinstance(it.get("artists"), list) or isinstance(it.get("audioSpec"), dict):
        return _snapshot_to_info(it)
    return dict(it)


async def _aggregate_album_detail_payload(request: Request, entry: dict) -> dict | None:
    """musicdl/lx 专辑：无真实专辑接口，从内存搜索缓存 + 当前用户收藏/历史聚合同名曲目合成。"""
    album_name = str(entry.get("album") or "").strip()
    src = str(entry.get("source") or "")
    track_guid = str(entry.get("track_guid") or "")
    if not album_name:
        # 无专辑名无法按专辑聚合（搜索结果常缺专辑字段），走业务错误
        return None

    anchor = entry.get("item") if isinstance(entry.get("item"), dict) else {}
    candidates: list[dict] = [anchor] if anchor else []
    # ① 内存搜索缓存：音源目录数据，与用户身份无关
    _clean_search_cache()
    for cache_entry in _SEARCH_CACHE.values():
        for it in cache_entry.get("items") or []:
            if isinstance(it, dict):
                candidates.append(it)
    # ② 当前用户的收藏/历史/歌单附加快照（探测失败则跳过磁盘源，只用缓存）
    upstream_client = get_upstream_client(request.app)
    try:
        is_authed, user_guid, _resp = await _probe_upstream_auth(request, upstream_client)
    except Exception:
        is_authed, user_guid = False, ""
    if is_authed and user_guid:
        candidates.extend(_user_album_snapshots(user_guid))

    infos: list[dict] = []
    seen_guids: set[str] = set()
    for it in candidates:
        if not isinstance(it, dict) or not it:
            continue
        try:
            g = online_guid_from_item(it)
        except Exception:
            continue
        if not g or not is_online_guid(g) or g in seen_guids:
            continue
        if source_from_online_guid(g) != src:
            continue
        info = _normalize_album_candidate(it)
        if str(info.get("album") or "").strip() != album_name:
            continue
        seen_guids.add(g)
        infos.append(info)
    if not infos:
        return None
    tracks = [build_online_track(info) for info in infos]
    return _album_detail_payload(f"{track_guid}:album", album_name, str(tracks[0].get("artist") or ""), tracks)


# 专辑详情合成缓存（fake guid → (过期时间, payload)）：客户端进专辑页会先调
# /album/detail 再调 /track/album-detail/list，避免同专辑合成两次；TTL 短，仅省重复请求
_ALBUM_PAYLOAD_CACHE: dict[str, tuple[float, dict]] = {}
_ALBUM_PAYLOAD_TTL_S = 120.0


async def _synthesize_album_payload(request: Request, entry: dict, raw_guid: str) -> "dict | None":
    """按源合成专辑详情 payload（带 120s TTL 缓存）；合成失败返回 None。"""
    now = time.monotonic()
    cached = _ALBUM_PAYLOAD_CACHE.get(raw_guid)
    if cached and cached[0] > now:
        return cached[1]
    src = str(entry.get("source") or "")
    payload = None
    try:
        if src == "netease":
            payload = await _netease_album_detail_payload(request, entry)
        else:
            payload = await _aggregate_album_detail_payload(request, entry)
    except Exception as e:
        logger.warning("album detail adapt failed for %s: %s", raw_guid, e)
    if payload is not None:
        if len(_ALBUM_PAYLOAD_CACHE) > 256:
            _ALBUM_PAYLOAD_CACHE.clear()
        _ALBUM_PAYLOAD_CACHE[raw_guid] = (now + _ALBUM_PAYLOAD_TTL_S, payload)
    return payload


def _album_list_envelope(request: Request, tracks: list[dict]) -> dict:
    """官方专辑曲目列表信封：与 /track/playlist-detail/list 同款 {list,total,sort}。"""
    try:
        page = max(int(request.query_params.get("page") or 1), 1)
    except (TypeError, ValueError):
        page = 1
    try:
        size = int(request.query_params.get("size") or 50)
    except (TypeError, ValueError):
        size = 50
    if size == -1:
        size = max(len(tracks), 1)
    if size < 1:
        size = 50
    start = (page - 1) * size
    return {
        "code": 0,
        "msg": "ok",
        "data": {
            "list": tracks[start:start + size],
            "total": len(tracks),
            "sort": request.query_params.get("sort") or "",
        },
    }


@app.api_route("/music/api/v1/album", methods=["GET", "HEAD"])
@app.api_route("/music/api/v1/album/{subpath:path}", methods=["GET", "HEAD"])
async def album_detail(request: Request, subpath: str = ""):
    raw_guid = str(
        request.query_params.get("guid")
        or request.query_params.get("albumGUID")
        or request.query_params.get("albumGuid")
        or request.query_params.get("id")
        or request.query_params.get("albumId")
        or ""
    ).strip()
    entry = resolve_fake_album(raw_guid)
    if entry is None:
        # 官方专辑或未知 guid：原样转发官方，官方专辑请求不受影响
        return await forward_to_upstream(request, get_upstream_client(request.app))

    payload = await _synthesize_album_payload(request, entry, raw_guid)
    if payload is not None:
        return JSONResponse(content=disguise_client_json(payload))
    logger.info("album detail not synthesizable: source=%s album=%r guid=%s", entry.get("source"), entry.get("album"), raw_guid)
    return JSONResponse(content={"code": -1, "msg": "该音源暂不支持专辑详情", "data": None})


@app.api_route("/music/api/v1/track/album-detail/list", methods=["GET", "HEAD"])
async def track_album_detail_list(request: Request):
    """专辑页曲目列表（官方 2.5 版客户端在 /album/detail 之后调用）。

    官方专辑原样透传；在线伪装专辑复用专辑详情合成结果分页下发，
    合成失败返回业务错误空列表，绝不透传官方"无此专辑"。
    """
    raw_guid = str(
        request.query_params.get("albumGUID")
        or request.query_params.get("albumGuid")
        or request.query_params.get("guid")
        or request.query_params.get("id")
        or ""
    ).strip()
    entry = resolve_fake_album(raw_guid)
    if entry is None:
        return await forward_to_upstream(request, get_upstream_client(request.app))

    payload = await _synthesize_album_payload(request, entry, raw_guid)
    if payload is None:
        return JSONResponse(content={"code": -1, "msg": "该音源暂不支持专辑详情", "data": None})
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    tracks = list(data.get("tracks") or [])
    return JSONResponse(content=disguise_client_json(_album_list_envelope(request, tracks)))


# === /search/album 在线专辑合并（issue #22，官方 2.5 版客户端专辑搜索 Tab）===
# 官方端点搜的是本地曲库专辑；这里透传官方结果后合并在线专辑：
#   - netease：musicbox type=album 真实专辑搜索，登记真实 album_id 直达详情
#   - musicdl/lx：无专辑接口，按关键词搜曲目后按"专辑名+源"聚合合成，
#     代表曲目 guid 注册伪装专辑（详情走聚合适配）
# 官方专辑永远排在前面；同名专辑（与官方结果撞名）不重复注入。

_ALBUM_SEARCH_LIMIT = 10


def _album_list_obj(album_guid: str, album_name: str, artist: str, cover_ref: str, track_count: int) -> dict:
    """专辑列表/搜索结果 VO（与 _album_detail_payload 同字段风格，无 tracks）。"""
    ts = int(time.time())
    artist_name = str(artist or "").strip() or "未知艺术家"
    return {
        "guid": album_guid,
        "name": str(album_name or "").strip() or "未知专辑",
        "artists": [{
            "guid": f"{album_guid}:artist",
            "name": artist_name,
            "coverId": None,
            "createdAt": ts,
            "updatedAt": ts,
        }],
        "coverId": cover_ref or album_guid,
        "releaseDate": None,
        "barcode": None,
        "createdAt": ts,
        "updatedAt": ts,
        "trackCount": int(track_count or 0),
    }


def _normalize_netease_album_row(row: dict) -> "tuple[str, str, str, str] | None":
    """网易专辑搜索行（CLI 与 web 兜底两种形状）→ (album_id, 名称, 歌手, 封面)。"""
    album_id = str(row.get("album_id") or row.get("albumId") or row.get("id") or "")
    name = str(row.get("album_name") or row.get("name") or row.get("title") or "").strip()
    if not album_id or album_id in ("0", "None") or not name:
        return None
    ar = row.get("artists") or row.get("artist") or []
    if isinstance(ar, list):
        artist = " / ".join(str(a.get("name") or "") for a in ar if isinstance(a, dict) and a.get("name"))
    else:
        artist = str(ar or "")
    cover = str(row.get("pic_url") or row.get("picUrl") or row.get("coverImgUrl") or row.get("cover") or "")
    return album_id, name, artist, cover


async def _netease_album_search_rows(request: Request, keyword: str, limit: int) -> list[dict]:
    if not CONF.get("netease_enabled"):
        return []
    client = get_musicbox_client(request.app)
    try:
        r = await client.get(
            "/api/v1/search",
            params={"keyword": keyword, "type": "album", "limit": max(limit, 5)},
            timeout=8.0,
        )
    except Exception as e:
        logger.debug("netease album search failed: %s", e)
        return []
    if r.status_code != 200:
        return []
    body = r.json() if r.headers.get("content-type", "").startswith(("application/json", "text/json")) else {}
    rows = body.get("data") if isinstance(body, dict) else None
    if not isinstance(rows, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        norm = _normalize_netease_album_row(row)
        if norm is None:
            continue
        album_id, name, artist, cover = norm
        if album_id in seen:
            continue
        seen.add(album_id)
        # 锚点 guid 仅供专辑伪装登记/反解，不对应任何真实曲目；
        # 形态对齐曲目锚点约定：专辑 guid = 锚点 + ":album"（register 内部拼）
        anchor = f"online:netease:album:{album_id}"
        register_fake_album(anchor, name, {"cover_url": cover} if cover else {}, album_id=album_id, persist=True)
        out.append(_album_list_obj(f"{anchor}:album", name, artist, f"{anchor}:album", 0))
        if len(out) >= limit:
            break
    return out


async def _aggregate_album_search_rows(request: Request, keyword: str, limit: int) -> list[dict]:
    """musicdl/lx：关键词搜曲目后按"专辑名+源"聚合合成专辑卡片。"""
    jobs: list = []
    if CONF.get("musicdl_enabled"):
        jobs.append(("musicdl", get_musicdl_client(request.app).get(
            "/search", params={"keyword": keyword, "limit": 20}, timeout=6.0,
        )))
    if CONF.get("lx_enabled"):
        params: dict = {"keyword": keyword, "limit": 20}
        lx_sources = CONF.get("lx_sources") or None
        if lx_sources:
            params["sources"] = ",".join(lx_sources)
        jobs.append(("lx", get_lx_client(request.app).get("/api/v1/search", params=params, timeout=6.0)))

    async def _run(coro):
        try:
            return await coro
        except Exception as e:
            logger.debug("album aggregate source search failed: %s", e)
            return None

    groups: "dict[tuple[str, str], list[dict]]" = {}
    for fut in asyncio.as_completed([_run(coro) for _name, coro in jobs]):
        r = await fut
        if r is None or r.status_code != 200:
            continue
        try:
            rows = r.json().get("items")
        except Exception:
            continue
        if not isinstance(rows, list):
            continue
        for it in rows:
            if not isinstance(it, dict):
                continue
            # lx 行的 id 是裸平台 id（如 kg:xxx），补 online: 前缀统一 guid 形态
            raw_id = str(it.get("id") or "")
            if raw_id and not raw_id.startswith(("online:", "lx:")):
                it = dict(it, id=f"lx:{raw_id}" if str(it.get("source") or "") == "lx" else raw_id)
            try:
                guid = online_guid_from_item(it)
            except Exception:
                continue
            src = source_from_online_guid(guid)
            album_name = str(it.get("album") or "").strip()
            if not guid or not is_online_guid(guid) or not album_name:
                continue
            groups.setdefault((src, album_name), []).append(it)

    out: list[dict] = []
    # 每组取曲目数最多的前 N 个专辑；代表曲目注册伪装专辑（详情走聚合适配）
    for (src, album_name), items in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        rep = items[0]
        try:
            rep_guid = online_guid_from_item(rep)
        except Exception:
            continue
        register_fake_album(rep_guid, album_name, rep, persist=True)
        out.append(_album_list_obj(
            f"{rep_guid}:album", album_name,
            str(rep.get("artist") or ""), rep_guid, len(items),
        ))
        if len(out) >= limit:
            break
    return out


async def _online_album_search(request: Request, keyword: str, limit: int) -> list[dict]:
    """在线专辑搜索：netease 真实接口优先，musicdl/lx 聚合补充（并行）。"""
    netease_coro = _netease_album_search_rows(request, keyword, limit)
    agg_coro = _aggregate_album_search_rows(request, keyword, max(limit // 2, 3))
    results = await asyncio.gather(netease_coro, agg_coro, return_exceptions=True)
    out: list[dict] = []
    seen: set[str] = set()
    for part in results:
        if isinstance(part, Exception):
            logger.debug("online album search branch failed: %s", part)
            continue
        for obj in part or []:
            name_key = str(obj.get("name") or "").strip().lower()
            if name_key and name_key in seen:
                continue
            seen.add(name_key)
            out.append(obj)
    return out[:limit]


@app.api_route("/music/api/v1/search/album", methods=["GET", "HEAD"])
@app.api_route("/music/api/v1/search/album/{subpath:path}", methods=["GET", "HEAD"])
async def search_album(request: Request, subpath: str = ""):
    upstream_client = get_upstream_client(request.app)
    envelope = await fetch_upstream_envelope(request, upstream_client)
    if not isinstance(envelope, dict) or envelope.get("code") != 0:
        # 官方错误（含未登录 401 信封）原样透传，不吞官方语义
        return envelope if not isinstance(envelope, dict) else JSONResponse(content=envelope)

    keyword = str(request.query_params.get("q") or request.query_params.get("keyword") or request.query_params.get("wd") or "").strip()
    online: list[dict] = []
    if keyword:
        try:
            online = await asyncio.wait_for(
                _online_album_search(request, keyword, _ALBUM_SEARCH_LIMIT), timeout=10.0,
            )
        except asyncio.TimeoutError:
            logger.debug("online album search timed out for %r", keyword)
        except Exception as e:
            logger.warning("online album search failed: %s", e)

    if online:
        data = envelope.get("data")
        if not isinstance(data, dict):
            data = {}
            envelope["data"] = data
        lst = data.get("list") if isinstance(data.get("list"), list) else None
        if lst is None:
            data["list"] = lst = []
        official_names = {
            str(x.get("name") or "").strip().lower()
            for x in lst if isinstance(x, dict)
        }
        add = [o for o in online if str(o.get("name") or "").strip().lower() not in official_names]
        data["list"] = lst + add
        if isinstance(data.get("total"), int):
            data["total"] = data["total"] + len(add)
        elif "total" not in data:
            data["total"] = len(data["list"])
    return JSONResponse(content=disguise_client_json(envelope))


@app.post("/music/api/v1/event/report")
async def event_report(request: Request):
    upstream_client = get_upstream_client(request.app)
    raw = await request.body()
    try:
        body = json.loads(raw.decode("utf-8") or "{}") if raw else {}
    except Exception:
        body = {}
    events = body.get("events") if isinstance(body, dict) else None
    online_plays: list[tuple[str, dict]] = []
    other_events: list = []
    if isinstance(events, list):
        for ev in events:
            if not isinstance(ev, dict):
                continue
            et = str(ev.get("eventType") or ev.get("type") or "")
            payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
            guid = resolve_real_guid(str(payload.get("trackGUID") or payload.get("guid") or ""))
            if et in ("track_play", "TrackPlay") and is_online_guid(guid):
                online_plays.append((guid, payload))
            else:
                other_events.append(ev)
    else:
        return await forward_to_upstream(request, upstream_client)

    if online_plays:
        is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
        if is_authed:
            async with _HISTORY_LOCK:
                for guid, payload in online_plays:
                    info = stub_online_info(guid)
                    title = str(info.get("title") or "").strip()
                    artist = str(info.get("artist") or "").strip()
                    album = ""
                    duration_s = None
                    if payload:
                        # 客户端上报若带元数据（App/Web 字段名可能不同）优先采信，
                        # 避免历史条目只有 guid、标题歌手为空。专辑可能是对象，先解开。
                        p_title, p_artist, p_album = _tag_fields({
                            "title": payload.get("title"),
                            "name": payload.get("name"),
                            "artist": payload.get("artist") or payload.get("artistName"),
                            "artists": payload.get("artists"),
                            "album": payload.get("album"),
                            "albumName": payload.get("albumName"),
                        })
                        # 客户端上报的是搜索列表里带来源标记的显示名，入库前剥离
                        # （传 guid 走精确匹配：online:kuwo:x → [kuwo]）
                        p_title = strip_source_tag(p_title, payload.get("trackGUID") or guid)
                        title = p_title or title
                        artist = p_artist or artist
                        album = p_album or album
                        raw_dur = payload.get("duration") or payload.get("durationMs") or payload.get("duration_ms")
                        try:
                            dv = float(raw_dur)
                            duration_s = dv / 1000.0 if dv > 10000 else dv
                        except (TypeError, ValueError):
                            duration_s = None
                    if not title or not artist or not album:
                        # 事件不带元数据时从内存搜索会话补齐（播放时会话必在）
                        retained, _entry = _retained_track(request, guid)
                        if retained:
                            r_title, r_artist, r_album = _tag_fields(retained)
                            title = title or r_title
                            artist = artist or r_artist
                            album = album or r_album
                            if not duration_s:
                                try:
                                    duration_s = float(retained.get("duration_s") or 0) or None
                                except (TypeError, ValueError):
                                    duration_s = None
                        if not title or not artist or not album:
                            served = _lookup_playlist_cache_track(guid)
                            if served:
                                s_title, s_artist, s_album = _tag_fields(served)
                                title = title or s_title
                                artist = artist or s_artist
                                album = album or s_album
                    cached = find_cache_file(guid)
                    if cached and (not title or not artist):
                        base = os.path.splitext(os.path.basename(cached))[0]
                        if " - " in base:
                            file_artist, file_title = base.split(" - ", 1)
                            artist = artist or file_artist
                            title = title or file_title
                        else:
                            title = title or base
                    snapshot = {
                        "guid": guid,
                        "title": title,
                        "artist": artist,
                        "source": source_from_online_guid(guid),
                    }
                    if album:
                        snapshot["album"] = album
                    if duration_s:
                        snapshot["duration_s"] = duration_s
                    dailyrec.record_online_play(user_guid, guid, snapshot)
        elif auth_resp is not None and not other_events:
            return auth_resp

    if other_events:
        headers = copy_incoming_headers(request)
        fwd = dict(body)
        fwd["events"] = other_events
        req = upstream_client.build_request(
            "POST",
            "/music/api/v1/event/report",
            headers=headers,
            content=json.dumps(fwd).encode("utf-8"),
        )
        resp = await upstream_client.send(req)
        resp_headers = filter_headers(resp.headers, exclude_keys={"content-length", "content-encoding"})
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            headers=resp_headers,
            media_type=resp.headers.get("content-type"),
        )
    return JSONResponse(content={"code": 0, "msg": "ok", "data": None})


@app.get("/music/api/v1/play-history/list")
async def play_history_list(request: Request):
    upstream_client = get_upstream_client(request.app)
    envelope = await fetch_upstream_envelope(request, upstream_client)
    if isinstance(envelope, Response):
        return envelope
    headers = envelope.pop("_ext_headers", {})
    if envelope.get("code") != 0:
        return JSONResponse(content=envelope, headers=headers)

    # 官方历史已取回成功（同一组请求头），此时探测被拒不回传鉴权错误，
    # 降级为仅返回官方列表（同收藏列表）。
    is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
    if not is_authed:
        logger.warning("play history list degraded to official-only: auth probe rejected after official list ok")
        return JSONResponse(content=envelope, headers=headers)

    data = envelope.get("data")
    if not isinstance(data, dict):
        data = {"list": [], "total": 0}
        envelope["data"] = data
    official = data.get("list")
    if not isinstance(official, list):
        official = []
        data["list"] = official

    async with _HISTORY_LOCK:
        online_items = dailyrec.load_online_play_history(user_guid)
    fav_set = {str(it.get("guid") or "") for it in load_online_favorites(user_guid)}
    template = official_track_template(official)
    online_tracks = []
    for it in reversed(online_items):
        guid = str(it.get("guid") or "")
        if not guid:
            continue
        track = it.get("track") if isinstance(it.get("track"), dict) else {}
        info = _snapshot_to_info(track) if track else None
        if not (info or {}).get("title"):
            # 历史快照可能没带元数据：从内存搜索会话补齐（无网络开销）
            retained, _entry = _retained_track(request, guid)
            if retained:
                r_title, r_artist, r_album = _tag_fields(retained)
                info = {
                    **(info or {}),
                    "title": r_title,
                    "artist": r_artist,
                    "album": r_album,
                    "duration_s": retained.get("duration_s") or 0,
                    "ext": retained.get("ext") or "",
                }
        obj = build_favorite_track_obj(guid, info, created_at=int(it.get("playedAt") or time.time()), template=template)
        obj["isFavorite"] = guid in fav_set
        online_tracks.append(disguise_client_json(obj))

    seen = {str(x.get("guid")) for x in official if isinstance(x, dict)}
    merged_online = [t for t in online_tracks if t.get("guid") not in seen]
    data["list"] = merged_online + official
    official_total = data.get("total")
    if not isinstance(official_total, int):
        official_total = len(official)
    data["total"] = official_total + len(merged_online)
    return JSONResponse(content=envelope, headers=headers)


async def _forward_official_play_history_delete(
    request: Request, client: httpx.AsyncClient, official: list[str],
) -> Response | None:
    """混合批次中官方部分先行。返回 None=官方成功，否则返回官方错误响应（本地不动）。"""
    req = client.build_request(
        "POST",
        "/music/api/v1/play-history/delete",
        headers=copy_incoming_headers(request),
        json={"trackGUIDs": official},
    )
    resp = await client.send(req)
    resp_headers = filter_headers(resp.headers, exclude_keys={"content-length", "content-encoding"})
    if resp.status_code != 200:
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            headers=resp_headers,
            media_type=resp.headers.get("content-type"),
        )
    try:
        payload = resp.json()
    except Exception:
        payload = None
    if not (isinstance(payload, dict) and payload.get("code") == 0):
        return JSONResponse(content=payload or {"code": -1, "msg": "upstream error", "data": None})
    return None


@app.api_route("/music/api/v1/play-history/delete", methods=["POST", "DELETE"])
async def play_history_delete(request: Request):
    """删除播放历史：online 条目删本地存储，官方条目转发官方后端。

    列表是代理拼的（list 合并本地在线历史），删除闭环也必须在代理完成，否则
    带（伪装成官方 32-hex 的）在线 id 的删除请求直达官方被拒。官方契约是批量
    字段 trackGUIDs（前端单条移除与"编辑"多选移除共用，官方后端 binding:"required"），
    兼容单数 trackGUID/guid（含 query 透传）；混合批次官方部分先行，官方失败
    本地不动，与 playlist/remove-track 同款分工。
    """
    upstream_client = get_upstream_client(request.app)
    try:
        body = await request.json()
    except Exception:
        body = {}

    raw = body.get("trackGUIDs") if isinstance(body, dict) else None
    if isinstance(raw, list) and raw:
        candidates = [str(g or "").strip() for g in raw]
    else:
        single = ""
        if isinstance(body, dict):
            single = str(body.get("trackGUID") or body.get("guid") or "").strip()
        if not single:
            single = str(request.query_params.get("trackGUID") or request.query_params.get("guid") or "").strip()
        candidates = [single] if single else []

    resolved = [resolve_real_guid(g) for g in candidates if g]
    online = [g for g in resolved if is_online_guid(g)]
    if not online:
        return await forward_to_upstream(request, upstream_client)

    is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
    if not is_authed and auth_resp is not None:
        return auth_resp

    official = [g for g in resolved if not is_online_guid(g)]
    if official:
        err = await _forward_official_play_history_delete(request, upstream_client, official)
        if err is not None:
            return err

    async with _HISTORY_LOCK:
        for guid in online:
            try:
                dailyrec.remove_online_play(user_guid, guid)
            except Exception as e:
                logger.warning("Error deleting from online play history for user %s: %s", user_guid, e)

    return JSONResponse(content={"code": 0, "msg": "", "data": None})


# 官方端点取证：未拦截路径 -> 转发次数（仅内存，重启清零；用于首见告警与采样）
_FORWARDED_PATH_STATS: dict[str, int] = {}


def _trace_forwarded_endpoint(request: Request) -> None:
    """catch_all 透传前的官方端点取证日志。

    未拦截的 /music/api 请求：同一路径首见打 INFO（官方 App 更新引入新端点时
    日志立刻可见），之后每 50 次采样一条；FNMUSIC_TRACE_FORWARD=detail 逐条记录。
    """
    path = request.url.path
    if not path.startswith("/music/api/"):
        return
    count = _FORWARDED_PATH_STATS.get(path, 0) + 1
    _FORWARDED_PATH_STATS[path] = count
    if CONF.get("trace_forward") or count == 1 or count % 50 == 0:
        logger.info(
            "forward-unhandled %s %s (#%d) —— 官方端点未被代理拦截，仅透传",
            request.method,
            path,
            count,
        )


@app.api_route("/{full_path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"])
async def catch_all(request: Request, full_path: str):
    _trace_forwarded_endpoint(request)
    return await forward_to_upstream(request, get_upstream_client(request.app))
