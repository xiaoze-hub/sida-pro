"""选主接手反例(2026-12-12 P0 补): 双 worker 竞争 / leader 退出后 standby 接手 /
重抢失败不双跑 / Redis 不可用 fail-closed / 重入不重复注册。

全部用**假 Redis + 注入时钟**, 不依赖真实 Redis 进程(测试机没有也不该有)。
每个 "worker" 都是同一份源码的独立模块实例(`importlib` 动态加载), 因为选主状态
是模块级全局 —— 同一进程里才能真正模拟两个 worker 的独立状态机。
"""
from __future__ import annotations

import importlib.util
import itertools
import threading
from pathlib import Path

import pytest

from src.core import scheduler_registry

SL_PATH = Path(__file__).resolve().parent.parent / "src" / "core" / "scheduler_leader.py"
_SEQ = itertools.count()


# ── 假 Redis(NX/EX/GET/DELETE + 注入时钟过期) ─────────────────────


class Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self._t = start
        self._lk = threading.RLock()

    def __call__(self) -> float:
        with self._lk:
            return self._t

    def advance(self, seconds: float) -> None:
        with self._lk:
            self._t += float(seconds)


class FakeRedisCluster:
    """进程内共享的假 Redis; TTL 用注入时钟判定(不 sleep)。"""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.down = False
        self.data: dict[str, tuple[bytes, float | None]] = {}
        self._lk = threading.RLock()

    def client(self):
        return _FakeClient(self)

    # 内部原语
    def _alive(self, key: str) -> bytes | None:
        item = self.data.get(key)
        if item is None:
            return None
        value, exp = item
        if exp is not None and self.clock() >= exp:
            self.data.pop(key, None)
            return None
        return value

    def set(self, key, value, nx=False, ex=None):
        if self.down:
            raise ConnectionError("redis down")
        with self._lk:
            cur = self._alive(key)
            if nx and cur is not None:
                return False
            raw = value.encode() if isinstance(value, str) else value
            self.data[key] = (raw, self.clock() + ex if ex else None)
            return True

    def get(self, key):
        if self.down:
            raise ConnectionError("redis down")
        with self._lk:
            return self._alive(key)

    def expire(self, key, ttl):
        if self.down:
            raise ConnectionError("redis down")
        with self._lk:
            cur = self._alive(key)
            if cur is None:
                return False
            self.data[key] = (cur, self.clock() + ttl)
            return True

    def delete(self, key):
        if self.down:
            raise ConnectionError("redis down")
        with self._lk:
            self.data.pop(key, None)
            return 1


class _FakeClient:
    def __init__(self, cluster: FakeRedisCluster) -> None:
        self._c = cluster

    def set(self, key, value, nx=False, ex=None):
        return self._c.set(key, value, nx=nx, ex=ex)

    def get(self, key):
        return self._c.get(key)

    def expire(self, key, ttl):
        return self._c.expire(key, ttl)

    def delete(self, key):
        return self._c.delete(key)


# ── 独立 worker 模块实例 ─────────────────────────────────────────


def new_worker(cluster: FakeRedisCluster, clock: Clock, wid: str, hook=None):
    """加载一份独立的 scheduler_leader 模块 = 一个独立 worker。"""
    name = f"_sl_test_{next(_SEQ)}"
    spec = importlib.util.spec_from_file_location(name, SL_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    mod._client = cluster.client  # 假 Redis, 不连真实进程
    mod.ACQUIRE_RETRY_SECONDS = 0  # 启动窗口不在测试里真 sleep 40s
    mod.worker_id = lambda w=wid: w  # type: ignore[assignment]
    # 让循环里的等待推进假时钟(而不是真 sleep)
    mod._wait = lambda s: (clock.advance(s), False)[1]  # type: ignore[assignment]
    # 续期线程在这里没用(时钟是假的), 明确换成 no-op; 过期由时钟推进模拟。
    mod._start_renewal = lambda r, w: None  # type: ignore[assignment]
    if hook is not None:
        mod.attach_services(hook)
    return mod


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    scheduler_registry.clear()
    monkeypatch.delenv("SIDA_ENABLE_SCHEDULERS", raising=False)
    monkeypatch.delenv("SIDA_SCHEDULER_SINGLE_INSTANCE", raising=False)
    monkeypatch.setenv("SIDA_SCHEDULER_STANDBY_TAKEOVER", "0")  # 默认不起真线程
    yield
    scheduler_registry.clear()


class _FakeSched:
    def __init__(self) -> None:
        self.pause_calls = 0
        self.resume_calls = 0

    def pause(self):
        self.pause_calls += 1

    def resume(self):
        self.resume_calls += 1


# ── ① 双 worker 竞争: 只有一方执行 ────────────────────────────────


def test_two_workers_only_one_becomes_executor():
    clock = Clock()
    cluster = FakeRedisCluster(clock)
    a_calls: list[str] = []
    b_calls: list[str] = []
    a = new_worker(cluster, clock, "w1", lambda: a_calls.append("w1") or True)
    b = new_worker(cluster, clock, "w2", lambda: b_calls.append("w2") or True)

    ok_a, why_a = a.try_acquire()
    ok_b, why_b = b.try_acquire()

    assert ok_a is True and "选主成功" in why_a
    assert a.leader_state() == "leader" and a_calls == ["w1"]
    assert ok_b is False and b.leader_state() == "standby"
    assert b_calls == [], "standby 不许注册/启动任何定时任务"
    assert "leader=w1" in why_b
    # 再抢一次仍然抢不到(反向断言: 不会因为重试就变成双跑)
    assert b.standby_attempt() == "busy"
    assert b_calls == [] and a_calls == ["w1"]


# ── ② leader 退出 → standby 在 N 秒内接手并真的执行 ────────────────


def test_standby_takes_over_within_sla(monkeypatch):
    clock = Clock()
    cluster = FakeRedisCluster(clock)
    a_calls: list[float] = []
    b_calls: list[float] = []
    a = new_worker(cluster, clock, "w1", lambda: a_calls.append(clock()) or True)
    b = new_worker(cluster, clock, "w2", lambda: b_calls.append(clock()) or True)

    assert a.try_acquire()[0] is True
    death_at = clock()
    assert b.try_acquire()[0] is False  # 启动时让位
    assert b.leader_state() == "standby"

    # 启动时让位后进入 standby 重抢(这里手动起线程, 便于先断言状态再观察接手)
    monkeypatch.setenv("SIDA_SCHEDULER_STANDBY_TAKEOVER", "1")
    t = b._start_standby_retry()
    assert t is not None
    # leader 进程已退出: 没有人续期, 键按 TTL 过期(时钟由 standby 循环自己推进)
    t.join(timeout=10)
    assert not t.is_alive(), "standby 重抢线程没在接手后退出"
    assert b.leader_state() == "leader"
    assert b_calls, "接手后必须真的调用注册回调"
    latency = b_calls[0] - death_at
    assert 0 < latency <= b.TAKEOVER_SLA_SECONDS, f"接手时延 {latency}s 超过 SLA"
    print(
        f"\n[接手实测] leader 退出 → standby 抢到并执行回调: {latency:.1f}s "
        f"(SLA={b.TAKEOVER_SLA_SECONDS}s, TTL={b.TTL_SECONDS}s, "
        f"poll={b.STANDBY_POLL_SECONDS}s+jitter<= {b.STANDBY_JITTER_SECONDS}s)"
    )
    # 原 leader 的回调没有被再次调用, 也没有被 standby 顶掉自己的状态
    assert a_calls == [a_calls[0]]
    return latency


# ── ③ 重抢失败不进入双跑 ──────────────────────────────────────────


def test_reacquire_failure_does_not_double_run():
    clock = Clock()
    cluster = FakeRedisCluster(clock)
    a_calls: list[str] = []

    def b_hook():
        raise RuntimeError("注册失败(模拟)")

    a = new_worker(cluster, clock, "w1", lambda: a_calls.append("w1") or True)
    b = new_worker(cluster, clock, "w2", b_hook)
    assert a.try_acquire()[0] is True
    assert a_calls == ["w1"]

    # A 还活着: B 抢不到, 不许执行
    assert b.standby_attempt() == "busy"
    assert b.leader_state() == "standby"

    # A 退出、键过期: B 抢到了, 但注册失败 → 必须释放租约 + 状态可见, 不许假装在跑
    cluster.data.clear()
    assert b.standby_attempt() == "error"
    assert b.leader_state() == "won_but_unregistered"
    assert b.leader_state_detail()["services_registered"] is False
    assert b.leader_state_detail()["error"]
    # 租约已释放(不能占着锁不干活), 下一个 worker 还能接手
    assert b.LOCK_KEY not in cluster.data


def test_hook_failure_releases_lease_and_state_visible():
    clock = Clock()
    cluster = FakeRedisCluster(clock)
    b = new_worker(cluster, clock, "w9", lambda: False)
    ok, why = b.try_acquire()
    assert ok is False
    assert "服务未注册" in why
    assert b.leader_state() == "won_but_unregistered"
    assert b.LOCK_KEY not in cluster.data
    detail = b.leader_state_detail()
    assert detail["state"] == "won_but_unregistered"
    assert detail["services_registered"] is False
    assert detail["takeover_sla_seconds"] >= 60


# ── ④ Redis 不可用: fail-closed + 状态可见 ────────────────────────


def test_redis_unavailable_fail_closed_and_visible():
    clock = Clock()
    cluster = FakeRedisCluster(clock)
    cluster.down = True
    calls: list[str] = []
    w = new_worker(cluster, clock, "w1", lambda: calls.append("w1") or True)
    w.ACQUIRE_RETRY_SECONDS = 0  # 不在启动窗口里空等
    ok, why = w.try_acquire()
    assert ok is False
    assert "fail-closed" in why
    assert w.leader_state() == "failed"
    assert calls == []
    detail = w.leader_state_detail()
    assert detail["state"] == "failed" and detail["services_registered"] is False

    # 重抢同样 fail-closed, 且状态继续如实报 failed
    assert w.standby_attempt() == "error"
    assert w.leader_state() == "failed"
    assert calls == []

    # Redis 恢复后可以正常接手(不是永久躺平)
    cluster.down = False
    assert w.standby_attempt() == "won"
    assert w.leader_state() == "leader"
    assert calls == ["w1"]


# ── ⑤ 重入 / reload 不重复注册 ───────────────────────────────────


def test_reload_reentry_registers_only_once(monkeypatch):
    """dev reload: 锁的 value 还是自己 → 走"续期"分支; 回调被再次调用,
    但 leader 服务侧的可重入守卫保证**只注册一次**(否则就是双跑)。"""
    from src.bootstrap import leader_services as ls

    monkeypatch.setattr(ls, "_state", "idle")
    monkeypatch.setattr(ls, "_last_error", None)
    calls: list[int] = []
    monkeypatch.setattr(ls, "_register_all", lambda app=None: calls.append(1))

    clock = Clock()
    cluster = FakeRedisCluster(clock)
    w = new_worker(cluster, clock, "w1")
    w.attach_services(lambda: ls.start_leader_services(None))

    assert w.try_acquire()[0] is True
    assert w.leader_state() == "leader" and calls == [1]
    # reload 重入: 同一 worker id 的残留锁 → 续期分支, 再次触发注册回调
    assert w.try_acquire()[0] is True
    assert calls == [1], "重复注册了 leader 服务(会双跑)"
    assert ls.leader_services_state()["state"] == "started"
    monkeypatch.setattr(ls, "_state", "idle")


# ── ⑥ 租约丢失: 真停 + 状态转 standby(不是 leader) ────────────────


def test_lease_lost_pauses_and_marks_standby():
    clock = Clock()
    cluster = FakeRedisCluster(clock)
    sched = _FakeSched()
    scheduler_registry.register("agent", sched)
    w = new_worker(cluster, clock, "w1", lambda: True)
    assert w.try_acquire()[0] is True

    # 被别人抢走(w2 写入)
    cluster.set(w.LOCK_KEY, "w2", nx=False, ex=w.TTL_SECONDS)
    assert w._renewal_once(cluster.client(), "w1", paused=False) is True
    assert sched.pause_calls == 1
    assert w.leader_state() == "standby"
    assert w.leader_state_detail()["acquired"] is False
    # 再次续期: 已经停过, 不重复 pause
    assert w._renewal_once(cluster.client(), "w1", paused=True) is True
    assert sched.pause_calls == 1


def test_failed_registration_never_reacquires_lease():
    """注册失败的进程不许"偷偷把锁抢回来": 占着锁却没人跑 = 最坏的 fail-open。"""
    clock = Clock()
    cluster = FakeRedisCluster(clock)
    w = new_worker(cluster, clock, "w1", lambda: False)
    assert w.try_acquire()[0] is False
    assert w.leader_state() == "won_but_unregistered"
    assert w.LOCK_KEY not in cluster.data

    # 续期线程下一轮: 既不重抢, 也不把状态改回 standby(否则健康面又变绿)
    assert w._renewal_once(cluster.client(), "w1", paused=True) is True
    assert w.LOCK_KEY not in cluster.data
    assert w.leader_state() == "won_but_unregistered"


def test_reacquired_lease_resumes_paused_schedulers():
    """曾作为 leader 被 pause 的调度器, standby 重抢成功后必须 resume(真的接着跑)。"""
    clock = Clock()
    cluster = FakeRedisCluster(clock)
    sched = _FakeSched()
    w = new_worker(cluster, clock, "w1", lambda: True)
    assert w.try_acquire()[0] is True
    scheduler_registry.register("agent", sched)

    # 被别的 worker 抢走 → 真停 + 状态 standby
    cluster.set(w.LOCK_KEY, "w2", nx=False, ex=w.TTL_SECONDS)
    assert w._renewal_once(cluster.client(), "w1", paused=False) is True
    assert sched.pause_calls == 1 and w.leader_state() == "standby"

    # 对方退出(键消失) → 本 worker 重抢成功 → 回调(可重入)被再次调用并 resume
    cluster.data.clear()
    assert w.standby_attempt() == "won"
    assert w.leader_state() == "leader"
    assert sched.resume_calls == 1
