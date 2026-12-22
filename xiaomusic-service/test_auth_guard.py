"""3.8.7 登录自愈护栏单测（native.authfix）。

覆盖 2026-12-22 真机事故：设备离线(code 101/608) 被上游当成登录失效 →
重登覆盖/清空 token → 整个账号被登出。
"""
import asyncio
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from native import authfix  # noqa: E402


class _Store:
    def __init__(self, path: Path):
        self.token_path = str(path)

    def save_token(self, token=None):
        if token:
            Path(self.token_path).write_text(json.dumps(token), encoding="utf-8")
        elif Path(self.token_path).exists():
            Path(self.token_path).unlink()


class _Session:
    def __init__(self):
        self.cookie_jar = self
        self.cleared = False

    def clear(self):
        self.cleared = True


class _Account:
    def __init__(self, token, store, fail_exc=None, login_ok=False, rotate=None,
                 fail_wipes=False):
        self.token = dict(token)
        self.token_store = store
        self.session = _Session()
        self.fail_exc = fail_exc
        self.login_ok = login_ok
        self.rotate = rotate or {}
        self.fail_wipes = fail_wipes
        self.calls = []
        self.login_calls = 0

    async def mi_request(self, sid, url, data, headers, relogin=True):
        self.calls.append(relogin)
        if relogin and self.fail_exc is not None:
            if self.fail_wipes:
                # 模拟真实 MiAccount.mi_request → login 失败路径：先毁 token 再抛
                self.token = None
                self.token_store.save_token()
            raise self.fail_exc
        return {"code": 0, "retried": not relogin}

    async def login(self, sid):
        self.login_calls += 1
        if self.login_ok:
            tok = dict(self.token)
            tok.update(self.rotate)
            tok[sid] = ("sec", "svc")
            self.token = tok
            self.token_store.save_token(tok)
            return True
        # 模拟 MiAccount.login 失败路径：token 置空 + 删除 .mi.token
        self.token = None
        self.token_store.save_token()
        return False


class _Auth:
    def __init__(self, conf_dir: Path):
        self.config = type("Cfg", (), {"conf_path": str(conf_dir)})()
        self.set_token_calls = 0

    def set_token(self, account):
        self.set_token_calls += 1


def _setup(tmp_path, auth_json=None, token=None):
    if auth_json is not None:
        (tmp_path / "auth.json").write_text(json.dumps(auth_json), encoding="utf-8")
    token_path = tmp_path / ".mi.token"
    if token is not None:
        token_path.write_text(json.dumps(token), encoding="utf-8")
    return auth_json, token_path


def test_looks_like_auth_error():
    assert authfix.looks_like_auth_error("Error https://api2.mina.mi.com/remote/ubus: Login failed")
    assert authfix.looks_like_auth_error("Auth error on request ... status 401")
    assert authfix.looks_like_auth_error("70016 错误(登录验证失败)")
    assert authfix.looks_like_auth_error("登录验证失败")

    offline = ('Error https://api2.mina.mi.com/remote/ubus: {\'code\': 101, '
               '\'data\': {"code":608,"error":{"code":-2,"message":"device offline"}}}')
    assert not authfix.looks_like_auth_error(offline)
    assert not authfix.looks_like_auth_error("TimeoutError: timed out")
    assert not authfix.looks_like_auth_error(None)


def test_device_offline_does_not_touch_login(tmp_path):
    auth = _Auth(tmp_path)
    auth_json = {"passToken": "old", "userId": "u1", "deviceId": "d1"}
    token = {"passToken": "live", "userId": "u1", "deviceId": "d1", "micoapi": ["s", "t"]}
    _, token_path = _setup(tmp_path, auth_json, token)
    raw_before = token_path.read_bytes()

    offline = Exception('Error https://api2.mina.mi.com/remote/ubus: '
                        '{"code": 101, "data": "device offline"}')
    acc = _Account(token, _Store(token_path), fail_exc=offline)
    acc.mi_request = authfix.build_guarded_mi_request(auth, acc)

    with pytest.raises(Exception, match="device offline"):
        asyncio.run(acc.mi_request("micoapi", "u", None, {}, True))

    assert acc.login_calls == 0
    assert auth.set_token_calls == 0
    assert acc.token == token
    assert token_path.read_bytes() == raw_before
    assert not acc.session.cleared


def test_auth_error_relogin_success_retries_without_touching_auth_json(tmp_path):
    auth = _Auth(tmp_path)
    auth_json = {"passToken": "old", "userId": "u1", "deviceId": "d1"}
    token = {"passToken": "new", "userId": "u1", "deviceId": "d1"}
    _, token_path = _setup(tmp_path, auth_json, token)

    acc = _Account(token, _Store(token_path), fail_exc=Exception("Login failed"),
                   login_ok=True, rotate={"passToken": "rotated"})
    acc.mi_request = authfix.build_guarded_mi_request(auth, acc)

    res = asyncio.run(acc.mi_request("micoapi", "u", None, {}, True))
    assert res == {"code": 0, "retried": True}
    assert acc.calls == [True, False]
    assert acc.login_calls == 1
    assert acc.token["micoapi"] == ("sec", "svc")
    # QR 写入的 auth.json 不能被改写（写回登录响应的 passToken 会让下次重启 70016）
    saved = json.loads((tmp_path / "auth.json").read_text(encoding="utf-8"))
    assert saved["passToken"] == "old"
    assert saved["userId"] == "u1" and saved["deviceId"] == "d1"


def test_auth_error_relogin_failure_restores_token_and_file(tmp_path):
    """真实失败路径会先把 token 置空并删 .mi.token 再抛：护栏必须用调用前快照恢复。"""
    auth = _Auth(tmp_path)
    auth_json = {"passToken": "old", "userId": "u1", "deviceId": "d1"}
    token = {"passToken": "live", "userId": "u1", "deviceId": "d1"}
    _, token_path = _setup(tmp_path, auth_json, token)
    raw_before = token_path.read_bytes()

    acc = _Account(token, _Store(token_path), fail_exc=Exception("Login failed"),
                   login_ok=False, fail_wipes=True)
    acc.mi_request = authfix.build_guarded_mi_request(auth, acc)

    with pytest.raises(Exception, match="Login failed"):
        asyncio.run(acc.mi_request("micoapi", "u", None, {}, True))

    assert acc.login_calls == 1
    assert acc.token == token
    assert token_path.exists() and token_path.read_bytes() == raw_before
    # 清 cookie jar 会打断依赖它的对话轮询（userprofile.mina）——不能清
    assert not acc.session.cleared


def test_failed_recovery_has_cooldown(tmp_path):
    auth = _Auth(tmp_path)
    token = {"passToken": "live", "userId": "u1", "deviceId": "d1"}
    _, token_path = _setup(tmp_path, {"passToken": "live", "userId": "u1",
                                      "deviceId": "d1"}, token)
    acc = _Account(token, _Store(token_path), fail_exc=Exception("Login failed"),
                   login_ok=False, fail_wipes=True)
    acc.mi_request = authfix.build_guarded_mi_request(auth, acc)

    for _ in range(4):
        with pytest.raises(Exception, match="Login failed"):
            asyncio.run(acc.mi_request("xiaomiio", "u", None, {}, True))

    # 冷却期内不重复撞小米登录接口；每次异常仍把 token 恢复原样
    assert acc.login_calls == 1
    assert acc.token == token
    assert token_path.exists()


def test_success_path_does_not_touch_auth_json(tmp_path):
    auth = _Auth(tmp_path)
    token = {"passToken": "old", "userId": "u1", "deviceId": "d1"}
    _, token_path = _setup(tmp_path, {"passToken": "old", "userId": "u1",
                                      "deviceId": "d1"}, token)

    class _RotAcc(_Account):
        async def mi_request(self, sid, url, data, headers, relogin=True):
            self.token = dict(self.token)
            self.token["passToken"] = "rotated"
            return {"code": 0}

    acc = _RotAcc(token, _Store(token_path))
    acc.mi_request = authfix.build_guarded_mi_request(auth, acc)
    assert asyncio.run(acc.mi_request("xiaomiio", "u", None, {}, True)) == {"code": 0}
    saved = json.loads((tmp_path / "auth.json").read_text(encoding="utf-8"))
    assert saved["passToken"] == "old"


def test_install_replaces_patch_account_without_touching_auth_json(tmp_path):
    auth_json = {"passToken": "stale", "userId": "u1", "deviceId": "d1"}
    token = {"passToken": "fresh", "userId": "u1", "deviceId": "d1"}
    _, token_path = _setup(tmp_path, auth_json, token)

    class _DummyAuth:
        _patch_account = lambda self, acc: None  # noqa: E731

    assert authfix.install(_DummyAuth) is True
    assert _DummyAuth._fn_auth_guarded is True
    # 重复安装幂等
    assert authfix.install(_DummyAuth) is True

    auth = _Auth(tmp_path)
    acc = _Account(token, _Store(token_path))
    _DummyAuth._patch_account(auth, acc)
    saved = json.loads((tmp_path / "auth.json").read_text(encoding="utf-8"))
    assert saved["passToken"] == "stale"
    assert callable(acc.mi_request)
