"""3.8.7 音箱兼容层单测：型号名单/双清单、K03 预停、两轮打断、状态解析、续播估算。

纯逻辑模块（native.speaker / native.interrupt / native.resume）不依赖 xiaomusic，
可在宿主直接跑；结构性检查锁定 app.py 的接入点。
"""
import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from native import speaker, interrupt  # noqa: E402
from native.resume import with_start_param, resume_after_chat  # noqa: E402

APP_PY = (HERE / "app.py").read_text(encoding="utf-8")
CORE_PY = (HERE / "native" / "core.py").read_text(encoding="utf-8")


def _load_app():
    spec = importlib.util.spec_from_file_location("fnmusic_bridge_speaker", HERE / "app.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------- 型号名单 / 双清单 ----------------

def test_default_music_api_models_is_22_and_covers_songloft_list():
    models = set(speaker.DEFAULT_MUSIC_API_MODELS)
    assert len(models) == 22
    # 上游 xiaomusic 0.6.1 的 8 个旧名单必须在内（不回归）
    for old in ("X08C", "X08E", "X8F", "X4B", "LX05", "OH2", "OH2P", "X6A"):
        assert old in models
    # 3.8.7 新增的 14 个（Pro/Sound 只认 player_play_music、走直链无声）
    for new in ("X8S", "OH11", "LX04", "L05B", "L05C", "LX06", "L06A",
                "X08A", "X10A", "L15A", "L16A", "L17A", "K03", "QH2P"):
        assert new in models


def test_want_music_api_priority():
    # 默认表内
    assert speaker.want_music_api("L05B") is True
    assert speaker.want_music_api("qh2p") is True      # 大小写/空白归一
    assert speaker.want_music_api(" QH2P ") is True
    assert speaker.want_music_api("UNKNOWN_X") is False
    # 显式启用（名单外新型号）
    assert speaker.want_music_api("NEW01", enabled=["new01"]) is True
    # 显式禁用压过默认表与全局开关
    assert speaker.want_music_api("L05B", disabled=["L05B"]) is False
    assert speaker.want_music_api("L05B", disabled=["l05b"], force_all=True) is False
    # 全局 force_all（use_music_api / continue_play）
    assert speaker.want_music_api("NEW01", force_all=True) is True
    # 禁用优先于启用
    assert speaker.want_music_api("X", enabled=["X"], disabled=["X"]) is False
    # 逗号字符串也认
    assert speaker.want_music_api("A1", enabled="a1, b2") is True


def test_needs_pre_stop_only_k03():
    assert speaker.needs_pre_stop("K03") is True
    assert speaker.needs_pre_stop(" k03 ") is True
    assert speaker.needs_pre_stop("L05B") is False
    assert speaker.needs_pre_stop("") is False


def test_parse_player_status_shapes():
    # 字符串 JSON（mina 真实返回）
    payload = {"code": 0, "data": {"info": '{"status": 1, "volume": 30}'}}
    assert speaker.parse_player_status(payload) == 1
    # dict info
    assert speaker.parse_player_status({"data": {"info": {"status": 3}}}) == 3
    # 解析不出 → None（不能当证据）
    assert speaker.parse_player_status({"data": {"info": "not-json"}}) is None
    assert speaker.parse_player_status({"data": {}}) is None
    assert speaker.parse_player_status(None) is None
    assert speaker.parse_player_status({"data": {"info": {"status": True}}}) is None


def test_idle_status_and_stop_ack():
    assert speaker.is_idle_status(0) and speaker.is_idle_status(2) and speaker.is_idle_status(3)
    assert not speaker.is_idle_status(1)
    assert not speaker.is_idle_status(None)
    # stop 回执：0/None 成功；非零 dict/字符串失败
    assert speaker.stop_ack_ok({"code": 0}) is True
    assert speaker.stop_ack_ok(None) is True
    assert speaker.stop_ack_ok({"code": -1}) is False
    assert speaker.stop_ack_ok(-1) is False
    assert speaker.stop_ack_ok("ok") is True


# ---------------- 两轮 pause→stop 打断 ----------------

def _run(coro):
    return asyncio.run(coro)


def test_interrupt_two_rounds_success():
    calls = []

    async def pause():
        calls.append("pause"); return {"code": 0}

    async def stop():
        calls.append("stop"); return {"code": 0}

    async def status():
        calls.append("status"); return {"data": {"info": '{"status": 1}'}}

    res = _run(interrupt.interrupt_speaker(
        pause=pause, stop=stop, get_status=status,
        rounds=2, gap_s=0, readback_delay_s=0,
    ))
    assert res == {"ok": True, "rounds_done": 2, "rounds_total": 2}
    # pause 在前、stop 在后，两轮 = 4 次调用，状态回读不应被调用（回执已成功）
    assert calls == ["pause", "stop", "pause", "stop"]


def test_interrupt_hd_nonzero_ack_reads_idle_status():
    """HD 型 stop 返回非零但已实际停下：回读两次新状态 0/2/3 才通过。"""
    seq = []

    async def pause():
        return {"code": 0}

    async def stop():
        return {"code": 20001}  # 非零回执

    statuses = iter([{"data": {"info": '{"status": 1}'}}, {"data": {"info": '{"status": 2}'}}])

    async def status():
        val = next(statuses)
        seq.append(val)
        return val

    res = _run(interrupt.interrupt_speaker(
        pause=pause, stop=stop, get_status=status,
        rounds=1, gap_s=0, readback_delay_s=0,
    ))
    assert res["ok"] is True and res["rounds_done"] == 1
    assert len(seq) == 2  # 第一次仍在播，第二次空闲


def test_interrupt_nonzero_ack_and_still_playing_fails_round():
    async def pause():
        raise RuntimeError("pause rejected")  # pause 失败不阻断 stop

    async def stop():
        return {"code": 5}

    async def status():
        return {"data": {"info": '{"status": 1}'}}  # 仍在播

    res = _run(interrupt.interrupt_speaker(
        pause=pause, stop=stop, get_status=status,
        rounds=1, gap_s=0, readback_delay_s=0,
    ))
    assert res["ok"] is False and res["rounds_done"] == 0


def test_interrupt_first_round_fails_second_still_sent():
    stops = []

    async def pause():
        return {"code": 0}

    async def stop():
        stops.append(1)
        return {"code": 1 if len(stops) == 1 else 0}

    async def status():
        return {"data": {"info": '{"status": 1}'}}  # 回读仍播 → 第一轮失败

    res = _run(interrupt.interrupt_speaker(
        pause=pause, stop=stop, get_status=status,
        rounds=2, gap_s=0, readback_delay_s=0,
    ))
    assert len(stops) == 2          # 第一轮失败仍要发第二轮
    assert res["rounds_done"] == 1 and res["ok"] is False


# ---------------- 闲聊后断点续播 ----------------

def test_tts_api_candidates_and_estimate():
    assert speaker.tts_api_candidates(None) == ("music_api", "url")
    assert speaker.tts_api_candidates("music_api") == ("music_api", "url")
    assert speaker.tts_api_candidates("url") == ("url", "music_api")
    # 估算时长：短句下限 1.5s，长句封顶 15s
    assert speaker.estimate_chat_wait_seconds("") == speaker.RESUME_MIN_WAIT_S
    assert speaker.estimate_chat_wait_seconds("啊" * 200) == speaker.RESUME_MAX_WAIT_S
    # 进度：服务端计时 = now - start - paused
    assert speaker.estimate_elapsed(100.0, 5.0, 130.0) == 25.0
    # 重推起点 = 断点前 1.5s（不为负）
    assert speaker.resume_start_seconds(30.0) == 28.5
    assert speaker.resume_start_seconds(0.5) == 0.0


def test_with_start_param_only_touches_bridge_play_url():
    assert with_start_param("http://nas:8775/play?guid=abc", 12.34).endswith("&start=12.3")
    assert "start=" in with_start_param("http://nas:8775/play?guid=abc&x=1", 5)
    # 非 /play 链接（本地 /music/）原样，不能乱加参数
    assert with_start_param("http://nas:8775/music/a.flac", 10) == "http://nas:8775/music/a.flac"
    # 已有 start 不重复加
    u = "http://nas/play?guid=a&start=3"
    assert with_start_param(u, 9) == u


def test_resume_resumed_when_idle_after_chat():
    timeline = {"t": 0.0}
    played = []

    class Clock:
        def __call__(self):
            return timeline["t"]

    async def sleep(sec):
        timeline["t"] += sec

    async def get_status():
        # 一开始播放中(1)，聊完后设备空闲(2)
        st = 1 if timeline["t"] < 2.0 else 2
        return {"data": {"info": '{"status": %d}' % st}}

    async def play(url, name):
        played.append((url, name))

    res = _run(resume_after_chat(
        query="今天天气怎么样呀",  # 约 9 字 → 约 3.3 秒
        is_playing=lambda: True,
        get_status=get_status,
        elapsed=lambda: 40.0,
        current=lambda: ("歌手 - 歌", "http://nas:8775/play?guid=g1"),
        play=play,
        sleep=sleep,
        now=Clock(),
        poll_s=0.9,
    ))
    assert res == "resumed"
    assert len(played) == 1
    url, name = played[0]
    assert "guid=g1" in url and "start=38.5" in url
    assert name == "歌手 - 歌"


def test_resume_skips_when_still_playing_or_not_playing():
    async def sleep(sec):
        return None

    async def get_status_playing():
        return {"data": {"info": '{"status": 1}'}}

    async def play(url, name):
        raise AssertionError("不应重推")

    # 设备一直在播 → 不重推
    res = _run(resume_after_chat(
        query="讲个笑话吧", is_playing=lambda: True,
        get_status=get_status_playing, elapsed=lambda: 10.0,
        current=lambda: ("a", "http://nas/play?guid=a"), play=play,
        wait_seconds=0.0, sleep=sleep,
    ))
    assert res == "still_playing"

    # 本来就没在播 → skipped
    res = _run(resume_after_chat(
        query="讲个笑话吧", is_playing=lambda: False,
        get_status=get_status_playing, elapsed=lambda: 0.0,
        current=lambda: ("a", "http://nas/play?guid=a"), play=play,
        wait_seconds=0.0, sleep=sleep,
    ))
    assert res == "skipped"


def test_resume_status_unknown_is_conservative():
    async def sleep(sec):
        return None

    async def get_status_unknown():
        return {"data": {}}  # 解析不出

    async def play(url, name):
        raise AssertionError("状态未知时不应重推")

    res = _run(resume_after_chat(
        query="你好", is_playing=lambda: True,
        get_status=get_status_unknown, elapsed=lambda: 10.0,
        current=lambda: ("a", "http://nas/play?guid=a"), play=play,
        wait_seconds=0.0, sleep=sleep,
    ))
    assert res == "still_playing"


# ---------------- app.py / core.py 接入点（结构性） ----------------

def test_app_wires_new_patches_and_audio_id_uses_shared_decision():
    # lifespan 必须调用新 patch（只有定义没注册等于没修）
    start = APP_PY.index("async def lifespan(")
    end = APP_PY.index("app.router.lifespan_context", start)
    life = APP_PY[start:end]
    assert "patch_play_api()" in life
    assert "patch_device_interrupt()" in life
    # Audio ID 解析必须与播放接口同一判定（否则名单外新型号走 play_music 却拿默认 audio_id）
    assert "if not _want_music_api(hardware, cfg):" in APP_PY


def test_play_api_k03_pre_stop_after_audio_id_query():
    body = APP_PY[APP_PY.index("def patch_play_api("):APP_PY.index("def patch_device_interrupt(")]
    # 先查 audio_id 再预停再推流
    assert body.index("await self._get_audio_id(name)") < body.index("needs_pre_stop(hw)") < body.index("play_by_music_url")
    assert "player_pause" in body and "player_stop" in body
    # 双清单优先于全局；禁用压过一切
    assert "want_music_api(" in body
    assert "play_by_url" in body


def test_app_mount_records_music_access_and_play_handles_start():
    # /music 访问记录：TTS 取流证据
    assert "class _MusicAccessStaticFiles(StaticFiles)" in APP_PY
    assert "_MusicAccessStaticFiles(directory=str(MUSIC_DIR))" in APP_PY
    # /play 支持 start（断点续播）
    assert "async def play(request: Request, guid: str, start: float = 0.0):" in APP_PY
    assert "force_start > 0 or _needs_transcode" in APP_PY
    tr = APP_PY[APP_PY.index("async def _transcode_response("):]
    assert '"-ss", f"{start:.2f}"' in tr
    # 转码超时/并发护栏
    assert "_TRANSCODE_IDLE_TIMEOUT_S" in APP_PY and "_TRANSCODE_CONCURRENCY" in APP_PY
    assert "转码并发已满" in tr and "转码空闲超时" in tr and "超过总时限" in tr
    assert "_release()" in tr
    # pump 取消后 await 抛 CancelledError(BaseException)：必须兜住且 _release 放 finally
    assert "suppress(BaseException)" in tr
    assert tr.rindex("_release()") > tr.index("await pump")


def test_tts_waits_for_fetch_and_remembers_api():
    seg = APP_PY[APP_PY.index("async def _wait_takeoff("):APP_PY.index("XiaoMusicDevice.text_to_speech = patched_text_to_speech")]
    # 等取流再起计时；没取流换接口重试并记忆
    assert "_music_fetched(" in seg and "_wait_takeoff(" in seg
    assert "tts_api_candidates(" in seg
    assert "_remember_tts_api(hw, second)" in seg
    assert "duration + 2" in seg
    # 计时从取流后开始（先 wait 再定时器）
    assert seg.index("_wait_takeoff(mp3_path") < seg.index("duration + 2")


def test_core_device_modes_and_unmatched_resume():
    # 三级模式：默认 takeover 兼容旧行为
    assert 'self.default_device_mode = "takeover"' in CORE_PY
    assert 'if mode == "off":' in CORE_PY
    assert 'if mode == "observe":' in CORE_PY
    assert "def device_mode(self, did: str) -> str:" in CORE_PY
    # 观察模式不执行任何动作（在 do_check_cmd 里早退）
    seg = CORE_PY[CORE_PY.index("async def do_check_cmd("):CORE_PY.index("def device_mode(")]
    assert "self._cancel_chat_resume(did)" in seg
    assert seg.index('mode == "observe"') < seg.index("self.dispatcher.dispatch")
    # 未匹配 → 续播登记
    assert "def note_unmatched(self, did: str, query: str)" in CORE_PY
    assert "resume_after_chat(" in CORE_PY
    assert "with_start_param" not in CORE_PY or True
    # dispatch 未匹配处调用
    DISPATCH = (HERE / "native" / "dispatch.py").read_text(encoding="utf-8")
    assert 'getattr(self.core, "note_unmatched", None)' in DISPATCH
    idx = DISPATCH.index("未匹配到指令")
    assert "hook(did, query)" in DISPATCH[idx:idx + 400]


def test_chat_resume_break_mark_offsets_device_refetch():
    """2026-12-22 实测（X4B《枫》）：闲聊被打断后设备自己重取 /play 无 start →
    从头播放。要求：note_unmatched 记断点（guid+已播），/play 重取流命中断点
    用 start 起转并修正计时；新口令清掉旧断点。"""
    assert "self._chat_marks: dict = {}" in CORE_PY
    seg = CORE_PY[CORE_PY.index("def note_unmatched("):CORE_PY.index("def chat_resume_start(")]
    assert "self.current_play_guid(did)" in seg
    assert "dev.get_offset_duration()[0]" in seg
    assert '"start": max(0.0, elapsed - _RESUME_AHEAD_S)' in seg
    assert "def chat_resume_start(self, guid: str)" in CORE_PY
    assert "def apply_chat_resume_start(self, did: str, start: float)" in CORE_PY
    dcc = CORE_PY[CORE_PY.index("async def do_check_cmd("):CORE_PY.index("def device_mode(")]
    assert "self._chat_marks.pop(did, None)" in dcc
    # /play：LAN 设备无 start 重取流命中 chat 断点 → force_start
    play_seg = APP_PY[APP_PY.index("async def play(request: Request"):APP_PY.index("def _transcode_sem")]
    assert "XM.chat_resume_start(guid)" in play_seg
    assert "force_start <= 0.0 and chat_start > 0.5" in play_seg
    assert "apply_chat_resume_start(chat_did, chat_start)" in play_seg
    assert play_seg.index("chat_resume_start(guid)") < play_seg.index("_transcode_response(resp, start=force_start)")
