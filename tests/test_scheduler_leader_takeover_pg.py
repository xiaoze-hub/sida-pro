"""真 APScheduler + 隔离 PG(含 TimescaleDB): 验证 standby 接手后**真的跑了一次任务**。

单元测试只能证明"回调被调用", 不能证明调度器真的把任务跑起来。这里用真实
`BackgroundScheduler` 起一个 0.3s 的 interval job, 任务体往 PG 的 `app_jobs`
写回执; leader 进程"死掉"后断言 standby 接手并在新时间点写出新的回执行。

隔离 PG 入口(二选一, 都指向**一次性**库, 绝不碰既有库):
  1. `SIDA_TEST_PG_ADMIN=postgresql+psycopg2://<可建库角色>:<pw>@127.0.0.1:5432/postgres`
  2. `pg_virtualenv -o shared_preload_libraries=timescaledb -- pytest tests/test_scheduler_leader_takeover_pg.py`
     (由 PG* 环境变量推导管理连接)

Redis 仍是假实现(测试机不该依赖真实 Redis), TTL/续期/重抢节奏按秒级缩短。
"""
from __future__ import annotations

import importlib.util
import itertools
import os
import re
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import quote

import pytest
from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parent.parent
SL_PATH = ROOT / "src" / "core" / "scheduler_leader.py"
_SEQ = itertools.count()

_DB_RE = re.compile(r"^sida_leader_t_[0-9a-f]{10}$")
_ROLE_RE = re.compile(r"^sida_leader_u_[0-9a-f]{10}$")
_FORBIDDEN = frozenset({"postgres", "template0", "template1", "sida", "sida-pro", "sida_pro"})


def _admin_url() -> str:
    url = (os.environ.get("SIDA_TEST_PG_ADMIN") or "").strip()
    if url:
        return url
    host = (os.environ.get("PGHOST") or "").strip()
    user = (os.environ.get("PGUSER") or "").strip()
    port = (os.environ.get("PGPORT") or "5432").strip()
    pwd = os.environ.get("PGPASSWORD") or ""
    if not host or not user:
        return ""
    auth = quote(user) + (f":{quote(pwd)}" if pwd else "")
    if host.startswith("/"):
        # unix socket 目录: 走 query 参数
        return f"postgresql+psycopg2://{auth}@/{quote('postgres')}?host={quote(host)}&port={port}"
    return f"postgresql+psycopg2://{auth}@{host}:{port}/postgres"


ADMIN_URL = _admin_url()


def _ident(name: str, pattern: re.Pattern[str]) -> str:
    if pattern.fullmatch(name) is None or name in _FORBIDDEN:
        raise RuntimeError(f"拒绝操作非专属测试对象: {name!r}")
    return name


@pytest.fixture(scope="module")
def pg_url():
    if not ADMIN_URL:
        pytest.skip(
            "需要隔离 PG(SIDA_TEST_PG_ADMIN 或 pg_virtualenv 的 PG* 环境变量); "
            "不接受在既有库上跑"
        )
    admin = create_engine(ADMIN_URL, isolation_level="AUTOCOMMIT", future=True)
    try:
        with admin.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001
        admin.dispose()
        pytest.skip(f"隔离 PG 连不上: {type(exc).__name__}: {exc}")

    suffix = uuid.uuid4().hex[:10]
    dbname = _ident(f"sida_leader_t_{suffix}", _DB_RE)
    role = _ident(f"sida_leader_u_{suffix}", _ROLE_RE)
    pwd = f"pw_{uuid.uuid4().hex[:16]}"
    with admin.connect() as conn:
        conn.execute(text(f'CREATE ROLE "{role}" LOGIN PASSWORD \'{pwd}\''))
        conn.execute(text(f'CREATE DATABASE "{dbname}" OWNER "{role}"'))
    url = make_url(ADMIN_URL).set(database=dbname, username=role, password=pwd)
    url = url.set(drivername="postgresql+psycopg2")
    url_str = url.render_as_string(hide_password=False)
    try:
        eng = create_engine(url_str, isolation_level="AUTOCOMMIT", future=True)
        with eng.connect() as conn:
            assert conn.execute(text("SELECT current_database()")).scalar_one() == dbname
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS timescaledb"))
            ext = conn.execute(
                text("SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'")
            ).scalar_one()
            # 证明这套隔离库真的带 TimescaleDB(生产 K 线口径的底座)
            conn.execute(
                text(
                    "CREATE TABLE IF NOT EXISTS klines_probe ("
                    " symbol TEXT NOT NULL, ts TIMESTAMPTZ NOT NULL, close DOUBLE PRECISION)"
                )
            )
            conn.execute(
                text("SELECT create_hypertable('klines_probe', 'ts', if_not_exists => TRUE)")
            )
            n_hyper = conn.execute(
                text(
                    "SELECT count(*) FROM timescaledb_information.hypertables "
                    "WHERE hypertable_name = 'klines_probe'"
                )
            ).scalar_one()
            assert n_hyper == 1
            conn.execute(
                text(
                    """
CREATE TABLE IF NOT EXISTS app_jobs (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  label TEXT DEFAULT '',
  status TEXT NOT NULL DEFAULT 'pending',
  progress INTEGER DEFAULT 0,
  stage TEXT DEFAULT '',
  message TEXT DEFAULT '',
  error TEXT DEFAULT '',
  created_at TIMESTAMP NOT NULL,
  updated_at TIMESTAMP NOT NULL,
  finished_at TIMESTAMP
)
"""
                )
            )
        eng.dispose()
        print(f"\n[隔离 PG] database={dbname} timescaledb={ext} hypertable=klines_probe(1 行)")
    except Exception:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{dbname}"'))
            conn.execute(text(f'DROP ROLE IF EXISTS "{role}"'))
        admin.dispose()
        raise
    try:
        yield url_str
    finally:
        with admin.connect() as conn:
            conn.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :d AND pid <> pg_backend_pid()"
                ),
                {"d": dbname},
            )
            conn.execute(text(f'DROP DATABASE IF EXISTS "{dbname}"'))
            conn.execute(text(f'DROP ROLE IF EXISTS "{role}"'))
        admin.dispose()


# ── 假 Redis(真时钟) ─────────────────────────────────────────────


class FakeRedisCluster:
    def __init__(self) -> None:
        self.down = False
        self.data: dict[str, tuple[bytes, float | None]] = {}
        self._lk = threading.RLock()

    def client(self):
        return self

    def _alive(self, key: str) -> bytes | None:
        item = self.data.get(key)
        if item is None:
            return None
        value, exp = item
        if exp is not None and time.time() >= exp:
            self.data.pop(key, None)
            return None
        return value

    def set(self, key, value, nx=False, ex=None):
        if self.down:
            raise ConnectionError("redis down")
        with self._lk:
            if nx and self._alive(key) is not None:
                return False
            raw = value.encode() if isinstance(value, str) else value
            self.data[key] = (raw, time.time() + ex if ex else None)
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
            self.data[key] = (cur, time.time() + ttl)
            return True

    def delete(self, key):
        with self._lk:
            self.data.pop(key, None)
            return 1


def new_worker(cluster: FakeRedisCluster, wid: str, hook):
    name = f"_sl_pg_{next(_SEQ)}"
    spec = importlib.util.spec_from_file_location(name, SL_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod._client = cluster.client  # type: ignore[assignment]
    mod.worker_id = lambda w=wid: w  # type: ignore[assignment]
    mod.ACQUIRE_RETRY_SECONDS = 0  # type: ignore[assignment]
    # 秒级化, 让"30s 租约 + 30s 重抢"在几秒内可测(生产值仍是 30/30)
    mod.TTL_SECONDS = 2  # type: ignore[assignment]
    mod.RENEW_INTERVAL = 0.3  # type: ignore[assignment]
    mod.STANDBY_POLL_SECONDS = 0.3  # type: ignore[assignment]
    mod.STANDBY_JITTER_SECONDS = 0.1  # type: ignore[assignment]
    mod.attach_services(hook)
    return mod


class Recorder:
    """每个 worker 一个: 起真 APScheduler, 任务写 app_jobs 回执。"""

    def __init__(self, engine, tag: str) -> None:
        self.engine = engine
        self.tag = tag
        self.scheduler = BackgroundScheduler(timezone="Asia/Shanghai")
        self.ticks = 0

    def tick(self) -> None:
        self.ticks += 1
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO app_jobs (id, kind, label, status, progress, stage, "
                    "message, error, created_at, updated_at, finished_at) "
                    "VALUES (:i, :k, :l, 'succeeded', 100, 'tick', :m, '', now(), now(), now())"
                ),
                {
                    "i": uuid.uuid4().hex,
                    "k": "leader-takeover-probe",
                    "l": f"worker-{self.tag}",
                    "m": f"tick by {self.tag}",
                },
            )

    def start(self) -> bool:
        self.scheduler.add_job(
            self.tick, "interval", seconds=0.3, id=f"probe-{self.tag}",
            max_instances=1, coalesce=True, misfire_grace_time=5,
        )
        self.scheduler.start()
        return True

    def stop(self) -> None:
        try:
            self.scheduler.shutdown(wait=False)
        except Exception:  # noqa: BLE001
            pass


def _rows(engine, tag: str) -> list[tuple]:
    with engine.connect() as conn:
        return list(
            conn.execute(
                text(
                    "SELECT id, message, created_at FROM app_jobs "
                    "WHERE message = :m ORDER BY created_at"
                ),
                {"m": f"tick by {tag}"},
            )
        )


def _wait_until(pred, timeout: float, interval: float = 0.05) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(interval)
    return pred()


def test_takeover_runs_a_real_scheduled_job(pg_url):
    engine = create_engine(pg_url, future=True)
    cluster = FakeRedisCluster()
    rec_a = Recorder(engine, "A")
    rec_b = Recorder(engine, "B")
    hook_calls: list[str] = []

    def hook_a():
        hook_calls.append("A")
        return rec_a.start()

    def hook_b():
        hook_calls.append("B")
        return rec_b.start()

    a = new_worker(cluster, "pgA:1", hook_a)
    b = new_worker(cluster, "pgB:2", hook_b)

    try:
        # 1) A 抢到租约并真的开始在跑任务
        assert a.try_acquire()[0] is True
        assert a.leader_state() == "leader"
        assert _wait_until(lambda: len(_rows(engine, "A")) >= 2, timeout=8), "A 的 job 没跑起来"

        # 2) B 启动: 只能 standby, 一条回执都不许写
        assert b.try_acquire()[0] is False
        assert b.leader_state() == "standby"
        assert hook_calls == ["A"]
        assert _rows(engine, "B") == []

        # 3) leader 进程"退出": 停调度器 + 停续期(租约等 TTL 自然过期)
        killed_at = time.time()
        rec_a.stop()
        a.shutdown()
        a_rows_at_kill = len(_rows(engine, "A"))

        # 4) standby 应在 SLA 内接手, 并真的跑起自己的 job
        assert _wait_until(lambda: b.leader_state() == "leader", timeout=10), (
            f"standby 没接手, state={b.leader_state()}"
        )
        takeover_at = time.time()
        assert b.leader_state() == "leader"
        assert hook_calls == ["A", "B"]
        assert _wait_until(lambda: len(_rows(engine, "B")) >= 1, timeout=8), "接手后 job 没跑"

        b_rows = _rows(engine, "B")
        a_rows_after = _rows(engine, "A")
        latency = takeover_at - killed_at
        print(
            f"\n[真 PG 接手实测] leader 死亡 → standby 接手: {latency:.2f}s "
            f"(TTL={b.TTL_SECONDS}s, poll={b.STANDBY_POLL_SECONDS}s)"
        )
        print(f"[真 PG 回执] A(t={'死于'}) rows={len(a_rows_after)} / B rows={len(b_rows)}")
        for r in b_rows[:3]:
            print(f"  app_jobs B: id={r[0]} message={r[1]} created_at={r[2]}")

        # 5) 红线: 交接后 A 不再有新增回执(B 起来后 A 的调度器已停), B 有真回执
        assert len(b_rows) >= 1
        assert len(a_rows_after) == a_rows_at_kill, "leader 已退出却还在跑任务(双跑)"
        # B 的回执时间必须晚于 kill(证明是接手后新跑的, 不是历史行)
        assert b_rows[0][2].timestamp() >= killed_at - 1.0
    finally:
        rec_a.stop()
        rec_b.stop()
        a.shutdown()
        b.shutdown()
        cluster.data.clear()
        engine.dispose()
