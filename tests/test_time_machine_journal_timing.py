# -*- coding: utf-8 -*-
"""主线复核补钉（不在分支内）：授权时序这一类「看起来有授权、其实当时还没授」的边界。"""
from __future__ import annotations

import sqlalchemy as sa

import src.core.time_machine as tm
from tests.test_time_machine import engine  # noqa: F401  (fixture 复用：建表)

DAY1, DAY2, DAY3 = "2026-11-03", "2026-11-04", "2026-11-05"


def _seed(con, *, granted, authorized_at, trade_created=None, consent_scope="behavior_lab"):
    con.exec_driver_sql(
        "INSERT INTO trade_journal_consent(id,user_id,scope,consent_text,consent_version,granted_at) "
        "VALUES (1,'u1',?,'t','v1',?)", (consent_scope, granted))
    con.exec_driver_sql(
        "INSERT INTO trade_journal_import(id,user_id,consent_id,file_sha256,status,authorized_at,created_at) "
        "VALUES (1,'u1',1,'f','authorized',?,?)", (authorized_at, DAY1))
    con.exec_driver_sql(
        "INSERT INTO trade_journal_trade(user_id,import_id,seq,trade_date,symbol,side,quantity,"
        "price,amount,fee,authorized,dedupe_key,created_at) "
        "VALUES ('u1',1,1,?,'600000.SH','buy',100,8,800,5,1,'d1',?)",
        (DAY1, trade_created or DAY1))


def _journal(eng):
    return tm.build_frame(eng, symbol="600000", user_id="u1", as_of=DAY3)["layers"]["position"]["journal"]


def test_consent_granted_after_batch_authorized_fails_closed(engine):  # noqa: F811
    """先授权批次、后补同意 = 时序造假，必须不可用。"""
    with engine.begin() as con:
        _seed(con, granted=DAY3, authorized_at=DAY1)
    j = _journal(engine)
    assert j["available"] is False and j["net_quantity"] is None


def test_trade_row_written_after_replay_day_fails_closed(engine):  # noqa: F811
    """成交行是回放日之后才写进来的（后补录）→ 不能当作当时已发生。"""
    with engine.begin() as con:
        _seed(con, granted=DAY1, authorized_at=DAY1, trade_created="2026-12-01")
    j = _journal(engine)
    assert j["available"] is False and j["net_quantity"] is None


def test_healthy_row_is_available(engine):  # noqa: F811
    """对照组：时序正常时必须可用，否则上面两条会「因为永远不可用」而假通过。"""
    with engine.begin() as con:
        _seed(con, granted=DAY1, authorized_at=DAY1)
    j = _journal(engine)
    assert j["available"] is True and j["net_quantity"] == 100
