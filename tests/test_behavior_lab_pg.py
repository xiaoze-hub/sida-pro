# -*- coding: utf-8 -*-
"""P3a 行为实验室在**真 PG** 上的验收（2026-12-13）。

SQLite 证不了的四件事：
  ① 迁移 268–274 的 DDL 在 PG 上真实可用（SERIAL / DOUBLE PRECISION / 唯一索引），重跑幂等；
  ② 逐笔授权 / 撤销的 `UPDATE`+`DELETE` 在真并发语义下不会串号；
  ③ 同一文件重复导入只落一行（`ux_trade_journal_import_user_sha` 真实生效）；
  ④ 「回退」= 只删新增的 7 张表：旧表数据原样，实验室读取降级为 available=false + 原因，不 500。

默认跳过；`SIDA_BEHAVIOR_LAB_PRIVATE_PG=1` 起只监听私有 Unix socket 的临时 PG。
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

from src.core.behavior_lab import consent as consent_mod
from src.core.behavior_lab import journal as journal_mod
from src.core.behavior_lab import lab as lab_mod
from src.web.migrations import (
    _m268_trade_journal_consent, _m269_trade_journal_import, _m270_trade_journal_trade,
    _m271_behavior_lab_plan, _m272_behavior_lab_run, _m273_behavior_lab_finding,
    _m274_behavior_lab_reminder,
)

pytestmark = pytest.mark.skipif(
    os.getenv("SIDA_BEHAVIOR_LAB_PRIVATE_PG") != "1", reason="需显式启用独立临时 PG",
)

NEW_MIGRATIONS = (
    _m268_trade_journal_consent, _m269_trade_journal_import, _m270_trade_journal_trade,
    _m271_behavior_lab_plan, _m272_behavior_lab_run, _m273_behavior_lab_finding,
    _m274_behavior_lab_reminder,
)
TABLES = ("trade_journal_consent", "trade_journal_import", "trade_journal_trade",
          "behavior_lab_plan", "behavior_lab_run", "behavior_lab_finding",
          "behavior_lab_reminder")


@pytest.fixture(scope="module")
def cluster():
    bindir = Path(subprocess.check_output(["pg_config", "--bindir"], text=True).strip())
    role = "blab_" + uuid4().hex[:10]
    with tempfile.TemporaryDirectory(prefix="blabpg_") as base:
        root = Path(base) / "data"
        subprocess.run([bindir / "initdb", "-D", root, "-U", role, "-A", "trust",
                        "--no-locale", "-E", "UTF8"], check=True)
        ctl = [bindir / "pg_ctl", "-D", root, "-w"]
        opts = f"-k {base} -c listen_addresses='' -c timezone=UTC"
        subprocess.run(ctl + ["-l", Path(base) / "pg.log", "-o", opts, "start"], check=True)
        try:
            yield sa.URL.create("postgresql+psycopg2", username=role, database="postgres",
                                query={"host": base, "port": "5432"})
        finally:
            subprocess.run(ctl + ["stop", "-m", "fast"], check=True)


@pytest.fixture()
def pg(cluster):
    db = "test_blab_" + uuid4().hex
    admin = sa.create_engine(cluster, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        assert conn.scalar(text("show unix_socket_directories")) == cluster.query["host"]
        conn.exec_driver_sql("CREATE DATABASE " + db)
    admin.dispose()
    eng = sa.create_engine(cluster.set(database=db))
    with eng.begin() as conn:
        assert conn.execute(text("SELECT current_database(), current_user")).one() == (
            db, cluster.username,
        )
        for fn in NEW_MIGRATIONS:
            fn(conn)
    try:
        yield eng
    finally:
        eng.dispose()


def _rec(dt: str, side: str, qty: float, px: float, fee: float = 0.0) -> dict:
    return {"datetime": dt, "symbol": "600000.SH", "name": "浦发银行", "side": side,
            "quantity": qty, "price": px, "amount": qty * px, "fee": fee, "market": "china_a"}


def test_migrations_268_274_are_pg_valid_and_rerunnable(pg):
    with pg.begin() as conn:
        for fn in NEW_MIGRATIONS:  # 重跑：不应 DuplicateTable / 重复索引
            fn(conn)
        tables = {r[0] for r in conn.execute(
            text("SELECT tablename FROM pg_tables WHERE schemaname='public'")
        )}
        assert set(TABLES) <= tables
    # 唯一索引真实存在且列正确
    with pg.connect() as conn:
        idx = {r[0]: r[1] for r in conn.execute(text(
            "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname='public'"
        ))}
    assert "ux_trade_journal_import_user_sha" in idx
    assert "user_id" in idx["ux_trade_journal_import_user_sha"]
    assert "ux_behavior_lab_reminder_key" in idx


def test_duplicate_upload_only_one_row_on_pg(pg):
    consent_mod.grant_consent(pg, "u1")
    recs = [_rec("2026-11-02 09:35:00", "buy", 100, 10.0)]
    a = journal_mod.stage_import(pg, "u1", recs, file_sha256="c" * 64)
    b = journal_mod.stage_import(pg, "u1", recs, file_sha256="c" * 64)
    assert b["duplicate"] is True and b["import"]["id"] == a["import"]["id"]
    with pg.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM trade_journal_import")).scalar() == 1
        assert conn.execute(text("SELECT count(*) FROM trade_journal_trade")).scalar() == 1


def test_authorize_and_revoke_keep_counts_consistent_on_pg(pg):
    consent_mod.grant_consent(pg, "u1")
    imp = journal_mod.stage_import(
        pg, "u1",
        [_rec("2026-11-02 09:35:00", "buy", 100, 10.0),
         _rec("2026-11-05 10:00:00", "sell", 100, 11.0),
         _rec("2026-11-06 10:00:00", "buy", 200, 10.5)],
        file_sha256="d" * 64,
    )["import"]
    res = journal_mod.authorize_trades(pg, "u1", imp["id"], include_seqs=[1, 2])
    assert res["authorized_rows"] == 2 and res["excluded_rows"] == 1
    assert len(journal_mod.load_authorized_trades(pg, "u1")) == 2

    rev = journal_mod.revoke_import(pg, "u1", imp["id"])
    assert rev["deleted_trades"] == 3
    with pg.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM trade_journal_trade")).scalar() == 0
        row = conn.execute(text(
            "SELECT status, trade_rows, authorized_rows FROM trade_journal_import"
        )).one()
    assert tuple(row) == ("revoked", 3, 0)


def test_consent_revoke_purges_and_results_are_gone_on_pg(pg):
    consent_mod.grant_consent(pg, "u1")
    imp = journal_mod.stage_import(
        pg, "u1",
        [_rec("2026-11-02 09:35:00", "buy", 100, 10.0),
         _rec("2026-11-05 10:00:00", "sell", 100, 11.0)],
        file_sha256="e" * 64,
    )["import"]
    journal_mod.authorize_trades(pg, "u1", imp["id"], all_rows=True)
    out = lab_mod.run(pg, "u1", bars_loader=lambda s, a, b: {})
    assert out["available"] is True

    res = consent_mod.revoke_consent(pg, "u1")
    assert res["purged_trades"] == 2 and res["invalidated_runs"] == 1
    with pg.connect() as conn:
        for table in ("trade_journal_trade", "behavior_lab_run",
                      "behavior_lab_finding", "behavior_lab_reminder"):
            assert conn.execute(text(f"SELECT count(*) FROM {table}")).scalar() == 0, table


def test_rollback_is_drop_new_tables_only(pg):
    """回退方案：只删这 7 张表；旧表不动，读取端降级为 available=false。"""
    consent_mod.grant_consent(pg, "u1")
    with pg.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE legacy_probe(id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql("INSERT INTO legacy_probe VALUES (1)")
    with pg.begin() as conn:
        for table in reversed(TABLES):
            conn.exec_driver_sql(f"DROP TABLE IF EXISTS {table}")
    with pg.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM legacy_probe")).scalar() == 1
        remaining = {r[0] for r in conn.execute(
            text("SELECT tablename FROM pg_tables WHERE schemaname='public'")
        )}
    assert not (set(TABLES) & remaining)
    # 读端：没有表 → available=false + 原因，不抛 500
    out = lab_mod.latest(pg, "u1")
    assert out["available"] is False and out["reason"]
