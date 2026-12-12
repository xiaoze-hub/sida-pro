"""P1a 决策假设日志的**隔离 PostgreSQL** 验证（行锁并发 / 只追加触发器 / 迁移回退）。

只跑隔离临时库（默认跳过）:
    SIDA_TEST_PG_URL=postgresql+psycopg2://user:pw@127.0.0.1:5432/sida_hyp_test \
      python -m pytest tests/test_decision_hypothesis_pg.py -q

安全闸：库名必须 `sida_hyp_` 开头，且不得是 sida/postgres 等真实库；不满足直接 fail。
"""

from __future__ import annotations

import os
import threading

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


@pytest.fixture(scope="module")
def pg():
    from src.web.migrations import _m175_decision_log, _m261_decision_hypothesis_journal

    url = os.environ["SIDA_TEST_PG_URL"]
    eng = sa.create_engine(url, future=True)
    assert eng.dialect.name == "postgresql", f"不是 PostgreSQL: {eng.dialect.name}"
    with eng.connect() as conn:
        dbname = str(conn.execute(sa.text("select current_database()")).scalar_one())
    assert dbname.startswith("sida_hyp_"), f"拒绝在非临时库上跑: {dbname}"
    assert dbname not in FORBIDDEN, f"拒绝在真实库上跑: {dbname}"
    with eng.begin() as conn:
        _m175_decision_log(conn)
        _m261_decision_hypothesis_journal(conn)
    with eng.begin() as conn:
        conn.execute(sa.text("TRUNCATE decision_evidence_event, decision_hypothesis"))
        conn.execute(sa.text("DELETE FROM decision_log"))
    return eng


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
    assert sum(outcomes) == 1, f"同一幂等键并发只应落 1 条, 实际 {outcomes}"
    ev, hyp = _counts(pg)
    assert ev == 1
    assert hyp[2] == 1 and hyp[3] == 1, "重放不得改最新态"


def test_concurrent_distinct_evidence_serialises_counts(pg):
    from src.core import decision_hypothesis as dh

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
    with pytest.raises(Exception) as ei:
        with pg.begin() as conn:
            conn.execute(sa.text("UPDATE decision_evidence_event SET reason = 'x'"))
    assert "append-only" in str(ei.value)
    with pytest.raises(Exception) as ei2:
        with pg.begin() as conn:
            conn.execute(sa.text("DELETE FROM decision_evidence_event"))
    assert "append-only" in str(ei2.value)


def test_concurrent_expiry_sweep_marks_once(pg):
    from src.core import decision_hypothesis as dh

    with pg.begin() as conn:
        conn.execute(sa.text("TRUNCATE decision_evidence_event, decision_hypothesis"))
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
    assert sum(results) == 1, f"并发到期扫描只应追加 1 次, 实际 {results}"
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
