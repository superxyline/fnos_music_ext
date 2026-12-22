"""小米登录自愈护栏（3.8.7 自测发现并加固）。

上游 xiaomusic 0.6.1 的 `AuthManager._patch_account` 把 **任何** `mi_request`
异常都当成登录失效：
  清 cookie jar → `set_token()` 从 auth.json 读（可能已旧的）passToken 重登
  → 重登失败时 `MiAccount.login` 的 except 会 `token=None` + `token_store.save_token()`
  **删掉 `.mi.token`**。

2026-12-22 实测两轮事故：
1. 一台小爱音箱离线（ubus 返回 code 101 / 608 device offline）就被触发，把刚
   续期的 token 覆盖并清空，整个账号登出。
2. `MiAccount.mi_request` 在缺 `xiaomiio`（TTS 用的 miio 服务）sid 时会内部调
   `login('xiaomiio')`（可能撞小米风控 70016），失败路径**先**把内存 token 置空、
   删掉 `.mi.token` 再抛异常——若在 except 里才快照，拿到的是空值，恢复不了；
   同时清空 cookie jar 会把依赖它的对话轮询（userprofile.mina）一起打死。

本护栏（在首次登录前替换 `AuthManager._patch_account`）：
1. 只有鉴权类错误（Login failed / Auth error / 70016 / 登录验证失败）才尝试恢复；
   设备离线、业务错误、超时等原样抛出，绝不动登录态与 token 文件。
2. **调用前**快照内存 token 与 `.mi.token`；任何异常都先恢复快照（`MiAccount`
   内部失败路径的破坏全部回滚）；不碰 cookie jar。
3. 重登尝试有冷却（`FNMUSIC_AUTH_RECOVER_COOLDOWN`，默认 120s），失败不刷屏、
   不连续撞小米登录接口。
4. **不改写 auth.json**：QR 扫码写入的 auth.json 里的 passToken 可跨重启复用；
   登录响应/内存 token 里的 passToken 是当前 session 专用的，写回 auth.json
   会导致下次重启重登撞小米 70016（2026-12-22 实测：13:22 未改写时重启成功，
   改写后 12:54 / 12:59 重启均登录失败）。auth.json 只由扫码登录写入。
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import time
from pathlib import Path

# 只认明确的鉴权失败特征；不能用泛化的 "auth" 之类子串误伤设备错误
_AUTH_ERROR_HINTS = (
    "login failed",
    "auth error",
    "unauthorized",
    "invalid token",
    "70016",
    "登录验证失败",
)


def _recover_cooldown() -> float:
    try:
        return max(0.0, float(os.getenv("FNMUSIC_AUTH_RECOVER_COOLDOWN", "120") or 120))
    except ValueError:
        return 120.0


def looks_like_auth_error(exc) -> bool:
    msg = str(exc or "").lower()
    return any(h in msg for h in _AUTH_ERROR_HINTS)


def _token_path(mi_account) -> str:
    store = getattr(mi_account, "token_store", None)
    p = getattr(store, "token_path", None)
    return str(p) if p else ""


def _snapshot_token(mi_account):
    cur = getattr(mi_account, "token", None)
    return dict(cur) if isinstance(cur, dict) else None


def _read_token_file(mi_account):
    p = _token_path(mi_account)
    if p and os.path.isfile(p):
        with contextlib.suppress(OSError):
            return Path(p).read_bytes()
    return None


def _restore_token(mi_account, tok, raw) -> None:
    """恢复内存 token 与 .mi.token 文件到调用前状态（空值 = 不处理该部分）。"""
    if tok is not None:
        with contextlib.suppress(Exception):
            mi_account.token = dict(tok)
    if raw is not None:
        p = _token_path(mi_account)
        if p:
            try:
                Path(p).write_bytes(raw)
                with contextlib.suppress(OSError):
                    os.chmod(p, 0o600)
            except OSError:
                pass


def sync_auth_json(auth_manager, mi_account) -> bool:
    """已废弃：不要写回 auth.json。

    历史教训（2026-12-22）：登录响应的 passToken 是 session 专用值，写回
    auth.json 后下次重启用它重登会撞小米 70016；auth.json 只应由扫码登录写入。
    保留空实现仅为兼容旧引用。
    """
    return False


def build_guarded_mi_request(auth_manager, mi_account, log=None):
    """返回带护栏的 `mi_request` 协程（替换 mi_account.mi_request）。"""
    log = log or logging.getLogger("bridge")
    original = mi_account.mi_request
    state = {"last_fail": 0.0}

    async def guarded(sid, url, data, headers, relogin=True):
        # 必须“调用前”快照：MiAccount 内部 login 失败路径会先置空 token / 删文件
        tok_snap = _snapshot_token(mi_account)
        raw_snap = _read_token_file(mi_account) if relogin else None
        try:
            result = await original(sid, url, data, headers, relogin)
        except Exception as exc:  # noqa: BLE001
            # 先把内部失败路径可能造成的破坏回滚（不恢复会让 micoapi/轮询一起死）
            if relogin:
                _restore_token(mi_account, tok_snap, raw_snap)
            if not relogin or not looks_like_auth_error(exc):
                raise
            now = time.monotonic()
            if now - state["last_fail"] < _recover_cooldown():
                raise
            state["last_fail"] = now
            log.warning("[auth-guard] 鉴权异常，尝试恢复登录: %s", exc)
            # 内存 token 被清空时才从 auth.json 兜底；绝不覆盖已有 passToken
            cur = getattr(mi_account, "token", None)
            if not isinstance(cur, dict) or not cur.get("passToken"):
                with contextlib.suppress(Exception):
                    auth_manager.set_token(mi_account)
            tok2 = _snapshot_token(mi_account)
            raw2 = _read_token_file(mi_account)
            ok = False
            with contextlib.suppress(Exception):
                ok = await mi_account.login(sid)
            if ok:
                log.info("[auth-guard] 重登成功，重试原请求")
                return await original(sid, url, data, headers, False)
            _restore_token(mi_account, tok2, raw2)
            log.warning("[auth-guard] 重登失败，已保留原登录态")
            raise
        else:
            # 注意：绝不能把登录响应的 passToken 写回 auth.json（见文件头第 4 点）
            return result

    return guarded


def install(AuthManager, log=None) -> bool:
    """替换 AuthManager._patch_account（需在首次登录前调用）。"""
    log = log or logging.getLogger("bridge")
    if AuthManager is None:
        return False
    if getattr(AuthManager, "_fn_auth_guarded", False):
        return True

    def _patch_account(self, mi_account):
        # 不写回 auth.json（QR passToken 长期有效，写回登录响应的 passToken 会让
        # 下次重启重登撞 70016）；只挂护栏
        mi_account.mi_request = build_guarded_mi_request(self, mi_account, log)

    AuthManager._patch_account = _patch_account
    AuthManager._fn_auth_guarded = True
    return True


def patch_auth_recovery(log=None) -> bool:
    """启动时调用：给正在使用的 AuthManager 装上登录自愈护栏。"""
    log = log or logging.getLogger("bridge")
    try:
        from xiaomusic.auth import AuthManager
    except ImportError:
        log.info("[auth-guard] 无 xiaomusic 环境，跳过登录护栏")
        return False
    ok = install(AuthManager, log)
    if ok:
        log.info("[auth-guard] 登录自愈护栏已生效（仅鉴权错误才重登，失败保留原 token）")
    return ok
