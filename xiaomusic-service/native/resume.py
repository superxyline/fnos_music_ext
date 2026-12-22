"""闲聊后断点续播（3.8.7）。

场景：正在播桥接推的歌，用户和小爱闲聊一句。小爱的回答会「抢麦」把音乐停掉；
回答结束后（按字数估算 / 看到设备回到空闲态）从断点前 1.5 秒重新推同一首歌。

约定（与 trackferry 实测一致）：
- 只有未匹配任何口令的对话才触发；用户主动暂停/停止/切歌会取消续播（见 core）。
- 进度由服务端计时（音箱不回报真实进度）：elapsed = now - start_time - paused_total。
- 重推时给桥接 `/play?guid=...` URL 追加 `start=<秒>`，由 /play 用 ffmpeg -ss 从该
  位置转码（见 xiaomusic-service/app.py 的 `_transcode_response` / `play`）。
"""
from __future__ import annotations

import asyncio
import logging
import urllib.parse

from .speaker import (
    RESUME_MIN_WAIT_S,
    RESUME_POLL_S,
    estimate_chat_wait_seconds,
    is_idle_status,
    parse_player_status,
    resume_start_seconds,
)

log = logging.getLogger("bridge")


def with_start_param(url: str, seconds: float) -> str:
    """给桥接 /play?guid=... URL 追加 start=<秒>（其它 URL 原样返回）。"""
    if not url or "start=" in url:
        return url
    if "/play?" not in url:
        return url
    sec = max(0.0, float(seconds))
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}start={sec:.1f}"


async def resume_after_chat(
    *,
    query: str,
    is_playing,
    get_status,
    elapsed,
    current,
    play,
    wait_seconds: float | None = None,
    poll_s: float = RESUME_POLL_S,
    sleep=asyncio.sleep,
    now=None,
) -> str:
    """等待小爱说完并把被打断的歌从断点前重推。

    参数（全部注入，便于单测）：
      is_playing() -> bool       桥接视角是否仍在播放
      get_status() -> payload    async，mina player_get_status 返回（可为 None）
      elapsed() -> float         服务端计时：按未被打断计算的已播秒数
      current() -> (name, url)   当前曲名与推流 URL（无则 ("", "")）
      play(url, name) -> None    async，重推（走设备播放接口）
    返回："skipped" | "still_playing" | "resumed" | "failed"
    """
    if not is_playing():
        return "skipped"
    name, url = current()
    if not url:
        return "skipped"

    wait = estimate_chat_wait_seconds(query) if wait_seconds is None else max(0.0, float(wait_seconds))
    import time as _time

    started = (_time.monotonic() if now is None else float(now()))

    async def _status():
        try:
            return parse_player_status(await get_status())
        except Exception:  # noqa: BLE001
            return None

    # 1) 等小爱说完：估算时长内每 poll_s 读一次状态，一看到空闲（且过了最短等待）就收手
    while True:
        spent = (_time.monotonic() if now is None else float(now())) - started
        if spent >= wait:
            break
        await sleep(min(poll_s, max(0.0, wait - spent)))
        st = await _status()
        spent = (_time.monotonic() if now is None else float(now())) - started
        if is_idle_status(st) and spent >= RESUME_MIN_WAIT_S:
            break

    # 2) 结束时判断：设备明确空闲 = 被打断了；仍在播(1) = 不需要；未知 = 保守不重推
    st = await _status()
    if st is not None and not is_idle_status(st):
        if st == 1:
            log.info("[resume] 闲聊结束设备仍在播，无需重推 did 静默")
        return "still_playing"
    if st is None:
        # 状态读不到：用“是否还在播”兜底（桥接标志）。
        if is_playing():
            return "still_playing"
    if not is_playing() and st is None:
        return "skipped"

    # 3) 重推：从断点前 1.5 秒
    target_url = with_start_param(url, resume_start_seconds(elapsed()))
    try:
        await play(target_url, name)
    except Exception as e:  # noqa: BLE001
        log.warning("[resume] 重推失败: %s", e)
        return "failed"
    log.info("[resume] 闲聊后从断点前重推《%s》start=%s", name, target_url[-24:])
    return "resumed"
