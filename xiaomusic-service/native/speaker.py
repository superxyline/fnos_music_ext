"""小爱音箱控制兼容层（3.8.7）：型号名单、预停、打断、状态解析、续播估算。

纯逻辑（不 import xiaomusic / miservice），便于单测。依据来自上游与同生态项目
实机踩坑：

- **Music API 型号名单**（songloft-plugin-miot DEFAULT_MUSIC_API_MODELS 22 个 ⊇
  上游 xiaomusic 0.6.1 的 8 个）：Pro/Sound 等固件只认 `player_play_music`，
  走直链就是「日志 Playing 但音箱无声」。用户可用双清单显式启用/禁用，优先级
  显式禁用 > 显式启用 > 全局 use_music_api/continue_play > 内置默认表。
- **K03 预停**：K03（小爱音箱儿童版）在播放中直接收 REPLACE_ALL 只停旧播、
  不拉新流，走 Music API 前必须先 pause→stop，且要等歌词查询（audio_id）完成后
  才发。
- **两轮打断**：L05b 被打断回答后仍会继续播故事，必须隔 ~600ms 再 pause→stop
  一次；HD 等型号 stop 返回非零但可能已停，需要回读两次新状态（0/2/3）才继续。
  `success:true` 只代表指令被接受，不证明已静音。
- **播报计时**：L05B 这类音箱放之前会先试探多次，播报可能在出声前就被当成播完；
  TTS 计时必须等「设备真正来取流」后再起算（见 app.patch_tts_timer）。
"""

from __future__ import annotations

# 走 player_play_music（Music API）的默认型号（22 个，去重并集）
DEFAULT_MUSIC_API_MODELS: tuple[str, ...] = (
    "X08C", "X08E", "X8S", "X8F", "X4B", "LX05",
    "OH11", "OH2", "OH2P", "X6A", "LX04",
    "L05B", "L05C", "LX06", "L06A",
    "X08A", "X10A", "L15A", "L16A", "L17A",
    "K03", "QH2P",
)
_MUSIC_API_SET = frozenset(DEFAULT_MUSIC_API_MODELS)

# 走 Music API 前仍需 pause→stop 预停的型号
PRE_STOP_MODELS = frozenset({"K03"})

# player_get_status 里 info.status 的非播放态（0 未播放 / 2 暂停 / 3 停止）
IDLE_STATUS = frozenset({0, 2, 3})

# 打断小爱回答的固定参数（songloft interrupt-answer 实测）
INTERRUPT_ROUNDS = 2
INTERRUPT_GAP_S = 0.6          # 两轮之间等待固件落定（原 2000ms，收敛到 600ms）
INTERRUPT_READBACK_DELAY_S = 0.7  # 非零回执后回读新状态的间隔
INTERRUPT_READBACK_TRIES = 2

# 闲聊后断点续播
RESUME_AHEAD_S = 1.5           # 从断点前 1.5 秒重推
RESUME_POLL_S = 0.9            # 有人说话/刚停时加快轮询
RESUME_MIN_WAIT_S = 1.5
RESUME_MAX_WAIT_S = 15.0
RESUME_CHAT_CHARS_PER_S = 5.0  # 上游 reset_timer_when_answer 的口径：字数/5 秒


def norm_hw(hardware: str | None) -> str:
    """型号统一大写去空格（上游表用大写；设备上报偶有空白）。"""
    return str(hardware or "").strip().upper().replace(" ", "")


def norm_models(values) -> frozenset[str]:
    """把配置里的型号列表（list / 逗号分隔字符串）归一化成集合。"""
    if not values:
        return frozenset()
    if isinstance(values, str):
        raw = values.replace("，", ",").split(",")
    elif isinstance(values, (list, tuple, set, frozenset)):
        raw = list(values)
    else:
        return frozenset()
    out = {norm_hw(v) for v in raw}
    out.discard("")
    return frozenset(out)


def want_music_api(
    hardware: str | None,
    *,
    enabled=(),
    disabled=(),
    force_all: bool = False,
) -> bool:
    """是否对该型号走 Music API（player_play_music）。

    优先级：显式禁用 > 显式启用 > 全局 force_all（config.use_music_api /
    continue_play）> 内置默认表。显式禁用可以压过全局开关——某些 Pro 型号
    ROM 更新后 Music API 反而更脆弱，用户要能自救。
    """
    hw = norm_hw(hardware)
    dis = norm_models(disabled)
    en = norm_models(enabled)
    if hw in dis:
        return False
    if hw in en:
        return True
    if force_all:
        return True
    return hw in _MUSIC_API_SET


def needs_pre_stop(hardware: str | None) -> bool:
    """走 Music API 前是否需要先 pause→stop 预停（K03）。"""
    return norm_hw(hardware) in PRE_STOP_MODELS


def parse_player_status(payload) -> "int | None":
    """从 mina player_get_status 返回里解析设备状态码（status）。

    返回 1 = 播放中；0/2/3 = 非播放态；None = 解析不了（不能当证据）。
    兼容 info 是 JSON 字符串或已解析 dict 两种形态。
    """
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    info = data.get("info")
    if isinstance(info, str):
        try:
            import json

            info = json.loads(info)
        except Exception:  # noqa: BLE001
            return None
    if not isinstance(info, dict):
        return None
    status = info.get("status")
    if isinstance(status, bool):
        return None
    if isinstance(status, (int, float)):
        return int(status)
    if isinstance(status, str) and status.strip().lstrip("-").isdigit():
        return int(status.strip())
    return None


def is_idle_status(status: "int | None") -> bool:
    return status is not None and status in IDLE_STATUS


def stop_ack_ok(result) -> bool:
    """判断 player_stop 回执是否"成功"。

    mina 成功一般是 {"code": 0, ...} 或 None（miservice 直接返回 body）；
    回执非零不代表一定没停（HD 型实测会实际停下但返回非零）→ 调用方需回读。
    """
    if result is None:
        return True  # miservice 的 player_stop 成功时可能返回空
    if isinstance(result, dict):
        code = result.get("code")
        if code is None:
            return True
        try:
            return int(code) == 0
        except (TypeError, ValueError):
            return bool(code) is False
    if isinstance(result, bool):
        return result
    if isinstance(result, (int, float)):
        return int(result) == 0
    if isinstance(result, str):
        s = result.strip().lower()
        return s in ("", "ok", "success", "true", "0")
    return True


def tts_api_candidates(current: str | None) -> tuple[str, str]:
    """TTS 推流接口尝试顺序（music_api ↔ url）。

    current 是上次记住的可用接口；没有记录时先 music_api（名单内设备）再 url。
    返回 (首选, 备选)。
    """
    c = str(current or "").strip().lower()
    if c in ("url", "play_url"):
        return ("url", "music_api")
    return ("music_api", "url")


def estimate_chat_wait_seconds(text: str) -> float:
    """按小爱回答字数估算播报时长（上游 reset_timer_when_answer 口径 + 缓冲）。"""
    n = len(str(text or "").strip())
    sec = n / RESUME_CHAT_CHARS_PER_S + 1.5
    return max(RESUME_MIN_WAIT_S, min(RESUME_MAX_WAIT_S, sec))


def estimate_elapsed(started_at: float, paused_total: float, now: float) -> float:
    """服务端计时：已播秒数（音箱不回报真实进度，只能按时间推）。"""
    if not started_at or started_at <= 0:
        return 0.0
    return max(0.0, float(now) - float(started_at) - max(0.0, float(paused_total or 0)))


def resume_start_seconds(elapsed: float) -> float:
    """重推起点：断点前 1.5 秒（不小于 0，且留一点回放余量）。"""
    return max(0.0, float(elapsed) - RESUME_AHEAD_S)
