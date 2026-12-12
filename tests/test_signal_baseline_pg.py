# -*- coding: utf-8 -*-
"""P2a 同池基准在**真 PG** 上的验收（2026-12-12）。

SQLite 证不了的三件事，这里单独证：
  ① 迁移 262 在 PG 上的 DDL 真实可用（SERIAL 主键 / DOUBLE PRECISION / 唯一索引），
     重跑幂等，且**不动** decision_log（回退 = 旧代码照读）；
  ② `upsert_snapshot` 的 UPDATE→INSERT 分支在 PG 的 UPDATE rowcount 语义下真的幂等
     （同一快照日重跑不堆行）；
  ③ `compute()` 的流式日线扫描与 `index_daily` 读取在 PG 方言下跑得通。

默认跳过；SIDA_BASELINE_PRIVATE_PG=1 启动只监听私有 Unix socket 的临时 PG，
SIDA_BASELINE_TIMESCALE=1 同时验证 hypertable；不读外部连接串，不清理任何已有表。
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy import text

from src.core import signal_baseline as sb
from src.web.migrations import (
    _m175_decision_log,
    _m261_decision_hypothesis_journal,
    _m262_signal_baseline_snapshot,
    _m263_signal_candidate_pool,
)

pytestmark = pytest.mark.skipif(
    os.getenv("SIDA_BASELINE_PRIVATE_PG") != "1", reason="需显式启用独立临时 PG",
)


@pytest.fixture(scope="module")
def cluster():
    bindir = Path(subprocess.check_output(["pg_config", "--bindir"], text=True).strip())
    role = "sb_" + uuid4().hex[:10]
    with tempfile.TemporaryDirectory(prefix="sbpg_") as base:
        root = Path(base) / "data"
        subprocess.run([bindir / "initdb", "-D", root, "-U", role, "-A", "trust",
                        "--no-locale", "-E", "UTF8"], check=True)
        ctl = [bindir / "pg_ctl", "-D", root, "-w"]
        opts = f"-k {base} -c listen_addresses='' -c timezone=UTC"
        if os.getenv("SIDA_BASELINE_TIMESCALE") == "1":
            opts += " -c shared_preload_libraries=timescaledb"
        subprocess.run(ctl + ["-l", Path(base) / "pg.log", "-o", opts, "start"], check=True)
        try:
            yield sa.URL.create("postgresql+psycopg2", username=role, database="postgres",
                                query={"host": base, "port": "5432"})
        finally:
            subprocess.run(ctl + ["stop", "-m", "fast"], check=True)


@pytest.fixture()
def pg(cluster):
    db = "test_sb_" + uuid4().hex
    admin = sa.create_engine(cluster, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        assert conn.scalar(text("show unix_socket_directories")) == cluster.query["host"]
        assert conn.scalar(text("select current_user")) == cluster.username
        conn.exec_driver_sql("CREATE DATABASE " + db)
    admin.dispose()
    eng = sa.create_engine(cluster.set(database=db))
    with eng.begin() as conn:
        assert conn.execute(text("SELECT current_database(), current_user, current_schema()" )).one() == (
            db, cluster.username, "public",
        )
        _m175_decision_log(conn)
        _m261_decision_hypothesis_journal(conn)
        _m262_signal_baseline_snapshot(conn)
        _m263_signal_candidate_pool(conn)
        conn.execute(text("ALTER TABLE decision_log ADD COLUMN regime VARCHAR(16)"))
        conn.execute(text("ALTER TABLE decision_log ADD COLUMN outcome_state VARCHAR(24)"))
        conn.execute(
            text(
                "CREATE TABLE klines (symbol TEXT, market TEXT, period TEXT, adjust TEXT, "
                "source TEXT, quality_flag INT, ts TIMESTAMPTZ, open DOUBLE PRECISION, "
                "high DOUBLE PRECISION, low DOUBLE PRECISION, close DOUBLE PRECISION, "
                "volume DOUBLE PRECISION)"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE index_daily (trade_date VARCHAR(10), code VARCHAR(16), "
                "market VARCHAR(8), close DOUBLE PRECISION)"
            )
        )
        if os.getenv("SIDA_BASELINE_TIMESCALE") == "1":
            conn.exec_driver_sql("CREATE EXTENSION timescaledb")
            conn.exec_driver_sql("SELECT create_hypertable('klines','ts')")
        for sym, base in (("600000", 10.0), ("300001", 20.0), ("000001", 8.0)):
            for i, day in enumerate(("2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05")):
                price = base + i * 0.1
                conn.execute(
                    text(
                        "INSERT INTO klines VALUES (:s,'CN','1d','qfq','tq',1,:ts,:p,:p2,:lo,:p,100)"
                    ),
                    {"s": sym, "ts": f"{day} 00:00:00+08:00", "p": price, "p2": price + 0.05,
                     "lo": price - 0.05},
                )
        for i in range(40):
            conn.execute(
                text("INSERT INTO index_daily VALUES (:d,'000001','CN',:c)"),
                {"d": f"2026-09-{i + 1:02d}", "c": 3000.0 + i},
            )
    try:
        yield eng
    finally:
        eng.dispose()


def _seed_signal(eng, *, day="20261103", kind="resonance3", symbol="600000"):
    with eng.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO decision_log (signal_kind, symbol, trade_date, created_at, regime) "
                "VALUES (:k,:s,:d,:ts,'ferment')"
            ),
            {"k": kind, "s": symbol, "d": day, "ts": f"{day[:4]}-{day[4:6]}-{day[6:]} 16:00:00"},
        )


def test_pg_migration_is_idempotent_and_additive(pg):
    with pg.begin() as conn:
        _m262_signal_baseline_snapshot(conn)  # 重跑
        cols = {
            r[0]
            for r in conn.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name='signal_baseline_snapshot'"
                )
            )
        }
        dl_cols = {
            r[0]
            for r in conn.execute(
                text(
                    "SELECT column_name FROM information_schema.columns WHERE table_name='decision_log'"
                )
            )
        }
        idx = conn.execute(
            text("SELECT indexname FROM pg_indexes WHERE tablename='signal_baseline_snapshot'")
        ).fetchall()
    assert {"excess_ret_pct", "cohort", "strata_json", "insufficient"} <= cols
    assert "signal_baseline_snapshot" not in dl_cols
    assert {"ret_t1", "hit_t5", "filled_at"} <= dl_cols, "旧表结构未被新迁移改动"
    assert any("ux_signal_baseline_key" in r[0] for r in idx)


def test_pg_compute_and_upsert_roundtrip_is_idempotent(pg):
    _seed_signal(pg, day="20261103")
    data = sb.compute(pg, days=60, horizons=[1], as_of="2026-11-10", min_sample=1, min_days=1)
    assert data["available"] and data["universe_size"] == 3
    it = data["items"][0]
    assert it["cohort"] == "recorded_same_day"
    assert it["gross"]["n"] == 1 and it["exec"]["n"] == 1

    assert sb.upsert_snapshot(pg, data) == 1
    with pg.connect() as conn:
        first = conn.execute(text("SELECT COUNT(*) FROM signal_baseline_snapshot")).scalar()
    assert sb.upsert_snapshot(pg, data) == 1
    with pg.connect() as conn:
        second = conn.execute(text("SELECT COUNT(*) FROM signal_baseline_snapshot")).scalar()
    assert first == second == 1, "同快照日重跑必须 UPDATE, 不堆行"

    loaded = sb.load(pg)
    assert loaded["available"] and loaded["as_of_date"] == "20261110"
    assert loaded["items"][0]["exec"]["excess_ret_pct"] == it["exec"]["excess_ret_pct"]
    assert isinstance(loaded["items"][0]["strata"], list)


def test_pg_old_read_paths_still_work_after_migration(pg):
    """迁移回退口径：只加表不动旧结构 ⇒ 旧读路径（stats/watchlist）照常。"""
    from src.core.decision_log import stats
    from src.core.signal_quality import watchlist_signal_quality

    _seed_signal(pg, day="20261103")
    out = stats(pg, days=60)
    assert out["rows"] and out["rows"][0]["signal_kind"] == "resonance3"
    # 自选池为空 → 显式不可用（不是异常、也不编造）
    wl = watchlist_signal_quality(pg, user_id="u-none", days=60)
    assert wl["available"] is False and wl["error"]

def test_pg_shanghai_midnight_and_missing_day(pg) -> None:
    with pg.connect() as conn:
        assert conn.scalar(text("SHOW timezone")) == "UTC"
    bars = dict(sb._iter_symbol_bars(pg, "2026-11-03", "2026-11-05"))["600000"]
    assert bars[0]["day"] == "2026-11-03" and bars[0]["open"] == 10.1
    _seed_signal(pg)
    with pg.begin() as conn:
        conn.exec_driver_sql("UPDATE klines SET quality_flag=0 WHERE symbol='600000' "
                             "AND ts='2026-11-03 16:00:00+00'")
    it = sb.compute(pg, days=60, horizons=[1], as_of="2026-11-10", min_sample=1, min_days=1)["items"][0]
    assert it["tradability"]["unknown"] == 1 and it["exec"]["n_days"] == 0

def test_pg_scan_to_snapshot_and_replay(pg, monkeypatch) -> None:
    """合成上游，实际扫描落账、首见、对照计算、快照和读取；进程 UTC。"""
    from src.core import resonance_scan as scan
    from src.core import signal_pool
    from src.core import market_regime
    from src.db import session

    codes = ["600000.SH", "300001.SZ"]
    monkeypatch.setattr(session, "get_write_engine", lambda: pg)
    monkeypatch.setattr(signal_pool, "now_cst", lambda: "2026-11-03T16:30:00+08:00")
    monkeypatch.setattr(market_regime, "current_regime", lambda: {"regime": "ferment"})
    monkeypatch.setattr(scan, "_stock_pool", lambda: [(s, "测试") for s in codes])
    monkeypatch.setattr(scan, "_fetch_daily", lambda *args: {
        c: [{"date": "20261103", "close": 10.1, "volume": 100}] for c in codes
    })
    monkeypatch.setattr(scan, "_fetch_funds", lambda *args: dict(zip(codes, [1, -1])))
    monkeypatch.setattr(scan, "evaluate_one", lambda bars, fund: dict(
        trend="G区间", activity=5, level="强", fund_net=fund, hits=[True, True, fund > 0],
        resonance=fund > 0, near=False,
    ))
    monkeypatch.setattr(scan, "_upsert", len)
    result = scan.scan(trade_date="20261103")
    assert result["logged"] == 1
    opts = dict(days=60, horizons=[1, 3], as_of="2026-11-05", min_sample=1, min_days=1)
    assert sb.refresh(pg, **opts)["written"] == 2
    snap = sb.load(pg)
    assert snap["cohorts"]["verified"] == 1  # 同一信号不能按期限重复累计
    it = snap["items"][0]
    assert it["match"]["paired_slots"] == it["n_days"] == 1
    assert it["exec"]["baseline_avg_ret_pct"] == pytest.approx(0.1 / 20.2 * 100 - 0.2, abs=1e-5)
    assert it["market_reference"]["n_days"] == 1
    with pg.begin() as conn:
        _m263_signal_candidate_pool(conn)
        assert conn.scalar(text("SELECT run_id FROM signal_candidate_pool")) == result["run_id"]
    for stmt in ("DELETE FROM signal_candidate_pool", "UPDATE signal_candidate_pool SET slots=2",
                 "TRUNCATE signal_candidate_pool"):
        with pytest.raises(sa.exc.DBAPIError, match="append-only"), pg.begin() as conn:
            conn.exec_driver_sql(stmt)
    # 新批次不能冒用旧批次的时刻，也不能留下可见的旧增量。
    assert scan.scan(trade_date="20261103")["logged"] == 1
    assert sb.refresh(pg, **opts)["written"] == 2
    snap = sb.load(pg)
    assert len(snap["items"]) == 2 and snap["cohorts"]["verified"] == 0
    assert all(it["insufficient"] for it in snap["items"])


def test_pg_migration_transaction_rollback(cluster) -> None:
    db = "test_sb_" + uuid4().hex
    admin = sa.create_engine(cluster, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        assert conn.scalar(text("show unix_socket_directories")) == cluster.query["host"]
        conn.exec_driver_sql("CREATE DATABASE " + db)
    admin.dispose()
    eng = sa.create_engine(cluster.set(database=db))
    with eng.begin() as conn:
        _m175_decision_log(conn)
        conn.exec_driver_sql("INSERT INTO decision_log(signal_kind,symbol,trade_date) "
                             "VALUES ('resonance3','600000','20261103')")
    with pytest.raises(RuntimeError, match="rollback"), eng.begin() as conn:
        _m262_signal_baseline_snapshot(conn)
        _m263_signal_candidate_pool(conn)
        raise RuntimeError("rollback")
    assert not sa.inspect(eng).has_table("signal_candidate_pool")
    assert not sa.inspect(eng).has_table("signal_baseline_snapshot")
    with eng.begin() as conn:
        assert conn.scalar(text("SELECT COUNT(*) FROM decision_log")) == 1
    eng.dispose()
