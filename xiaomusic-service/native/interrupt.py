"""两轮 pause→stop 打断小爱回答（songloft interrupt-answer 的移植，注入式）。"""
from __future__ import annotations

import asyncio
import logging

from .speaker import (
    INTERRUPT_GAP_S,
    INTERRUPT_READBACK_DELAY_S,
    INTERRUPT_READBACK_TRIES,
    INTERRUPT_ROUNDS,
    is_idle_status,
    parse_player_status,
    stop_ack_ok,
)

log = logging.getLogger("bridge")


async def _readback_idle(get_status, *, tries: int, delay_s: float) -> bool:
    """stop 回执非零时回读若干次新状态：出现过明确的非播放态（0/2/3）才算停。"""
    for _ in range(max(0, int(tries))):
        await asyncio.sleep(delay_s)
        try:
            status = parse_player_status(await get_status())
        except Exception:  # noqa: BLE001
            status = None
        if is_idle_status(status):
            return True
    return False


async def interrupt_speaker(
    *,
    pause,
    stop,
    get_status,
    rounds: int = INTERRUPT_ROUNDS,
    gap_s: float = INTERRUPT_GAP_S,
    readback_tries: int = INTERRUPT_READBACK_TRIES,
    readback_delay_s: float = INTERRUPT_READBACK_DELAY_S,
) -> dict:
    """执行打断：每轮 `pause → stop`（pause 只是兼容性前置，失败不阻断 stop）。

    - stop 回执成功（code=0 / None）→ 本轮通过
    - stop 回执非零（HD 型实测可能已停）→ 回读最多 `readback_tries` 次新状态，
      出现 0/2/3 才通过；回读失败/未知/仍在播 → 本轮失败
    - 两轮之间固定等 `gap_s`（L05b 被打断后还会继续播故事）；第一轮失败仍要
      发第二轮（不用状态回读替代第二轮）
    返回 {"ok": bool, "rounds_done": int, "rounds_total": int}
    """
    rounds = max(1, int(rounds))
    done = 0
    for i in range(rounds):
        if i:
            await asyncio.sleep(gap_s)
        # pause 是兼容性前置：单独拒绝/异常都不影响 stop
        try:
            await pause()
        except Exception as e:  # noqa: BLE001
            log.debug("[interrupt] pause 失败（继续 stop）: %s", e)
        ok = False
        try:
            ack = await stop()
            ok = stop_ack_ok(ack)
            if not ok:
                log.info("[interrupt] stop 回执非零，回读状态确认（第 %d 轮）", i + 1)
                ok = await _readback_idle(
                    get_status, tries=readback_tries, delay_s=readback_delay_s
                )
        except Exception as e:  # noqa: BLE001
            log.debug("[interrupt] stop 异常（第 %d 轮）: %s", i + 1, e)
            ok = False
        if ok:
            done += 1
    return {"ok": done == rounds, "rounds_done": done, "rounds_total": rounds}
