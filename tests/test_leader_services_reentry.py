"""leader 侧服务注册的可重入性(2026-12-12 P0 补)。

为什么必须锁: standby 接手、dev reload 重入、以及续期线程都可能再次触发注册回调。
只要有一次重复建调度器/重复注册 job/重复起微信 BOT, 就是"同一时刻两个执行者"
(红线)。这里用假 `_register_all` 断言真正建服务的函数只跑一次。
"""
from __future__ import annotations

import pytest

from src.bootstrap import leader_services as ls


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setattr(ls, "_state", "idle")
    monkeypatch.setattr(ls, "_last_error", None)
    monkeypatch.setattr(ls, "_started_at", None)
    yield
    monkeypatch.setattr(ls, "_state", "idle")


def test_start_twice_registers_once(monkeypatch):
    calls: list[int] = []
    monkeypatch.setattr(ls, "_register_all", lambda app=None: calls.append(1))

    assert ls.start_leader_services(None) is True
    assert ls.start_leader_services(None) is True  # 重入: 直接返回, 不重复注册
    assert calls == [1]
    state = ls.leader_services_state()
    assert state["state"] == "started" and state["error"] is None
    assert state["started_at"] is not None


def test_concurrent_reentry_while_starting_is_refused(monkeypatch):
    monkeypatch.setattr(ls, "_state", "starting")
    calls: list[int] = []
    monkeypatch.setattr(ls, "_register_all", lambda app=None: calls.append(1))
    assert ls.start_leader_services(None) is False
    assert calls == []


def test_failure_is_sticky_and_visible(monkeypatch):
    calls: list[int] = []

    def boom(app=None):
        calls.append(1)
        raise RuntimeError("调度器建不起来")

    monkeypatch.setattr(ls, "_register_all", boom)
    with pytest.raises(RuntimeError):
        ls.start_leader_services(None)
    state = ls.leader_services_state()
    assert state["state"] == "failed"
    assert "调度器建不起来" in str(state["error"])

    # 失败的进程不再重试半途注册(那会重复注册一部分 job), 只能重启;
    # 状态保持 failed 供 /health 报 down。
    assert ls.start_leader_services(None) is False
    assert calls == [1]
    assert ls.leader_services_state()["state"] == "failed"


def test_stop_is_safe_when_never_started(monkeypatch):
    monkeypatch.setattr(ls, "_state", "idle")
    ls.stop_leader_services(None)  # 不该抛
    assert ls.leader_services_state()["state"] == "idle"


def test_startup_wires_hook_before_acquiring():
    """源码级锁定: 必须先 attach_services 再 try_acquire, 否则首个 leader 没人注册。"""
    from pathlib import Path

    src = (Path(__file__).resolve().parent.parent / "src/bootstrap/startup.py").read_text(
        encoding="utf-8"
    )
    i_attach = src.index("_sl.attach_services(")
    i_acquire = src.index("_sl.try_acquire()")
    assert i_attach < i_acquire
    assert "start_leader_services" in src and "stop_leader_services" in src
