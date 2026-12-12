# -*- coding: utf-8 -*-
"""P2b 治理在**真 PG** 上的验收（2026-12-13）。

SQLite 证不了的四件事：
  ① 迁移 264–267 的 DDL 在 PG 上真实可用（SERIAL / DOUBLE PRECISION / 唯一索引 / 触发器），
     重跑幂等；
  ② 参数版本与生命周期事件是**库级 append-only**（UPDATE/DELETE 被触发器拒绝）；
  ③ 指标表 `ON CONFLICT` upsert 在 PG 下同键重跑只更新、不堆行；
  ④ 「回退」= 只删新增表：旧表（decision_log / signal_baseline_snapshot）数据原样，
     治理读取降级为 available=false + 原因，不 500。

默认跳过；SIDA_GOVERNANCE_PRIVATE_PG=1 起只监听私有 Unix socket 的临时 PG
（SIDA_GOVERNANCE_TIMESCALE=1 同时验证 TimescaleDB 扩展可加载）。
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy import text

from src.core import signal_governance as gov
from src.web.migrations import (
    _m175_decision_log,
    _m261_decision_hypothesis_journal,
    _m262_signal_baseline_snapshot,
    _m263_signal_candidate_pool,
    _m264_signal_param_version,
    _m265_signal_governance_metric,
    _m266_signal_shadow_run,
    _m267_signal_lifecycle,
)

pytestmark = pytest.mark.skipif(
    os.getenv("SIDA_GOVERNANCE_PRIVATE_PG") != "1", reason="需显式启用独立临时 PG",
)

NEW_MIGRATIONS = (
    _m264_signal_param_version, _m265_signal_governance_metric,
    _m266_signal_shadow_run, _m267_signal_lifecycle,
)


@pytest.fixture(scope="module")
def cluster():
    bindir = Path(subprocess.check_output(["pg_config", "--bindir"], text=True).strip())
    role = "gov_" + uuid4().hex[:10]
    with tempfile.TemporaryDirectory(prefix="govpg_") as base:
        root = Path(base) / "data"
        subprocess.run([bindir / "initdb", "-D", root, "-U", role, "-A", "trust",
                        "--no-locale", "-E", "UTF8"], check=True)
        ctl = [bindir / "pg_ctl", "-D", root, "-w"]
        opts = f"-k {base} -c listen_addresses='' -c timezone=UTC"
        if os.getenv("SIDA_GOVERNANCE_TIMESCALE") == "1":
            opts += " -c shared_preload_libraries=timescaledb"
        subprocess.run(ctl + ["-l", Path(base) / "pg.log", "-o", opts, "start"], check=True)
        try:
            yield sa.URL.create("postgresql+psycopg2", username=role, database="postgres",
                                query={"host": base, "port": "5432"})
        finally:
            subprocess.run(ctl + ["stop", "-m", "fast"], check=True)


@pytest.fixture()
def pg(cluster):
    db = "test_gov_" + uuid4().hex
    admin = sa.create_engine(cluster, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        assert conn.scalar(text("show unix_socket_directories")) == cluster.query["host"]
        assert conn.scalar(text("select current_user")) == cluster.username
        conn.exec_driver_sql("CREATE DATABASE " + db)
    admin.dispose()
    eng = sa.create_engine(cluster.set(database=db))
    with eng.begin() as conn:
        assert conn.execute(text("SELECT current_database(), current_user, current_schema()")).one() == (
            db, cluster.username, "public",
        )
        _m175_decision_log(conn)
        _m261_decision_hypothesis_journal(conn)
        _m262_signal_baseline_snapshot(conn)
        _m263_signal_candidate_pool(conn)
        for fn in NEW_MIGRATIONS:
            fn(conn)
    try:
        yield eng
    finally:
        eng.dispose()


def test_migrations_264_267_are_pg_valid_and_rerunnable(pg):
    with pg.begin() as conn:
        for fn in NEW_MIGRATIONS:  # 重跑：不应 DuplicateTable / 重复种子
            fn(conn)
        tables = {r[0] for r in conn.execute(text(
            "SELECT tablename FROM pg_tables WHERE schemaname='public'"
        ))}
        assert {"signal_param_version", "signal_governance_metric",
                "signal_shadow_run", "signal_lifecycle_state",
                "signal_lifecycle_event"} <= tables
        assert conn.execute(text("SELECT count(*) FROM signal_lifecycle_state")).scalar() == 6
        assert conn.execute(text("SELECT count(*) FROM signal_lifecycle_event WHERE event_type='seed'")).scalar() == 6


def test_param_version_and_lifecycle_event_are_db_level_append_only(pg):
    with pg.begin() as conn:
        conn.execute(text(
            "INSERT INTO signal_param_version (signal_kind, version, params_json, params_hash) "
            "VALUES ('resonance3', 1, '{}', :h)"
        ), {"h": "a" * 64})
    with pytest.raises(Exception):
        with pg.begin() as conn:
            conn.execute(text("UPDATE signal_param_version SET version=2"))
    with pytest.raises(Exception):
        with pg.begin() as conn:
            conn.execute(text("DELETE FROM signal_param_version"))
    with pytest.raises(Exception):
        with pg.begin() as conn:
            conn.execute(text("UPDATE signal_lifecycle_event SET reason='tamper'"))


def test_freeze_and_metric_upsert_are_idempotent_on_pg(pg):
    v1 = gov.freeze_param_version(pg, "resonance3")
    assert v1 and v1["version"] == 1
    assert gov.freeze_param_version(pg, "resonance3")["id"] == v1["id"]
    v2 = gov.freeze_param_version(pg, "resonance3", {"signal_kind": "resonance3", "min_sample": 40})
    assert v2["version"] == 2
    fields = dict(as_of_date="20261212", metric_kind="oos", signal_kind="resonance3",
                  horizon=1, arm="verified", n_days=60, n_slots=240, verdict="retrospective",
                  pit_ok=False, insufficient=False, delta_pct=1.2, ci_low=0.4, ci_high=2.0,
                  detail_json={"folds": []})
    assert gov._write_metric(pg, **fields) is True
    fields["delta_pct"] = 1.5
    assert gov._write_metric(pg, **fields) is True
    with pg.connect() as conn:
        rows = conn.execute(text(
            "SELECT count(*), max(delta_pct) FROM signal_governance_metric"
        )).one()
    assert rows[0] == 1 and rows[1] == 1.5


def test_lifecycle_approval_roundtrip_on_pg(pg):
    prop = gov.propose_transition(
        pg, subject_key="resonance3", to_state="production",
        reason="样本外与影子均达标，申请转正", actor_id="a1", actor_role="owner",
    )
    assert prop["status"] == "pending"
    assert {s["subject_key"]: s["state"] for s in gov.lifecycle_states(pg)}["resonance3"] == "observe"
    gov.decide_proposal(pg, prop["proposal_id"], approve=True, reason="复核通过",
                        actor_id="a2", actor_role="owner")
    assert {s["subject_key"]: s["state"] for s in gov.lifecycle_states(pg)}["resonance3"] == "production"
    with pytest.raises(ValueError):
        gov.decide_proposal(pg, prop["proposal_id"], approve=True)


def test_rollback_keeps_old_tables_and_degrades_governance(pg):
    with pg.begin() as conn:
        conn.execute(text(
            "INSERT INTO decision_log (signal_kind, symbol, trade_date, created_at) "
            "VALUES ('resonance3', '600000', '20261211', '2026-12-11 16:00:00')"
        ))
        conn.execute(text(
            "INSERT INTO signal_baseline_snapshot (as_of_date, signal_kind, cohort, horizon) "
            "VALUES ('20261211', 'resonance3', 'verified', 1)"
        ))
    # 模拟回退：只删本阶段新增表（生产回退 = 旧镜像 + 保留旧表）
    with pg.begin() as conn:
        for t in ("signal_governance_metric", "signal_shadow_run", "signal_lifecycle_event",
                  "signal_lifecycle_state", "signal_param_version"):
            conn.execute(text(f"DROP TABLE {t}"))
        assert conn.execute(text("SELECT count(*) FROM decision_log")).scalar() == 1
        assert conn.execute(text("SELECT count(*) FROM signal_baseline_snapshot")).scalar() == 1
    out = gov.load_governance(pg)
    assert out["available"] is False and "未迁移" in out["reason"]
    assert gov.governance_refresh(pg, days=30, as_of="2026-12-11", ingest_shadow=False)["reason"]
