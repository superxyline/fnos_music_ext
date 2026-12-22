"""`.env` 断电恢复（3.8.7，对齐上游 3.4.0 #173）。

NAS 异常断电后 `.env` 可能变 0 字节：代理/管理台启动或热重载时要从最近一份
完好备份（`.env.bak` / `.env.webui.bak` / `.env.merge.bak`）恢复，并把损坏
原件另存 `.corrupt.<ts>`；原子写入要先 fsync 临时文件再替换、替换前备份旧值。
"""
import os
import time
from pathlib import Path

from proxy.env_merge import recover_env_file, write_env_atomic


def test_write_env_atomic_backs_up_previous_value(tmp_path):
    p = tmp_path / ".env"
    write_env_atomic(p, "A=1\nB=abc\n")
    assert p.read_text(encoding="utf-8") == "A=1\nB=abc\n"
    write_env_atomic(p, "A=2\nB=abc\n")
    assert p.read_text(encoding="utf-8") == "A=2\nB=abc\n"
    bak = tmp_path / ".env.bak"
    assert bak.is_file()
    assert bak.read_text(encoding="utf-8") == "A=1\nB=abc\n"
    # 再写一次：备份滚动为上一版（不是第一次的值）
    write_env_atomic(p, "A=3\nB=abc\n")
    assert bak.read_text(encoding="utf-8") == "A=2\nB=abc\n"
    # 临时文件不残留
    assert not list(tmp_path.glob(".env.merge.*")) and not list(tmp_path.glob(".env.bak.*"))


def test_recover_zero_byte_env_from_bak_keeps_corrupt_copy(tmp_path):
    p = tmp_path / ".env"
    p.write_text("FNMUSIC_BROKEN=1\n", encoding="utf-8")
    (tmp_path / ".env.bak").write_text("FNMUSIC_OLD=ok\n", encoding="utf-8")
    p.write_bytes(b"")  # 模拟断电截断
    rec = recover_env_file(p)
    assert rec is not None
    assert rec["restored"].endswith(".env.bak")
    assert rec["corrupt"] and ".corrupt." in rec["corrupt"]
    assert p.read_text(encoding="utf-8") == "FNMUSIC_OLD=ok\n"
    corrupt = Path(rec["corrupt"])
    assert corrupt.exists() and corrupt.stat().st_size == 0
    # 恢复后再调：文件完好 → 无动作
    assert recover_env_file(p) is None


def test_recover_missing_env_picks_newest_usable_backup(tmp_path):
    webui = tmp_path / ".env.webui.bak"
    webui.write_text("X=old\n", encoding="utf-8")
    bak = tmp_path / ".env.bak"
    bak.write_text("X=new\n", encoding="utf-8")
    # 让 webui.bak 明显更旧
    old = time.time() - 100
    os.utime(webui, (old, old))
    p = tmp_path / ".env"  # 不存在（被删/从未落盘）
    rec = recover_env_file(p)
    assert rec is not None and rec["restored"].endswith(".env.bak")
    assert p.read_text(encoding="utf-8") == "X=new\n"
    assert rec["corrupt"] is None


def test_recover_skips_unusable_backups(tmp_path):
    p = tmp_path / ".env"
    # 空 + 只有注释的备份都不可用
    (tmp_path / ".env.bak").write_bytes(b"")
    (tmp_path / ".env.merge.bak").write_text("# only comment\n\n", encoding="utf-8")
    good = tmp_path / ".env.webui.bak"
    good.write_text("GOOD=1\n", encoding="utf-8")
    rec = recover_env_file(p)
    assert rec is not None
    assert rec["restored"].endswith(".env.webui.bak")
    assert p.read_text(encoding="utf-8") == "GOOD=1\n"


def test_recover_noop_when_healthy_or_no_backup(tmp_path):
    p = tmp_path / ".env"
    p.write_text("A=1\n", encoding="utf-8")
    assert recover_env_file(p) is None
    p.write_bytes(b"")
    # 坏但没有任何备份：不抛异常、不动原文件
    assert recover_env_file(p) is None
    assert p.exists() and p.stat().st_size == 0


def test_recovery_wired_in_proxy_and_webui():
    root = Path(__file__).resolve().parents[2]
    pa = (root / "proxy" / "app.py").read_text(encoding="utf-8")
    assert "def _recover_env_file(" in pa
    # apply_env_hot_reload 开头就会尝试恢复（.env 截断后下一次热重载即恢复）
    seg = pa[pa.index("def apply_env_hot_reload("):]
    assert "_recover_env_file(path)" in seg[:500]
    # watch loop：.env 消失（stat None）也会尝试恢复
    wseg = pa[pa.index("async def _env_watch_loop("):][:1200]
    assert "_recover_env_file(_env_watch_path())" in wseg
    wa = (root / "webui-service" / "app.py").read_text(encoding="utf-8")
    assert "recover_env_file(ENV_PATH)" in wa
