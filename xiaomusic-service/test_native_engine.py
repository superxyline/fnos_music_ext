"""native 引擎结构性回归测试（默认不依赖 xiaomusic 导入）。

双引擎架构（xiaomusic | native）的关键防护：
- native 引擎复用上游登录/设备/轮询/播放组件，但必须钉死三个开关
  （enable_pull_ask=True / get_ask_by_mina=False / web_music_proxy=False），
  否则复现历史静默故障（口令全不到达 / mina 空壳 KeyError / 音箱多绕一跳）；
- 引擎开关默认 xiaomusic（灰度安全），切换入口与 health 暴露齐全；
- 口令默认值单一来源（native/keywords.py），防止双引擎漂移。

带 xiaomusic 环境的集成用例自动跳过（pytest.importorskip）。
"""
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
APP_PY = (HERE / "app.py").read_text(encoding="utf-8")
NATIVE = HERE / "native"

CORE = (NATIVE / "core.py").read_text(encoding="utf-8")
DISPATCH = (NATIVE / "dispatch.py").read_text(encoding="utf-8")
CONFIG = (NATIVE / "config.py").read_text(encoding="utf-8")
KEYWORDS = (NATIVE / "keywords.py").read_text(encoding="utf-8")


def test_native_package_files_exist():
    for name in ("__init__.py", "core.py", "dispatch.py", "config.py",
                 "qrlogin.py", "keywords.py"):
        assert (NATIVE / name).is_file(), f"native 包缺少 {name}"


def test_native_config_pins_critical_flags():
    """三个开关任何一个被改回默认值都会复现历史故障，必须钉死。"""
    assert "enable_pull_ask=True" in CONFIG, "必须显式开启口令轮询（默认 false 会空转）"
    assert "get_ask_by_mina=False" in CONFIG, "mina ubus 在本机固件是空壳，必须关"
    assert "web_music_proxy=False" in CONFIG, "native 应让音箱直连桥接 /play 取流"


def test_native_core_reuses_upstream_components():
    """登录/设备/轮询/歌单/播放必须复用上游类（自研只做编排与分发）。"""
    assert "from xiaomusic.auth import AuthManager" in CORE
    assert "from xiaomusic.conversation import ConversationPoller" in CORE
    assert "from xiaomusic.device_manager import DeviceManager" in CORE
    assert "from xiaomusic.music_library import MusicLibrary" in CORE
    # 装配顺序：device_manager 先于 auth_manager（AuthManager 依赖它）
    assert CORE.index("DeviceManager(") < CORE.index("AuthManager(")


def test_native_core_has_shim_surface():
    """XiaoMusicDevice/DevicePlayer 会回调这些方法，缺一个运行即崩。"""
    for sig in ("async def do_tts(", "async def handle_fatal_error(",
                "async def add_singer_song(", "async def play_music_list(",
                "async def play(", "async def do_check_cmd(",
                "async def reset_timer_when_answer(", "async def run_forever("):
        assert sig in CORE, f"NativeCore 缺少 {sig}"
    # 关闭自动搜歌入歌单（DevicePlayer 判 None 直接 return）
    assert "self.js_plugin_manager = None" in CORE


# 口令表能产出的全部动作（默认关键词 + 桥接推送的关键词）。
# 缺任何一个的后果不是没反应，而是半截行为（见 core.py 注释与 2026-10-19 停止播放事故）。
NATIVE_COMMAND_SURFACE = [
    "play",                  # user_key_word_dict「播放」→ 点歌
    "play_music_list",       # keywords_playlist → 播收藏歌单
    "play_music_list_index", # 「播放列表第N个」
    "playlocal",             # keywords_playlocal → 播本地下载
    "stop",                  # keywords_stop → 停止（必须取消下一曲定时器）
    "play_next",             # 下一首
    "play_prev",             # 上一首
    "set_play_type_one",     # 单曲循环
    "set_play_type_all",     # 全部循环
    "set_play_type_rnd",     # 随机播放
    "set_play_type_sin",     # 单曲播放
    "set_play_type_seq",     # 顺序播放
    "stop_after_minute",     # 分钟后关机
    "gen_music_list",        # 刷新列表
    "select_index",          # 多匹配待选态「第几个」
    "play_favorites_seq",    # 顺序播放本地歌曲（保序歌单 + 整张循环）
    "play_singer_favorites", # 播放X的本地收藏歌曲（歌手合辑随机播放）
    "sleep_timer",           # 半小时后停止播放（睡眠定时）
    "cancel_sleep_timer",    # 取消定时
    "fav_current",           # 收藏这首歌（当前播放 → 飞牛收藏）
]


def test_native_implements_full_command_surface():
    """NativeCore 必须实现口令表能产出的每个动作。

    2026-10-19 事故：stop 未实现时，分发器执行前的 group_force_stop_xiaoai
    暂停了音箱（用户以为停了），但 is_playing 仍为 True、下一曲定时器未取消，
    poller 的 reset_timer_when_answer 把定时器重新 armed，58 秒后自动续播。
    """
    for action in NATIVE_COMMAND_SURFACE:
        assert f"async def {action}(" in CORE, f"NativeCore 缺少口令动作 {action}"


def test_native_command_surface_is_async(tmp_path):
    """集成：口令动作必须全是协程（dispatcher 用 await func(...) 调用）。"""
    pytest.importorskip("xiaomusic", reason="需要 xiaomusic 环境（容器内/开发 venv）")
    import asyncio
    import inspect
    import logging

    from native.config import build_config
    from native.core import NativeCore

    conf = tmp_path / "conf"
    music = tmp_path / "music"
    conf.mkdir(parents=True)
    music.mkdir(parents=True)

    async def _build():
        return NativeCore(
            build_config(conf_dir=conf, music_dir=music,
                         nas_ip="192.168.x.x", public_port=8775),
            logging.getLogger("test"))

    core = asyncio.run(_build())
    for action in NATIVE_COMMAND_SURFACE:
        func = getattr(core, action, None)
        assert func is not None, action
        assert inspect.iscoroutinefunction(func), action


def test_native_dispatch_handles_pending_selection():
    """多匹配待选态：「第几个」必须走 select_index（移植自 command_handler）。"""
    assert "_pending_selection" in DISPATCH
    assert '"select_index", query' in DISPATCH


def test_bridge_serves_music_files_for_tts():
    """/music/* 静态路由必须挂载（TTS 确认音与本地歌曲播放都靠它）。

    xiaomusic 的 _get_file_url 拼 http://{nas_ip}:{public_port}/music/... 发给
    音箱；桥接不提供该路由时音箱 404，小爱提示"播放服务遇到问题"
    （2026-10-18~19 日志 26 次请求全 404，v3.3.0 起潜伏，两引擎同病）。
    """
    assert "from fastapi.staticfiles import StaticFiles" in APP_PY
    start = APP_PY.index("async def lifespan(")
    end = APP_PY.index("app.router.lifespan_context", start)
    assert '_app.mount("/music", _MusicAccessStaticFiles(directory=str(MUSIC_DIR))' in APP_PY[start:end]


def test_native_dispatch_matches_like_upstream():
    """匹配逻辑必须与上游 command_handler 同构（完全匹配+模糊+激活过滤+停小爱）。"""
    assert "def check_full_match_cmd(" in DISPATCH
    assert "def match_cmd(" in DISPATCH
    assert "KEY_WORD_ARG_BEFORE_DICT" in DISPATCH
    assert "get_active_cmd_arr()" in DISPATCH
    assert "group_force_stop_xiaoai()" in DISPATCH
    # 未匹配不能执行任何动作
    assert "return None, None" in DISPATCH


def test_app_single_engine_wired():
    """单一 native 引擎：无引擎切换、无 /xm 挂载、lifespan 只建 native。

    2026-10-20：xiaomusic 引擎（XiaoMusic 主类 + /xm api 子应用）整体移除，
    native 成为唯一引擎——双引擎灰度期结束（真机全链路验证通过后）。
    """
    assert "def create_native():" in APP_PY
    assert "def create_xiaomusic(" not in APP_PY
    assert "XM_APP" not in APP_PY
    assert '"/api/engine"' not in APP_PY
    start = APP_PY.index("async def lifespan(")
    end = APP_PY.index("app.router.lifespan_context", start)
    lifespan = APP_PY[start:end]
    assert "create_native()" in lifespan
    assert '_app.mount("/xm"' not in lifespan
    assert 'CFG.get("engine")' not in APP_PY, "不应再有任何引擎分支判断"


def test_native_playlist_channel_is_music_list_json():
    """歌单必须走 music_list_json 通道。

    MusicLibrary._append_music_list 只消费 config.music_list_json；
    music_list_url 仅是 xiaomusic 引擎 refresh_web_music_list 的备用拉取路径。
    曾漏掉此通道导致 native 引擎歌单为空——三处（读设置/推送/落盘）都要在。
    """
    assert 'music_list_json=settings.get("music_list_json", "")' in CONFIG
    assert '"music_list_json": music_list_json' in CORE
    assert '"music_list_json"' in APP_PY


def test_native_analytics_stub_is_async():
    """device_player.py:612 会 `await self.xiaomusic.analytics.send_play_event(...)`。

    同步桩会在播放前一刻崩掉（TypeError: object NoneType can't be used in
    'await'），口令有反应、音箱无声——2026-10-19 实测踩坑。
    """
    assert "async def send_play_event" in CORE


def test_native_playlist_entries_use_public_url():
    """web_music_proxy=False，条目 URL 原样发给音箱，必须对外可达。

    127.0.0.1:8005 是容器内环地址，音箱拿到只会连它自己（2026-10-19 实测
    播放无声）。单一引擎后不再有代理包装路径，恒定用对外地址。
    """
    assert "def _play_entry_base()" in APP_PY
    base = APP_PY[APP_PY.index("def _play_entry_base()"):]
    base = base[:base.index("\ndef ")]
    assert "PUBLIC_PORT" in base
    assert "SELF_URL" not in base
    # build_playlist 必须用 _play_entry_base 而不是硬编码 SELF_URL
    body = APP_PY[APP_PY.index("def build_playlist("):]
    body = body[:body.index("\n\n")]
    assert "_play_entry_base()" in body
    assert 'f"{SELF_URL}/play?guid=' not in body


def test_app_native_branches_present():
    """桥接各路径都走引擎直调（不再经 /xm/* HTTP 内循环）。"""
    for marker in (
        "XM.push_config(",              # push_playlist（歌单+口令）
        "XM.refresh_music_list()",      # 点歌下载后刷新
        "return await XM.fetch_devices(",  # _fetch_devices
        "_save_engine_setting(",        # mi_login / wizard_devices / wizard_reset
        "XM.qrlogin.get_qrcode()",      # wizard_qrcode
    ):
        assert marker in APP_PY, f"app.py 缺少直调: {marker}"
    # 双引擎时代的 /xm HTTP 内循环与根级代理不得残留
    for dead in ('"/xm/', 'post("/xm', 'get("/xm', 'proxy/music'):
        assert dead not in APP_PY, f"app.py 残留 xiaomusic 引擎代码: {dead}"


def test_keywords_single_source():
    """口令默认值只准有一处定义（native/keywords.py），app.py 只准 import。"""
    assert "KEYWORDS_PLAYLIST_DEFAULT" in KEYWORDS
    assert "from native.keywords import" in APP_PY
    assert "KEYWORDS_PLAYLIST_DEFAULT" in APP_PY
    # push_playlist 里不允许再出现内联的口令清单（双份必然漂移）
    push = APP_PY[APP_PY.index("async def push_playlist("):]
    push = push[:push.index("\n\n")]
    assert "播放列表" not in push, "push_playlist 又内联了口令清单，应改用共享常量"


# ---------------- 集成用例（需 xiaomusic 环境，开发机无 xiaomusic 时自动跳过） ----------------


def test_native_engine_smoke(tmp_path):
    """构造 NativeCore + 口令匹配（不联网：不触发登录与轮询）。"""
    pytest.importorskip("xiaomusic", reason="需要 xiaomusic 环境（容器内/开发 venv）")
    import asyncio

    from native.config import build_config
    from native.core import NativeCore

    conf = tmp_path / "conf"
    music = tmp_path / "music"
    conf.mkdir(parents=True)
    music.mkdir(parents=True)

    cfg = build_config(
        conf_dir=conf, music_dir=music,
        nas_ip="192.168.x.x", public_port=8775,
        settings={"mi_did": "936484158"},
    )
    assert cfg.enable_pull_ask is True
    assert cfg.get_ask_by_mina is False
    assert cfg.web_music_proxy is False
    assert cfg.key_word_dict.get("播放列表") == "play_music_list"
    assert cfg.key_word_dict.get("播放") == "play"

    async def _build():
        return NativeCore(cfg, __import__("logging").getLogger("test"))

    core = asyncio.run(_build())
    assert core.device_manager.xiaomusic is core
    assert core.mi_logged_in() is False

    class _Dev:
        is_playing = False

    dev = _Dev()
    assert core.dispatcher.match_cmd(dev, "播放列表", False) == ("play_music_list", "")
    assert core.dispatcher.match_cmd(dev, "播放本地收藏歌曲", False) == ("play_music_list", "")
    assert core.dispatcher.match_cmd(dev, "播放晴天", False) == ("play", "晴天")
    assert core.dispatcher.match_cmd(dev, "播放本地歌曲", False) == ("play_music_list", "")
    assert core.dispatcher.match_cmd(dev, "今天天气怎么样", False) == (None, None)

    core.push_config(
        music_list_json="[]",
        keywords_playlist="播放列表,播放歌单",
        keywords_playlocal="播放下载歌曲",
        user_key_word_dict={"播放": "play"},
        music_list_url="http://192.168.x.x:8775/playlist.json",
    )
    assert "播放歌单" in core.config.key_word_dict
    assert core.config.music_list_url.endswith("/playlist.json")


def _fresh_bridge(tmp_path, monkeypatch):
    """按当前 tmp_path 全新加载 app 模块。

    必须按文件路径加载并起独立模块名：pytest prepend 模式会把各测试目录插入
    sys.path，组合运行时 `import app` 可能命中 webui-service/app.py
    （2026-10-20 实测踩坑）；import 时绑定 env 路径，故每次全新执行模块。
    """
    monkeypatch.setenv("XIAOMUSIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NAS_IP", "192.168.x.x")
    import importlib.util
    import sys

    here = str(HERE)
    if here not in sys.path:
        sys.path.insert(0, here)
    spec = importlib.util.spec_from_file_location(
        f"fnmusic_bridge_app_{tmp_path.name}", HERE / "app.py")
    bridge = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bridge)
    return bridge


def test_native_shim_awaits_like_device_player(tmp_path):
    """按 device_player 的真实调用方式 await 桩方法（复刻 612 行崩溃点）。"""
    pytest.importorskip("xiaomusic", reason="需要 xiaomusic 环境（容器内/开发 venv）")
    import asyncio
    import inspect
    import logging

    from native.config import build_config
    from native.core import NativeCore

    conf = tmp_path / "conf"
    music = tmp_path / "music"
    conf.mkdir(parents=True)
    music.mkdir(parents=True)
    cfg = build_config(conf_dir=conf, music_dir=music,
                       nas_ip="192.168.x.x", public_port=8775)

    async def _build():
        return NativeCore(cfg, logging.getLogger("test"))

    core = asyncio.run(_build())
    # device_player.py:612 —— 这一行崩过，必须可 await
    assert inspect.iscoroutinefunction(core.analytics.send_play_event)
    asyncio.run(core.analytics.send_play_event("晴天", 239.0, "LX06"))
    # 其余桩方法同样必须可 await
    for m in (core.do_tts, core.handle_fatal_error, core.add_singer_song):
        assert inspect.iscoroutinefunction(m), m


def test_native_playlist_entry_urls_are_speaker_reachable(tmp_path, monkeypatch):
    """build_playlist 生成的条目 URL 必须是音箱可达地址。"""
    pytest.importorskip("xiaomusic", reason="需要 xiaomusic 环境（容器内/开发 venv）")
    bridge = _fresh_bridge(tmp_path, monkeypatch)

    bridge.CFG["nas_ip"] = "192.168.x.x"
    playlist = bridge.build_playlist([
        {"guid": "abc123", "title": "晴天",
         "artists": [{"name": "周杰伦"}], "album": {"name": "叶惠美"}},
    ])
    url = playlist[0]["musics"][0]["url"]
    assert url == "http://192.168.x.x:8775/play?guid=abc123"


def test_curated_core_dependencies():
    """native 引擎的 xiaomusic 侧依赖必须锁死且精选。

    依赖清单来自 2026-10-20 容器内 ast + 运行时双重导入追踪；上游重依赖
    （yt-dlp 25M / sentry / apscheduler / watchdog / ga4mp / aiofiles /
    psutil / pyjwt / python-multipart）不在 native 运行路径，全部裁掉。
    """
    core_req = (HERE / "requirements-core.txt").read_text(encoding="utf-8")
    for dep in ("miservice-fork", "aiohttp", "requests", "pycryptodome",
                "qrcode", "tzlocal", "mutagen", "pillow",
                "opencc-python-reimplemented==0.1.7", "edge-tts"):
        assert dep in core_req, f"精选依赖缺少 {dep}"
    # 桥接自身依赖与核心依赖分离（requirements.txt 不再含 xiaomusic）
    bridge_req = (HERE / "requirements.txt").read_text(encoding="utf-8")
    assert "xiaomusic==" not in bridge_req
    assert "fastapi" in bridge_req


def test_dockerfile_installs_xiaomusic_without_deps():
    """xiaomusic 必须 --no-deps 安装，否则上游重依赖全回来。"""
    dockerfile = (HERE.parent / "container" / "Dockerfile").read_text(encoding="utf-8")
    # pip_install 函数化后 no-deps 与 -i 同行（镜像源参数化）
    assert "--no-deps" in dockerfile and "xiaomusic==0.6.1" in dockerfile
    assert "req.xiaomusic-core" in dockerfile


def test_curated_core_dependencies():
    """native 引擎的 xiaomusic 侧依赖必须锁死且精选。

    依赖清单来自 2026-10-20 容器内 ast + 运行时双重导入追踪；上游重依赖
    （yt-dlp 25M / sentry / apscheduler / watchdog / ga4mp / aiofiles /
    psutil / pyjwt / python-multipart）不在 native 运行路径，全部裁掉。
    """
    core_req = (HERE / "requirements-core.txt").read_text(encoding="utf-8")
    for dep in ("miservice-fork", "aiohttp", "requests", "pycryptodome",
                "qrcode", "tzlocal", "mutagen", "pillow",
                "opencc-python-reimplemented==0.1.7", "edge-tts"):
        assert dep in core_req, f"精选依赖缺少 {dep}"
    # 桥接自身依赖与核心依赖分离（requirements.txt 不再含 xiaomusic）
    bridge_req = (HERE / "requirements.txt").read_text(encoding="utf-8")
    assert "xiaomusic==" not in bridge_req
    assert "fastapi" in bridge_req


def test_dockerfile_installs_xiaomusic_without_deps():
    """xiaomusic 必须 --no-deps 安装，否则上游重依赖全回来。"""
    dockerfile = (HERE.parent / "container" / "Dockerfile").read_text(encoding="utf-8")
    # pip_install 函数化后 no-deps 与 -i 同行（镜像源参数化）
    assert "--no-deps" in dockerfile and "xiaomusic==0.6.1" in dockerfile
    assert "req.xiaomusic-core" in dockerfile


# ---------------- 口语化停止指令（2026-10-21 用户反馈） ----------------
# 场景：对小爱说"停下来吧"——小爱自带技能接走并停了音箱，但桥接侧
# is_playing 仍为 True、下一曲定时器仍 armed，到点自动续播一首
# （用户感知"停一会又播"）。两道防线：
#   1. 停止口令扩充 + 停止优先匹配（keywords.py / dispatch.py）
#   2. 未匹配指令的停止兜底：拆定时器 + is_playing=False（dispatch.py）

UPSTREAM_STOP_KEYWORDS = [
    "关机", "暂停", "停止", "停止播放", "关闭", "退出", "关掉音乐",
]
COLLOQUIAL_STOP_KEYWORDS = [
    "停下来", "停下来吧", "停下", "停一下", "停了", "停掉", "停",
    "别放了", "别放歌了", "别播了", "别唱了", "别响了", "不要再放了",
    "不要放了", "安静", "安静点", "消停", "消停点", "闭嘴",
    "音乐停", "停止音乐", "暂停播放", "关闭音乐", "退出播放", "关掉",
]


def test_stop_keywords_cover_upstream_and_colloquial():
    """停止口令 = 上游默认 + 口语变体（少一个上游词都是行为回退）。"""
    assert "KEYWORDS_STOP_DEFAULT" in KEYWORDS
    for kw in UPSTREAM_STOP_KEYWORDS:
        assert f'"{kw}"' in KEYWORDS, f"停止口令丢了上游默认词 {kw}"
    for kw in COLLOQUIAL_STOP_KEYWORDS:
        assert f'"{kw}"' in KEYWORDS, f"停止口令缺口语变体 {kw}"


def test_native_config_passes_stop_keywords():
    """build_config 必须把停止口令传给上游 Config（否则只有上游规范词生效）。"""
    assert "keywords_stop=" in CONFIG, "build_config 未传 keywords_stop"
    assert "KEYWORDS_STOP_DEFAULT" in CONFIG


def test_dispatch_has_stop_priority_and_fallback():
    """分发器必须：停止口令先于点歌模糊匹配 + 未匹配时的停止兜底。"""
    assert "_TIMED_STOP_RE" in DISPATCH, "「N分钟后关机」必须免于被停止口令抢走"
    assert "_PLAY_INTENT_RE" in DISPATCH, "「播放安静」是点歌，必须免于被停止抢走"
    assert "_stop_fallback" in DISPATCH, "缺未匹配指令的停止兜底（自动续播根因）"
    assert "cancel_group_next_timer" in DISPATCH
    assert "STOP_HINT_RE" in DISPATCH


class _FakeLog:
    def info(self, *a, **k):
        pass

    def warning(self, *a, **k):
        pass

    def debug(self, *a, **k):
        pass


class _FakeConfig:
    """最小 Config 桩：key_match_order/key_word_dict/get_active_cmd_arr。"""

    def __init__(self):
        self.key_match_order = [
            "分钟后关机", "下一首", "上一首", "关机", "刷新列表",
            "播放列表", "播放",
        ]
        self.key_word_dict = {
            "分钟后关机": "stop_after_minute",
            "下一首": "play_next",
            "上一首": "play_prev",
            "关机": "stop",
            "刷新列表": "gen_music_list",
            "播放列表": "play_music_list",
            "播放": "play",
        }

    def get_active_cmd_arr(self):
        return []


class _FakeDevice:
    def __init__(self):
        self.is_playing = True
        self._pending_selection = None
        self.group_name = "g"
        self.calls = []

    async def group_force_stop_xiaoai(self):
        self.calls.append("force_stop")

    async def cancel_group_next_timer(self):
        self.calls.append("cancel_group")

    async def cancel_next_timer(self):
        self.calls.append("cancel_next")


class _FakeCore:
    def __init__(self):
        self.config = _FakeConfig()
        self.log = _FakeLog()
        self.device = _FakeDevice()
        self.device_manager = type("DM", (), {"devices": {"did1": self.device}})()
        self.calls = []

    async def stop(self, did="", arg1="", **kw):
        self.calls.append(("stop", arg1))

    async def play(self, did="", arg1="", **kw):
        self.calls.append(("play", arg1))

    async def play_next(self, did="", **kw):
        self.calls.append(("play_next", ""))

    async def stop_after_minute(self, did="", arg1=0, **kw):
        self.calls.append(("stop_after_minute", arg1))

    async def gen_music_list(self, **kw):
        self.calls.append(("gen_music_list", ""))


def test_dispatch_stop_colloquial_variants():
    """口语停止词必须命中 stop 动作（用户原话：停下来吧）。"""
    import asyncio

    for query in ("停下来吧", "别放了", "安静", "停一下", "闭嘴", "消停点"):
        core = _FakeCore()
        d = core.device
        asyncio.run(_run_dispatch(core, query))
        assert core.calls == [("stop", "")], f"{query!r} 未命中 stop: {core.calls}"
        assert "force_stop" in d.calls


async def _run_dispatch(core, query):
    from native.dispatch import CommandDispatcher
    await CommandDispatcher(core).dispatch("did1", query)


def test_dispatch_stop_beats_play_fuzzy():
    """「停止播放音乐」必须先判停止——否则被「播放」抢走变成点歌(arg=音乐)。"""
    import asyncio

    core = _FakeCore()
    asyncio.run(_run_dispatch(core, "停止播放音乐"))
    assert core.calls == [("stop", "")], core.calls


def test_dispatch_timed_stop_not_hijacked():
    """「30分钟后关机」是定时关机，不能被停止口令抢走变成立即停止。"""
    import asyncio

    core = _FakeCore()
    asyncio.run(_run_dispatch(core, "30分钟后关机"))
    assert core.calls == [("stop_after_minute", "30")], core.calls


def test_dispatch_play_intent_not_hijacked():
    """「播放安静」是点歌（歌名），不能被停止口令抢走。"""
    import asyncio

    core = _FakeCore()
    asyncio.run(_run_dispatch(core, "播放安静"))
    assert core.calls == [("play", "安静")], core.calls


def _stub_sleep_actions(core):
    """给 _FakeCore 挂上 async 的睡眠定时动作桩（dispatcher await 调用）。"""
    async def _sleep(did="", arg1=None, **kw):
        core.calls.append(("sleep_timer", arg1))

    async def _cancel(did="", arg1="", **kw):
        core.calls.append(("cancel_sleep_timer", ""))

    core.sleep_timer = _sleep
    core.cancel_sleep_timer = _cancel


def test_dispatch_sleep_timer_variants():
    """睡眠定时口令族：中文时长/阿拉伯数字/定时前缀都能命中 sleep_timer。"""
    import asyncio

    cases = {
        "半小时后停止播放": 30,
        "一个小时后停止播放": 60,
        "一个半小时后停止播放": 90,
        "30分钟后停止播放": 30,
        "定时45分钟": 45,
        "定时半小时": 30,
        "两小时后停止": 120,
    }
    for query, minutes in cases.items():
        core = _FakeCore()
        _stub_sleep_actions(core)
        asyncio.run(_run_dispatch(core, query))
        assert core.calls == [("sleep_timer", minutes)], f"{query!r}: {core.calls}"


def test_dispatch_sleep_timer_not_stopped_immediately():
    """「半小时后停止播放」含停止词，不得被停止口令立即执行。"""
    import asyncio

    core = _FakeCore()
    _stub_sleep_actions(core)
    asyncio.run(_run_dispatch(core, "半小时后停止播放"))
    assert core.calls == [("sleep_timer", 30)], core.calls


def test_dispatch_sleep_timer_upstream_guanji_untouched():
    """「30分钟后关机」仍走上游 stop_after_minute，睡眠定时口令不接。"""
    import asyncio

    core = _FakeCore()
    _stub_sleep_actions(core)
    asyncio.run(_run_dispatch(core, "30分钟后关机"))
    assert core.calls == [("stop_after_minute", "30")], core.calls


def _stub_fav_current(core):
    async def _fav(did="", arg1="", **kw):
        core.calls.append(("fav_current", ""))

    core.fav_current = _fav


def test_dispatch_fav_current_variants():
    """收藏当前歌曲口令族命中 fav_current；不带限定的「收藏」不误触发。"""
    import asyncio

    for query in ("收藏这首歌", "收藏一下这首歌", "收藏当前歌曲", "把这首歌收藏",
                  "正在播放的这首收藏一下"):
        core = _FakeCore()
        _stub_fav_current(core)
        asyncio.run(_run_dispatch(core, query))
        assert core.calls == [("fav_current", "")], f"{query!r}: {core.calls}"
    # 「播放收藏」歌单口令等不得误触发
    for query in ("播放收藏", "播放本地收藏"):
        core = _FakeCore()
        _stub_fav_current(core)
        asyncio.run(_run_dispatch(core, query))
        assert all(c[0] != "fav_current" for c in core.calls), f"{query!r}: {core.calls}"


def test_dispatch_cancel_sleep_timer():
    """「取消睡眠定时」「取消定时」命中 cancel_sleep_timer。"""
    import asyncio

    for query in ("取消睡眠定时", "取消定时", "不定时了"):
        core = _FakeCore()
        _stub_sleep_actions(core)
        asyncio.run(_run_dispatch(core, query))
        assert core.calls == [("cancel_sleep_timer", "")], f"{query!r}: {core.calls}"


def test_dispatch_stop_fallback_cancels_timer():
    """未匹配指令的口语停止（小爱已接走）：必须拆定时器 + is_playing=False，
    否则桥接定时器到点自动续播（用户反馈的根因）。"""
    import asyncio

    core = _FakeCore()
    asyncio.run(_run_dispatch(core, "别放啦"))
    assert core.calls == [], "兜底不应执行任何口令动作"
    assert core.device.calls == ["cancel_group"], core.device.calls
    assert core.device.is_playing is False


def test_dispatch_stop_fallback_noop_when_not_playing():
    """没在播放时口语词不触发兜底（无定时器可拆）。"""
    import asyncio

    core = _FakeCore()
    core.device.is_playing = False
    asyncio.run(_run_dispatch(core, "别放啦"))
    assert core.calls == [] and core.device.calls == []


def test_dispatch_stop_fallback_skips_play_intent():
    """含点歌意图词的Query不走停止兜底（「放首别的歌」之类）。"""
    import asyncio

    core = _FakeCore()
    asyncio.run(_run_dispatch(core, "放首别放过的歌"))
    assert core.calls == [] and core.device.calls == []
    assert core.device.is_playing is True


# ---------------- 顺序播放本地歌曲（v3.5.1） ----------------

class _SeqDevStub:
    """match_cmd 用的最小设备桩。"""

    is_playing = True


def _fav_seq_dispatcher():
    """不依赖 xiaomusic 的分发器桩：复刻上游默认表的相关部分。

    「顺序播放」→ set_play_type_seq 排在 key_match_order 前排——正是它
    会把「顺序播放本地歌曲」整句抢成模式切换的根源，必须原样复刻。
    """
    import logging

    from native.dispatch import CommandDispatcher

    class _Cfg:
        key_match_order = ["顺序播放", "播放本地歌曲", "播放列表", "播放"]
        key_word_dict = {
            "顺序播放": "set_play_type_seq",
            "播放本地歌曲": "play_music_list",
            "播放列表": "play_music_list",
            "播放": "play",
        }

        def get_active_cmd_arr(self):
            return []

    class _Core:
        config = _Cfg()
        log = logging.getLogger("test-fav-seq")

    return CommandDispatcher(_Core())


def test_fav_seq_dispatch_beats_upstream_mode_word():
    """「顺序播放本地歌曲」必须判成 play_favorites_seq。

    上游默认词「顺序播放」（set_play_type_seq）在 key_match_order 默认表
    前排，模糊匹配会把整句抢成模式切换（arg=本地歌曲）——音箱什么都不播。
    """
    d = _fav_seq_dispatcher()
    for q in ("顺序播放本地歌曲", "顺序播放本地收藏", "按顺序播放本地歌曲",
              "挨着播放本地收藏", "顺序播放一下本地歌曲"):
        assert d.match_cmd(_SeqDevStub(), q, True) == ("play_favorites_seq", ""), q


def test_fav_seq_does_not_steal_upstream_seq_mode():
    """上游「顺序播放」模式切换与点歌不被误收编（口令都带本地/收藏）。"""
    d = _fav_seq_dispatcher()
    assert d.match_cmd(_SeqDevStub(), "顺序播放", True) == ("set_play_type_seq", "")
    assert d.match_cmd(_SeqDevStub(), "顺序播放周杰伦", True) == ("set_play_type_seq", "周杰伦")
    assert d.match_cmd(_SeqDevStub(), "播放晴天", True) == ("play", "晴天")
    assert d.match_cmd(_SeqDevStub(), "播放本地歌曲", True) == ("play_music_list", "")


def test_fav_seq_keywords_require_local_or_favorite():
    """口令表与兜底正则都必须带「本地/收藏」：绝不误伤模式切换与点歌。"""
    from native.keywords import FAV_SEQ_HINT_RE, KEYWORDS_FAV_SEQ_DEFAULT

    kws = [k.strip() for k in KEYWORDS_FAV_SEQ_DEFAULT.split(",") if k.strip()]
    assert kws, "顺序播放口令表不能为空"
    for kw in kws:
        assert ("本地" in kw) or ("收藏" in kw), f"口令 {kw} 缺本地/收藏限定"
    assert FAV_SEQ_HINT_RE.search("顺序播放一下本地歌曲")
    assert FAV_SEQ_HINT_RE.search("挨着播放收藏")
    assert not FAV_SEQ_HINT_RE.search("顺序播放")        # 上游模式切换
    assert not FAV_SEQ_HINT_RE.search("顺序播放周杰伦")  # 点歌
    assert not FAV_SEQ_HINT_RE.search("播放本地歌曲")    # 乱序歌单口令


def test_fav_seq_action_plays_first_song_in_order(tmp_path):
    """顺序播放动作：切 SEQ 模式（不播报）+ 点名第一首开播。

    第一首必须显式点名：上游 _play_next→get_music 恒取"当前曲的下一首"
    （index+1），空位置会落到第二首——随机模式无感，顺序模式就是跳过
    第一首收藏。
    """
    pytest.importorskip("xiaomusic", reason="需要 xiaomusic 环境（容器内/开发 venv）")
    import asyncio
    import logging
    import types

    from native.core import NativeCore
    from xiaomusic.const import PLAY_TYPE_ALL

    core = NativeCore.__new__(NativeCore)
    core.log = logging.getLogger("test-fav-seq-action")
    core.playlist_seq_name = "本地收藏（顺序）"
    calls: dict = {}

    class _Dev:
        device = types.SimpleNamespace(
            playlist2music={"本地收藏（顺序）": "旧歌"}, cur_music="旧歌")

        async def set_play_type(self, play_type, dotts=True):
            calls["play_type"] = (play_type, dotts)

        async def play_music_list(self, list_name, music_name=""):
            calls["play"] = (list_name, music_name)

        async def do_tts(self, value):
            calls["tts"] = value

    core.device_manager = types.SimpleNamespace(devices={"d1": _Dev()})
    core.music_library = types.SimpleNamespace(music_list={
        "本地收藏": ["乱序A", "乱序B"],
        "本地收藏（顺序）": ["第一首 - 甲", "第二首 - 乙"],
    })
    asyncio.run(core.play_favorites_seq(did="d1"))

    # ALL（播放全部）而非 SEQ：SEQ 触底即停，ALL 触底回卷成整张循环
    assert calls["play_type"] == (PLAY_TYPE_ALL, False), "整张循环模式且不播报切换"
    assert calls["play"] == ("本地收藏（顺序）", "第一首 - 甲"), "从第一首开始"
    assert "tts" not in calls, "正常路径不播报"


def test_fav_seq_action_warns_when_playlist_missing(tmp_path):
    """保序歌单没推下来（首次同步未完成）：明确播报，不静默失败。"""
    pytest.importorskip("xiaomusic", reason="需要 xiaomusic 环境（容器内/开发 venv）")
    import asyncio
    import logging
    import types

    from native.core import NativeCore

    core = NativeCore.__new__(NativeCore)
    core.log = logging.getLogger("test-fav-seq-missing")
    core.playlist_seq_name = "本地收藏（顺序）"
    calls: dict = {}

    class _Dev:
        async def set_play_type(self, play_type, dotts=True):
            calls["play_type"] = True

        async def play_music_list(self, list_name, music_name=""):
            calls["play"] = True

        async def do_tts(self, value):
            calls["tts"] = value

    core.device_manager = types.SimpleNamespace(devices={"d1": _Dev()})
    core.music_library = types.SimpleNamespace(music_list={"本地收藏": ["a - b"]})
    asyncio.run(core.play_favorites_seq(did="d1"))

    assert "play_type" not in calls and "play" not in calls
    assert "还没准备好" in (calls.get("tts") or ""), "缺歌单要明确播报"


# ---------------- 保序歌单保护（v3.6.2 修「顺序播放从心痛2009开始」） ----------------

def test_seq_order_guard_installed_before_first_playlist_gen():
    """guard 必须装在首次 gen_all_music_list 之前：入库那一刻上游就在排序。"""
    install = CORE.index("_install_seq_playlist_order_guard()")
    first_gen = CORE.index("self.music_library.gen_all_music_list()")
    assert install < first_gen, "guard 晚于首次歌单生成，收藏顺序已经丢了"


def test_seq_order_guard_skips_upstream_name_sort():
    """保序歌单必须躲开上游两处按歌名的字典序重排。

    2026-10-28 实测：282 首收藏按 Unicode 码位排序后第 0 位是
    「欢子 - 心痛2009」，与用户听到的「顺序播放从心痛2009开始」完全吻合——
    收藏顺序在入库那一刻就被覆盖，顺序播放等于没生效。
    上游两处排序（music_library.py:181 入库、device_player.py:245 取下一曲）
    都以 is_online_music() 为开关，guard 因此把保序歌单视为网络歌单。
    """
    pytest.importorskip("xiaomusic", reason="需要 xiaomusic 环境（容器内/开发 venv）")
    import logging

    from native.core import NativeCore

    core = NativeCore.__new__(NativeCore)
    core.log = logging.getLogger("test-seq-guard")
    core.playlist_seq_name = "本地收藏（顺序）"

    class _ML:
        musics = {
            "本地收藏（顺序）": ["贺一航 - 请先说你好", "欢子 - 心痛2009"],
            "本地收藏": ["乱序B", "乱序A"],
        }

        def is_online_music(self, name):
            return name.startswith("_online_")

    ml = _ML()
    core.music_library = ml
    core._install_seq_playlist_order_guard()

    def upstream_sort(list_name):
        """复刻上游两处的排序条件与效果（custom_sort_key 即字典序）。"""
        if not ml.is_online_music(list_name):
            ml.musics[list_name].sort()
        return ml.musics[list_name]

    assert upstream_sort("本地收藏（顺序）") == [
        "贺一航 - 请先说你好", "欢子 - 心痛2009"
    ], "收藏顺序被上游按歌名重排覆盖"
    # 其它歌单行为保持不变（乱序歌单仍按名字排序，不误伤历史行为）
    assert upstream_sort("本地收藏") == ["乱序A", "乱序B"]
    # 真正的网络歌单判定不受影响
    assert ml.is_online_music("_online_iwp_love") is True
    # 歌手合辑临时歌单同样要保住打乱顺序（同一 guard 集合）
    core._order_guard_names.add("__singer__周杰伦")
    assert ml.is_online_music("__singer__周杰伦") is True
    # 歌单名未下发时（playlist_seq_name 为空）不做任何特殊对待
    core.playlist_seq_name = ""
    assert ml.is_online_music("本地收藏（顺序）") is False
    assert ml.is_online_music("__singer__周杰伦") is True, "临时歌单不依赖 seq_name"


# ---------------- 按歌手播本地收藏（2026-10-28） ----------------

def test_singer_fav_dispatch_extracts_singer():
    """「播放X的本地收藏歌曲」类口令：命中 play_singer_favorites 且歌手名正确。"""
    d = _fav_seq_dispatcher()
    cases = {
        "播放周杰伦的本地收藏歌曲": "周杰伦",
        "播放周杰伦的本地收藏": "周杰伦",
        "播放周杰伦本地收藏": "周杰伦",
        "来点五月天的收藏": "五月天",
        "放几首林俊杰本地歌": "林俊杰",
        "帮我播放陈奕迅的收藏歌曲": "陈奕迅",
        "想听王菲的本地音乐": "王菲",
        "放一下张学友的本地歌曲": "张学友",
    }
    for q, singer in cases.items():
        assert d.match_cmd(_SeqDevStub(), q, True) == ("play_singer_favorites", singer), q


def test_singer_fav_does_not_steal_other_commands():
    """不带歌手的歌单口令、泛指词、点歌、顺序播放都不能被这条口令抢走。"""
    d = _fav_seq_dispatcher()
    for q in ("播放本地收藏歌曲", "播放本地歌曲", "播放收藏", "播放本地音乐"):
        assert d.match_cmd(_SeqDevStub(), q, True)[0] != "play_singer_favorites", q
    for q in ("播放全部收藏", "播放我的本地收藏", "播放所有本地歌曲"):
        assert d.match_cmd(_SeqDevStub(), q, True)[0] != "play_singer_favorites", q
    assert d.match_cmd(_SeqDevStub(), "播放周杰伦的晴天", True) == ("play", "周杰伦的晴天")
    assert d.match_cmd(_SeqDevStub(), "顺序播放本地收藏", True) == ("play_favorites_seq", "")


def test_singer_fav_action_shuffles_only_that_singer():
    """歌手合辑：只收该歌手的收藏、随机打乱进临时歌单、整张循环播放。"""
    pytest.importorskip("xiaomusic", reason="需要 xiaomusic 环境（容器内/开发 venv）")
    import asyncio
    import logging
    import types

    from native.core import SINGER_PLAYLIST_PREFIX, NativeCore
    from xiaomusic.const import PLAY_TYPE_ALL

    core = NativeCore.__new__(NativeCore)
    core.log = logging.getLogger("test-singer-fav")
    core.playlist_seq_name = "本地收藏（顺序）"
    core._order_guard_names = set()
    calls: dict = {}

    class _Dev:
        async def set_play_type(self, play_type, dotts=True):
            calls["play_type"] = (play_type, dotts)

        async def play_music_list(self, list_name, music_name=""):
            calls["play"] = (list_name, music_name)

        async def do_tts(self, value):
            calls["tts"] = value

    core.device_manager = types.SimpleNamespace(devices={"d1": _Dev()})
    hits = ["周杰伦 - 晴天", "周杰伦 - 稻香", "周杰伦 - 七里香"]
    lib = types.SimpleNamespace(music_list={
        "本地收藏（顺序）": ["周杰伦 - 晴天", "五月天 - 倔强", "周杰伦 - 稻香",
                             "周杰伦 - 七里香", "陈奕迅 - 十年"],
    })
    core.music_library = lib
    asyncio.run(core.play_singer_favorites(did="d1", arg1="周杰伦"))

    list_name = f"{SINGER_PLAYLIST_PREFIX}周杰伦"
    assert list_name in lib.music_list, "要建临时歌单（只含该歌手）"
    assert sorted(lib.music_list[list_name]) == sorted(hits), "别人的歌不能混进来"
    assert list_name in core._order_guard_names, "临时歌单必须登记进保序集合"
    assert calls["play_type"] == (PLAY_TYPE_ALL, False), "整张循环且不播报切换"
    assert calls["play"] == (list_name, lib.music_list[list_name][0]), "从打乱后的第一首开播"
    assert "tts" not in calls, "正常路径不播报"


def test_singer_fav_action_tts_when_singer_absent():
    """收藏里没有这个歌手：明确播报，不切模式也不开播。"""
    pytest.importorskip("xiaomusic", reason="需要 xiaomusic 环境（容器内/开发 venv）")
    import asyncio
    import logging
    import types

    from native.core import NativeCore

    core = NativeCore.__new__(NativeCore)
    core.log = logging.getLogger("test-singer-fav-miss")
    core.playlist_seq_name = "本地收藏（顺序）"
    core._order_guard_names = set()
    calls: dict = {}

    class _Dev:
        async def set_play_type(self, play_type, dotts=True):
            calls["play_type"] = True

        async def play_music_list(self, list_name, music_name=""):
            calls["play"] = True

        async def do_tts(self, value):
            calls["tts"] = value

    core.device_manager = types.SimpleNamespace(devices={"d1": _Dev()})
    core.music_library = types.SimpleNamespace(music_list={
        "本地收藏（顺序）": ["周杰伦 - 晴天"],
    })
    asyncio.run(core.play_singer_favorites(did="d1", arg1="张信哲"))

    assert "play_type" not in calls and "play" not in calls
    assert "没有张信哲" in (calls.get("tts") or "")



def test_build_playlist_emits_shuffled_and_ordered_lists(tmp_path, monkeypatch):
    """两份同曲歌单：乱序在前（空参数口令取第一个），保序在后（顺序播放入口）。

    顺序不能反：MusicLibrary 按 JSON 顺序入库，「播放收藏」空参数模糊匹配
    取第一个歌单——保序的排在前面会让乱序口令变成顺序播放。
    """
    bridge = _fresh_bridge(tmp_path, monkeypatch)
    bridge.CFG["nas_ip"] = "192.168.x.x"
    favs = [
        {"guid": f"g{i:02d}", "title": f"歌{i}", "artists": [{"name": f"手{i}"}]}
        for i in range(12)
    ]
    playlist = bridge.build_playlist(favs)

    assert len(playlist) == 2
    rnd, seq = playlist
    assert rnd["name"] == bridge.CFG["playlist_name"] == "本地收藏"
    assert seq["name"] == bridge.CFG["playlist_seq_name"] == "本地收藏（顺序）"
    rnd_names = [m["name"] for m in rnd["musics"]]
    seq_names = [m["name"] for m in seq["musics"]]
    assert seq_names == [f"手{i} - 歌{i}" for i in range(12)], "保序歌单必须严格按收藏顺序"
    assert sorted(rnd_names) == sorted(seq_names), "两份歌单必须同曲"
    assert rnd_names != seq_names, "乱序歌单不应与保序相同（12 首全同序概率可忽略）"


def test_bridge_push_config_forwards_seq_playlist_name(tmp_path, monkeypatch):
    """push_playlist 必须把保序歌单名传给引擎（顺序播放据此定位歌单）。"""
    assert "playlist_seq_name" in APP_PY
    assert 'CFG.get("playlist_seq_name"' in APP_PY


def test_bridge_config_merges_defaults_over_file(tmp_path, monkeypatch):
    """老安装的配置文件缺新键：默认值必须打底（3.5.1 实测 KeyError 500）。

    load_json 读到文件就整份返回，新增默认键（playlist_seq_name）对老安装
    缺席，do_sync 直接 KeyError——歌单停更、顺序播放不可用。
    """
    conf = tmp_path / "bridge"
    conf.mkdir(parents=True)
    # 老配置文件：只有旧键（模拟 3.5.0 及以前写出的 config.json）
    (conf / "config.json").write_text(
        '{"nas_ip": "10.0.0.1", "playlist_name": "本地收藏"}', encoding="utf-8")
    bridge = _fresh_bridge(tmp_path, monkeypatch)

    assert bridge.CFG["nas_ip"] == "10.0.0.1", "配置文件的值优先"
    assert bridge.CFG["playlist_name"] == "本地收藏"
    assert bridge.CFG["playlist_seq_name"] == "本地收藏（顺序）", "新键必须由默认值打底"
    # build_playlist 不再抛 KeyError，且两份歌单都在
    playlist = bridge.build_playlist([
        {"guid": "g1", "title": "晴天", "artists": [{"name": "周杰伦"}]},
    ])
    assert [p["name"] for p in playlist] == ["本地收藏", "本地收藏（顺序）"]

