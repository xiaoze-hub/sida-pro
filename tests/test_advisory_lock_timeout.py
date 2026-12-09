"""advisory lock 有界获取（2026-12-09）—— 防「残留会话持锁 → 启动永久挂死」。

事故形态（2026-12-08 生产实测）：两个 idle 会话各持一把 `pg_advisory_lock`，
4 个 worker 全部停在 `Waiting for application startup`，**日志无一行错误**，
容器 Up 但 8000 不监听，只能人工 `pg_terminate_backend`。

这里用假连接覆盖控制流（不依赖 PG），另有一条真 PG 用例（无 `SIDA_TEST_PG_URL` 跳过）。
"""
from __future__ import annotations

import os
import time

import pytest

from src.db import locks


class FakeConn:
    """最小 SQLAlchemy Connection 替身：按顺序返回预设的 try_lock 结果。"""

    def __init__(self, results: list[bool], holders: list[tuple] | None = None):
        self.results = list(results)
        self.holders = holders or []
        self.calls: list[tuple[str, dict]] = []
        self.closed = False

    def execute(self, stmt, params=None):
        sql = str(stmt)
        self.calls.append((sql, params or {}))
        if "pg_try_advisory_lock" in sql:
            value = self.results.pop(0) if self.results else False
            return _Row(value)
        if "pg_locks" in sql:
            return _Rows(self.holders)
        return _Row(None)


class _Row:
    def __init__(self, value):
        self.value = value

    def scalar(self):
        return self.value

    def fetchall(self):
        return []


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows


def test_acquire_returns_immediately_when_free():
    conn = FakeConn([True])
    locks.acquire(conn, 123, label="测试锁", timeout_s=5, poll_s=0)
    assert any("pg_try_advisory_lock" in s for s, _ in conn.calls)


def test_acquire_retries_then_succeeds():
    conn = FakeConn([False, False, True])
    started = time.monotonic()
    locks.acquire(conn, 123, timeout_s=5, poll_s=0.01)
    assert time.monotonic() - started < 2
    tries = [s for s, _ in conn.calls if "pg_try_advisory_lock" in s]
    assert len(tries) == 3


def test_acquire_times_out_with_holder_diagnostics():
    holders = [
        (4242, "sida_migrator", "idle", "server.py", 512, "SELECT pg_advisory_lock(729138)"),
    ]
    conn = FakeConn([False] * 1000, holders=holders)
    with pytest.raises(locks.AdvisoryLockTimeout) as exc:
        locks.acquire(conn, 729138, label="版本化迁移锁", timeout_s=0.2, poll_s=0.02)
    msg = str(exc.value)
    assert "超时" in msg and "729138" in msg
    assert "pid=4242" in msg and "sida_migrator" in msg
    # 诊断查询用的是拆分后的 classid/objid
    diag = [p for s, p in conn.calls if "pg_locks" in s]
    assert diag and set(diag[0]) == {"classid", "objid"}


def test_acquire_reports_unknown_holder_without_raising_again():
    conn = FakeConn([False] * 1000, holders=[])
    with pytest.raises(locks.AdvisoryLockTimeout) as exc:
        locks.acquire(conn, 1, timeout_s=0.1, poll_s=0.02)
    assert "未查到持锁会话" in str(exc.value)


def test_release_swallows_errors():
    class Boom(FakeConn):
        def execute(self, stmt, params=None):
            raise RuntimeError("connection lost")

    locks.release(Boom([]), 5)  # 不抛


def test_timeout_from_env_clamps_and_defaults(monkeypatch):
    monkeypatch.delenv("STARTUP_LOCK_TIMEOUT_S", raising=False)
    assert locks.timeout_from_env() == locks.DEFAULT_TIMEOUT_S
    monkeypatch.setenv("STARTUP_LOCK_TIMEOUT_S", "5")
    assert locks.timeout_from_env() == 5.0
    monkeypatch.setenv("STARTUP_LOCK_TIMEOUT_S", "0")
    assert locks.timeout_from_env() == 1.0  # 下限 1s
    monkeypatch.setenv("STARTUP_LOCK_TIMEOUT_S", "abc")
    assert locks.timeout_from_env() == locks.DEFAULT_TIMEOUT_S


def test_key_parts_split_64bit():
    classid, objid = locks._key_parts(0x534944413031)
    assert (classid << 32) | objid == 0x534944413031
    assert locks._key_parts(729138) == (0, 729138)


def test_startup_ddl_lock_uses_bounded_acquire(monkeypatch):
    """`_startup_ddl_lock` 必须走有界获取（不再有裸 pg_advisory_lock）。"""
    import src.web.database as db_mod

    called = {}

    def fake_acquire(conn, key, **kw):
        called["key"] = key
        called["label"] = kw.get("label")

    monkeypatch.setattr(locks, "acquire", fake_acquire)
    monkeypatch.setattr(locks, "release", lambda conn, key: called.setdefault("released", key))

    class FakeEngine:
        class dialect:
            name = "postgresql"

        def connect(self):
            class C:
                def execution_options(self, **kw):
                    return self

                def close(self):
                    called["closed"] = True

            return C()

    with db_mod._startup_ddl_lock(FakeEngine()):
        pass
    assert called["key"] == 0x534944413031
    assert called["label"] == "启动 DDL 锁"
    assert called["released"] == 0x534944413031


def test_run_versioned_migrations_uses_bounded_acquire(monkeypatch):
    """迁移路径同样必须有界（旧实现是裸 pg_advisory_lock，无超时）。"""
    import src.web.migrations as mig

    called = {}

    def fake_acquire(conn, key, **kw):
        called["key"] = key

    monkeypatch.setattr(locks, "acquire", fake_acquire)
    monkeypatch.setattr(locks, "release", lambda conn, key: called.setdefault("released", key))
    monkeypatch.setattr(mig, "_run_migrations_inner", lambda engine: called.setdefault("ran", True))

    class FakeEngine:
        class dialect:
            name = "postgresql"

        def connect(self):
            class C:
                def execution_options(self, **kw):
                    return self

                def close(self):
                    pass

            return C()

    mig.run_versioned_migrations(FakeEngine())
    assert called["key"] == mig._MIGRATION_LOCK_KEY
    assert called.get("ran") is True
    assert called.get("released") == mig._MIGRATION_LOCK_KEY


# ── 真 PG（有 SIDA_TEST_PG_URL 才跑）────────────────────────────────────

@pytest.mark.skipif(
    not os.getenv("SIDA_TEST_PG_URL"), reason="需要隔离 PG（SIDA_TEST_PG_URL）"
)
def test_pg_lock_timeout_and_recovery():
    from sqlalchemy import create_engine, text

    url = os.environ["SIDA_TEST_PG_URL"]
    engine = create_engine(url)
    key = 987654321
    holder = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    try:
        assert holder.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": key}).scalar()
        waiter = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
        try:
            with pytest.raises(locks.AdvisoryLockTimeout) as exc:
                locks.acquire(waiter, key, timeout_s=0.6, poll_s=0.1)
            # 诊断里应能看到持锁者 pid
            assert "pid=" in str(exc.value)
        finally:
            waiter.close()
    finally:
        holder.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": key})
        holder.close()
        engine.dispose()
