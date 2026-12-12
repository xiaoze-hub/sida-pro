"""P1a 决策假设日志的**隔离 PostgreSQL** 验证（行锁并发 / 只追加触发器 / 迁移回退）。

只跑隔离临时库（默认跳过）:
    SIDA_TEST_PG_URL="postgresql+psycopg2://$role@/sida_hyp_test?host=$private_socket" \
      python -m pytest tests/test_decision_hypothesis_pg.py -q

安全闸：库名必须 `sida_hyp_` 开头，且不得是 sida/postgres 等真实库；不满足直接 fail。
"""

from __future__ import annotations

import os
import threading

from typing import Any

import pytest
import sqlalchemy as sa

pytestmark = pytest.mark.skipif(
    not os.environ.get("SIDA_TEST_PG_URL"),
    reason="未提供 SIDA_TEST_PG_URL(隔离临时 PG 库), 跳过真实 PG 验证",
)

FORBIDDEN = {"sida", "postgres", "template1", "sida_prod", "panwatch"}
DAY = "20261212"
KEY = "resonance3|002361|20261212"


def _ev(snapshot: dict, *, etype="first_seen", visible="2026-12-12T10:31:00+08:00"):
    ev = {
        "event_type": etype,
        "source": "pg-test",
        "visible_at": visible,
        "as_of": DAY,
        "snapshot": snapshot,
        "algorithm": "pg.v1",
        "run_id": "v0.11.69",
        "pool_version": "pool-1",
    }
    if etype in ("revised", "confirmed", "invalidated"):
        ev["reason"] = "pg test"
    return ev


@pytest.fixture()
def pg():
    from src.web.migrations import _m175_decision_log, _m261_decision_hypothesis_journal

    url = os.environ["SIDA_TEST_PG_URL"]
    eng = sa.create_engine(url, future=True)
    assert eng.dialect.name == "postgresql", f"不是 PostgreSQL: {eng.dialect.name}"
    with eng.connect() as conn:
        dbname = str(conn.execute(sa.text("select current_database()")).scalar_one())
    assert dbname.startswith("sida_hyp_"), f"拒绝在非临时库上跑: {dbname}"
    assert dbname not in FORBIDDEN, f"拒绝在真实库上跑: {dbname}"
    from uuid import uuid4

    # 迁移查询 public；不能靠 search_path 隔离。仅在本机私有 socket 上新建随机空库。
    with eng.connect() as conn:
        assert conn.scalar(sa.text("SELECT inet_server_addr() IS NULL")), "必须用本机私有 socket"
        role = conn.scalar(sa.text("SELECT current_user"))
    tmp = "sida_hyp_" + uuid4().hex
    probe = sa.create_engine(eng.url.set(database=tmp))
    created = False
    try:
        with eng.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.exec_driver_sql(f'CREATE DATABASE "{tmp}"')
            created = True
        with probe.begin() as conn:
            assert tuple(conn.execute(sa.text(
                "SELECT current_database(), current_user, current_schema(), inet_server_addr() IS NULL"
            )).one()) == (tmp, role, "public", True)
            _m175_decision_log(conn)
            _m261_decision_hypothesis_journal(conn)
        yield probe
    finally:
        probe.dispose()
        if created:
            with eng.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                conn.exec_driver_sql(f'DROP DATABASE "{tmp}"')
                assert not conn.scalar(sa.text("SELECT 1 FROM pg_database WHERE datname=:n"), {"n": tmp})
        eng.dispose()


def _counts(eng):
    with eng.connect() as conn:
        ev = int(conn.execute(sa.text("SELECT COUNT(*) FROM decision_evidence_event")).scalar())
        hyp = conn.execute(
            sa.text("SELECT supporting, counter, event_count, revision, status FROM decision_hypothesis "
                    "WHERE hypothesis_key = :k AND scope = 'system'"),
            {"k": KEY},
        ).fetchone()
    return ev, hyp


def test_concurrent_identical_replay_leaves_one_event(pg):
    from src.core import decision_hypothesis as dh

    barrier = threading.Barrier(8)
    outcomes: list[int] = []
    lock = threading.Lock()

    def worker():
        barrier.wait()
        out = dh.record_events(
            pg, signal_kind="resonance3", symbol="002361", trade_date=DAY,
            scope="system", origin="signal", algorithm="pg.v1", run_id="v0.11.69",
            pool_version="pool-1", events=[_ev({"same": 1})],
        )
        with lock:
            outcomes.append(int(out["accepted"]))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert len(outcomes) == 8 and sum(outcomes) == 1, f"同一幂等键并发只应落 1 条, 实际 {outcomes}"
    ev, hyp = _counts(pg)
    assert ev == 1
    assert hyp[2] == 1 and hyp[3] == 1, "重放不得改最新态"


def test_concurrent_distinct_evidence_serialises_counts(pg):
    from src.core import decision_hypothesis as dh

    dh.record_events(pg, signal_kind="resonance3", symbol="002361", trade_date=DAY,
                     events=[_ev({"same": 1})])
    barrier = threading.Barrier(6)

    def worker(i: int):
        barrier.wait()
        dh.record_events(
            pg, signal_kind="resonance3", symbol="002361", trade_date=DAY,
            scope="system", origin="signal", algorithm="pg.v1", run_id="v0.11.69",
            pool_version="pool-1", events=[_ev({"support": i}, etype="support")],
        )

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    ev, hyp = _counts(pg)
    assert ev == 7, f"1 首次 + 6 条不同正证据, 实际 {ev}"
    assert hyp[0] == 6, f"正证据计数应为 6, 实际 {hyp[0]}"
    assert hyp[2] == 7 and hyp[3] == 7, "事件数与修订号应精确等于实际追加数"
    # 序号连续无重复（行锁串行 + 唯一索引）
    with pg.connect() as conn:
        seqs = [r[0] for r in conn.execute(
            sa.text("SELECT seq FROM decision_evidence_event WHERE hypothesis_key = :k ORDER BY seq"),
            {"k": KEY},
        ).fetchall()]
    assert seqs == list(range(1, 8)), seqs


def test_append_only_trigger_on_pg(pg):
    from src.core import decision_hypothesis as dh
    dh.record_events(pg, signal_kind="resonance3", symbol="002361", trade_date=DAY,
                     events=[_ev({"same": 1})])
    with pytest.raises(Exception) as ei:
        with pg.begin() as conn:
            conn.execute(sa.text("UPDATE decision_evidence_event SET reason = 'x'"))
    assert "append-only" in str(ei.value)
    with pytest.raises(Exception) as ei2:
        with pg.begin() as conn:
            conn.execute(sa.text("DELETE FROM decision_evidence_event"))
    assert "append-only" in str(ei2.value)


def test_concurrent_expiry_sweep_marks_once(pg, monkeypatch: pytest.MonkeyPatch) -> None:
    from src.core import decision_hypothesis as dh

    monkeypatch.setattr(dh, "today_cst", lambda: "2026-12-20")
    monkeypatch.setattr(dh, "now_cst", lambda: "2026-12-20T18:40:00+08:00")

    dh.record_events(
        pg, signal_kind="expiry", symbol="600000", trade_date=DAY, scope="system",
        algorithm="pg.v1", run_id="v", pool_version="p", deadline="2026-12-15",
        events=[_ev({"e": 1})],
    )
    results: list[int] = []
    lock = threading.Lock()

    def worker():
        out = dh.expire_due(pg, as_of="20261220")
        with lock:
            results.append(int(out["expired"]))

    ts = [threading.Thread(target=worker) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=30)
    assert len(results) == 4 and sum(results) == 1, f"并发到期扫描只应追加 1 次, 实际 {results}"
    hyp = dh.get_timeline(pg, key="expiry|600000|20261212")["hypothesis"]
    assert hyp["status"] == dh.STATUS_EXPIRED
    assert hyp["event_count"] == 2


def test_migration_rerun_and_rollback_keep_old_path_working(pg):
    from src.core.decision_hypothesis import has_journal_tables, observe_signal
    from src.core.decision_log import record_signal
    from src.web.migrations import _m261_decision_hypothesis_journal as m261

    # 回退：删触发器/函数/两张表（等价于把迁移 261 整体撤掉）
    with pg.begin() as conn:
        conn.execute(sa.text("DROP TRIGGER IF EXISTS trg_decision_evidence_no_update ON decision_evidence_event"))
        conn.execute(sa.text("DROP TRIGGER IF EXISTS trg_decision_evidence_no_delete ON decision_evidence_event"))
        conn.execute(sa.text("DROP TRIGGER IF EXISTS trg_decision_evidence_no_truncate ON decision_evidence_event"))
        conn.execute(sa.text("DROP FUNCTION IF EXISTS decision_evidence_event_append_only()"))
        conn.execute(sa.text("DROP TABLE IF EXISTS decision_evidence_event"))
        conn.execute(sa.text("DROP TABLE IF EXISTS decision_hypothesis"))
    from src.core import decision_hypothesis as dh

    dh._table_cache.clear()
    assert has_journal_tables(pg) is False
    # 旧代码路径照常写信号；证据旁路静默跳过
    record_signal(pg, signal_kind="resonance3", symbol="600000", trade_date="2026-12-11",
                  price=8.8, source="pg-test")
    assert observe_signal(pg, signal_kind="resonance3", symbol="600000",
                          trade_date="2026-12-11", source="pg-test", price=8.8) is None
    with pg.connect() as conn:
        n = int(conn.execute(sa.text("SELECT COUNT(*) FROM decision_log")).scalar())
    assert n >= 1
    # 重新升级（幂等）
    with pg.begin() as conn:
        m261(conn)
        m261(conn)
    dh._table_cache.clear()
    assert has_journal_tables(pg) is True


def test_pg_rejects_truncate(pg) -> None:
    with pytest.raises(sa.exc.DBAPIError, match="append-only"):
        with pg.begin() as conn:
            conn.execute(sa.text("TRUNCATE decision_evidence_event"))


def test_pg_concurrent_signal_and_private_track(pg) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from src.core import decision_hypothesis as dh
    from src.core.decision_log import record_signal

    args: dict[str, Any] = dict(signal_kind="race", symbol="000001", trade_date=DAY)
    with ThreadPoolExecutor(max_workers=8) as workers:
        list(workers.map(lambda i: record_signal(pg, **args, price=i, source="scan"), range(1, 9)))
        results = list(workers.map(lambda i: dh.track_for_user(
            pg, **args, user_id=f"member{i % 4}", visible_at=f"2026-12-12T11:00:{i:02d}+08:00"
        ), range(16)))
    assert sum(r["accepted"] for r in results) == 4
    tl = dh.get_timeline(pg, key="race|000001|20261212")
    assert tl["count"] == 8
    with pg.connect() as conn:
        price = conn.scalar(sa.text("SELECT price_at_signal FROM decision_log WHERE signal_kind='race'"))
    assert tl["events"][-1]["snapshot"]["price_at_signal"] == price
    for i in range(4):
        private = dh.get_timeline(pg, key="race|000001|20261212", scope=f"user:member{i}")
        assert private["count"] == 1 and private["events"][0]["snapshot"]["source_revision"] == 8


def test_pg_savepoint_rollback_and_settlement_dates(pg: sa.Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    from src.core import decision_hypothesis as dh
    from src.core.decision_log import record_signal

    monkeypatch.setattr(dh, "today_cst", lambda: "2026-12-12")
    args: dict[str, Any] = dict(signal_kind="race", symbol="000001", trade_date=DAY)
    record_signal(pg, **args, source="scan", price=10)
    with monkeypatch.context() as mp:
        def fail_journal(engine: sa.Engine, *, connection: sa.Connection, **kwargs: Any) -> None:
            connection.exec_driver_sql("SELECT 1 / 0")
        mp.setattr(dh, "observe_signal", fail_journal)
        record_signal(pg, **args, source="scan", price=11)
    with pg.connect() as conn:
        assert conn.scalar(sa.text("SELECT price_at_signal FROM decision_log")) == 11
    for value in ("20991231", "bad-date", ""):
        with pytest.raises(dh.HypothesisError):
            dh.expire_due(pg, as_of=value)
        with pytest.raises(dh.HypothesisError):
            dh.reconcile_outcome(pg, **args, as_of=value, reason="test", outcome="confirmed", evidence=["test"])
    tl = dh.get_timeline(pg, key="race|000001|20261212")
    assert tl["count"] == 1 and tl["hypothesis"]["status"] == "open"
