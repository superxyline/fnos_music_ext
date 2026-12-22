"""fnmusic-xiaomusic 桥接（fnmusic-ext 内置版）

作为 fnmusic-ext fnmusic-sources 容器内的第 5 个 supervisor 进程运行
（默认 8005，宿主映射 8775）：

  - 口令引擎（native/ 目录）：复用 xiaomusic 的登录/设备/轮询/播放组件
    （miservice/AuthManager/DeviceManager/ConversationPoller/MusicLibrary/
    XiaoMusicDevice），编排与命令分发为自研实现；不挂载其 api 子应用
  - 桥接飞牛音乐：收藏同步、歌单生成、带认证音频流代理
  - 配置入口：fnmusic-ext 管理台「小爱音箱」页（WebUI 代理本服务的向导 API）；
    本服务自带的 / 页面保留作旁路调试入口

数据目录 /data/xiaomusic/{conf,music,bridge}（sources-data 卷内独立子目录）。
推送给音箱的外部地址 = http://{nas_ip}:{PUBLIC_PORT}（宿主映射 8775）。
飞牛音乐地址默认取容器默认网关（宿主 docker0），音箱访问地址由用户在
管理台配置页确认（NAS 局域网 IP）。
"""

import asyncio
import base64
import contextlib
import hashlib
import io
import json
import logging
import os
import random
import re
import secrets
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from fnmusic_client import FnMusicClient, sign_authx
from audio_id_resolver import (
    AudioIdCache,
    resolve_audio_ids,
    search_audio_id,
    DEFAULT_AUDIO_ID,
    normalize_text,
    strip_tags,
)
from native.keywords import (
    KEYWORDS_PLAYLIST_DEFAULT,
    KEYWORDS_PLAYLOCAL_DEFAULT,
    USER_KEY_WORD_DICT_DEFAULT,
    is_lyric_query,
)
from native.speaker import (
    DEFAULT_MUSIC_API_MODELS,
    needs_pre_stop,
    norm_hw,
    norm_models,
    tts_api_candidates,
    want_music_api,
)
from native.authfix import patch_auth_recovery

# ---------------- 配置 ----------------
# 数据目录独立子目录：避免与 musicbox/lxmusic 等服务的数据混居（同卷 /data）
DATA_DIR = Path(os.getenv("XIAOMUSIC_DATA_DIR", "/data/xiaomusic"))
CONF_DIR = DATA_DIR / "conf"          # xiaomusic 配置（setting.json / auth.json / .mi.token）
MUSIC_DIR = DATA_DIR / "music"        # xiaomusic 音乐目录（本方案只用网络歌单，保持为空）
BRIDGE_DIR = DATA_DIR / "bridge"      # 桥接数据
WIZARD_STATE_FILE = BRIDGE_DIR / "wizard_state.json"
BRIDGE_CONFIG_FILE = BRIDGE_DIR / "config.json"
AUDIO_ID_CACHE_FILE = BRIDGE_DIR / "audio_id_cache.json"

# 内部监听端口（容器内）：WebUI 与 xiaomusic 自身的内环调用都走它
BRIDGE_PORT = int(os.getenv("BRIDGE_PORT", "8005"))
# 对外端口（宿主映射）：xiaomusic 推给音箱的 URL 用 http://{nas_ip}:{PUBLIC_PORT}
PUBLIC_PORT = int(os.getenv("XIAOMUSIC_PUBLIC_PORT", "8775"))
SELF_URL = f"http://127.0.0.1:{BRIDGE_PORT}"


def _default_gateway() -> str:
    """容器默认网关 IP（= 宿主 docker0）。飞牛音乐跑在宿主上，HTTP 走网关可达。"""
    try:
        with open("/proc/net/route", encoding="ascii") as fh:
            for line in fh.readlines()[1:]:
                parts = line.split()
                if len(parts) >= 4 and parts[1] == "00000000":
                    gw = parts[2]
                    return ".".join(str(int(gw[i:i + 2], 16)) for i in (6, 4, 2, 0))
    except Exception:
        pass
    return ""


GATEWAY_IP = _default_gateway()
# nas_ip 是「音箱访问本机的地址」，必须是 NAS 局域网 IP（由管理台配置页确认）；
# 未配置时先用网关兜底（至少保证桥接→飞牛音乐的方向可用）。
NAS_IP = os.getenv("NAS_IP") or GATEWAY_IP or "127.0.0.1"

log = logging.getLogger("bridge")
# 运行日志落盘（logs/xiaomusic.log）：与 proxy 共用 fnlog，容器内共享 /repo/logs
try:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # /srv：复用 proxy/fnlog
    from proxy.fnlog import setup_logging as _fn_setup_logging, write_env_snapshot as _fn_env_snapshot

    _fn_setup_logging("", "xiaomusic")
    _fn_env_snapshot("container")
except Exception as _e:  # noqa: BLE001
    log.warning("文件日志初始化失败（仅 stdout）: %s", _e)

DEFAULT_CONFIG = {
    "nas_ip": NAS_IP,
    # 注意：容器内 127.0.0.1 是容器自身，飞牛音乐在 NAS 宿主网络，
    # 默认地址用容器网关（宿主 docker0）；音箱访问地址需用户在管理台确认为 NAS 局域网 IP
    "fnmusic_base_url": f"http://{NAS_IP}:5666",
    "fnmusic_username": "",
    "fnmusic_password": "",
    "playlist_name": "本地收藏",
    "playlist_seq_name": "本地收藏（顺序）",
    "playlist_keyword": "播放本地收藏歌曲",
    "sync_interval": 300,
    "transcode_mode": "auto",
    "wizard_done": False,
}


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


# 加载顺序：默认值打底 + 配置文件覆盖——新增默认键（如 playlist_seq_name）
# 对老安装必须自动生效，不能读不到键就 KeyError（2026-10-22 3.5.1 实测：
# load_json 读到文件就整份返回，新键缺席导致 /sync 500）
CFG = {**DEFAULT_CONFIG, **load_json(BRIDGE_CONFIG_FILE, {})}


# ---------------- 3.8.7：型号接口 / TTS 取流确认 / 断点续播 所需状态 ----------------
# /music 静态文件访问记录（path → 最近访问时间）。TTS 播报后「设备是否来取流」
# 只能靠它证明：L05B 等型号会先试探好几次，没等到取流就起计时会把播报在出声
# 前当成播完（trackferry #81）。
_MUSIC_ACCESS: dict = {}
# device_id → 强制播放接口（"music_api" / "url"）：TTS 换接口重试时临时写入，
# 在 patch_play_api 的 play_one_url 里消费一次即弹掉。
_FORCE_PLAY_API: dict = {}
_TTS_API_FILE = BRIDGE_DIR / "tts_api.json"
_TTS_API_MEMORY: dict = load_json(_TTS_API_FILE, {}) or {}


def _music_api_prefs() -> "tuple[frozenset, frozenset]":
    """用户双清单（显式启用/禁用），存在 bridge/config.json。"""
    return (norm_models(CFG.get("music_api_models_enabled")),
            norm_models(CFG.get("music_api_models_disabled")))


def _want_music_api(hardware: str, cfg=None) -> bool:
    enabled, disabled = _music_api_prefs()
    force_all = bool(getattr(cfg, "use_music_api", False)
                     or getattr(cfg, "continue_play", False))
    return want_music_api(hardware, enabled=enabled, disabled=disabled,
                          force_all=force_all)


class _MusicAccessStaticFiles(StaticFiles):
    """记录 /music 文件访问：TTS「设备是否来取流」的唯一证据。"""

    async def get_response(self, path, scope):
        try:
            key = str(path).replace("\\", "/")
            _MUSIC_ACCESS[key] = time.time()
            if len(_MUSIC_ACCESS) > 400:
                for k in sorted(_MUSIC_ACCESS, key=_MUSIC_ACCESS.get)[:200]:
                    _MUSIC_ACCESS.pop(k, None)
        except Exception:  # noqa: BLE001
            pass
        return await super().get_response(path, scope)


def _music_fetched(file_path: str, since: float) -> bool:
    """该文件在 since 之后是否被取过（按相对路径或文件名匹配）。"""
    try:
        rel = os.path.relpath(str(file_path), str(MUSIC_DIR)).replace("\\", "/")
    except Exception:  # noqa: BLE001
        rel = ""
    base = os.path.basename(str(file_path))
    for key, ts in list(_MUSIC_ACCESS.items()):
        if ts >= since and (key == rel or os.path.basename(key) == base):
            return True
    return False


def _tts_takeoff_wait() -> float:
    try:
        return max(0.3, min(10.0, float(os.getenv("FNMUSIC_TTS_TAKEOFF_WAIT", "2.5") or 2.5)))
    except ValueError:
        return 2.5


def _remember_tts_api(hardware: str, api: str) -> None:
    """记住某型号可用的播报接口（music_api / url），持久化到 bridge/tts_api.json。"""
    hw = norm_hw(hardware)
    if not hw or api not in ("music_api", "url"):
        return
    if _TTS_API_MEMORY.get(hw) == api:
        return
    _TTS_API_MEMORY[hw] = api
    with contextlib.suppress(Exception):
        save_json(_TTS_API_FILE, _TTS_API_MEMORY)
    log.info("[tts] 记住 %s 可用播报接口: %s", hw, api)


# 小米曲库 audio_id 缓存（X4B 等带屏设备屏幕显示的元数据来源，见 audio_id_resolver）
AUDIO_ID_CACHE = AudioIdCache(AUDIO_ID_CACHE_FILE)

# ---------------- 口令引擎 ----------------
# 注意：引擎构造内部会创建 aiohttp.ClientSession，必须在有事件循环的
# 异步上下文中执行，因此延迟到 FastAPI lifespan 里创建（uvicorn 保证
# lifespan 先于任何请求完成）。

XM = None   # 口令引擎实例（NativeCore）


def create_native():
    """创建口令引擎（复用 xiaomusic 的登录/设备/轮询/播放组件，自建编排与分发）。

    - 不挂载 xiaomusic 的 api 子应用（/xm/*），向导/歌单/取流全走桥接自身端点
    - 配置从 conf/setting.json 读取
    - web_music_proxy=False：音箱直连桥接 /play 取流，不经 xiaomusic 代理
    必须在有事件循环的异步上下文调用（AuthManager 内部建 aiohttp.ClientSession）。
    """
    global XM
    for d in (CONF_DIR, MUSIC_DIR, MUSIC_DIR / "tmp", MUSIC_DIR / "download",
              MUSIC_DIR / "cache", BRIDGE_DIR):
        d.mkdir(parents=True, exist_ok=True)

    from native.config import build_config
    from native.core import NativeCore

    settings = load_json(CONF_DIR / "setting.json", {})
    cfg = build_config(
        conf_dir=CONF_DIR,
        music_dir=MUSIC_DIR,
        nas_ip=CFG.get("nas_ip", NAS_IP),
        public_port=PUBLIC_PORT,
        settings=settings,
    )
    XM = NativeCore(cfg, log)
    XM.bridge = STATE  # 口令收藏：/play 记录当前播放 + favorites 快照判断
    # 每设备三级模式（3.8.7）：bridge/config.json 持久化，默认 takeover 兼容旧行为
    XM.device_modes = dict(CFG.get("device_modes") or {})
    XM.default_device_mode = str(CFG.get("default_device_mode") or "takeover")


app = FastAPI(title="小爱音箱·飞牛音乐")


# ---------------- 桥接核心状态 ----------------
class State:
    fn: FnMusicClient | None = None
    token: str | None = None
    favorites: list = []
    playlist_songs: int = 0
    last_sync_at: float = 0
    last_push_at: float = 0
    last_error: str = ""
    push_ok: bool = False


STATE = State()


def new_fn_client() -> FnMusicClient:
    return FnMusicClient(
        CFG["fnmusic_base_url"],
        CFG["fnmusic_username"],
        CFG["fnmusic_password"],
    )


# ---------------- 播放列表生成（乱序 + 同名去重） ----------------
def _play_entry_base() -> str:
    """歌单条目基地址（音箱拉流用）。

    web_music_proxy=False，条目 URL 原样发给音箱，必须用**对外可达**地址
    http://{nas_ip}:{public_port}——127.0.0.1:8005 是容器内环地址，音箱拿到
    只会连它自己（2026-10-19 实测播放无声）。
    """
    return f"http://{CFG.get('nas_ip', NAS_IP)}:{PUBLIC_PORT}"


def build_playlist(favorites: list) -> list:
    """歌单（两份同曲、顺序不同）：
    - 「本地收藏」：乱序——口令「播放收藏」随机听（历史行为）
    - 「本地收藏（顺序）」：按收藏进入的先后排列——口令「顺序播放本地歌曲」
      从第一首开始顺序听（2026-10-22 用户需求）
    保序歌单必须在乱序歌单之后：MusicLibrary 按 JSON 顺序入库，
    「播放收藏」空参数模糊匹配取第一个歌单，不能因此变成顺序版。
    """
    musics = []
    seen = set()
    for t in favorites:
        title = t.get("title") or "未知歌曲"
        artists = t.get("artists") or []
        artist = artists[0].get("name", "") if artists else ""
        album = (t.get("album") or {}).get("name", "")
        name = f"{artist} - {title}" if artist else title
        if name in seen:  # 同名不同专辑：加专辑名区分
            name = f"{name}（{album}）" if album else f"{name}（{t.get('guid', '')[:6]}）"
            if name in seen:
                continue
        seen.add(name)
        musics.append({
            "name": name,
            "url": f"{_play_entry_base()}/play?guid={t.get('guid', '')}",
        })
    shuffled = list(musics)
    random.shuffle(shuffled)
    return [
        {"name": CFG.get("playlist_name", "本地收藏"), "musics": shuffled},
        {"name": CFG.get("playlist_seq_name", "本地收藏（顺序）"), "musics": musics},
    ]


# ---------------- 飞牛音乐同步 ----------------
async def do_sync(force: bool = False) -> dict:
    """登录飞牛 → 拉收藏 → 生成歌单（乱序+保序两份）→ 推送 xiaomusic"""
    if not CFG["fnmusic_username"] or not CFG["fnmusic_password"]:
        return {"updated": False, "reason": "未配置飞牛账号"}

    STATE.fn = new_fn_client()
    try:
        await STATE.fn.login()
        STATE.token = STATE.fn.token
    except Exception as e:
        STATE.last_error = f"登录失败: {e}"
        log.warning("飞牛登录失败: %s", e)
        return {"updated": False, "error": str(e)}

    try:
        favorites = await STATE.fn.get_favorites()
    except Exception as e:
        STATE.last_error = f"获取收藏失败: {e}"
        log.warning("获取收藏失败: %s", e)
        return {"updated": False, "error": str(e)}

    changed = force or [t.get("guid") for t in favorites] != [
        t.get("guid") for t in STATE.favorites
    ]
    STATE.favorites = favorites
    STATE.last_sync_at = time.time()
    STATE.last_error = ""

    if changed:
        playlist = build_playlist(favorites)
        STATE.playlist_songs = len(playlist[0]["musics"]) if playlist else 0
        log.info("收藏列表变化，重建歌单（%d 首：乱序 + 保序两份）", STATE.playlist_songs)
        await push_playlist(playlist)
        _spawn_audio_id_resolve(playlist)
    return {"updated": changed, "favorites": len(favorites)}


async def push_playlist(playlist: list):
    """把歌单和口令配置推进引擎（xiaomusic 走 HTTP 内循环，native 走直接调用）"""
    # 口令变体全量推送（每次同步自愈，防止被默认值/旧值覆盖）；
    # 默认值单一来源：native/keywords.py（两个引擎共用）
    keywords_playlist = KEYWORDS_PLAYLIST_DEFAULT
    keywords_playlocal = KEYWORDS_PLAYLOCAL_DEFAULT
    user_key_word_dict = dict(USER_KEY_WORD_DICT_DEFAULT)
    music_list_url = f"{SELF_URL}/playlist.json"

    # 单一 native 引擎：歌单走 music_list_json（MusicLibrary 直接消费）+
    # 口令变体经 Config.update_config 重建；setting.json 落盘保持配置互通
    music_list_json = json.dumps(playlist, ensure_ascii=False)
    XM.push_config(
        music_list_json=music_list_json,
        keywords_playlist=keywords_playlist,
        keywords_playlocal=keywords_playlocal,
        user_key_word_dict=user_key_word_dict,
        music_list_url=music_list_url,
        playlist_seq_name=CFG.get("playlist_seq_name", ""),
    )
    _save_engine_setting({"music_list_json": music_list_json})
    STATE.last_push_at = time.time()
    STATE.push_ok = True
    log.info("已推送歌单与口令变体并通知引擎刷新")


async def sync_loop():
    """定时同步循环"""
    await asyncio.sleep(3)
    while True:
        try:
            if CFG.get("wizard_done"):
                await do_sync()
        except Exception as e:
            STATE.last_error = str(e)
            log.exception("同步循环异常")
        await asyncio.sleep(int(CFG.get("sync_interval", 300)))


@contextlib.asynccontextmanager
async def lifespan(_app):
    # bridge 日志（必须在 uvicorn 启动后挂 handler——uvicorn 的 logging config
    # 会 disable_existing_loggers，module-level 创建的 logger 会被禁用）
    _h = logging.StreamHandler(sys.stdout)
    _h.setFormatter(logging.Formatter("%(asctime)s [bridge] %(message)s"))
    log.addHandler(_h)
    log.setLevel(logging.INFO)
    # 1. 创建引擎实例（需要事件循环，lifespan 保证先于请求执行）
    create_native()
    log.info("引擎: native（复用 xiaomusic 登录/设备/轮询/播放组件，自建编排）")
    # 1.5 登录自愈护栏（3.8.7 自测）：必须在首次登录前装上——设备离线等非鉴权错误
    #     不能触发重登，更不能覆盖/清空 token（实测会把整个账号登出）
    patch_auth_recovery(log)
    # 2. 手动驱动登录+口令轮询（等效 xiaomusic 自身 lifespan 的行为）
    asyncio.create_task(XM.run_forever())
    # 3. 播放行为修正：口令重发时重新打乱歌单（见 patch_playlist_behavior）
    patch_playlist_behavior()
    # 3.5 点歌兜底：搜收藏 → 无则飞牛搜索并收藏 → 播放
    patch_play_search()
    # 3.6 轮询看门狗：登录失效时停止撞击小米接口（避免风控恶性循环）
    patch_poll_watchdog()
    # 3.7 audio_id 解析：带屏设备屏幕显示正确的歌曲信息（见 patch docstring）
    patch_audio_id_resolver()
    # 3.72 型号级播放接口（22 型号 + 双清单）+ K03 预停（3.8.7）
    patch_play_api()
    # 3.73 两轮 pause→stop 打断 + HD 非零回执回读（3.8.7）
    patch_device_interrupt()
    # 3.75 TTS 定时器：播报结束取消上游的"到点停止"，避免播报后把音乐停掉
    patch_tts_timer()
    # 3.8 轮询间隔守卫：登录态变化时把 pull_ask_sec 在 1s / 60s 之间切换
    asyncio.create_task(poll_guard_loop())
    # 3.82 下一曲定时器竞态修复：失引用旧定时器到期误触发换歌（频繁暂停/继续）
    patch_next_timer()
    # 3.9 本地音乐文件服务（/music/*）：
    #     xiaomusic 的 _get_file_url 会拼 http://{nas_ip}:{public_port}/music/...
    #     发给音箱——edge-tts 确认音在 music/tmp/ 下、点歌下载的本地歌曲在
    #     music/ 根下，都走这个 URL。桥接必须提供该路由，否则音箱拉不到音频，
    #     小爱会提示"播放服务遇到问题"。
    #     （v3.3.0 起潜伏的 bug：2026-10-18~19 日志里 26 次请求全部 404，
    #      xiaomusic/native 两引擎同病——引擎只负责拼 URL，路由在桥接侧）
    _app.mount("/music", _MusicAccessStaticFiles(directory=str(MUSIC_DIR)), name="music")
    # 4. 启动桥接同步循环
    asyncio.create_task(sync_loop())
    log.info("fnmusic-xiaomusic v2 启动完成，端口 %s", BRIDGE_PORT)
    yield
    # 关闭：取消 xiaomusic 后台任务
    with contextlib.suppress(Exception):
        await XM.cancel_all_tasks()


app.router.lifespan_context = lifespan


# ---------------- 口令轮询看门狗：登录失效时停止撞击小米接口 ----------------
def patch_poll_watchdog():
    """小米登录不可用时跳过对话记录拉取，并降频等待重新登录。

    背景（2026-10-19 实测）：登录失效后 poll_latest_ask 仍按 pull_ask_sec（1s）
    遍历每台设备请求对话记录。此时设备列表为空、hardware 取不到，每次必然 400
    （实测 10 分钟 6396 次请求），形成「失效 → 狂撞接口 → 风控加重 → 更难恢复」
    的恶性循环，同时刷满日志、浪费 NAS 资源。

    做法：包装 ConversationPoller.get_latest_ask_from_xiaoai——
      - auth_manager.mina_service 为空（登录未成功）→ 直接返回，一个请求都不发，
        并把 pull_ask_sec 抬到 60，让外层循环低频空转；
      - 登录可用 → pull_ask_sec 恢复 1s，正常拉取口令。
    重新扫码后 mina_service 会被赋值，最多 60 秒内自动恢复，无需重启进程。
    """
    if XM is None:
        return
    poller = getattr(XM, "conversation_poller", None)
    if poller is None:
        return
    original = poller.get_latest_ask_from_xiaoai
    state = {"degraded": None}   # None=未初始化，True=降频中，False=正常

    async def patched_get_latest_ask_from_xiaoai(session, device_id):
        healthy = bool(XM.auth_manager and XM.auth_manager.mina_service)
        if state["degraded"] != (not healthy):
            state["degraded"] = not healthy
            if healthy:
                XM.config.pull_ask_sec = 1
                log.info("[poll] 小米登录恢复，指令轮询回到 1s")
            else:
                XM.config.pull_ask_sec = 60
                log.warning(
                    "[poll] 小米登录不可用，暂停拉取对话记录"
                    "（不再请求小米接口，避免风控；每 60s 检查一次登录态）"
                )
        if not healthy:
            return None
        return await original(session, device_id)

    poller.get_latest_ask_from_xiaoai = patched_get_latest_ask_from_xiaoai
    log.info("[poll] 轮询看门狗已生效")


def poll_degraded() -> bool:
    """指令轮询是否因登录不可用而降频（health 与前端据此提示）"""
    if XM is None:
        return False
    am = getattr(XM, "auth_manager", None)
    return bool(am is not None and am.mina_service is None)


async def poll_guard_loop():
    """周期性核对轮询间隔，与登录态保持一致。

    为什么需要它：登录失败后 device_manager.device_id_did 会变空，
    poll_latest_ask 没有设备可遍历，get_latest_ask_from_xiaoai（看门狗包装的那层）
    根本不会被调用——此时 pull_ask_sec 会一直停在 1，health 观测不准。
    本任务每 10 秒核对一次：登录可用→1s，不可用→60s，变化时才打日志。
    与 patch_poll_watchdog 分工：它拦请求，这里维护间隔与可观测性。
    """
    while True:
        await asyncio.sleep(10)
        try:
            if XM is None:
                continue
            healthy = bool(XM.auth_manager and XM.auth_manager.mina_service)
            want = 1 if healthy else 60
            if getattr(XM.config, "pull_ask_sec", None) != want:
                XM.config.pull_ask_sec = want
                if healthy:
                    log.info("[poll] 小米登录恢复，轮询间隔回到 %ss", want)
                else:
                    log.warning("[poll] 小米登录不可用，轮询间隔降为 %ss（不请求小米接口）", want)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.debug("[poll] 轮询守护检查失败: %s", e)


# ---------------- 播放行为修正 ----------------
def patch_playlist_behavior():
    """修正口令播放行为：任意时刻发「播放本地收藏歌曲」都重新打乱并从头播放。

    xiaomusic 原版行为（device_player.play_music_list）：
      1. update_playlist(force_reshuffle=True) 洗牌时把当前歌"钉"在列表顶端；
      2. music_name 从 device.playlist2music 取"上次播放到的那首"；
      3. _play_internal 里 name 非空直接播那首 —— 暂停后重发口令会"继续"而非重开。
    这里包装 XiaoMusic.play_music_list（command_handler 通过 getattr(实例, 动作)
    动态调用，实例属性 patch 有效）：清空 playlist2music 和 cur_music，
    使 _play_internal 走 check_play_next→_play_next→get_next_music 分支，
    从洗牌后的新列表第一首开始播放。
    另：随机歌单播放前把设备切回随机模式——「顺序播放本地歌曲」会把设备切到
    整张循环模式（PLAY_TYPE_ALL，保序歌单不被洗牌），若不切回，之后的
    「播放收藏」在循环模式下直接取推送时 baked 的乱序、不再每次重洗，
    "重新打乱"的承诺就丢了。
    """
    if XM is None:
        return
    try:
        from xiaomusic.const import PLAY_TYPE_RND
    except ImportError:  # 无 xiaomusic 环境（本地测试）：上游常量值兜底
        PLAY_TYPE_RND = 2
    original = XM.play_music_list

    async def patched_play_music_list(did="", arg1="", **kwargs):
        try:
            list_name = (arg1 or "").split("|")[0].strip()
            dev = XM.device_manager.devices.get(did)
            if dev is not None:
                dev.device.playlist2music.clear()
                dev.device.cur_music = ""
                if getattr(dev.device, "play_type", None) != PLAY_TYPE_RND:
                    # 不播报模式切换（dotts=False）：口令播放歌单本就安静
                    await dev.set_play_type(PLAY_TYPE_RND, False)
                log.info("[playlist] 口令播放歌单，已重置播放位置（重新洗牌从头播）list=%r", list_name)
        except Exception as e:
            log.warning("[playlist] 重置播放位置失败: %s", e)
        return await original(did=did, arg1=arg1, **kwargs)

    XM.play_music_list = patched_play_music_list
    log.info("[playlist] 播放行为修正已生效")


# ---------------- 点歌兜底：搜索飞牛并自动收藏 ----------------
# 2026-11-23 用户反馈：点「陶喆的就是爱你」被播成张杰《这就是爱》。官方
# /search/track 是歌名+歌手+**歌词**全文匹配，歌词撞词的本地条目会排在前面；
# 旧实现只按「整串 vs 歌名」的 difflib 相似度排序（「就是爱你 / 这就是爱」
# 相似度正好 0.75），没有任何歌名校验就播了错歌。现改为歌名级确定性匹配：
# 只认歌名，本地优先、本地没有才走在线源。手机 App / 网页端搜索走官方接口，
# 不经过本文件，行为不变。

# 来源标签前缀：本地曲库里带音源标记的歌名（「[kuwo]就是爱你」），匹配前剥掉。
# 只认开头、ASCII 短标签，避免误伤歌名里本身带方括号的情况。
_SOURCE_TAG_RE = re.compile(r"^\s*[\[【]\s*[A-Za-z0-9_\-]{1,12}\s*[\]】]\s*")

# 标点剥离：「这,就是爱」这类官方歌名带标点，点歌口令通常不带（真机实测）
_PUNCT_RE = re.compile(r"[\s,，.。、·!！?？:：;；'\"“”‘’()（）\[\]【】<>《》\-–—_/\\|~]+")


def _norm_title(s: str) -> str:
    """歌名归一化：繁→简 / 全角→半角 / 去来源标签 / 去版本后缀 / 去标点 / 小写。"""
    return _PUNCT_RE.sub("", strip_tags(_SOURCE_TAG_RE.sub("", normalize_text(s or ""))))


def _track_artists(t: dict) -> list[str]:
    return [
        (a.get("name") or "").strip()
        for a in (t.get("artists") or [])
        if (a.get("name") or "").strip()
    ]


def _track_full_name(t: dict) -> str:
    """搜索条目的完整名（「歌手 - 歌名」），与歌单条目格式一致。"""
    artists = " / ".join(_track_artists(t))
    title = (t.get("title") or "").strip()
    return f"{artists} - {title}" if artists else title


def _title_hit(query: str, title: str) -> bool:
    """判定候选歌名是否真的对应点歌口令（确定性规则，不做模糊相似度）。

    口令通常是「歌手 + 歌名」（「陶喆的就是爱你」「周杰伦的晴天」）：
      - 歌名 == 口令                              → 命中
      - 歌名是口令子串（去掉歌手前缀即得歌名）    → 命中
      - 口令是歌名子串且相差不超 6 字（Live/伴奏等）→ 命中
    反例：「就是爱你」与「这就是爱」互不为子串 → 不命中（不再因歌词误播）。
    单字歌名（如《爱》）只接受完全相等，避免「爱」撞进任何长口令。
    """
    q, t = _norm_title(query), _norm_title(title)
    if not q or not t:
        return False
    if q == t:
        return True
    if len(t) == 1:
        return False
    if t in q:
        return True
    if q in t and len(t) - len(q) <= 6:
        return True
    return False


def _artist_in_query(query: str, t: dict) -> bool:
    """候选歌手是否出现在口令里（「陶喆的就是爱你」含「陶喆」）。仅用于排序加权。"""
    q = normalize_text(query).replace(" ", "")
    if not q:
        return False
    for name in _track_artists(t):
        n = normalize_text(name).replace(" ", "")
        if n and n in q:
            return True
    return False


# 次选版本标记：同歌名的现场/伴奏/纯音乐/DJ 版排在录音室版之后（只影响排序）
_LOW_PRIORITY_VERSION_RE = re.compile(
    r"(live|伴奏|纯音乐|karaoke|ktv|dj|剧场|remix|cover|翻唱)", re.I
)


def _version_rank(title: str) -> int:
    """0=常规版本，1=现场/伴奏等次选版本。"""
    return 1 if _LOW_PRIORITY_VERSION_RE.search(title or "") else 0


def _match_favorite(name: str):
    """在收藏里按**歌名**匹配口令，返回可精确播放的完整名（歌手 - 歌名）。

    只认歌名（用户要求：小爱点歌只匹配歌曲名，不因歌词/歌手误命中）。多个
    候选时取「歌名完全相等 → 歌名更长（更具体）」的那一首——旧实现返回第一个
    宽松命中，收藏里《晴天娃娃》会抢在《晴天》前面。未命中返回 None。
    """
    n = _norm_title(name)
    if not n:
        return None
    best = None  # (score, full)
    for t in STATE.favorites:
        title = (t.get("title") or "").strip()
        if not _title_hit(name, title):
            continue
        score = (0 if _norm_title(title) == n else 1, -len(_norm_title(title)))
        if best is None or score < best[0]:
            best = (score, _track_full_name(t))
    return best[1] if best else None


def _artist_favorite_pick(name: str):
    """口令恰好是某位歌手名 → 随机播该歌手一首收藏（歌名匹配失败时的唯一例外）。

    「播放陶喆」这类没有歌名的口令保留原有便利；歌名匹配命中优先，这里只做
    兜底。必须是歌手名完全相等，不做包含匹配，避免又变成模糊点歌。
    """
    n = normalize_text(name or "").replace(" ", "")
    if not n:
        return None
    pool = [
        t for t in STATE.favorites
        if any(normalize_text(a).replace(" ", "") == n for a in _track_artists(t))
    ]
    if not pool:
        return None
    full = _track_full_name(random.choice(pool))
    log.info("[play] 「%s」是收藏里的歌手名，随机选播该歌手一曲：%s", name, full)
    return full


async def _resolve_song(name: str):
    """解析点歌请求，返回 (mode, arg)：
    - ("ready", 精确歌名)：收藏/本地曲库命中（本地曲库只注入内存播放列表，
      绝不写入飞牛收藏——点歌≠收藏）
    - ("downloaded", 歌名)：在线歌已下载到本地音乐目录（不进收藏）
    - (None, None)：找不到
    """
    global STATE
    if STATE.fn is None:
        STATE.fn = new_fn_client()
    fn = STATE.fn
    try:
        await fn.login()
        STATE.token = fn.token
    except Exception as e:
        log.warning("[play] 飞牛登录失败: %s", e)
        return None, None

    def _is_online(t):
        return str(t.get("guid") or "").startswith("online:")

    keywords = [name]
    if "的" in name:
        keywords.append(name.replace("的", " "))  # 「周杰伦的晴天」→「周杰伦 晴天」

    online_track = None
    for kw in keywords:
        try:
            # 窗口给到 50：正主可能被歌词撞词的条目挤到 20 条之外
            tracks = await fn.search_track(kw, page_size=50)
        except Exception as e:
            log.warning("[play] 搜索 %r 失败: %s", kw, e)
            continue
        if not tracks:
            continue
        # 只保留**歌名真正对应**的结果：官方搜索是歌名+歌手+歌词全文匹配，
        # 歌词撞词的条目（点「就是爱你」返回《这就是爱》）必须在这里剔除，
        # 否则后面无论怎么排序都会播出错歌（2026-11-23 用户反馈的根因）。
        hits = [t for t in tracks if _title_hit(name, t.get("title") or "")]
        if not hits:
            log.info(
                "[play] 搜索 %r 返回 %d 条，歌名均不匹配「%s」，跳过",
                kw, len(tracks), name,
            )
            continue
        # 本地优先 → 歌名完全相等 → 歌手一致 → 录音室版优先于 Live/伴奏
        #（后三项只排序，不是命中条件）
        hits.sort(key=lambda t: (
            1 if _is_online(t) else 0,
            0 if _norm_title(t.get("title") or "") == _norm_title(name) else 1,
            0 if _artist_in_query(name, t) else 1,
            _version_rank(t.get("title") or ""),
        ))
        # 本地曲库命中：注入内存播放列表直接播，绝不写入飞牛收藏
        # （点歌≠收藏；旧实现 add_favorite 会污染用户收藏）
        for t in hits:
            if _is_online(t):
                continue
            guid = t.get("guid") or ""
            if not guid:
                continue
            full = _inject_to_playlist(_track_full_name(t), guid)
            if not full:
                continue
            log.info("[play] 本地曲库命中「%s」，已注入播放列表（不入收藏）", full)
            return "ready", full
        # 本地没有，记住歌名匹配的在线结果，继续下一变体（也可能变体有本地结果）
        if online_track is None:
            online_track = next((t for t in hits if _is_online(t)), None)

    # 本地曲库没有 → 在线歌：经 proxy /track/stream 下载到本地音乐目录（不进收藏）
    if online_track is not None:
        ok = await _download_online_track(online_track)
        if ok:
            # 播的是下载后的本地 mp3（不经 /play），记录在线 guid 供「收藏这首歌」
            # 走代理红心链路：整轨无损落库 + 转官方收藏（音质门槛自动生效）
            if XM is not None:
                XM.last_played_guid = online_track.get("guid") or ""
                XM.last_played_title = (online_track.get("title") or "").strip()
                XM.last_played_at = time.time()
            return "downloaded", _track_full_name(online_track)
    log.info("[play] 搜索「%s」无可用结果", name)
    return None, None


def _inject_to_playlist(name: str, guid: str) -> str:
    """把点歌曲目注入内存播放列表（不写 setting.json、不改飞牛收藏）。

    xiaomusic 的播放要求歌名在 music_library.all_music / music_list 里。
    历史做法是 add_favorite 后强制同步——会污染用户收藏（用户反馈：点歌
    ≠收藏）。这里直接改内存结构：当下可点播、下一首可接续（update_playlist
    从 music_list 取歌）；下次歌单重建（收藏变化/刷新列表/点歌下载）自动
    清掉，不落盘、不进收藏。返回规范化歌名（失败返回空串）。

    注入后 is_web_music(name) 为真（all_music[name] 是 http URL），
    播放/时长/取流走与收藏条目完全相同的代码路径。
    """
    lib = getattr(XM, "music_library", None)
    name = (name or "").strip()
    if lib is None or not name:
        return ""
    url = f"{_play_entry_base()}/play?guid={guid}"
    lib.all_music[name] = url
    index = getattr(lib, "_extra_index_search", None)
    if isinstance(index, dict):
        index[url] = name
    list_name = CFG.get("playlist_name", "本地收藏")
    bucket = lib.music_list.setdefault(list_name, [])
    if name not in bucket:
        bucket.append(name)
    return name


def _safe_filename(name: str) -> str:
    import re as _re
    return _re.sub(r'[\\/:*?"<>|]', "_", name).strip() or "unknown"


async def _download_online_track(track: dict) -> bool:
    """把在线歌曲经 proxy 流下载转码为 mp3，存入 xiaomusic 本地音乐目录"""
    guid = track.get("guid") or ""
    title = (track.get("title") or "").strip()
    artists = " / ".join(
        (a.get("name") or "").strip() for a in (track.get("artists") or []) if a.get("name")
    )
    out_path = MUSIC_DIR / (_safe_filename(f"{artists} - {title}") + ".mp3")
    if out_path.exists() and out_path.stat().st_size > 100000:
        log.info("[play] 「%s」已在本地音乐库", out_path.name)
        return True
    log.info("[play] 在线歌曲「%s」开始下载...", title)
    try:
        fn = STATE.fn
        resp = await fn.open_stream(guid)
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-loglevel", "error", "-i", "pipe:0",
            "-c:a", "libmp3lame", "-b:a", "192k", str(out_path),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(180):
                async for chunk in resp.aiter_bytes(65536):
                    proc.stdin.write(chunk)
                    await proc.stdin.drain()
        finally:
            await resp.aclose()
            try:
                await proc.stdin.drain()
                proc.stdin.close()
            except Exception:
                pass
            await proc.wait()
        if proc.returncode != 0 or not out_path.exists() or out_path.stat().st_size < 100000:
            log.warning("[play] 下载「%s」失败（rc=%s）", title, proc.returncode)
            out_path.unlink(missing_ok=True)
            return False
        log.info("[play] 下载完成：%s（%.1fMB），刷新本地列表", out_path.name,
                 out_path.stat().st_size / 1048576)
    except Exception as e:
        log.warning("[play] 下载「%s」异常: %s", title, e)
        out_path.unlink(missing_ok=True)
        return False
    # 通知引擎重新扫描本地音乐目录
    try:
        await XM.refresh_music_list()
    except Exception as e:
        log.warning("[play] refreshlist 失败: %s", e)
    return True


def _spawn_auto_playlist_guard(did: str, cmd_snapshot: str):
    """点播的歌自然播完且无新指令时，自动接播收藏随机歌单"""

    def _last_cmd() -> str:
        return getattr(XM, "last_cmd", "")

    async def guard():
        try:
            dev = XM.device_manager.devices.get(did)
            if dev is None:
                return
            started = False
            for _ in range(240):  # 最多监控 20 分钟
                await asyncio.sleep(5)
                if _last_cmd() != cmd_snapshot:
                    return  # 用户发出了新指令，不干预
                if dev.is_playing:
                    started = True
                elif started:
                    break  # 自然播完
            else:
                return
            if _last_cmd() != cmd_snapshot:
                return
            log.info("[play] 点播结束且无新指令，接播收藏随机歌单")
            await XM.play_music_list(did=did, arg1=CFG.get("playlist_name", "本地收藏"))
        except Exception as e:
            log.warning("[play] 自动接歌单异常: %s", e)
    asyncio.create_task(guard())


def patch_play_search():
    """点歌口令：先搜收藏，没有则调飞牛搜索（本地曲库注入播放列表 / 在线歌下载），
    再播放——点歌绝不写入飞牛收藏。

    「播放晴天」经 user_key_word_dict 匹配到 play 动作（arg1=晴天）。
    这里包装 XM.play：先在收藏里**按歌名**匹配（命中则用完整歌名精确播放），
    口令恰好是歌手名时随机播该歌手一首收藏，仍未命中调 fnmusicext 搜索：
      - 本地曲库歌名命中 → 注入内存播放列表直接播（v3.3.5 起，旧版会 add_favorite）
      - 本地没有 → 在线源同名歌下载到本地音乐目录后播（不入收藏）
      - 歌名都对不上 → TTS「没有找到」，宁可不播也不播错歌
    """
    if XM is None:
        return
    original_play = XM.play

    async def patched_play(did="", arg1="", **kwargs):
        name = (arg1 or "").strip()
        if name and is_lyric_query(name):
            # 「播放搜歌词 某人」这类：dispatch 已拦下纯前缀口令，这里兜住
            # 被「播放」抢走的情况——绝不把歌词口令送进搜索链路
            log.info("[play] 搜歌词口令：音箱端不支持，提示后返回. arg=%r", name)
            try:
                await XM.do_tts(did, "小爱音箱不支持按歌词搜歌，请直接说歌名")
            except Exception as e:  # noqa: BLE001
                log.warning("[play] TTS 失败: %s", e)
            return
        if name:
            cmd_snapshot = getattr(XM, "last_cmd", "")
            exact = _match_favorite(name)
            if exact is None:
                # 歌名匹配失败时的唯一例外：口令恰好是收藏里的歌手名
                exact = _artist_favorite_pick(name)
            if exact is None:
                log.info("[play] 收藏中没有「%s」，解析本地曲库/在线下载", name)
                mode, exact = await _resolve_song(name)
                if mode is None:
                    try:
                        dev = XM.device_manager.devices.get(did)
                        if dev is not None:
                            await dev.do_tts(f"没有找到{name}")
                    except Exception as e:
                        log.warning("[play] TTS 失败: %s", e)
                    return
                if exact != name:
                    arg1 = exact  # 用精确歌名确保 xiaomusic 命中
            elif exact != name:
                arg1 = exact
            _spawn_auto_playlist_guard(did, cmd_snapshot)
        return await original_play(did=did, arg1=arg1, **kwargs)

    XM.play = patched_play
    log.info("[play] 点歌搜索兜底已生效")


# ---------------- audio_id 解析：带屏设备屏幕显示正确的歌曲信息 ----------------
def _spawn_audio_id_resolve(playlist: list):
    """歌单重建后后台预解析条目的 audio_id（不等结果，播放时缓存即生效）。

    只解析未缓存的（增量）；登录不可用则跳过，等下次同步补。
    """
    names = []
    for group in playlist or []:
        for m in (group.get("musics") or []):
            n = (m.get("name") or "").strip()
            if n:
                names.append(n)
    # 两份歌单（乱序/保序）曲目相同：去重后再解析，避免预解析数量翻倍
    names = list(dict.fromkeys(names))
    if not names:
        return

    async def _task():
        mina = None
        if XM is not None and XM.auth_manager is not None:
            mina = XM.auth_manager.mina_service
        if mina is None:
            log.info("[audio_id] 小米未登录，跳过预解析（播放时按需解析）")
            return
        log.info("[audio_id] 开始预解析（%d 首待查）", len(names))
        try:
            stats = await resolve_audio_ids(mina, names, AUDIO_ID_CACHE)
            pruned = AUDIO_ID_CACHE.prune(names)
            AUDIO_ID_CACHE.save()
            log.info("[audio_id] 预解析完成 %s（清理过期缓存 %d 条）", stats, pruned)
        except Exception as e:
            log.warning("[audio_id] 预解析任务异常: %s", e)

    asyncio.create_task(_task())


def patch_next_timer():
    """修上游下一曲定时器的"失引用"竞态（频繁暂停/继续导致换歌的根因）。

    2026-11-28 实测：上游 set_next_music_timeout 的 _do_next 到期时读
    self._next_timer 当"当前定时器"——被后续 set/cancel 覆盖失去引用的旧
    task 到期时，会把新 timer 误当成自己的：cancel 掉它再强行 _play_next。
    管理台「继续」会重建定时器（set 里 await cancel 有让出窗口），与上游
    口令播放/poller 的 set 并发交错后必然出现失引用旧 task，到期即换歌。

    修复：task 闭包持有自身引用，到期校验 self._next_timer is 自身 才执行；
    被替代的旧 task 静默退出。语义与上游一致（最新 set 生效、单曲模式到点
    停止）。
    """
    try:
        from xiaomusic.const import PLAY_TYPE_SIN
        from xiaomusic.device_player import XiaoMusicDevice
    except ImportError:
        log.info("[timer] 无 xiaomusic 环境，跳过下一曲定时器补丁")
        return

    async def patched_set(self, sec):
        await self.cancel_next_timer()

        async def _do_next():
            await asyncio.sleep(max(1.0, float(sec)))
            this_task = asyncio.current_task()
            if self._next_timer is not this_task:
                self.log.info("[timer] 下一曲定时器已被替代，静默退出 did: %s", self.did)
                return
            self._next_timer = None
            try:
                if self.device.play_type == PLAY_TYPE_SIN:
                    self.log.info(f"单曲播放不继续播放下一首 did: {self.did}")
                    await self.stop(arg1="notts")
                else:
                    await self._play_next()
            except Exception as e:  # noqa: BLE001
                self.log.error(f"[timer] _do_next 异常: {e}")

        self._next_timer = asyncio.create_task(_do_next())
        self.log.info(f"{sec} 秒后将会播放下一首歌曲 did: {self.did}")

    XiaoMusicDevice.set_next_music_timeout = patched_set
    log.info("[timer] 下一曲定时器失引用校验已生效")


def patch_audio_id_resolver():
    """包装上游 XiaoMusicDevice._get_audio_id，修掉带屏设备"屏幕显示错歌"。

    原理（2026-10-20 源码级定位）：X4B 等 NEED_USE_PLAY_MUSIC_API 设备走
    mina ubus player_play_music，屏幕歌名/歌手/封面/歌词全由 audio_id 的
    曲库记录决定（播放内容则是桥接 URL，两者无绑定）。上游 _get_audio_id
    按「歌名-歌手」拆名，而桥接歌单名是「歌手 - 歌名」（artist 在前），
    拆分后与曲库歌名永远不相等 → 掉 songList[0] 兜底：蒙对显示正确，
    蒙错屏幕显示另一首歌（用户反馈"偶尔显示错误"的根因）。

    本包装：仅对真正走 play_music 路径的设备（名单内或 use_music_api/
    continue_play）生效，行为 = 缓存优先 → 规范化多候选搜索 → 仍不中则
    上游原逻辑兜底；解析结果写缓存（负缓存防反复打接口）。
    """
    if XM is None:
        return
    try:
        from xiaomusic.device_player import XiaoMusicDevice
    except ImportError:
        log.info("[audio_id] 无 xiaomusic 环境，跳过 audio_id 解析包装")
        return
    original = XiaoMusicDevice._get_audio_id

    async def patched(self, name):
        cfg = self.config
        fixed = str(getattr(cfg, "use_music_audio_id", None) or DEFAULT_AUDIO_ID)
        name = (name or "").strip()
        if not name:
            return fixed
        hardware = getattr(self, "hardware", "") or ""
        # 3.8.7：与 play_one_url 同一套判定（22 型号默认表 + 用户双清单）
        if not _want_music_api(hardware, cfg):
            # 非 play_music 路径的设备屏幕不显示卡片，照搬上游：用配置值
            return fixed
        # 1. 缓存优先（"" = 负缓存：查过曲库没有）
        cached = AUDIO_ID_CACHE.get(name)
        if cached is not None:
            return cached or fixed
        # 2. 规范化多候选搜索
        audio_id = ""
        try:
            mina = getattr(self.auth_manager, "mina_service", None)
            if mina is not None:
                audio_id = await search_audio_id(mina, name)
        except Exception as e:
            log.warning("[audio_id] 解析 %r 失败，回退上游逻辑: %s", name, e)
        # 3. 仍不中：保留上游宽松兜底语义（异常时也不阻断播放）
        if not audio_id:
            try:
                audio_id = await original(self, name)
            except Exception as e:
                log.debug("[audio_id] 上游兜底失败: %s", e)
                audio_id = ""
        audio_id = str(audio_id or "")
        AUDIO_ID_CACHE.set(name, audio_id)
        AUDIO_ID_CACHE.save()
        log.info("[audio_id] 解析 %r -> %s", name, audio_id or "默认占位")
        return audio_id or fixed

    XiaoMusicDevice._get_audio_id = patched
    log.info("[audio_id] 屏幕音频ID解析已生效（缓存 %s）", AUDIO_ID_CACHE.stats())


def patch_play_api():
    """型号级播放接口 + K03 预停（3.8.7）。

    - 接口判定：显式禁用 > 显式启用 > 全局 use_music_api/continue_play >
      22 型号默认表（native.speaker）。部分 Pro/Sound 固件只认
      player_play_music，走直链就是「日志 Playing 但无声」（songloft #164）。
    - K03（儿童版）直收 REPLACE_ALL 只停旧播不拉新流：走 Music API 前先
      pause→stop 预停；顺序放在 _get_audio_id（曲目/歌词查询）之后、推流之前。
    """
    try:
        from xiaomusic.device_player import XiaoMusicDevice
    except ImportError:
        log.info("[play-api] 无 xiaomusic 环境，跳过型号接口包装")
        return

    async def patched(self, device_id, url, name):
        cfg = getattr(self, "config", None)
        hw = norm_hw(getattr(self, "hardware", ""))
        enabled, disabled = _music_api_prefs()
        forced = _FORCE_PLAY_API.pop(device_id, None)
        if forced:
            use_api = (forced == "music_api") and hw not in disabled
        else:
            use_api = want_music_api(
                hw, enabled=enabled, disabled=disabled,
                force_all=bool(getattr(cfg, "use_music_api", False)
                               or getattr(cfg, "continue_play", False)))
        continue_play = bool(getattr(cfg, "continue_play", False)) and hw not in disabled
        try:
            audio_id = await self._get_audio_id(name)
            mina = self.auth_manager.mina_service
            if use_api and needs_pre_stop(hw):
                # K03：等 _get_audio_id 查询结束后再预停（songloft #164）
                for fn_name in ("player_pause", "player_stop"):
                    try:
                        await getattr(mina, fn_name)(device_id)
                    except Exception as e:  # noqa: BLE001
                        log.debug("[play-api] K03 预停 %s 失败: %s", fn_name, e)
            if continue_play and use_api:
                ret = await mina.play_by_music_url(device_id, url, _type=1, audio_id=audio_id)
            elif use_api:
                ret = await mina.play_by_music_url(device_id, url, audio_id=audio_id)
            else:
                ret = await mina.play_by_url(device_id, url)
            log.info("[play-api] %s hw=%s api=%s", name or "(tts)", hw or "?",
                     "music" if use_api else "url")
            return ret
        except Exception as e:  # noqa: BLE001
            log.exception("[play-api] play_one_url 异常: %s", e)
            return None

    XiaoMusicDevice.play_one_url = patched
    log.info("[play-api] 型号级播放接口已生效（%d 个默认型号 + 用户双清单）",
             len(DEFAULT_MUSIC_API_MODELS))


def patch_device_interrupt():
    """两轮 pause→stop 打断（3.8.7，songloft interrupt-answer 的移植）。

    上游 force_stop_xiaoai 只做一轮 pause + 条件 stop：L05b 被打断回答后还会
    继续说/播故事；HD 型 stop 回执非零但实际已停。改为两轮（间隔 600ms），
    非零回执回读两次新状态（0/2/3）确认。FNMUSIC_INTERRUPT_ROUNDS=1 可退回单轮。
    """
    try:
        from xiaomusic.device_player import XiaoMusicDevice
    except ImportError:
        log.info("[interrupt] 无 xiaomusic 环境，跳过打断包装")
        return
    from native.interrupt import interrupt_speaker

    def _rounds() -> int:
        try:
            return max(1, min(4, int(os.getenv("FNMUSIC_INTERRUPT_ROUNDS", "2") or 2)))
        except ValueError:
            return 2

    async def patched(self, device_id):
        mina = getattr(getattr(self, "auth_manager", None), "mina_service", None)
        if mina is None:
            return None
        try:
            res = await interrupt_speaker(
                pause=lambda: mina.player_pause(device_id),
                stop=lambda: mina.player_stop(device_id),
                get_status=lambda: mina.player_get_status(device_id),
                rounds=_rounds(),
            )
            log.info("[interrupt] 完成 ok=%s rounds=%s/%s device=%s",
                     res["ok"], res["rounds_done"], res["rounds_total"], device_id)
            return res
        except Exception as e:  # noqa: BLE001
            log.debug("[interrupt] 打断异常: %s", e)
            return None

    XiaoMusicDevice.force_stop_xiaoai = patched
    log.info("[interrupt] 两轮 pause→stop 打断已生效（rounds=%s）", _rounds())


def patch_tts_timer():
    """TTS 优先走设备**原生语音通道**：不打断音乐、播完自然续播且不丢进度。

    2026-11-23 实测 edge-tts 路径的三个坑（都是 `play_by_music_url`
    → `REPLACE_ALL` 替换了媒体队列导致的）：
      - 上游 TTS 定时器到点 stop → 播报后音乐被暂停；
      - 取消定时器 → 设备把 TTS mp3 当单曲循环，同一句无限重复；
      - 拦截 stop 改成重播原曲 → 能放，但从头开始（进度丢失）。
    原生 TTS（miio 自定义命令 / mina text_to_speech）是设备"说话"通道，
    不占播放队列，音乐继续、进度保持。

    策略：优先原生；原生失败（无 mina 服务 / 硬件不支持）回退 edge-tts，
    回退路径保留 stop("notts") 拦截，至少把音乐接回来。
    """
    try:
        from miservice import miio_command
        from xiaomusic.const import TTS_COMMAND
        from xiaomusic.device_player import XiaoMusicDevice
    except ImportError:
        log.info("[tts] 无 xiaomusic 环境，跳过 TTS 包装")
        return

    original_tts = XiaoMusicDevice.text_to_speech
    original_edge = getattr(XiaoMusicDevice, "_text_to_speech_edge_tts", None)
    original_stop = XiaoMusicDevice.stop

    # 家庭屏 mini 上报型号是 X4B，miio 命令族与 ASX4B 相同（TTS_COMMAND 里只有 ASX4B）
    _TTS_ALIAS = {"X4B": "ASX4B"}

    async def _native_tts(dev, value: str) -> bool:
        """原生播报，成功返回 True（不占用播放队列）。

        只走 **miio 自定义命令**（L05B/LX06 等实测可靠）。不再尝试 mina
        `text_to_speech`：2026-11-23 实测家庭屏 mini 返回 code=0 但设备
        完全无声（该固件 mina 是空壳，与项目里 get_ask_by_mina=False 的
        结论一致）。没有可用命令就返回 False，交给 edge-tts 回退——宁可
        打断音乐，也不能没声音。
        """
        # 应急开关：置 FNMUSIC_NATIVE_TTS=0 全部退回 edge-tts
        if os.getenv("FNMUSIC_NATIVE_TTS", "1") == "0":
            return False
        try:
            hardware = getattr(dev, "hardware", "") or ""
            cmd = TTS_COMMAND.get(hardware) or TTS_COMMAND.get(_TTS_ALIAS.get(hardware, ""))
            if not cmd:
                return False
            await miio_command(
                dev.auth_manager.miio_service, dev.did,
                f"{cmd} {value.replace(' ', ',')}",
            )
            dev.log.info("[tts] 原生 miio 播报（不打断音乐）: %s", value)
            return True
        except Exception as e:  # noqa: BLE001
            dev.log.warning("[tts] 原生播报失败，回退 edge-tts: %s", e)
            return False

    async def patched_text_to_speech(self, value):
        if not value:
            return
        if await _native_tts(self, value):
            return
        return await original_tts(self, value)

    async def _wait_takeoff(mp3_path: str, since: float, timeout: float) -> bool:
        """等 /music 文件被设备真正取流（L05B 会先试探多次，取流才是出声证据）。"""
        deadline = time.time() + max(0.1, float(timeout))
        while time.time() < deadline:
            if _music_fetched(mp3_path, since):
                return True
            await asyncio.sleep(0.15)
        return _music_fetched(mp3_path, since)

    async def _push_tts(self, url: str, api: str):
        device_id = getattr(self, "device_id", None)
        if device_id is None:
            return await self.group_player_play(url)
        _FORCE_PLAY_API[device_id] = api
        try:
            return await self.group_player_play(url)
        finally:
            _FORCE_PLAY_API.pop(device_id, None)

    async def patched_edge_tts(self, value):
        """edge-tts 回退播报（3.8.7）：先确认真被取流，再起播报计时。

        上游直接「推流 → 立刻 duration+2 定时 → stop」：L05B 这类音箱放之前
        会先试探几次，播报常在出声前就被当成播完停掉（trackferry #81）。
        现在：推流后等 /music 文件被访问（取流证据）→ 没来取就换接口
        （music_api ↔ url）重推一次并记住该型号可用组合 → 再把计时起算。
        """
        try:
            from xiaomusic.utils.music_utils import get_local_music_duration
            from xiaomusic.utils.network_utils import text_to_mp3
        except ImportError:
            return await original_edge(self, value)
        try:
            if getattr(self, "_tts_timer", None):
                self._tts_timer.cancel()
                self._tts_timer = None
            # 记录 TTS 前的播放状态，定时器到点时据此恢复原曲（patched_stop）
            try:
                playing = bool(getattr(self, "is_playing", False))
                self._tts_resume_music = self.get_cur_music() if playing else ""
            except Exception:  # noqa: BLE001
                self._tts_resume_music = ""
            mp3_path = await text_to_mp3(
                text=value, save_dir=self.config.temp_dir,
                voice=self.config.edge_tts_voice,
            )
            url = self.xiaomusic.music_library._get_file_url(mp3_path)
            hw = norm_hw(getattr(self, "hardware", ""))
            first, second = tts_api_candidates(_TTS_API_MEMORY.get(hw))
            wait_s = _tts_takeoff_wait()
            sent_at = time.time()
            await _push_tts(self, url, first)
            got = await _wait_takeoff(mp3_path, sent_at, wait_s)
            if not got:
                log.info("[tts] 播报未被取流（%s），换接口重试：%s → %s",
                         hw or "?", first, second)
                sent_at = time.time()
                await _push_tts(self, url, second)
                got = await _wait_takeoff(mp3_path, sent_at, wait_s)
                if got:
                    _remember_tts_api(hw, second)
            elif _TTS_API_MEMORY.get(hw) != first:
                _remember_tts_api(hw, first)
            if not got:
                log.warning("[tts] 两种接口都未看到取流（%s），仍按原时长计时", hw or "?")
            duration = await get_local_music_duration(mp3_path, self.config)
            if duration <= 0:
                return
            log.info("[tts] edge-tts 播报已起计时 %.1fs（取流=%s）", duration, got)

            async def _tts_timeout():
                await asyncio.sleep(duration + 2)
                try:
                    if self._tts_timer is asyncio.current_task():
                        self._tts_timer = None
                    await self.stop(arg1="notts")
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    log.error("[tts] 播报定时器异常: %s", e)

            self._tts_timer = asyncio.create_task(_tts_timeout())
        except Exception as e:  # noqa: BLE001
            log.exception("[tts] edge-tts 播报失败: %s", e)

    async def patched_stop(self, arg1=""):
        resume = getattr(self, "_tts_resume_music", "") if arg1 == "notts" else ""
        if resume:
            self._tts_resume_music = ""
            try:
                self.log.info("[tts] 回退路径：播报结束，恢复播放《%s》", resume)
                return await self._play(resume)
            except Exception as e:  # noqa: BLE001
                self.log.warning("[tts] 恢复播放失败，回退停止: %s", e)
        return await original_stop(self, arg1=arg1)

    XiaoMusicDevice.text_to_speech = patched_text_to_speech
    if original_edge is not None:
        XiaoMusicDevice._text_to_speech_edge_tts = patched_edge_tts
    XiaoMusicDevice.stop = patched_stop
    log.info("[tts] 原生播报优先已生效（不打断音乐；edge-tts 回退带恢复）")


# ---------------- 当前播放（管理台「小爱音箱」页展示） ----------------
# 歌单条目 URL 形如 /play?guid=<guid>；在线源 guid 为 online:<源>:<id>，
# 走自定义音源（lx）时多一层平台段 online:lx:<平台>:<id>（kw/kg/tx/wy/mg）。
# 非 online: 前缀一律视为本地曲库（飞牛音乐里的收藏/曲库歌）。
ONLINE_SOURCE_LABELS = {
    "kuwo": "酷我", "kw": "酷我",
    "kugou": "酷狗", "kg": "酷狗",
    "migu": "咪咕", "mg": "咪咕",
    "qq": "QQ音乐", "tx": "QQ音乐",
    "netease": "网易云音乐", "wy": "网易云音乐",
    "bilibili": "哔哩哔哩", "bili": "哔哩哔哩",
    "joox": "JOOX", "youtube": "YouTube", "yt": "YouTube",
}
LOCAL_SOURCE_KEY = "local"
LOCAL_SOURCE_LABEL = "本地曲库"


def _source_label(key: str) -> str:
    """在线源键 → 展示名（未知源回退成大写键名，绝不吞掉信息）。"""
    key = (key or "").strip()
    if not key:
        return "在线音源"
    return ONLINE_SOURCE_LABELS.get(key.lower(), key.upper())


def _guid_source(guid: str):
    """guid → (来源键, 展示名)。返回给管理台做「本地歌曲 / 哪个在线源」标注。"""
    guid = (guid or "").strip()
    if not guid.startswith("online:"):
        return LOCAL_SOURCE_KEY, LOCAL_SOURCE_LABEL
    parts = guid.split(":")
    if len(parts) >= 4 and parts[1] == "lx":
        return parts[2].lower(), f"在线 · {_source_label(parts[2])}"
    if len(parts) >= 3:
        return parts[1].lower(), f"在线 · {_source_label(parts[1])}"
    return "online", "在线音源"


def _favorite_display_name(guid: str) -> str:
    """收藏快照里按 guid 反查「艺术家 - 歌名」，找不到返回空串。"""
    for t in STATE.favorites:
        if str(t.get("guid") or "") == (guid or "").strip():
            artists = " / ".join(
                (a.get("name") or "").strip() for a in (t.get("artists") or [])
                if a.get("name")
            )
            title = (t.get("title") or "").strip()
            return f"{artists} - {title}" if artists else title
    return ""


def _now_playing() -> dict:
    """当前播放快照：歌名 + 来源（本地曲库 / 具体在线源）。

    歌名优先级：
    1. 设备当前曲（上游 _playmusic 写入的 device.cur_music）——最贴近"音箱正在放"；
    2. 该曲在 all_music 里的取流 URL 里带的 guid（收藏/注入曲目都走 /play）；
    3. /play 最近一次取流的 guid（在线源下载后播本地文件时 URL 是文件路径，只能靠它）。
    来源一律由 guid 判定，与歌名解耦，避免"下载到本地就算本地歌"的误标。
    """
    snap = {"name": "", "source": LOCAL_SOURCE_KEY, "source_label": "",
            "is_playing": False, "device": "", "at": 0}
    try:
        devices = getattr(getattr(XM, "device_manager", None), "devices", {}) or {}
        dev = None
        for cand in devices.values():
            if getattr(cand, "is_playing", False):
                dev = cand
                break
        if dev is None and devices:
            dev = next(iter(devices.values()))
        dev_info = getattr(dev, "device", None)
        snap["is_playing"] = bool(getattr(dev, "is_playing", False))
        snap["device"] = (getattr(dev_info, "name", "") or
                          getattr(dev_info, "did", "") or "")
        name = (getattr(dev_info, "cur_music", "") or "").strip()
        guid = ""
        all_music = getattr(getattr(XM, "music_library", None), "all_music", {}) or {}
        url = all_music.get(name, "") if name else ""
        m = re.search(r"[?&]guid=([^&]+)", url or "")
        if m:
            guid = urllib.parse.unquote(m.group(1))
        last_guid = (getattr(XM, "last_played_guid", "") or "").strip()
        last_title = (getattr(XM, "last_played_title", "") or "").strip()
        if not guid and last_guid and (not name or not last_title or last_title == name):
            guid = last_guid
        key, label = _guid_source(guid)
        snap.update(
            name=name or _favorite_display_name(guid) or last_title,
            source=key,
            source_label=label,
            at=getattr(XM, "last_played_at", 0) or 0,
        )
    except Exception as e:  # noqa: BLE001
        log.debug("[health] 读取当前播放失败: %s", e)
    return snap


# ---------------- 音频流代理（桥接 → 飞牛） ----------------
@app.get("/play")
@app.head("/play")
async def play(request: Request, guid: str, start: float = 0.0):
    """带认证请求飞牛音乐取流，跟随 302，流式回传（支持 Range）。

    FLAC 等音箱媒体播放器不支持的格式（实测 L05B「播放中但静音」）在
    transcode_mode=auto（默认）时用容器内置 ffmpeg 流式转 mp3 320k：
    转码流不支持 Range（从头转），播放器从头拉即可；原格式直通路径不变。
    """
    if not CFG.get("wizard_done"):
        return JSONResponse({"error": "尚未完成安装向导"}, status_code=503)
    # 口令收藏（fav_current）：音箱开播哪首就来取哪首的流，这里即"当前播放"。
    # 但上游在列表播完一轮时会**后台预缓存下一首**，预缓存也会打这个端点——
    # 来源是容器内部（127.0.0.1 或 docker 网关），不能当"当前播放"记录，
    # 否则「收藏这首歌」会收藏到下一首（2026-11-23 实测：《就是爱你》被记成
    # 《分手季节》）。真正的音箱取流来源是局域网 IP。
    client_host = (request.client.host if request.client else "") or ""
    if XM is not None:
        if client_host in ("127.0.0.1", "::1") or client_host == GATEWAY_IP:
            log.info("[play] 预缓存取流（内部来源 %s）guid=%s，不记为当前播放",
                     client_host, guid[:40])
        else:
            XM.last_played_guid = guid
            # 顺带反查歌名（收藏快照命中才有值）；在线源流拿不到名字，靠设备当前曲兜底
            XM.last_played_title = _favorite_display_name(guid) or ""
            XM.last_played_at = time.time()
            log.info("[play] 记录当前播放 guid=%s（来源 %s）", guid[:40], client_host)
    # 3.8.7 闲聊续播断点：X4B 等设备被小爱回答打断后会自己重取同一首 /play（无 start
    # → 从头拉流，用户听到“歌又从头了”）。若该 guid 刚被闲聊未匹配口令标过断点，
    # 这次重取流直接从断点前 1.5s 起转，并修正桥接计时（避免下一首定时器提前切）。
    chat_did, chat_start = "", 0.0
    if (XM is not None and client_host not in ("", "127.0.0.1", "::1", GATEWAY_IP)
            and float(start or 0.0) <= 0.0):
        with contextlib.suppress(Exception):
            chat_did, chat_start = XM.chat_resume_start(guid)
    STATE.fn = STATE.fn or new_fn_client()
    range_header = request.headers.get("range")
    try:
        # 探测流不带 Range：转码分支要全量输入（从头转）；直通分支如需 Range
        # 再按原样重开一次（开流成本只是一次 302 + 响应头）
        resp = await STATE.fn.open_stream(guid, range_header=None)
    except Exception as e:
        log.warning("取流失败 guid=%s: %s", guid, e)
        return JSONResponse({"error": f"取流失败: {e}"}, status_code=502)
    try:
        if resp.status_code >= 400:
            body = await resp.aread()
            return JSONResponse(
                {"error": f"飞牛返回 HTTP {resp.status_code}", "detail": body[:200]},
                status_code=resp.status_code)
        force_start = max(0.0, float(start or 0.0))
        if force_start <= 0.0 and chat_start > 0.5:
            force_start = chat_start
            log.info("[resume] 闲聊后续播：设备重取流命中断点 guid=%s start=%.1fs 来源=%s",
                     guid[:40], chat_start, client_host)
            if chat_did:
                asyncio.create_task(XM.apply_chat_resume_start(chat_did, chat_start))
        if force_start > 0 or _needs_transcode(resp.headers.get("Content-Type", "")):
            # start>0（闲聊后断点续播）：无论原格式都要 ffmpeg -ss 起转
            return await _transcode_response(resp, start=force_start)
        if range_header:
            await resp.aclose()
            resp = await STATE.fn.open_stream(guid, range_header=range_header)
            if resp.status_code >= 400:
                body = await resp.aread()
                return JSONResponse(
                    {"error": f"飞牛返回 HTTP {resp.status_code}", "detail": body[:200]},
                    status_code=resp.status_code)
        headers = {}
        for h in ("Content-Length", "Content-Range", "Accept-Ranges"):
            v = resp.headers.get(h)
            if v:
                headers[h] = v
        return StreamingResponse(
            resp.aiter_bytes(),
            status_code=resp.status_code,
            media_type=resp.headers.get("Content-Type", "application/octet-stream"),
            headers=headers)
    except Exception as e:
        with contextlib.suppress(Exception):
            await resp.aclose()
        return JSONResponse({"error": str(e)}, status_code=500)


# /play 转码：FLAC（实测 L05B 解码静音）→ mp3 320k。transcode_mode=off 关闭。
TRANSCODE_TYPES = {"audio/flac"}

# 转码边界（3.8.7）：卡住的 ffmpeg / 无数据的上游必须尽快放开，否则占住协程
# 与并发位让后面的歌全放不出来（trackferry 1.28：转码卡住或超时立刻放开）。
# 空闲超时 = 多久没有新输出就放弃；总时限 = 单个转码会话最长存活。
_TRANSCODE_IDLE_TIMEOUT_S = max(1.0, float(os.getenv("FNMUSIC_TRANSCODE_IDLE_TIMEOUT", "20") or 20))
_TRANSCODE_MAX_SECONDS = max(10.0, float(os.getenv("FNMUSIC_TRANSCODE_MAX_SECONDS", "900") or 900))
_TRANSCODE_CONCURRENCY = max(1, int(os.getenv("FNMUSIC_TRANSCODE_CONCURRENCY", "2") or 2))
_TRANSCODE_ACQUIRE_TIMEOUT_S = max(0.5, float(os.getenv("FNMUSIC_TRANSCODE_QUEUE_TIMEOUT", "10") or 10))
_TRANSCODE_SEM = None


def _transcode_sem():
    """有界并发：同一时刻最多 N 路 ffmpeg（容器 CPU 有限，转码抢核会拖垮播放）。"""
    global _TRANSCODE_SEM
    if _TRANSCODE_SEM is None:
        _TRANSCODE_SEM = asyncio.Semaphore(_TRANSCODE_CONCURRENCY)
    return _TRANSCODE_SEM


def _needs_transcode(content_type: str) -> bool:
    mode = str(CFG.get("transcode_mode", "auto") or "auto").strip().lower()
    if mode in ("off", "never"):
        return False
    ctype = (content_type or "").split(";")[0].strip().lower()
    return ctype in TRANSCODE_TYPES


async def _transcode_response(resp, start: float = 0.0) -> StreamingResponse:
    """上游音频流 → ffmpeg → mp3 流式响应；客户端断开/上游结束/空闲超时均清理子进程。

    `start > 0` 时用 `ffmpeg -ss` 从该秒数起转（断点续播：从断点前 1.5s 重推）。
    空闲超时（无输出）与总时限到点都会立刻退出并释放并发位，下游拿到的流结束，
    播放器可重新拉取；绝不会因为一路卡死而占住并发位不放。
    """
    sem = _transcode_sem()
    try:
        await asyncio.wait_for(sem.acquire(), timeout=_TRANSCODE_ACQUIRE_TIMEOUT_S)
    except asyncio.TimeoutError:
        # 转码位排满且等待超时：退回直通（≤音频原格式），不阻塞请求线程
        log.warning("[play] 转码并发已满（%d），退回直通", _TRANSCODE_CONCURRENCY)
        return StreamingResponse(
            resp.aiter_bytes(),
            media_type=resp.headers.get("Content-Type", "application/octet-stream"))
    released = False

    def _release():
        nonlocal released
        if not released:
            released = True
            with contextlib.suppress(Exception):
                sem.release()

    args = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
    if start > 0:
        args += ["-ss", f"{start:.2f}"]
    args += ["-i", "pipe:0", "-vn",
             "-c:a", "libmp3lame", "-b:a", "320k",
             "-f", "mp3", "pipe:1"]
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except Exception as e:  # noqa: BLE001
        _release()
        # 无 ffmpeg / 启动失败：退回直通，静音也比没歌强不了多少，但至少不崩
        log.warning("[play] ffmpeg 不可用，退回直通原格式: %s", e)
        return StreamingResponse(
            resp.aiter_bytes(),
            media_type=resp.headers.get("Content-Type", "application/octet-stream"))

    async def _pump():
        # 注意：StreamWriter.write() 是普通方法（非协程），必须配 drain()；
        # 误写 await write() 会 TypeError 被下面 except 吞掉 → ffmpeg 永远
        # 等不到输入，表现为 0 字节转码流（2026-11-28 实测）
        err = None
        try:
            async for chunk in resp.aiter_bytes():
                proc.stdin.write(chunk)
                await asyncio.wait_for(proc.stdin.drain(), timeout=_TRANSCODE_IDLE_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001  # 客户端断开/上游异常/写堵塞超时：让 ffmpeg 收到 EOF
            err = exc
        finally:
            if err is not None:
                log.debug("[play] 转码泵中断（客户端断开/超时属正常）: %s", err)
            with contextlib.suppress(Exception):
                await proc.stdin.close()

    async def _gen():
        pump = asyncio.create_task(_pump())
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _TRANSCODE_MAX_SECONDS
        try:
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    log.warning("[play] 转码超过总时限 %.0fs，强制结束", _TRANSCODE_MAX_SECONDS)
                    break
                idle = min(_TRANSCODE_IDLE_TIMEOUT_S, remaining)
                try:
                    chunk = await asyncio.wait_for(proc.stdout.read(64 * 1024), timeout=idle)
                except asyncio.TimeoutError:
                    log.warning("[play] 转码空闲超时 %.0fs（上游无数据/ffmpeg 卡住），释放连接",
                                _TRANSCODE_IDLE_TIMEOUT_S)
                    break
                if not chunk:
                    break
                yield chunk
        finally:
            try:
                pump.cancel()
                # 取消的是 pump 自己：await 抛 CancelledError（BaseException，
                # suppress(Exception) 拦不住）；不能让它跳过后面的清理，否则
                # 并发位泄漏、子进程残留（2026-12-22 容器卡流自测踩到）
                with contextlib.suppress(BaseException):
                    await pump
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=3)
                with contextlib.suppress(Exception):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=3)
                with contextlib.suppress(BaseException):
                    await resp.aclose()
            finally:
                _release()

    log.info("[play] 格式需转码（%s → mp3 320k，transcode_mode=%s%s）",
             resp.headers.get("Content-Type", "?"),
             CFG.get("transcode_mode", "auto"),
             f"，start={start:.1f}s" if start > 0 else "")
    return StreamingResponse(_gen(), media_type="audio/mpeg")


@app.get("/playlist.json")
async def playlist_json():
    """歌单 JSON（xiaomusic 的 music_list_url 指向这里）"""
    if not STATE.favorites:
        with contextlib.suppress(Exception):
            await do_sync()
    playlist = build_playlist(STATE.favorites)
    return JSONResponse(playlist)


@app.post("/sync")
async def sync_now():
    result = await do_sync(force=True)
    return {"ret": "OK", **result}


# ---------------- 向导 API ----------------
@app.get("/api/wizard/state")
async def wizard_state():
    """向导当前状态（前端据此渲染步骤）"""
    mi_logged = _mi_logged_in()
    step = 1
    if mi_logged:
        step = 2
    if mi_logged and _devices_selected():
        step = 3
    if CFG.get("wizard_done"):
        step = 4
    return {
        "step": step,
        "nas_ip": CFG.get("nas_ip", NAS_IP),
        "gateway": GATEWAY_IP,
        "public_port": PUBLIC_PORT,
        "mi_account": _mi_setting().get("account", ""),
        "mi_did": _mi_setting().get("mi_did", ""),
        "fnmusic": {k: CFG.get(k) for k in
                    ("fnmusic_base_url", "fnmusic_username")},
        "favorites": len(STATE.favorites),
        "playlist_songs": STATE.playlist_songs,
        "last_error": STATE.last_error,
        "push_ok": STATE.push_ok,
    }


def _mi_setting() -> dict:
    return load_json(CONF_DIR / "setting.json", {})


def _devices_selected() -> bool:
    return bool(_mi_setting().get("mi_did"))


def _mi_logged_in() -> bool:
    """小米登录是否真实有效（mia_session 存在说明 xiaomusic 登录成功）。

    注意：不能只看 setting.json 的 mi_did——迁移过来的配置可能
    账号密码为空、auth.json 的 passToken 已被小米服务端吊销，
    此时配置在但登录是失败的，向导必须让用户重新登录。
    """
    if not _mi_setting().get("mi_did"):
        return False
    try:
        return (XM is not None
                and XM.auth_manager is not None
                and XM.auth_manager.mina_service is not None)
    except Exception:
        return False


def _save_engine_setting(data: dict):
    """写 conf/setting.json 并同步内存 Config（引擎配置的统一落盘通道）。"""
    settings = load_json(CONF_DIR / "setting.json", {})
    settings.update(data)
    save_json(CONF_DIR / "setting.json", settings)
    if XM is not None:
        with contextlib.suppress(Exception):
            XM.config.update_config(data)


@app.post("/api/wizard/mi_login")
async def mi_login(request: Request):
    """Step1a：小米账号密码登录"""
    data = await request.json()
    account, password = data.get("account", "").strip(), data.get("password", "")
    if not account or not password:
        return JSONResponse({"ok": False, "message": "账号和密码不能为空"}, status_code=400)
    try:
        _save_engine_setting({"account": account, "password": password})
        # fetch_devices(trigger_login=True) 内部会 init_all_data(force_login=True)
        devices = await XM.fetch_devices(trigger_login=True)
        if not devices:
            # status_code 必须给：前端 api() 同时检查 HTTP 状态与 body.ok，
            # 双保险（2026-11-28 修复失败被误报为成功）
            return JSONResponse({"ok": False, "message": "登录失败或设备列表为空，请检查账号密码"},
                                status_code=400)
        return {"ok": True, "devices": devices}
    except Exception as e:
        log.exception("小米登录异常")
        return JSONResponse({"ok": False, "message": str(e)}, status_code=500)


@app.get("/api/wizard/qrcode")
async def wizard_qrcode():
    """Step1b：获取扫码登录二维码（复用 xiaomusic 官方实现）"""
    try:
        # 直调 MiJiaAPI；拿到 lp 后后台轮询扫码状态，成功后 auth.json 落盘
        qr = XM.qrlogin.get_qrcode()
        if qr is False:
            devices = await XM.fetch_devices()
            return {"ok": True, "already_logged_in": True, "devices": devices}
        lp = (qr or {}).get("lp", "")
        if lp:
            XM.qrlogin.start_status_poll(lp)
        image_url = XM.qrlogin.image_url(qr or {})
        if not image_url:
            return JSONResponse({"ok": False, "message": "二维码生成失败"}, status_code=400)
        return {"ok": True, "qrcode_url": image_url, "expire_seconds": 120}
    except Exception as e:
        return JSONResponse({"ok": False, "message": str(e)}, status_code=500)


@app.get("/api/wizard/qrcode_status")
async def wizard_qrcode_status():
    """轮询扫码结果：auth.json 出现有效 token 且引擎登录成功即为完成"""
    auth = load_json(CONF_DIR / "auth.json", {})
    if not (auth.get("passToken") and auth.get("userId")):
        return {"ok": True, "status": "waiting"}
    # token 已写入，触发引擎用 token 登录
    devices = await _fetch_devices(trigger_login=True)
    if devices:
        return {"ok": True, "status": "success", "devices": devices}
    return {"ok": True, "status": "waiting"}


async def _fetch_devices(trigger_login: bool = False):
    """从小爱侧拉设备列表；trigger_login=True 时先触发一次重新登录。

    直接走 AuthManager/DeviceManager（内部含 did 映射刷新）。绝不允许用
    deviceID（UUID）充当 did——mi_did 存 UUID 会导致口令只对单台生效甚至
    完全不生效（音箱走自己的播放）。
    """
    try:
        return await XM.fetch_devices(trigger_login=trigger_login)
    except Exception as e:
        log.warning("拉取设备列表失败: %s", e)
        return []


@app.get("/api/wizard/devices")
async def wizard_devices_get():
    """刷新设备列表（登录成功后随时可拉取）"""
    devices = await _fetch_devices()
    return {"ok": True, "devices": devices}


@app.post("/api/wizard/devices")
async def wizard_devices(request: Request):
    """Step2：保存勾选的小爱音箱"""
    data = await request.json()
    dids = [str(d).strip() for d in (data.get("dids") or []) if str(d).strip()]
    if not dids:
        return JSONResponse({"ok": False, "message": "请至少勾选一台音箱"}, status_code=400)
    # did 必须是纯数字（xiaomusic 的 did 形如 865284534）。存进 UUID（deviceID）
    # 会让 mi_did 失配——口令只对单台生效甚至全部走音箱自己的播放。
    bad = [d for d in dids if not d.isdigit()]
    if bad:
        return JSONResponse(
            {"ok": False,
             "message": "设备标识异常（取到了 UUID 而非 did），请返回上一步重新获取设备列表"},
            status_code=400)
    try:
        _save_engine_setting({"mi_did": ",".join(dids)})
        # 设备列表由 DeviceManager 按 mi_did 过滤，立即刷新一次
        await XM.device_manager.update_device_info(XM.auth_manager)
        return {"ok": True}
    except Exception as e:
        return JSONResponse({"ok": False, "message": str(e)}, status_code=500)


@app.get("/api/wizard/scan_fnmusic")
async def scan_fnmusic():
    """Step3a：自动扫描飞牛音乐服务（端口自动发现，3.8.7）。

    不再写死 5666/5667：候选 = 已配置地址 + 环境/配置端口 + `/proc/net/tcp{,6}`
    全部 LISTEN 端口（issue #9：用户改过飞牛网关端口后永远扫不到）。
    """
    from gateway_discovery import (candidate_urls, discover_gateways,
                                   read_listen_ports, read_proc_net_dir)

    hosts = []
    for h in (GATEWAY_IP, CFG.get("nas_ip", NAS_IP), "127.0.0.1"):
        h = (h or "").strip()
        if h and h not in hosts:
            hosts.append(h)
    extra = []
    env_port = os.getenv("FNMUSIC_GATEWAY_PORT", "").strip()
    if env_port.isdigit():
        extra.append(int(env_port))
    cfg_port = str(CFG.get("fnmusic_gateway_port") or "").strip()
    if cfg_port.isdigit():
        extra.append(int(cfg_port))
    listen_ports = read_listen_ports()
    # 容器里 /proc/net 只看到容器自己的端口；宿主 /proc/net 若挂载进来
    # （FNMUSIC_HOST_PROC_NET，例如 /host_proc_net）一并纳入候选
    host_net = os.getenv("FNMUSIC_HOST_PROC_NET", "").strip()
    if host_net and os.path.isdir(host_net):
        for port in read_proc_net_dir(host_net):
            if port not in listen_ports:
                listen_ports.append(port)
    endpoints = candidate_urls(
        hosts, listen_ports,
        configured=str(CFG.get("fnmusic_base_url") or ""),
        extra_ports=extra,
    )
    scanned = [f"http://{h}:{p}" for h, p in endpoints]
    # follow_redirects=True + verify=False：fnOS 默认强制 HTTPS
    # （http://:5666 → 302 → https://:5667 自签证书）。不跟随重定向 +
    # 严格 TLS 校验时，强制 HTTPS 的 fnOS 永远扫不到（issue #5 复现）；
    # 本探测只读 initialization/state，不携带任何凭据，跟随重定向无泄漏风险。
    # trust_env=False：不继承容器里的 HTTP_PROXY（在线源代理），内网直连。
    async with httpx.AsyncClient(timeout=3, follow_redirects=True,
                                 verify=False, trust_env=False) as cli:
        found = await discover_gateways(cli, endpoints)
    return {"ok": True, "found": found, "scanned": scanned,
            "gateway": GATEWAY_IP, "listen_ports": listen_ports[:20]}


@app.post("/api/wizard/fnmusic")
async def wizard_fnmusic(request: Request):
    """Step3b：保存飞牛音乐配置并验证登录"""
    data = await request.json()
    base_url = (data.get("base_url") or "").strip().rstrip("/")
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    if not base_url or not username or not password:
        return JSONResponse({"ok": False, "message": "请填写完整的地址、账号和密码"}, status_code=400)
    # 验证登录
    try:
        client = FnMusicClient(base_url, username, password)
        await client.login()
        favorites = await client.get_favorites()
        await client.aclose()
    except Exception as e:
        # 带 NAS_IP:4565 这类错误地址时登录会吃 HTTP 400，message 里已含
        # 服务端响应片段；必须给 status_code，前端才能直接走 throw 路径
        return JSONResponse({"ok": False, "message": f"登录失败: {e}"}, status_code=400)
    # 保存配置，标记向导完成。
    # base_url 取登录后的实际值：强制 HTTPS 环境下 FnMusicClient 会在首次
    # 登录时把 http://:5666 自动升级为 https://:5667（issue #5），落盘真实
    # 地址，重启后不再探测、管理台显示的也是实际在用的地址
    CFG.update({
        "fnmusic_base_url": client.base_url,
        "fnmusic_username": username,
        "fnmusic_password": password,
        "nas_ip": data.get("nas_ip") or CFG.get("nas_ip", NAS_IP),
        "wizard_done": True,
    })
    save_json(BRIDGE_CONFIG_FILE, CFG)
    # 立即同步一次
    asyncio.create_task(do_sync(force=True))
    return {"ok": True, "favorites": len(favorites), "base_url": client.base_url}


@app.post("/api/wizard/reset")
async def wizard_reset():
    """完全重置向导：清小米登录态（mi_did + 登录令牌）与飞牛配置。

    调用方（WebUI）随后会重启本进程——内存里的登录会话也随之清零，
    重启后 wizard_state 回到第一步，用户重新登录小米 → 勾选设备 → 填飞牛。
    """
    # mi_did/account 经引擎自己的配置通道清（内存与 setting.json 同步，
    # 避免直接改文件被进程退出时的写回覆盖）
    try:
        _save_engine_setting({"mi_did": "", "account": ""})
    except Exception as e:
        log.warning("reset: 清 mi_did/account 失败: %s", e)
    # 登录令牌删除：进程重启后无令牌可登，_mi_logged_in() 为 False，向导回第一步
    for f in (CONF_DIR / "auth.json", CONF_DIR / ".mi.token"):
        with contextlib.suppress(Exception):
            f.unlink(missing_ok=True)
    CFG.update({"fnmusic_username": "", "fnmusic_password": "", "wizard_done": False})
    save_json(BRIDGE_CONFIG_FILE, CFG)
    log.info("向导已完全重置（小米登录态与飞牛配置已清）")
    return {"ok": True}


# ---------------- 设备控制（管理台「小爱音箱」页直接下发指令，2026-11-28） ----------------

@app.get("/api/xm/devices_state")
async def xm_devices_state():
    """已接管设备逐台快照：did/名称/型号/播放状态/当前曲目。

    device_manager.devices 即按 mi_did 过滤后的已接管设备集合；
    did/device_id 从 Device 对象取（不信任 dict key，与 _now_playing 同模式）。
    供管理台「设备控制」卡片展示，随 /api/xiaomusic/status 每 5s 合并下发。
    """
    out = []
    mi_ready = bool(XM is not None and XM.auth_manager is not None
                    and XM.auth_manager.mina_service is not None)
    try:
        devices = getattr(getattr(XM, "device_manager", None), "devices", {}) or {}
        for dev in devices.values():
            info = getattr(dev, "device", None)
            did = str(getattr(info, "did", "") or "")
            if not did:
                continue
            # 来源标注（与「正在播放」同一判定链）：cur_music → all_music URL 里的
            # guid → _guid_source。拿不到 guid 时留空，前端不显示徽标。
            cur_name = (getattr(info, "cur_music", "") or "").strip()
            src_label = ""
            if cur_name:
                try:
                    url = (getattr(getattr(XM, "music_library", None),
                                   "all_music", {}) or {}).get(cur_name, "")
                    m = re.search(r"[?&]guid=([^&]+)", url or "")
                    if m:
                        src_label = _guid_source(
                            urllib.parse.unquote(m.group(1)))[1]
                except Exception:  # noqa: BLE001
                    src_label = ""
            out.append({
                "did": did,
                "name": getattr(info, "name", "") or "",
                "hardware": getattr(info, "hardware", "") or "",
                "is_playing": bool(getattr(dev, "is_playing", False)),
                "cur_music": cur_name,
                "cur_playlist": (getattr(info, "cur_playlist", "") or "").strip(),
                "source_label": src_label,
                # 3.8.7 三级模式：off / observe / takeover
                "mode": XM.device_mode(did),
            })
    except Exception as e:  # noqa: BLE001
        log.warning("[ctrl] 读取设备状态失败: %s", e)
    out.sort(key=lambda d: (not d["is_playing"], d["name"]))
    return {"ok": True, "mi_logged": mi_ready, "devices": out}


# 设备控制（action）的同设备互斥与去抖状态：pause/play 并发到达会乱序打给
# 小米（播放器状态机错乱），也是下一曲定时器失引用竞态的温床
_CTRL_LOCKS: dict = {}
_CTRL_LAST: dict = {}


@app.post("/api/xm/device_cmd")
async def xm_device_cmd(request: Request):
    """向指定已接管设备下发指令。

    - {did, action:"pause"|"play"}：直接走 mina player_pause/player_play。
      暂停/继续必须用这个通道——语音口令的「暂停」映射到 stop（清空播放、
      不留进度），按钮语义是"可续播的暂停"，与口令行为不同（miservice-fork
      2.9.3 MiNAService.player_pause/player_play，device_id 用 UUID）。
    - {did, query:"..."}：与语音口令完全同路径（dispatcher.dispatch）。
      先用同一匹配器本地预判是否可识别（dispatch 本身恒返回 None，无法
      判断成败）；识别后异步执行立即返回——点歌含搜索/下载可能几十秒，
      同步等待会拖死请求。do_check_cmd 内部已兜异常，不会伤轮询。
    """
    data = await request.json()
    did = str(data.get("did") or "").strip()
    action = str(data.get("action") or "").strip()
    query = str(data.get("query") or "").strip()
    if not did:
        return JSONResponse({"ok": False, "message": "缺少 did"}, status_code=400)
    if not action and not query:
        return JSONResponse({"ok": False, "message": "缺少指令内容"}, status_code=400)
    if XM is None:
        return JSONResponse({"ok": False, "message": "引擎未启动"}, status_code=503)
    dm = getattr(XM, "device_manager", None)
    device = (getattr(dm, "devices", {}) or {}).get(did) if dm is not None else None
    if device is None:
        return JSONResponse({"ok": False, "message": "设备不在接管列表，请刷新页面"},
                            status_code=400)

    if action:
        if action not in ("pause", "play"):
            return JSONResponse({"ok": False, "message": "不支持的动作"},
                                status_code=400)
        # 同设备操作串行 + 去抖：锁内执行避免 pause/play 乱序到达小米；
        # 400ms 内同动作连点直接吞掉（双击防抖），不同动作（暂停↔继续）不受影响
        lock = _CTRL_LOCKS.setdefault(did, asyncio.Lock())
        async with lock:
            if time.time() - _CTRL_LAST.get((did, action), 0) < 0.4:
                log.info("[ctrl] 去抖吞掉重复 %s did=%s", action, did)
                return {"ok": True,
                        "message": "已暂停" if action == "pause" else "已继续播放"}
            mina = getattr(getattr(XM, "auth_manager", None), "mina_service", None)
            if mina is None:
                return JSONResponse({"ok": False,
                                     "message": "小米登录未就绪，暂无法控制音箱"},
                                    status_code=400)
            device_id = getattr(device, "device_id", None) or getattr(
                getattr(device, "device", None), "device_id", None)
            try:
                if action == "pause":
                    await mina.player_pause(device_id)
                    # 同步桥接内存状态：轮询链路感知不到 ubus 暂停（不产生对话
                    # 记录、不触发播放结束事件），is_playing 不改 → 设备快照永远
                    # "播放中"（管理台按钮永远是「暂停」，看不到「继续」，2026-11-28
                    # 实测），且下一曲定时器到点会自动跳歌（暂停失效）。拆定时器
                    # 的处理与 dispatcher._stop_fallback 一致；暂停起点单独记录，
                    # 继续播放时补进 _paused_time（上游 offset 计算专用）。
                    device.is_playing = False
                    device._fn_paused_at = time.time()
                    with contextlib.suppress(Exception):
                        await device.cancel_group_next_timer()
                else:
                    await mina.player_play(device_id)
                    device.is_playing = True
                    # 暂停时长补进上游 _paused_time（offset = now - start - paused，
                    # 两者都是上游为 TTS 暂停设计的字段），再按剩余时长重建下一曲
                    # 定时器——暂停时拆掉了，恢复后播完这首仍能自动接下一首。
                    paused_at = float(getattr(device, "_fn_paused_at", 0) or 0)
                    if paused_at:
                        device._paused_time = float(
                            getattr(device, "_paused_time", 0) or 0) + max(
                                0.0, time.time() - paused_at)
                        device._fn_paused_at = 0
                    offset, duration = 0.0, 0.0
                    with contextlib.suppress(Exception):
                        offset, duration = device.get_offset_duration()
                    if duration > 0:
                        remain = max(5.0, float(duration) - float(offset or 0))
                        with contextlib.suppress(Exception):
                            await device.set_next_music_timeout(remain)
            except Exception as e:  # noqa: BLE001
                log.warning("[ctrl] %s 下发失败 did=%s: %s", action, did, e)
                return JSONResponse({"ok": False, "message": f"下发失败: {e}"},
                                    status_code=502)
            _CTRL_LAST[(did, action)] = time.time()
            # 手动暂停/继续也是用户指令：更新 last_cmd 让「点播自然播完自动接播
            # 收藏歌单」守护失效——否则按暂停后约 5 秒会被当成播完自动开播歌单
            # （2026-12-22 实机自测 T10 踩到）
            XM.last_cmd = f"[ctrl:{action}]"
            log.info("[ctrl] %s -> did=%s", action, did)
            return {"ok": True, "message": "已暂停" if action == "pause" else "已继续播放"}

    try:
        opvalue, _oparg = XM.dispatcher.match_cmd(device, query, True)
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"ok": False, "message": f"口令解析异常: {e}"},
                            status_code=500)
    if not opvalue:
        handled = False
        try:
            handled = await XM.dispatcher._stop_fallback(device, query)
        except Exception:  # noqa: BLE001
            handled = False
        if not handled:
            return JSONResponse({"ok": False,
                                 "message": "未识别的口令（可下发的指令见「语音口令」表）"},
                                status_code=400)
        return {"ok": True, "message": "已按停止处理"}
    asyncio.create_task(XM.do_check_cmd(did, query, ctrl_panel=True))
    log.info("[ctrl] 下发口令 %r -> did=%s (action=%s)", query, did, opvalue)
    return {"ok": True, "message": f"已下发（{opvalue}）"}


# ---------------- 3.8.7：设备模式 / 型号接口双清单 / 观察记录 / 手动打断 ----------------
@app.get("/api/xm/device_modes")
async def xm_device_modes():
    """每台已接管设备的三级模式：off 不接入 / observe 观察 / takeover 接管。"""
    devices = getattr(getattr(XM, "device_manager", None), "devices", {}) or {}
    out = []
    for dev in devices.values():
        info = getattr(dev, "device", None)
        did = str(getattr(info, "did", "") or "")
        if not did:
            continue
        out.append({"did": did, "name": getattr(info, "name", "") or "",
                    "mode": XM.device_mode(did) if XM is not None else "takeover"})
    return {
        "ok": True,
        "default_mode": str(CFG.get("default_device_mode") or "takeover"),
        "modes": dict(CFG.get("device_modes") or {}),
        "devices": out,
        "observe_log": XM.observe_log() if XM is not None else [],
    }


@app.post("/api/xm/device_mode")
async def xm_set_device_mode(request: Request):
    """设置某台设备的模式（持久化到 bridge/config.json）。

    - off：不接入（完全忽略口令，不打断音乐）
    - observe：观察（只记录"会放什么"到观察记录，不出声）
    - takeover：接管（默认）
    """
    data = await request.json()
    did = str(data.get("did") or "").strip()
    mode = str(data.get("mode") or "").strip().lower()
    if not did:
        return JSONResponse({"ok": False, "message": "缺少 did"}, status_code=400)
    if mode not in ("off", "observe", "takeover"):
        return JSONResponse({"ok": False, "message": "mode 只能是 off / observe / takeover"},
                            status_code=400)
    modes = dict(CFG.get("device_modes") or {})
    modes[did] = mode
    CFG["device_modes"] = modes
    save_json(BRIDGE_CONFIG_FILE, CFG)
    if XM is not None:
        XM.device_modes = dict(modes)
    log.info("[mode] did=%s 模式设为 %s", did, mode)
    return {"ok": True, "did": did, "mode": mode}


@app.get("/api/xm/play_api")
async def xm_play_api_get():
    return {
        "ok": True,
        "default_models": sorted(DEFAULT_MUSIC_API_MODELS),
        "enabled": sorted(_music_api_prefs()[0]),
        "disabled": sorted(_music_api_prefs()[1]),
    }


@app.post("/api/xm/play_api")
async def xm_play_api_set(request: Request):
    """用户双清单：显式启用 / 显式禁用（禁用优先），可对任意型号（含名单外新型号）。"""
    data = await request.json()
    enabled = _parse_models_field(data.get("enabled"))
    disabled = _parse_models_field(data.get("disabled"))
    # 互斥归一：同一型号同时出现在两边时以显式禁用为准
    enabled -= disabled
    CFG["music_api_models_enabled"] = sorted(enabled)
    CFG["music_api_models_disabled"] = sorted(disabled)
    save_json(BRIDGE_CONFIG_FILE, CFG)
    log.info("[play-api] 双清单更新 enabled=%s disabled=%s",
             sorted(enabled), sorted(disabled))
    return {"ok": True, "enabled": sorted(enabled), "disabled": sorted(disabled)}


def _parse_models_field(raw) -> set:
    """把 {enabled:[...]}/字符串/逗号文本归一成型号集合。"""
    if raw is None:
        return set()
    if isinstance(raw, str):
        raw = raw.replace("，", ",").replace("\n", ",").split(",")
    return {norm_hw(x) for x in raw if norm_hw(x)}


@app.post("/api/xm/interrupt")
async def xm_interrupt(request: Request):
    """手动打断指定音箱（两轮 pause→stop + 非零回执回读）——管理台/排障用。"""
    data = await request.json()
    did = str(data.get("did") or "").strip()
    if not did or XM is None:
        return JSONResponse({"ok": False, "message": "缺少 did"}, status_code=400)
    dev = (getattr(getattr(XM, "device_manager", None), "devices", {}) or {}).get(did)
    if dev is None:
        return JSONResponse({"ok": False, "message": "设备不在接管列表"}, status_code=400)
    mina = getattr(getattr(XM, "auth_manager", None), "mina_service", None)
    if mina is None:
        return JSONResponse({"ok": False, "message": "小米登录未就绪"}, status_code=400)
    from native.interrupt import interrupt_speaker

    res = await interrupt_speaker(
        pause=lambda: mina.player_pause(dev.device_id),
        stop=lambda: mina.player_stop(dev.device_id),
        get_status=lambda: mina.player_get_status(dev.device_id),
    )
    log.info("[interrupt] 手动打断 did=%s %s", did, res)
    # 手动打断同样算用户指令：让点播后的自动接播歌单守护失效
    XM.last_cmd = "[interrupt]"
    return {"ok": res["ok"], **res}


# ---------------- 状态页与 UI ----------------
@app.get("/health")
@app.get("/healthz")
async def health():
    return {
        "ok": True,
        "token": STATE.token is not None,
        "mi_logged": _mi_logged_in(),
        "favorites": len(STATE.favorites),
        "playlist": CFG["playlist_name"],
        "playlist_songs": STATE.playlist_songs,
        "last_sync_at": STATE.last_sync_at,
        "last_push_at": STATE.last_push_at,
        "push_ok": STATE.push_ok,
        "wizard_done": CFG.get("wizard_done", False),
        "last_error": STATE.last_error,
        "nas_ip": CFG.get("nas_ip", NAS_IP),
        "public_port": PUBLIC_PORT,
        "fnmusic_base_url": CFG.get("fnmusic_base_url", ""),
        "gateway": GATEWAY_IP,
        # 指令轮询开关：false 时 poller 空转，口令全不到达（静默故障，必须暴露）
        "pull_ask_on": bool(XM and getattr(XM.config, "enable_pull_ask", False)),
        # 指令拉取通道：xiaoai=对话记录 API（可用）/ mina=ubus（部分固件返回空壳）
        "ask_channel": ("mina" if (XM and getattr(XM.config, "get_ask_by_mina", False))
                        else "xiaoai"),
        # 登录不可用导致轮询降频：此时不再请求小米接口（避免 400 风暴加重风控）
        "poll_degraded": poll_degraded(),
        # 当前实际轮询间隔（秒）：正常 1，登录失效降频 60
        "pull_ask_sec": (getattr(XM.config, "pull_ask_sec", None) if XM else None),
        # 带屏设备 audio_id 缓存：resolved=已匹配曲库ID，negative=查过没有
        "audio_id_cache": AUDIO_ID_CACHE.stats(),
        # 当前播放（管理台「小爱音箱」页）：歌名 + 来源（本地曲库 / 具体在线源）
        "now_playing": _now_playing(),
    }


@app.get("/", response_class=HTMLResponse)
async def index():
    html = (Path(__file__).parent / "static" / "wizard.html").read_text(encoding="utf-8")
    logo = Path(__file__).parent / "static" / "logo.png"
    if logo.exists():
        b64 = base64.b64encode(logo.read_bytes()).decode()
        html = html.replace("__LOGO_B64__", b64)
    # no-store：向导页修 bug 后必须立即可见，不能吃浏览器缓存（2026-11-28 测试包）
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=BRIDGE_PORT)
